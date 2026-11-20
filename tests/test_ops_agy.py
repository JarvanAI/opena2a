from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from opena2a.daemon.orca import RuntimeSnapshot, Session, match_screen
from opena2a.store import open_db
from test_daemon_delivery import KEY, SCOPE, START, AFTER_15, AFTER_30

VERSIONS = {'agy': '1.5.13', 'orca': '1.4.263'}


class AgyRepairTests(unittest.TestCase):
    def test_advice_checks_dependencies_and_event_identity(self):
        from opena2a.ops.agy import repair_advice

        args = dict(versions=VERSIONS, revision_verified=True, dependencies_verified=True,
                    trigger='valid_token', identity_matches=True)
        self.assertEqual(repair_advice(**args), 'recommend_probe')
        for trigger in ('token_exchange_failed', 'not_logged_in', 'token_expired'):
            self.assertEqual(repair_advice(**(args | {'trigger': trigger})), 'recommend_route')
        for changes in (
            {'revision_verified': False}, {'dependencies_verified': False}, {'identity_matches': False},
            {'versions': {}}, {'trigger': 'invented'},
        ):
            self.assertEqual(repair_advice(**(args | changes)), 'repair_review_required')

    def test_exit_codes_and_timeout_have_fixed_results(self):
        from opena2a.ops.agy import repair_result

        expected = ('route_available', 'route_unavailable', 'region_unavailable', 'cooldown',
                    'authentication_unavailable', 'quota_exhausted', 'repair_unknown')
        self.assertEqual(tuple(repair_result(code) for code in range(7)), expected)
        self.assertEqual(repair_result(None), 'repair_timeout')

    def test_eligibility_failure_is_separate_from_401(self):
        from opena2a.daemon.events import DetectionRules, detect_events

        marker = match_screen('antigravity', [
            'Eligibility check failed: POST https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist: EOF',
        ])
        self.assertEqual(marker, ('agy_eligibility_failed',))
        with TemporaryDirectory() as root, closing(open_db(Path(root) / 'runtime.sqlite')) as conn:
            session = Session(KEY, 'antigravity', scope=SCOPE, live=True, markers=marker, screen_known=True)
            event, = detect_events(conn, RuntimeSnapshot('active', True, SCOPE, (session,)), (),
                                   now=START, rules=DetectionRules())
            self.assertEqual(event.code, 'agy_eligibility_failed')

    def test_401_attempts_survive_rebinding_and_restarting(self):
        from opena2a.daemon.events import DetectionRules, detect_events
        from opena2a.ops.agy import claim_401_mail

        with TemporaryDirectory() as root:
            path = Path(root) / 'runtime.sqlite'
            original = Session(KEY, 'antigravity', scope=SCOPE, live=True, waiting=False, dispatched=True,
                               markers=('agy_unauthorized',), screen_known=True, tab_key='5' * 64,
                               last_progress_at=START, state='idle')
            for i in range(4):
                with closing(open_db(path)) as conn:
                    session = replace(original, key=str(i) * 64)
                    events = detect_events(conn, RuntimeSnapshot('active', True, SCOPE, (session,)), (),
                                           now=START, rules=DetectionRules())
                    event_id = next(event.id for event in events if event.scope_key == session.key)
                    result = claim_401_mail(conn, event_id, session, now=AFTER_15)
                    if i < 3:
                        self.assertEqual(result.code, 'mail_continue')
                        self.assertEqual(claim_401_mail(conn, event_id, session, now=AFTER_30).code, 'already_claimed')
                    else:
                        self.assertEqual(result.code, 'repair_review_required')
                    self.assertNotIn(session.key, repr(result))

    def test_protected_or_ambiguous_401_tabs_are_never_claimed(self):
        from opena2a.ops.agy import claim_401_mail

        with TemporaryDirectory() as root, closing(open_db(Path(root) / 'runtime.sqlite')) as conn:
            session = Session(KEY, 'antigravity', scope=SCOPE, live=True, waiting=False, dispatched=True,
                              markers=('agy_unauthorized',), screen_known=True, tab_key='5' * 64, state='idle')
            for updates, code in (
                ({'dispatched': False}, 'notify_only'), ({'waiting': True}, 'manual_review'),
                ({'live': False}, 'manual_review'), ({'tab_key': None}, 'manual_review'),
                ({'screen_known': False}, 'manual_review'),
                ({'markers': ('agy_eligibility_failed',)}, 'manual_review'),
            ):
                event_id = 'evt_' + 'a' * 32
                self.assertEqual(claim_401_mail(conn, event_id, replace(session, **updates), now=START).code, code)
            self.assertEqual(conn.execute('SELECT count(*) FROM agy_401_attempts').fetchone()[0], 0)


class AgyGlobalRecoveryTests(unittest.TestCase):
    def test_each_missing_experiment_requires_isolated_launch(self):
        from opena2a.ops.agy import global_switch_advice

        for missing in range(1, 5):
            self.assertEqual(global_switch_advice(True, accepted_experiments={1, 2, 3, 4} - {missing},
                                                  restored_sessions=2, observed_minutes=60),
                             'global_evidence_pending')
        self.assertEqual(global_switch_advice(False), 'global_version_unverified')
        self.assertEqual(global_switch_advice(True, accepted_experiments={1, 2, 3, 4},
                                              restored_sessions=2, observed_minutes=59), 'global_evidence_pending')
        self.assertEqual(global_switch_advice(True, accepted_experiments={1, 2, 3, 4},
                                              restored_sessions=1, observed_minutes=60), 'global_evidence_pending')
        self.assertEqual(global_switch_advice(True, accepted_experiments={1, 2, 3, 4},
                                              restored_sessions=2, observed_minutes=60), 'global_manual_review')

    def test_daemon_recommends_isolated_launch_for_agy_quota_event(self):
        from opena2a.daemon.events import _open, event_view
        from opena2a.daemon.service import record_playbook_advice

        with TemporaryDirectory() as root, closing(open_db(Path(root) / 'runtime.sqlite')) as conn:
            with conn:
                _open(conn, 'quota_limit', 'account', KEY, 'fresh_quota', START,
                      account='<agy-fixture>', agent='antigravity')
            event_id = conn.execute('SELECT id FROM daemon_events').fetchone()[0]
            versions = VERSIONS | {'agy-auth': '0.5.0', 'agyw': '0.3.0'}
            self.assertEqual(record_playbook_advice(conn, event_id, now=START, tool_versions=versions),
                             'global_evidence_pending')
            advice = event_view(conn, event_id)['advice']
            self.assertEqual(advice['next_playbook'], 'P-agyw-launch')
            self.assertEqual(advice['next_step'], 'use_isolated_launch')
            self.assertEqual(conn.execute('SELECT step FROM playbook_runs').fetchone()[0], 'advice')
