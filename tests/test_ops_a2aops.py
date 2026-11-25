from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
from shutil import which
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from opena2a.daemon.events import _open, event_view
from opena2a.runner import CommandError
from opena2a.store import open_db
from test_daemon_delivery import START


SESSION = 'session-00000000-0000-4000-8000-000000000001'


class A2AOpsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.database = self.root / 'runtime.sqlite'

    def event(self):
        with closing(open_db(self.database)) as conn, conn:
            _open(conn, 'stalled', 'local', uuid4().hex, 'structured_stall', START)
            return conn.execute('SELECT id FROM daemon_events ORDER BY rowid DESC').fetchone()[0]

    def run_agent(self, event, runner):
        from opena2a.ops.a2aops import run_event

        with closing(open_db(self.database)) as conn:
            return run_event(conn, self.root, event, now=START, harness=runner)

    @unittest.skipUnless(os.name == 'posix', 'A2AOps persistence is supported on POSIX')
    def test_first_turn_creates_session_and_restart_adopts_it(self):
        calls = []

        def harness(view, session, request):
            calls.append((view, session))
            return SESSION, ['events', 'escalate', view['id'], '--code', 'manual_review']

        first, second = self.event(), self.event()
        self.assertEqual(self.run_agent(first, harness), 'escalated')
        self.assertEqual(self.run_agent(second, harness), 'escalated')
        self.assertEqual([call[1] for call in calls], [None, SESSION])
        self.assertEqual({call[0]['id'] for call in calls}, {first, second})
        self.assertNotIn('deliveries', calls[0][0])
        sid = self.root / 'a2aops-session'
        self.assertEqual(stat.S_IMODE(sid.stat().st_mode), 0o600)
        self.assertEqual(sid.read_text(encoding='utf-8').strip(), SESSION)

    @unittest.skipUnless(os.name == 'posix', 'A2AOps persistence is supported on POSIX')
    def test_only_one_persistent_turn_runs_at_a_time(self):
        from threading import Event

        entered, release = Event(), Event()
        first, second = self.event(), self.event()

        def harness(view, session, request):
            entered.set()
            self.assertTrue(release.wait(timeout=3))
            return SESSION, ['events', 'resolve', view['id'], '--code', 'verified']

        with ThreadPoolExecutor(2) as pool:
            active = pool.submit(self.run_agent, first, harness)
            try:
                self.assertTrue(entered.wait(timeout=2))
                self.assertEqual(self.run_agent(second, harness), 'a2aops_busy')
            finally:
                release.set()
            self.assertEqual(active.result(), 'resolved')

    @unittest.skipUnless(os.name == 'posix', 'A2AOps persistence is supported on POSIX')
    def test_scope_rejects_other_events_files_shell_and_free_text(self):
        from opena2a.ops.a2aops import authorize_intent

        first, other = self.event(), self.event()
        with closing(open_db(self.database)) as conn:
            view = event_view(conn, first, minimal=True)
        for intent in (
            ['events', 'resolve', other, '--code', 'verified'],
            ['events', 'resolve', first, '--code', 'fixture@example.com'],
            ['events', 'resolve', first, '--code', 'verified', '--extra'],
            ['bash', '-c', 'pwd'], ['read_file', 'fixture.txt'], ['codex-auth', 'current'],
            ['playbook', 'show', 'P-grok-switch'], 'escalate',
        ):
            self.assertIsNone(authorize_intent(view, intent))
        self.assertEqual(authorize_intent(view, ['events', 'resolve', first, '--code', 'verified']),
                         ('resolve', 'verified'))
        status = self.run_agent(first, lambda view, sess, req: (SESSION, ['events', 'resolve', other, '--code', 'verified']))
        self.assertEqual(status, 'a2aops_invalid_intent')

    @unittest.skipUnless(os.name == 'posix', 'A2AOps persistence is supported on POSIX')
    def test_crash_or_timeout_retains_known_session_for_next_event(self):
        self.assertEqual(self.run_agent(self.event(), lambda *args: (SESSION, None)), 'a2aops_no_result')
        for cause in ('timeout', 'exit_1', 'session_missing'):
            def failure(view, session, request):
                self.assertEqual(session, SESSION)
                raise CommandError(cause)

            expected = {'timeout': 'a2aops_timeout', 'exit_1': 'a2aops_failed',
                        'session_missing': 'a2aops_session_unknown'}[cause]
            self.assertEqual(self.run_agent(self.event(), failure), expected)
        self.assertEqual((self.root / 'a2aops-session').read_text(encoding='utf-8').strip(), SESSION)

    @unittest.skipUnless(os.name == 'posix', 'A2AOps persistence is supported on POSIX')
    def test_failed_first_start_removes_marker_and_allows_next_event_to_create_session(self):
        marker = self.root / 'a2aops-session'
        for failure, expected in (
            (CommandError('timeout'), 'a2aops_timeout'),
            (CommandError('stopped'), 'a2aops_failed'),
            (ValueError('fixture error'), 'a2aops_failed'),
            (KeyboardInterrupt(), None),
            (None, 'a2aops_session_unknown'),
        ):
            with self.subTest(failure=failure):
                marker.unlink(missing_ok=True)

                def failed(view, session, request):
                    self.assertIsNone(session)
                    self.assertEqual(marker.read_text(encoding='utf-8'), 'starting\n')
                    if failure is not None:
                        raise failure
                    return 'invalid-session', None

                if expected is None:
                    with self.assertRaises(KeyboardInterrupt):
                        self.run_agent(self.event(), failed)
                else:
                    self.assertEqual(self.run_agent(self.event(), failed), expected)
                self.assertFalse(marker.exists())

                def retry(view, session, request):
                    self.assertIsNone(session)
                    return SESSION, None

                self.assertEqual(self.run_agent(self.event(), retry), 'a2aops_no_result')
                self.assertEqual(marker.read_text(encoding='utf-8').strip(), SESSION)

    @unittest.skipUnless(os.name == 'posix', 'A2AOps persistence is supported on POSIX')
    def test_first_timeout_retains_session_if_native_harness_proved_its_id(self):
        from opena2a.ops.a2aops import NativeDsh

        def runner(argv, *, env, timeout, max_bytes):
            if argv == ['dsh', '--version']:
                return '0.2.2-rc.3\n'
            turn = Path(env['OPENA2A_A2AOPS_TURN'])
            (turn / 'session.json').write_text(json.dumps({'session_id': SESSION, 'ready': True}), encoding='utf-8')
            raise CommandError('timeout')

        status = self.run_agent(self.event(), NativeDsh(self.root, runner=runner))
        self.assertEqual(status, 'a2aops_timeout')
        self.assertEqual((self.root / 'a2aops-session').read_text(encoding='utf-8').strip(), SESSION)

    @unittest.skipUnless(os.name == 'posix', 'A2AOps persistence is supported on POSIX')
    def test_abandoned_start_marker_allows_session_creation_after_restart(self):
        marker = self.root / 'a2aops-session'
        marker.write_text('starting\n', encoding='utf-8')

        def harness(view, session, request):
            self.assertIsNone(session)
            return SESSION, None

        self.assertEqual(self.run_agent(self.event(), harness), 'a2aops_no_result')
        self.assertEqual(marker.read_text(encoding='utf-8').strip(), SESSION)

    @unittest.skipUnless(os.name == 'posix', 'A2AOps persistence is supported on POSIX')
    def test_dsh_call_uses_native_profile_and_event_only_prompt(self):
        from opena2a.ops.a2aops import NativeDsh

        events = []

        def runner(argv, *, env, timeout, max_bytes):
            if argv == ['dsh', '--version']:
                return '0.2.2-rc.3\n'
            events.append(argv)
            turn = Path(env['OPENA2A_A2AOPS_TURN'])
            self.assertIn('model: deepseek-flash', (turn / 'patch.yml').read_text(encoding='utf-8'))
            event = json.loads((turn / 'input.json').read_text(encoding='utf-8'))['event']
            (turn / 'session.json').write_text(json.dumps({'session_id': SESSION, 'ready': True}), encoding='utf-8')
            (turn / 'intent.json').write_text(json.dumps(['events', 'resolve', event['id'], '--code', 'verified']), encoding='utf-8')
            return json.dumps({'type': 'session', 'sessionId': SESSION}) + '\n'

        invoke = NativeDsh(self.root, runner=runner)
        event = self.event()
        self.assertEqual(self.run_agent(event, invoke), 'resolved')
        self.assertEqual(events[0][:3], ['dsh', '--profile', 'headless'])
        self.assertEqual(events[0][-2:], ['--json', event])
        self.assertNotIn('--session-id', events[0])

    def test_agy_turn_receives_only_fixed_receipt_for_its_event(self):
        from opena2a.ops.a2aops import NativeDsh
        from opena2a.daemon.delivery import atomic_private_text
        from opena2a.timeutil import format_utc

        event = {'id': 'evt_' + 'a' * 32, 'code': 'quota_limit', 'severity': 'rootorc',
                 'scope': 'account', 'playbook': 'P-agy-global-switch'}
        receipt = {'event_id': event['id'], 'state': 'restored', 'observation': 'observing',
                   'updated_at': format_utc(), 'draft': 'fixture private text'}
        atomic_private_text(self.root / 'agy-switch' / 'events' / (event['id'] + '.json'), json.dumps(receipt))

        def runner(argv, *, env, timeout, max_bytes):
            if argv[-1] == '--version':
                return '0.2.2-rc.3'
            turn = Path(env['OPENA2A_A2AOPS_TURN'])
            view = json.loads((turn / 'input.json').read_text(encoding='utf-8'))
            self.assertEqual(view['agy_switch'], {'state': 'restored', 'observation': 'observing'})
            self.assertNotIn('fixture private text', json.dumps(view))
            atomic_private_text(turn / 'session.json', json.dumps({'ready': True, 'session_id': SESSION}))
            return json.dumps({'type': 'session', 'sessionId': SESSION})

        self.assertEqual(NativeDsh(self.root, runner=runner)(event, None, 'fixture-request'), (SESSION, None))

    @unittest.skipUnless(which('node'), 'Node is needed to exercise the DSH harness module.')
    def test_agy_harness_rejects_other_events_and_step_arguments(self):
        event_id = 'evt_' + 'a' * 32
        body = {'event': {'id': event_id, 'playbook': 'P-agy-global-switch'},
                'body': 'fixture', 'codes': {'resolve': [], 'escalate': []},
                'agy_switch': {'state': 'restored', 'observation': 'observed'}}
        (self.root / 'input.json').write_text(json.dumps(body), encoding='utf-8')
        harness = Path(__file__).resolve().parents[1] / 'opena2a/data/a2aops/harness.mjs'
        # A fixture context exercises the actual registered tool, without DSH or Orca.
        script = '''
const { apply } = await import(process.argv[1]);
const eventId = process.argv[2];
const tools = new Map();
apply({
  headlessStartup: { task: eventId },
  tools: { register(tool) { tools.set(tool.name, tool); } },
  on() {},
  provide() {}
});
const tool = tools.get('agy_switch_status');
const state = JSON.parse(await tool.execute({ event_id: eventId }));
if (state.state !== 'restored') throw Error('missing result');
for (const args of [{ event_id: 'evt_' + 'b'.repeat(32) }, { event_id: eventId, step: 'switch' }]) {
  try {
    await tool.execute(args);
  } catch (error) {
    if (error.message === 'opena2a_scope_denied') continue;
    throw error;
  }
  throw Error('scope violation');
}
if (tools.has('bash') || tools.has('agy_switch_apply')) throw Error('unexpected write tool');
'''
        result = subprocess.run([which('node'), '--input-type=module', '-e', script,
                                 harness.as_uri(), event_id], cwd=self.root,
                                env={'OPENA2A_A2AOPS_TURN': str(self.root)}, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
