from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout, redirect_stderr
from dataclasses import replace
from functools import partial
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.daemon.delivery import ack_delivery, advance_delivery
from opena2a.daemon.events import DetectionRules, detect_events, prune_closed_events
from opena2a.daemon.orca import RuntimeSnapshot, Session
from opena2a.store import MIGRATIONS, open_db
from test_daemon_delivery import RECIPIENT, SCOPE, KEY, START, AFTER_15, AFTER_30, Transport


class EventsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / 'opena2a.sqlite'
        self.enterContext(patch.dict('os.environ', {'OPENA2A_DATA_DIR': str(self.root)}))
        self.snapshot = RuntimeSnapshot('active', True, SCOPE, (
            Session(KEY, 'codex', scope=SCOPE, waiting=True, owner=RECIPIENT.key),
        ))

    def create_event(self, conn):
        return detect_events(conn, self.snapshot, (), now=START, rules=DetectionRules())[0]

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                status = main(['events', *args])
            except SystemExit as error:
                status = error.code
        return status, out.getvalue(), err.getvalue()

    def test_show_missing_database_does_not_create_it(self):
        self.assertEqual(self.cli('show', 'evt_' + 'a' * 32), (1, 'unknown_event\n', ''))
        self.assertFalse(self.path.exists())

    def test_show_reads_p4_database_without_migrating_or_exposing_keys(self):
        # Use the P4 schema even when the current detection query has additional columns.
        with patch('opena2a.store.MIGRATIONS', MIGRATIONS[:6]):
            with closing(open_db()) as conn, conn:
                event_id = 'evt_' + 'd' * 32
                conn.execute("""
                    INSERT INTO daemon_events(id, fingerprint, code, severity, scope, scope_key,
                        runtime_key, evidence, first_at, last_at)
                    VALUES (?, ?, 'confirmation_wait', 'rootorc', 'session', ?, ?, 'agent_wait', ?, ?)
                """, (event_id, 'f' * 64, KEY, SCOPE, START, START))
                conn.commit()
                status, out, err = self.cli('show', event_id, '--json')
                self.assertEqual((status, err), (0, ''))
                self.assertNotIn(KEY, out)
                self.assertNotIn(SCOPE, out)
                self.assertEqual(json.loads(out)['scope'], 'session')
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 6)

    def test_resolve_and_escalate_are_idempotent_and_keep_results(self):
        with closing(open_db()) as conn:
            event = self.create_event(conn)
            self.assertEqual(self.cli('escalate', event.id, '--code', 'manual_review')[0], 0)
            self.assertEqual(self.cli('escalate', event.id, '--code', 'manual_review')[0], 0)
            self.assertEqual(self.cli('resolve', event.id, '--code', 'verified')[0], 0)
            self.assertEqual(self.cli('resolve', event.id, '--code', 'verified')[0], 0)
            self.assertEqual(self.cli('resolve', event.id, '--code', 'recovered')[0], 1)
            status, out, err = self.cli('show', event.id, '--json')
            self.assertEqual((status, err), (0, ''))
            view = json.loads(out)
            self.assertEqual(view['resolution']['code'], 'verified')
            self.assertEqual(view['escalation']['code'], 'manual_review')
            self.assertEqual(self.cli('resolve', event.id, '--code', 'fixture@example.com'),
                             (2, '', 'invalid_arguments\n'))

    def test_concurrent_conflicting_resolutions_have_one_winner(self):
        from opena2a.daemon.events import write_disposition

        with closing(open_db()) as conn:
            event = self.create_event(conn)
        ready = Barrier(2)

        def write(code):
            with closing(open_db()) as conn:
                ready.wait(timeout=5)
                return write_disposition(conn, event.id, 'resolve', code, now=AFTER_15)

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(write, ('verified', 'recovered')), ('resolved', 'event_conflict'))

    def test_only_current_running_claim_can_write_a_disposition(self):
        from opena2a.daemon.events import write_disposition

        with closing(open_db()) as conn:
            event = self.create_event(conn)
            with conn:
                conn.execute("""
                    INSERT INTO a2aops_runs(request_id, event_id, state, claimed_at) VALUES (?, ?, 'running', ?)
                """, ('request_fixture_current', event.id, START))
            write = partial(write_disposition, conn, event.id, 'escalate', 'manual_review', now=AFTER_15)
            self.assertEqual(write(), 'event_claimed')
            self.assertEqual(write(claim=('a2aops_runs', 'request_fixture_old')), 'stale_claim')
            self.assertEqual(write(claim=('a2aops_runs', 'request_fixture_current')), 'escalated')

    def test_concurrent_resolve_and_escalate_follow_transaction_order(self):
        from opena2a.daemon.events import write_disposition

        with closing(open_db()) as conn:
            event = self.create_event(conn)
        ready = Barrier(2)

        def write(choice):
            with closing(open_db()) as conn:
                ready.wait(timeout=5)
                return write_disposition(conn, event.id, *choice, now=AFTER_15)

        with ThreadPoolExecutor(2) as pool:
            result = list(pool.map(write, (('resolve', 'verified'), ('escalate', 'manual_review'))))
        self.assertEqual(result[0], 'resolved')
        self.assertIn(result[1], ('event_conflict', 'escalated'))
        view = json.loads(self.cli('show', event.id, '--json')[1])
        self.assertEqual(view['escalation'] is not None, result[1] == 'escalated')

    def test_new_delivery_tracks_separate_receipt_and_survives_restart(self):
        from opena2a.daemon.events import write_disposition

        transport = Transport()
        send = partial(advance_delivery, recipients=(RECIPIENT,), transport=transport)
        with closing(open_db()) as conn:
            event = self.create_event(conn)
            send(conn, event, now=START)
            original = transport.calls[-1][-1]
            write_disposition(conn, event.id, 'resolve', 'verified', now=AFTER_15)
        with closing(open_db()) as conn:
            ended = replace(self.snapshot, sessions=(replace(self.snapshot.sessions[0], waiting=False),))
            pending = detect_events(conn, ended, (), now=AFTER_30, rules=DetectionRules())
            current, = pending
            self.assertEqual(current.id, event.id)
            self.assertEqual(ack_delivery(conn, original, now=AFTER_30).status, 'acknowledged')
            self.assertEqual(send(conn, current, now=AFTER_30).codes, ('mail_accepted',))
            new = transport.calls[-1][-1]
            self.assertNotEqual(original, new)
            self.assertEqual(prune_closed_events(conn, now='2032-05-01T00:00:00Z'), 0)
            self.assertEqual(ack_delivery(conn, new, now=AFTER_30).status, 'acknowledged')
            self.assertEqual(send(conn, current, now=AFTER_30).codes, ())
            self.assertEqual(detect_events(conn, ended, (), now=AFTER_30, rules=DetectionRules()), [])
