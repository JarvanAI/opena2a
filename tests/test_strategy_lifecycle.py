from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import date
import io
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.catalog.build import Catalog
from opena2a.quota.forecast import load_quota_rules
from opena2a.router.recommend import RouteRequest, recommend
from opena2a.router.rules import RULES_PATH, RouteRulesError, load_route_rules
from opena2a.store import open_db
from opena2a.strategy import read_snapshot, save_snapshot
from opena2a.strategy_lifecycle import approval_streaks, evaluate_rule_expiry, record_approval_event
from opena2a.strategy_view import strategy_view


RULE = 'R-worker-order'
EXPIRY = '2026-12-20'


class StrategyLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(TemporaryDirectory()))
        self.data = self.workspace / 'data'
        self.folder = self.data / 'strategy'
        config = self.workspace / 'config'
        config.mkdir()
        self.enterContext(patch.dict(os.environ, {
            'OPENA2A_CONFIG_DIR': str(config), 'OPENA2A_DATA_DIR': str(self.data),
        }))
        (config / 'accounts.toml').write_text(
            '[[account]]\nid = "<fixture-claude>"\nagent = "claude"\nplan = "pro"\n', encoding='utf-8',
        )
        (config / 'strategy-expectations.toml').write_bytes(
            (RULES_PATH.parents[1] / 'strategy-expectations.example.toml').read_bytes(),
        )
        (config / 'strategy-expectations.toml').chmod(0o600)

    def rules(self, metadata='', *, warn_days=None):
        path = self.workspace / 'rules.toml'
        source = RULES_PATH.read_text(encoding='utf-8').replace(f'expires = "{EXPIRY}"\n', '')
        source = source.replace('rule_review_days = 14\n', '')
        if warn_days is not None:
            source = source.replace('[expiry]\n', f'[expiry]\nrule_review_days = {warn_days}\n')
        path.write_text(source.replace(f'[rules.{RULE}]\n', f'[rules.{RULE}]\n{metadata}'), encoding='utf-8')
        return path

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(['strategy', *args])
        return code, out.getvalue(), err.getvalue()

    def test_rule_dates_accept_quoted_and_existing_toml_dates(self):
        self.assertEqual(load_route_rules().metadata[RULE].expires, EXPIRY)
        for value in (f'"{EXPIRY}"', EXPIRY):
            with self.subTest(value=value):
                rule = load_route_rules(self.rules(f'expires = {value}\nautonomy_stage = "C"\n')).metadata[RULE]
                self.assertEqual((rule.expires, rule.autonomy_stage), (EXPIRY, 'C'))
        rule = load_route_rules(self.rules()).metadata[RULE]
        self.assertEqual((rule.expires, rule.autonomy_stage), (None, 'A'))

    def test_rule_dates_and_stage_reject_invalid_values(self):
        for field in ('expires = "2026-02-30"', 'expires = "20261220"', 'expires = "2026-W01-1"',
                      'expires = 2026-12-20T00:00:00Z', 'autonomy_stage = "D"'):
            with self.subTest(field=field), self.assertRaises(RouteRulesError):
                load_route_rules(self.rules(field + '\n'))

    def test_new_expiry_is_advisory_and_legacy_recommendation_warning_is_preserved(self):
        with closing(open_db()) as conn:
            def warnings(rules):
                return recommend(
                    conn, RouteRequest('worker', 'implement'), accounts=[], rules=rules,
                    quota_rules=load_quota_rules(), catalog=Catalog([], [], None, {}),
                    now='2026-12-21T12:00:00Z', today=date(2026, 12, 21),
                ).warnings

            warning = f'rule_premise_review:{RULE}'
            self.assertNotIn(warning, warnings(load_route_rules()))
            self.assertIn(warning, warnings(load_route_rules(self.rules(f'expires = {EXPIRY}\n'))))

    def test_expiry_classifies_day_zero_and_the_inclusive_lead_window(self):
        rules = load_route_rules().metadata
        for day, days, status in ((date(2026, 12, 21), -1, 'expired'), (date(2026, 12, 20), 0, 'expiring_soon'),
                                  (date(2026, 12, 6), 14, 'expiring_soon'), (date(2026, 12, 5), 15, 'ok')):
            with self.subTest(day=day):
                self.assertEqual(evaluate_rule_expiry(rules, today=day), [{
                    'rule_id': RULE, 'expires': EXPIRY, 'days_remaining': days, 'status': status,
                    'needs_review': status != 'ok',
                }])
        self.assertEqual(evaluate_rule_expiry(rules, today=date(2026, 12, 6), warn_days=0)[0]['status'], 'ok')

    def test_ten_approvals_are_advisory_and_an_override_resets_the_streak(self):
        self.assertEqual(approval_streaks(self.folder), {})
        self.assertFalse(self.folder.exists())
        for count in range(1, 11):
            record_approval_event(self.folder, rule_id=RULE, outcome='approved_as_proposed')
            self.assertEqual(approval_streaks(self.folder)[RULE], {
                'stage': 'A', 'streak': count, 'eligible_for_stage_b': count == 10,
            })
        path = self.folder / 'approval-streaks.json'
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        record_approval_event(self.folder, rule_id=RULE, outcome='overridden')
        self.assertEqual(approval_streaks(self.folder)[RULE], {
            'stage': 'A', 'streak': 0, 'eligible_for_stage_b': False,
        })

    def test_overrides_demote_one_stage_and_leave_other_rules_untouched(self):
        other_rule = 'R-pool-capacity'
        record_approval_event(self.folder, rule_id=other_rule, outcome='approved_as_proposed')
        record_approval_event(self.folder, rule_id=RULE, outcome='approved_as_proposed', stage='C')
        for stage in ('B', 'A', 'A'):
            record_approval_event(self.folder, rule_id=RULE, outcome='overridden')
            streaks = approval_streaks(self.folder)
            self.assertEqual(streaks[RULE], {'stage': stage, 'streak': 0, 'eligible_for_stage_b': False})
            self.assertEqual(streaks[other_rule]['streak'], 1)

    def test_simultaneous_approvals_are_all_recorded(self):
        def approve(_):
            record_approval_event(self.folder, rule_id=RULE, outcome='approved_as_proposed')

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(approve, range(12)))
        self.assertEqual(approval_streaks(self.folder)[RULE]['streak'], 12)

    def test_lifecycle_cli_inspects_and_records_only_explicit_events(self):
        with patch('opena2a.strategy_lifecycle.date', wraps=date) as clock:
            clock.today.return_value = date(2026, 12, 21)
            code, out, err = self.invoke('lifecycle', '--json')
            self.assertEqual((code, err), (0, ''))
            self.assertEqual(json.loads(out)['expiring_rules'][0]['status'], 'expired')
            self.assertEqual(json.loads(out)['streaks'], {})
            self.assertFalse(self.data.exists())
            self.assertEqual(self.invoke('lifecycle', '--record-approval', RULE)[0], 2)
            self.assertFalse(self.data.exists())
            code, out, err = self.invoke('lifecycle', '--record-approval', RULE, '--outcome', 'approved', '--json')
            self.assertEqual((code, err), (0, ''))
            self.assertEqual(json.loads(out)['streaks'][RULE]['streak'], 1)

    def test_snapshot_and_check_include_advisories_without_route_or_expectation_changes(self):
        today = date(2026, 12, 6)
        with patch('opena2a.strategy._clock', return_value=('2026-12-06T12:00:00Z', today)):
            code, out, err = self.invoke('snapshot')
            self.assertEqual((code, err), (0, ''))
            snapshot = read_snapshot(self.folder / out.strip())
            code, out, err = self.invoke('check', '--json')
            self.assertEqual((code, err), (0, ''))
            self.assertEqual(json.loads(out)['violations'], 0)
            lifecycle = snapshot['rule_lifecycle']
            self.assertEqual(json.loads(out)['rule_lifecycle'], lifecycle)
            self.assertTrue(lifecycle['expiring_rules'][0]['needs_review'])
            self.assertIn('needs_review', self.invoke('check')[1])
            code, out, err = self.invoke('snapshot', '--rules', str(self.rules()))
            self.assertEqual((code, err), (0, ''))
            without_expiry = read_snapshot(self.folder / out.strip())
            self.assertEqual(len(snapshot['routes']), 22)
            self.assertEqual(snapshot['routes'], without_expiry['routes'])
            proposal = self.rules(f'expires = "{EXPIRY}"\n', warn_days=10)
            code, out, err = self.invoke('check', '--rules', str(proposal), '--json')
            self.assertEqual((code, err), (0, ''))
            self.assertFalse(json.loads(out)['rule_lifecycle']['expiring_rules'][0]['needs_review'])
        with closing(open_db()) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM decisions').fetchone()[0], 0)

    def test_strategy_view_surfaces_lifecycle_and_accepts_legacy_snapshots(self):
        with patch('opena2a.strategy._clock', return_value=('2026-12-06T12:00:00Z', date(2026, 12, 6))):
            code, out, err = self.invoke('snapshot')
        self.assertEqual((code, err), (0, ''))
        snapshot = read_snapshot(self.folder / out.strip())
        lifecycle = snapshot.pop('rule_lifecycle')
        with patch('opena2a.strategy_lifecycle.date', wraps=date) as clock:
            clock.today.return_value = date(2026, 12, 6)
            self.assertEqual(strategy_view(self.folder)['rule_lifecycle'], lifecycle)
            clock.today.return_value = date(2026, 12, 21)
            self.assertEqual(strategy_view(self.folder)['rule_lifecycle']['expiring_rules'][0]['status'], 'expired')
        self.assertEqual(self.invoke('lifecycle', '--record-approval', RULE, '--outcome', 'approved')[0], 0)
        self.assertEqual(strategy_view(self.folder)['rule_lifecycle']['streaks'][RULE]['streak'], 1)
        save_snapshot(self.folder, 'legacy', snapshot)
        self.assertIsNone(strategy_view(self.folder)['rule_lifecycle'])
