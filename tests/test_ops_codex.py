from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from opena2a.daemon.orca import RuntimeSnapshot, Session
from opena2a.quota.accounts import Account
from opena2a.quota.collect import ActiveAccount, QuotaRow
from opena2a.quota.forecast import load_quota_rules
from opena2a.router.rules import load_route_rules
from opena2a.store import open_db
from test_daemon_delivery import KEY, SCOPE, START, AFTER_15

RESET = '2031-06-01T00:00:00Z'
FROM = '<codex-old>'
TARGET = '<codex-new>'
VERSIONS = {'codex-auth': '0.11.1', 'codex': '0.169.1', 'orca': '1.4.263'}
EVENT = 'evt_' + 'a' * 32


class CodexPlaybookTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'runtime.sqlite'
        self.conn = self.enterContext(closing(open_db(self.path)))
        self.accounts = [
            Account(FROM, 'codex', 'plus', 'fixture-old', None, True),
            Account(TARGET, 'codex', 'plus', 'fixture-new', None, True),
        ]
        self.rows = [
            QuotaRow(account, 'codex', 'default', period, usage, RESET, START, 'codex-auth', 0, (), 'ok')
            for account, period, usage in ((FROM, '5h', 100), (TARGET, '5h', 30), (TARGET, 'weekly', 50))
        ]
        self.model = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high',
                      'tier': 'high', 'status': 'allowed', 'flags': [], 'pool': 'default'}
        self.session = Session(KEY, 'codex', scope=SCOPE, home='default', live=True,
                               waiting=False, state='idle', dispatched=True)
        self.snapshot = RuntimeSnapshot('active', True, SCOPE, (self.session,))

    def advise(self, **changes):
        from opena2a.ops.codex import advise_switch
        from opena2a.router.recommend import RouteRequest

        args = dict(accounts=self.accounts, rows=self.rows, active=ActiveAccount(FROM, START, 'known'),
                    has_credits=False, model=self.model, compatible_accounts={TARGET}, now=START,
                    rules=load_route_rules(), quota_rules=load_quota_rules(), versions=VERSIONS,
                    request=RouteRequest('suborc', 'investigation'))
        return advise_switch(self.conn, **(args | changes))

    def test_valid_quota_suggests_one_anonymous_target_only(self):
        advice = self.advise()
        self.assertEqual((advice.code, advice.account), ('manual_switch_review', TARGET))
        self.assertNotIn('fixture-new', repr(advice))

    def test_credits_unknown_or_available_stop_before_candidate_selection(self):
        self.assertEqual(self.advise(has_credits=None).code, 'credits_unknown')
        self.assertEqual(self.advise(has_credits=True).code, 'credits_available')

    def test_every_target_window_must_be_current_and_have_capacity(self):
        for rows in (self.rows[:-1], self.rows[:-1] + [replace(self.rows[-1], used_percent=100)],
                     self.rows[:-1] + [replace(self.rows[-1], flags=('stale',))]):
            self.assertEqual(self.advise(rows=rows).code, 'compatible_quota_unavailable')
        self.assertEqual(self.advise(compatible_accounts=set()).code, 'compatible_quota_unavailable')
        self.assertEqual(self.advise(versions={}).code, 'unsupported_version')

    def test_fresh_verified_stop_required(self):
        self.assertEqual(self.advise(rows=self.rows[1:]).code, 'quota_stop_unverified')
        self.assertEqual(self.advise(active=ActiveAccount(FROM, START, 'stale')).code, 'quota_stop_unverified')

    def test_full_census_must_remain_idle_and_keep_same_members(self):
        from opena2a.ops.codex import idle_census

        self.assertEqual(idle_census(self.snapshot, self.snapshot), 'all_idle')
        for session in (replace(self.session, state='running'), replace(self.session, live=None),
                        replace(self.session, waiting=True), replace(self.session, home=None)):
            self.assertEqual(idle_census(self.snapshot, replace(self.snapshot, sessions=(session,))),
                             'idle_unverified')
        newcomer = replace(self.session, key='5' * 64)
        self.assertEqual(idle_census(self.snapshot, replace(self.snapshot, sessions=(self.session, newcomer))),
                         'session_set_changed')

    def test_activation_requires_fresh_matching_identity_daemon_and_plan(self):
        from opena2a.ops.codex import verify_activation

        active = ActiveAccount(TARGET, AFTER_15, 'known')
        args = dict(cache=active, orca=active, expected_plan='plus', observed_plan='plus',
                    daemon_ready=True, switched_at=START, now=AFTER_15, max_age_minutes=10)
        self.assertEqual(verify_activation(FROM, TARGET, **args), 'switch_verified')
        for update in (
            dict(daemon_ready=None), dict(cache=replace(active, account=FROM)), dict(observed_plan='free'),
            dict(orca=replace(active, observed_at=START)),
        ):
            self.assertEqual(verify_activation(FROM, TARGET, **(args | update)), 'switch_unverified')

    def test_resume_policy_protects_unverified_or_non_dispatch_targets(self):
        from opena2a.daemon.orca import resume_action

        args = dict(original=self.session, current=self.session, switch_verified=True, interactive=True,
                    git_checked=True, composer_ready=True, mail='failed')
        self.assertEqual(resume_action(**args), 'terminal_once')
        for update, expected in (
            (dict(mail='unattempted'), 'mail_continue'), (dict(mail='accepted'), 'check_progress'),
            (dict(mail='progressing'), 'resumed'), (dict(mail='unknown'), 'manual_review'),
            (dict(interactive=False, current=replace(self.session, live=False)), 'redispatch_review'),
            (dict(current=replace(self.session, key='5' * 64)), 'manual_review'),
            (dict(current=replace(self.session, dispatched=False)), 'notify_only'),
            (dict(current=replace(self.session, waiting=True)), 'manual_review'),
            (dict(composer_ready=False), 'manual_review'), (dict(git_checked=False), 'manual_review'),
            (dict(switch_verified=False), 'manual_review'),
        ):
            self.assertEqual(resume_action(**(args | update)), expected)

    def test_continue_nonce_is_stable_and_terminal_claim_survives_restart(self):
        from opena2a.ops.codex import claim_terminal_continue, continue_nonce

        with self.conn:
            self.conn.execute("""
                INSERT INTO daemon_events(id, fingerprint, code, severity, scope, scope_key,
                    evidence, first_at, last_at)
                VALUES (?, 'fingerprint', 'quota_limit', 'rootorc', 'account',
                    'key', 'fresh_quota', ?, ?)
            """, (EVENT, START, START))
        self.assertEqual(continue_nonce(EVENT, KEY), continue_nonce(EVENT, KEY))
        self.assertNotEqual(continue_nonce(EVENT, KEY), continue_nonce(EVENT, '5' * 64))

        def claim(_):
            with closing(open_db(self.path)) as conn:
                return claim_terminal_continue(conn, EVENT, now=AFTER_15)

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(claim, (1, 2)), (True, False))
        self.assertFalse(claim(None))
