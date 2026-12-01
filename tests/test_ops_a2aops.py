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
from unittest.mock import patch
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

    def tool_failure(self, code='launch_statusline_skipped'):
        from opena2a.daemon.events import open_tool_failure

        with closing(open_db(self.database)) as conn:
            open_tool_failure(conn, 'agy_launch', code, START)
            return conn.execute("SELECT id FROM daemon_events WHERE code = 'tool_failed' ORDER BY rowid DESC").fetchone()[0]

    def disposition(self, event):
        with closing(open_db(self.database)) as conn:
            row = conn.execute('SELECT resolution_code, escalation_code FROM daemon_events WHERE id = ?', (event,)).fetchone()
            return row['resolution_code'] or row['escalation_code']

    @unittest.skipUnless(os.name == 'posix', 'A2AOps persistence is supported on POSIX')
    def test_listed_repair_runs_in_the_service_and_records_its_result(self):
        from opena2a.ops import repairs

        for works, status, code in ((True, 'resolved', 'recovered'), (False, 'escalated', 'operation_failed')):
            with self.subTest(works=works), patch.dict(repairs.REPAIRS, {'agy_display_settings': lambda: works}):
                event = self.tool_failure()
                self.assertEqual(self.run_agent(event, lambda view, s, r: (SESSION, ['repair', 'agy_display_settings', view['id']])),
                                 status)
                self.assertEqual(self.disposition(event), code)
                with closing(open_db(self.database)) as conn:
                    conn.execute("UPDATE daemon_events SET closed_at = ? WHERE id = ?", (START, event))
                    conn.commit()

    @unittest.skipUnless(os.name == 'posix', 'A2AOps persistence is supported on POSIX')
    def test_repair_scope_is_the_failure_and_its_listed_repairs(self):
        from opena2a.ops.a2aops import authorize_intent

        failure, other, stalled = self.tool_failure(), self.tool_failure('launch_unavailable'), self.event()
        with closing(open_db(self.database)) as conn:
            views = {event: event_view(conn, event, minimal=True) for event in (failure, other, stalled)}
        self.assertEqual(authorize_intent(views[failure], ['repair', 'agy_display_settings', failure]),
                         ('repair', 'agy_display_settings'))
        for view, intent in ((views[failure], ['repair', 'agy_display_settings', other]),
                             (views[failure], ['repair', 'bash', failure]),
                             (views[failure], ['repair', 'agy_display_settings', failure, '--all']),
                             (views[other], ['repair', 'agy_display_settings', other]),
                             (views[stalled], ['repair', 'agy_display_settings', stalled])):
            with self.subTest(intent=intent):
                self.assertIsNone(authorize_intent(view, intent))
        ran = []
        with patch.dict('opena2a.ops.repairs.REPAIRS', {'agy_display_settings': lambda: ran.append(1) or True}):
            status = self.run_agent(other, lambda view, s, r: (SESSION, ['repair', 'agy_display_settings', view['id']]))
        self.assertEqual((status, ran), ('a2aops_invalid_intent', []))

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
            events.append(argv)
            self.assertEqual(env['DEEPSEEK_API_KEY'], 'fixture-key')
            turn = Path(env['OPENA2A_A2AOPS_TURN'])
            self.assertIn('model: deepseek-flash', (turn / 'patch.yml').read_text(encoding='utf-8'))
            record = json.loads((turn / 'input.json').read_text(encoding='utf-8'))
            self.assertEqual(record['repairs'], [])
            event = record['event']
            (turn / 'session.json').write_text(json.dumps({'session_id': SESSION, 'ready': True}), encoding='utf-8')
            (turn / 'intent.json').write_text(json.dumps(['events', 'resolve', event['id'], '--code', 'verified']), encoding='utf-8')
            return json.dumps({'type': 'session', 'sessionId': SESSION}) + '\n'

        invoke = NativeDsh(self.root, runner=runner)
        event = self.event()
        with patch('opena2a.strategy_review.dsh_api_key', return_value='fixture-key'):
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

    @unittest.skipUnless(which('node'), 'Node is needed to exercise the DSH harness module.')
    def test_harness_offers_only_the_listed_repairs_for_its_event(self):
        event_id = 'evt_' + 'a' * 32
        harness = Path(__file__).resolve().parents[1] / 'opena2a/data/a2aops/harness.mjs'
        script = '''
import { readFileSync } from 'node:fs';
const { apply } = await import(process.argv[1]);
const eventId = process.argv[2];
const tools = new Map();
apply({
  headlessStartup: { task: eventId },
  tools: { register(tool) { tools.set(tool.name, tool); } },
  on() {},
  provide() {}
});
const repair = tools.get('repair_run');
if (process.argv[3] === 'none') {
  if (repair) throw Error('unlisted repair tool');
  process.exit(0);
}
if (JSON.stringify(repair.parameters.properties.action.enum) !== '["agy_display_settings"]') throw Error('enum');
for (const args of [{ event_id: 'evt_' + 'b'.repeat(32), action: 'agy_display_settings' },
                    { event_id: eventId, action: 'bash' },
                    { event_id: eventId, action: 'agy_display_settings', all: 'yes' }]) {
  try {
    await repair.execute(args);
  } catch (error) {
    if (error.message === 'opena2a_scope_denied') continue;
    throw error;
  }
  throw Error('scope violation');
}
await repair.execute({ event_id: eventId, action: 'agy_display_settings' });
const intent = JSON.parse(readFileSync('intent.json', 'utf8'));
if (JSON.stringify(intent) !== JSON.stringify(['repair', 'agy_display_settings', eventId])) throw Error('intent');
'''
        for repairs in (['agy_display_settings'], []):
            with self.subTest(repairs=repairs):
                (self.root / 'intent.json').unlink(missing_ok=True)
                body = {'event': {'id': event_id, 'playbook': 'P-tool-failure'}, 'body': 'fixture',
                        'codes': {'resolve': ['recovered'], 'escalate': ['manual_review']}, 'repairs': repairs}
                (self.root / 'input.json').write_text(json.dumps(body), encoding='utf-8')
                result = subprocess.run([which('node'), '--input-type=module', '-e', script,
                                         harness.as_uri(), event_id, 'listed' if repairs else 'none'],
                                        cwd=self.root, env={'OPENA2A_A2AOPS_TURN': str(self.root)}, text=True,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)

    def _catalog_event(self, code='catalog_unmapped'):
        with closing(open_db(self.database)) as conn, conn:
            _open(conn, code, 'local', uuid4().hex, 'cached_catalog_delta', START)
            return conn.execute('SELECT id FROM daemon_events ORDER BY rowid DESC').fetchone()[0]

    @unittest.skipUnless(os.name == 'posix', 'A2AOps persistence is supported on POSIX')
    def test_scoped_config_write_validates_backs_up_and_rolls_back_on_error(self):
        from opena2a.ops.a2aops import authorize_intent

        cfg = self.root / 'cfg'
        cfg.mkdir()
        aa_map = cfg / 'aa-map.toml'
        original = (
            'schema_version = 1\n'
            '[[entries]]\nagent = "codex"\nmodel = "existing"\npool = "default"\n'
        )
        aa_map.write_text(original, encoding='utf-8')
        aa_map.chmod(0o600)

        with closing(open_db(self.database)) as conn, conn:
            cur = conn.execute("""
                INSERT INTO inventory_runs(agent, observed_at, ok, error, source)
                VALUES ('cursor', ?, 1, NULL, 'cli:cursor-agent')
            """, (START,))
            conn.execute("""
                INSERT INTO inventory_models(run_id, model, effort, cli_model_id)
                VALUES (?, 'custom-model', NULL, 'custom-model')
            """, (cur.lastrowid,))

        ev = self._catalog_event('catalog_unmapped')
        stalled = self.event()
        with closing(open_db(self.database)) as conn:
            ev_view = event_view(conn, ev, minimal=True)
            stalled_view = event_view(conn, stalled, minimal=True)

        # Out-of-whitelist and out-of-scope targets are rejected.
        for bad in (
            ['config_write', 'secrets.env', ev, 'KEY=1'],
            ['config_write', 'accounts.toml', ev, 'schema_version = 1\n'],
            ['config_write', '../daemon.toml', ev, 'a2aops = true\n'],
            ['config_write', 'agyw_settings:profile1', ev, '{}'],
            ['config_write', 'labels', ev, 'schema_version = 1\n'],
            ['config_write', 'aa_map', stalled, original],
            ['config_write', 'aa_map', ev, 'bad\x00content'],
        ):
            self.assertIsNone(authorize_intent(ev_view, bad))
        self.assertIsNone(authorize_intent(stalled_view, ['config_write', 'aa_map', stalled, original]))

        with closing(open_db(self.database)) as conn, conn:
            conn.execute("""
                INSERT INTO aa_snapshots(id, fetched_at, ii_version, model_count)
                VALUES (1, ?, 4, 1)
            """, (START,))
            conn.execute("""
                INSERT INTO aa_models(snapshot_id, slug, name, ii)
                VALUES (1, 'real-slug', 'Real Model', 60.0)
            """)

        with patch.dict(os.environ, {'OPENA2A_CONFIG_DIR': str(cfg)}):
            # Invalid TOML automatically rolls back and escalates operation_failed.
            ev_bad = self._catalog_event('catalog_unmapped')
            status = self.run_agent(ev_bad, lambda view, s, r: (
                SESSION, ['config_write', 'aa_map', view['id'], 'not valid toml = ['],
            ))
            self.assertEqual(status, 'escalated')
            self.assertEqual(self.disposition(ev_bad), 'operation_failed')
            self.assertEqual(aa_map.read_text(encoding='utf-8'), original)

            # Hallucinated aa_slug introduces aa_slug_missing -> automatically rolls back.
            ev_hallucinated = self._catalog_event('catalog_unmapped')
            hallucinated = (
                original
                + '[[entries]]\nagent = "cursor"\nmodel = "custom-model"\npool = "cursor-models"\naa_slug = "nonexistent-slug"\n'
            )
            status = self.run_agent(ev_hallucinated, lambda view, s, r: (
                SESSION, ['config_write', 'aa_map', view['id'], hallucinated],
            ))
            self.assertEqual(status, 'escalated')
            self.assertEqual(self.disposition(ev_hallucinated), 'operation_failed')
            self.assertEqual(aa_map.read_text(encoding='utf-8'), original)

            # No-op valid TOML that does not reduce unmapped combos rolls back and escalates operation_failed.
            ev_noop = self._catalog_event('catalog_unmapped')
            status = self.run_agent(ev_noop, lambda view, s, r: (
                SESSION, ['config_write', 'aa_map', view['id'], original],
            ))
            self.assertEqual(status, 'escalated')
            self.assertEqual(self.disposition(ev_noop), 'operation_failed')
            self.assertEqual(aa_map.read_text(encoding='utf-8'), original)

            # Valid mapping resolves the unmapped combo and creates a 0600 backup.
            fixed = (
                original
                + '[[entries]]\nagent = "cursor"\nmodel = "custom-model"\npool = "cursor-models"\n'
            )
            status = self.run_agent(ev, lambda view, s, r: (
                SESSION, ['config_write', 'aa_map', view['id'], fixed],
            ))
            self.assertEqual(status, 'resolved')
            self.assertEqual(self.disposition(ev), 'recovered')
            self.assertEqual(aa_map.read_text(encoding='utf-8'), fixed)
            self.assertEqual(stat.S_IMODE(aa_map.stat().st_mode), 0o600)
            backups = list((self.root / 'backups' / 'a2aops').glob('aa_map.*.bak'))
            self.assertTrue(backups)
            self.assertEqual(backups[-1].read_text(encoding='utf-8'), original)

            # Symlink target is strictly refused and never followed.
            secret = self.root / 'secrets.env'
            secret.write_text('KEEP=1\n', encoding='utf-8')
            aa_map.unlink()
            aa_map.symlink_to(secret)
            ev_sym = self._catalog_event('catalog_unmapped')
            status = self.run_agent(ev_sym, lambda view, s, r: (
                SESSION, ['config_write', 'aa_map', view['id'], fixed],
            ))
            self.assertEqual(status, 'escalated')
            self.assertEqual(self.disposition(ev_sym), 'operation_failed')
            self.assertEqual(secret.read_text(encoding='utf-8'), 'KEEP=1\n')

    @unittest.skipUnless(which('node'), 'Node is needed to exercise the DSH harness module.')
    def test_harness_scoped_config_tools_enforce_whitelist(self):
        event_id = 'evt_' + 'a' * 32
        harness = Path(__file__).resolve().parents[1] / 'opena2a/data/a2aops/harness.mjs'
        body = {
            'event': {'id': event_id, 'code': 'catalog_unmapped', 'playbook': None},
            'body': None,
            'codes': {'resolve': ['recovered'], 'escalate': ['manual_review']},
            'repairs': [],
            'writable_targets': ['aa_map'],
            'config_files': {'aa_map': 'schema_version = 1\n'},
            'catalog': {'unmapped_total': 1, 'unmapped': [{'agent': 'cursor', 'model': 'm', 'effort': None}],
                        'missing_slugs': [], 'aa_slugs': ['gpt-5']},
        }
        (self.root / 'input.json').write_text(json.dumps(body), encoding='utf-8')
        script = '''
import { readFileSync } from 'node:fs';
const { apply } = await import(process.argv[1]);
const eventId = process.argv[2];
const tools = new Map();
apply({
  headlessStartup: { task: eventId },
  tools: { register(tool) { tools.set(tool.name, tool); } },
  on() {},
  provide() {}
});
if (tools.has('bash') || tools.has('credentials')) throw Error('unexpected unrestricted tool');
if (await tools.get('config_read').execute({ target: 'aa_map' }) !== 'schema_version = 1\\n') throw Error('read');
const cat = JSON.parse(await tools.get('catalog_inspect').execute({ event_id: eventId }));
if (cat.unmapped_total !== 1) throw Error('catalog');
for (const [name, args] of [
  ['config_read', { target: 'secrets.env' }],
  ['config_read', { target: '__proto__' }],
  ['catalog_inspect', { event_id: 'evt_' + 'b'.repeat(32) }],
  ['config_write', { event_id: eventId, target: 'secrets.env', content: 'x' }],
  ['config_write', { event_id: 'evt_' + 'b'.repeat(32), target: 'aa_map', content: 'x' }],
]) {
  try {
    await tools.get(name).execute(args);
  } catch (error) {
    if (error.message === 'opena2a_scope_denied') continue;
    throw error;
  }
  throw Error('scope violation for ' + name);
}
await tools.get('config_write').execute({ event_id: eventId, target: 'aa_map', content: 'schema_version = 1\\n' });
const intent = JSON.parse(readFileSync('intent.json', 'utf8'));
if (JSON.stringify(intent) !== JSON.stringify(['config_write', 'aa_map', eventId, 'schema_version = 1\\n'])) {
  throw Error('intent');
}
'''
        result = subprocess.run([which('node'), '--input-type=module', '-e', script,
                                 harness.as_uri(), event_id], cwd=self.root,
                                env={'OPENA2A_A2AOPS_TURN': str(self.root)}, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
