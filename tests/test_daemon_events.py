from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from opena2a.daemon.orca import RuntimeSnapshot, Session, match_screen
from opena2a.quota.collect import ActiveAccount, QuotaRow
from opena2a.store import open_db

BEGAN = '2031-05-01T12:00:00Z'
LATEST = '2031-05-01T12:16:00Z'
RESET = '2031-05-01T13:00:00Z'
KEY = '1' * 64
SCOPE = '2' * 64


def session(**changes):
    return replace(Session(KEY, 'antigravity', scope=SCOPE, live=True, started_at=BEGAN,
                           dispatched=True), **changes)


class EventsTests(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / 'events.sqlite'
        self.conn = self.enterContext(closing(open_db(self.db)))

    def poll(self, *sessions, at=LATEST, rows=(), active=None, complete=True, credits=()):
        from opena2a.daemon.events import DetectionRules, detect_events
        return detect_events(self.conn, RuntimeSnapshot('active', complete, SCOPE, sessions), rows,
                             now=at, rules=DetectionRules(), active_accounts=active, credits=credits)

    def codes(self, *sessions, **kwargs):
        return {event.code for event in self.poll(*sessions, **kwargs)}

    def test_finished_without_done_and_agy_quota_marker_reports_limit(self):
        stopped = session(stop_reason='finished', live=False)
        self.assertEqual(self.codes(stopped), {'ended_without_report'})
        marker = match_screen('antigravity', ['Individual quota reached. Resets in 1h 2m'], stopped=True)
        stopped = replace(stopped, markers=marker, screen_known=True)
        self.assertEqual(self.codes(stopped), {'quota_limit'})
        self.assertEqual(self.codes(replace(stopped, done=True)), set())

    def test_confirmation_wait_covers_trust_external_read_and_command(self):
        for line, expected in (
            ('Do you trust the files in this folder?', 'trust_wait'),
            ('Allow reading files outside the workspace?', 'external_read_wait'),
            ('Do you want to run this command?', 'command_wait'),
        ):
            with self.subTest(line=line):
                marks = match_screen('codex', [line], waiting=True)
                self.assertEqual(marks, (expected,))
                self.assertEqual(self.codes(session(agent='codex', waiting=True, markers=marks,
                                                    state='start_unknown')), {'confirmation_wait'})
        self.assertEqual(self.codes(session(agent='codex', waiting=True)), {'confirmation_wait'})
        self.assertEqual(self.codes(session(agent='codex', waiting=False)), set())

    def test_codex_start_unknown_with_progress_does_not_alert_stuck(self):
        uncertain = session(agent='codex', state='start_unknown')
        self.assertEqual(self.codes(uncertain, at='2031-05-01T12:09:00Z'), set())
        self.assertEqual(self.codes(uncertain, at='2031-05-01T12:10:00Z'), set())
        self.assertEqual(self.codes(uncertain, at='2031-05-01T12:10:00Z'), set())
        self.assertEqual(self.codes(uncertain, at='2031-05-01T12:11:00Z'), {'start_unconfirmed'})
        self.assertEqual(self.codes(replace(uncertain, last_progress_at='2031-05-01T12:01:00Z')), set())
        self.assertEqual(self.codes(replace(uncertain, state='running')), set())

    def test_agy_401_and_explicit_auth_failure_have_safe_scope(self):
        self.assertEqual(match_screen('antigravity', ['> Error: 401 Unauthorized',
            'Error: 401 Unauthorized from https://unrelated.example.com']), ())
        marker = match_screen('antigravity', ['Error: 401 Unauthorized'])
        self.assertEqual(marker, ('agy_unauthorized',))
        event = self.poll(session(home='isolated', markers=marker, screen_known=True))[0]
        self.assertEqual((event.code, event.scope, event.account), ('agy_unauthorized', 'session', None))
        self.assertEqual(self.codes(session(home='isolated', state='running', screen_known=True)), set())
        markers = match_screen('codex', ['Authentication failed. Please log in again.'])
        self.assertEqual(self.codes(session(agent='codex', markers=markers, screen_known=True)), {'authentication_failed'})

    def test_idle_requires_positive_evidence_for_over_fifteen_minutes(self):
        idle = session(state='idle', waiting=False)
        self.assertEqual(self.codes(idle, at=BEGAN), set())
        self.assertEqual(self.codes(idle, at='2031-05-01T12:15:00Z'), set())
        self.assertEqual(self.codes(idle), {'idle'})
        self.assertEqual(self.codes(replace(idle, state='running'), at='2031-05-01T12:17:00Z'), set())
        self.assertEqual(self.codes(idle, at='2031-05-01T12:18:00Z'), set())

    def test_idle_rules_only_watch_dispatched_workers(self):
        idle = session(state='idle', waiting=False)
        for i, owner in enumerate((None, '3' * 64), 4):
            for j, state in enumerate(('idle', 'stalled', 'start_unknown'), 1):
                with self.subTest(owner=owner, state=state):
                    other = Session((str(i) + str(j)) * 32, 'antigravity', scope=SCOPE,
                                    live=True, waiting=False, started_at=BEGAN, owner=owner, state=state)
                    self.assertEqual(self.codes(other, at=BEGAN), set())
                    self.assertEqual(self.codes(other), set())
                    self.assertEqual(self.codes(other, at='2031-05-01T12:17:00Z'), set())
        self.assertEqual(self.codes(idle, at=BEGAN), set())
        self.assertEqual(self.codes(idle), {'idle'})
        self.assertEqual(self.codes(replace(idle, dispatched=False), at='2031-05-01T12:17:00Z'), set())

    def test_tab_loss_requires_complete_repeated_observations(self):
        reference = {'terminal_handle': 'term_fixture'}
        self.assertEqual(self.codes(session(expected=True, session_ref=reference), at=BEGAN), set())
        self.assertEqual(self.codes(complete=False, at='2031-05-01T12:01:00Z'), set())
        self.assertEqual(self.codes(at='2031-05-01T12:02:00Z'), set())
        missing, = self.poll(at='2031-05-01T12:03:00Z')
        self.assertEqual(missing.code, 'tab_missing')
        self.assertEqual(missing.session_ref, reference)
        self.assertEqual(self.codes(session(done=True), at='2031-05-01T12:04:00Z'), set())

    def test_event_lifecycle_survives_restart_without_copying_screen_or_mail(self):
        waiting = session(waiting=True, markers=('trust_wait', 'fixture@example.com'))
        first = self.poll(waiting, at=BEGAN)[0]
        with closing(open_db(self.db)) as new:
            from opena2a.daemon.events import DetectionRules, detect_events
            again = detect_events(new, RuntimeSnapshot('active', True, SCOPE, (waiting,)), (),
                                  now=LATEST, rules=DetectionRules())[0]
            self.assertEqual(first.id, again.id)
        self.poll(session(waiting=False), at='2031-05-01T12:17:00Z')
        self.assertNotEqual(first.id, self.poll(waiting, at='2031-05-01T12:18:00Z')[0].id)
        self.assertNotIn('fixture@example.com', '\n'.join(self.conn.iterdump()))

    def test_closed_events_are_pruned_after_retention(self):
        from opena2a.daemon.events import prune_closed_events
        first = self.poll(session(waiting=True), at=BEGAN)[0]
        self.poll(session(waiting=False), at=LATEST)
        with self.conn:
            self.conn.execute('INSERT INTO daemon_deliveries(event_id, recipient_key, receipt_id) VALUES (?,?,?)',
                              (first.id, KEY, 'receipt_fixture'))
        still_open = self.poll(session(waiting=True), at='2031-05-01T12:17:00Z')[0]
        self.assertEqual(prune_closed_events(self.conn, now='2031-06-01T12:00:00Z', retention_days=45), 0)
        self.assertEqual(prune_closed_events(self.conn, now='2031-07-01T12:00:00Z', retention_days=45), 1)
        self.assertEqual([row['id'] for row in self.conn.execute('SELECT id FROM daemon_events')], [still_open.id])
        self.assertEqual(self.conn.execute('SELECT count(*) FROM daemon_deliveries').fetchone()[0], 0)

    def test_severity_distinguishes_reset_recovery_rootorc_and_human(self):
        account = '<agy-test>'
        active = {'antigravity': ActiveAccount(account, LATEST, 'known')}
        row = QuotaRow(account, 'antigravity', 'gemini', 'weekly', 100, RESET, LATEST, 'orca', 0, (), 'ok')
        stopped = session(home='default', pools=('gemini',), stop_reason='finished',
                          markers=('agy_quota_limit',), screen_known=True)
        alerts = self.poll(stopped, rows=[row], active=active, credits=[
            SimpleNamespace(account=account, observed_at=LATEST, available=1, expiries=(RESET,)),
        ])
        self.assertEqual({(event.code, event.severity) for event in alerts},
                         {('quota_limit', 'rootorc'), ('reset_card_available', 'human')})
        self.assertEqual(self.codes(rows=(), active=active, at=RESET), set())
        reason = self.conn.execute("SELECT close_reason FROM daemon_events WHERE code='quota_limit'").fetchone()[0]
        self.assertEqual(reason, 'window_reset')

    def test_unused_quota_notice_deduplicates_by_reset_window(self):
        from opena2a.daemon.events import DetectionRules, detect_events
        from opena2a.quota.forecast import Forecast
        from opena2a.router.capacity import WindowCapacity
        from opena2a.router.recommend import WindowEvidence
        row = QuotaRow('<agy-test>', 'antigravity', 'gemini', 'weekly', 56, RESET, LATEST, 'orca', 0, (), 'ok')
        active = {'antigravity': ActiveAccount(row.account, LATEST, 'known')}
        snap = RuntimeSnapshot('active', True, SCOPE)
        detection = DetectionRules()

        def observe(forecast):
            window = WindowEvidence(WindowCapacity('weekly', 3, 6, 7), row, 'ok', forecast)
            return detect_events(self.conn, snap, [row], now=LATEST, rules=detection,
                                 active_accounts=active, unused_windows=(window,))

        self.assertEqual(observe(Forecast('insufficient')), [])
        notice = observe(Forecast('lasts_to_reset', unused_at_reset=18))[0]
        self.assertEqual((notice.code, notice.unused_tasks, notice.unused_points),
                         ('unused_quota_at_reset', 3, 18))
        self.assertEqual(observe(Forecast('lasts_to_reset', unused_at_reset=18))[0].id, notice.id)

    def test_absent_session_closes_transient_alerts_and_expires_old_tab_missing(self):
        self.assertEqual(self.codes(session(expected=True, waiting=True), at=BEGAN), {'confirmation_wait'})
        self.assertEqual(self.codes(at='2031-05-01T12:01:00Z'), {'confirmation_wait'})
        self.assertEqual(self.codes(at='2031-05-01T12:02:00Z'), {'tab_missing'})
        wait_reason = self.conn.execute(
            "SELECT close_reason FROM daemon_events WHERE code='confirmation_wait'"
        ).fetchone()[0]
        self.assertEqual(wait_reason, 'session_absent')
        # Still open before 24h, auto-expires at >= 24h.
        self.assertEqual(self.codes(at='2031-05-02T12:01:00Z'), {'tab_missing'})
        self.assertEqual(self.codes(at='2031-05-02T12:03:00Z'), set())
        missing_reason = self.conn.execute(
            "SELECT close_reason FROM daemon_events WHERE code='tab_missing'"
        ).fetchone()[0]
        self.assertEqual(missing_reason, 'session_expired')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM daemon_session_health').fetchone()[0], 0)

    def test_runtime_restart_closes_stale_session_events_from_old_runtime(self):
        from opena2a.daemon.events import DetectionRules, detect_events

        self.assertEqual(self.codes(session(expected=True, waiting=True), at=BEGAN), {'confirmation_wait'})
        new_scope = '3' * 64
        events = detect_events(
            self.conn, RuntimeSnapshot('active', True, new_scope, ()), (),
            now=LATEST, rules=DetectionRules(),
        )
        self.assertEqual(events, [])
        row = self.conn.execute(
            "SELECT closed_at, close_reason FROM daemon_events WHERE code='confirmation_wait'"
        ).fetchone()
        self.assertEqual((row['closed_at'], row['close_reason']), (LATEST, 'runtime_restarted'))
        self.assertEqual(self.conn.execute('SELECT count(*) FROM daemon_session_health').fetchone()[0], 0)
