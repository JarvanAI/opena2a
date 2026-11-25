from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.registry import AgentRegistry, AuthorityScope
from opena2a.registry.schema import DIAGNOSTICS
from opena2a.runner import CommandError

from test_registry_collect import RUNTIME, Topology, live_terminal


class InitTopology(Topology):
    def __init__(self):
        terminals = [live_terminal(ptyPid=100), live_terminal('term_new', 'inc-new', ptyPid=200)]
        super().__init__(terminals, [dict(kind='terminal', worktreeId='tree-a', paneKey='tab-a:leaf-term_old',
                                          orcaSessionId='session-fixture', agent='codex')])
        self.fail_rename = False

    def __call__(self, argv, *, timeout):
        if argv[1:3] == ['terminal', 'rename']:
            self.calls.append(tuple(argv[1:]))
            if self.fail_rename:
                raise CommandError('exit_1')
            return json.dumps({'ok': True, '_meta': {'runtimeId': RUNTIME}, 'result': {}})
        return super().__call__(argv, timeout=timeout)


class AgentInitTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(folder) / 'registry.sqlite3'
        self.scope = AuthorityScope('test', 'development')
        self.topology = InitTopology()
        self.enterContext(patch.dict('os.environ', ORCA_TERMINAL_HANDLE='term_old',
                                     OPENA2A_CONFIG_DIR=folder))
        self.enterContext(patch('opena2a.daemon.orca.resolve_orca', return_value='fixture-orca'))
        self.enterContext(patch('opena2a.daemon.orca.RuntimeReader.run', side_effect=self.topology))
        self.enterContext(patch('opena2a.registry.collect.default_home', return_value=Path(folder)))
        self.metadata = self.enterContext(patch('opena2a.registry.collect.read_pane_metadata',
                                               return_value=('codex', 'codex-test', 'high')))

    def invoke(self, agent='example-agent', *args, code=None):
        out = StringIO()
        with redirect_stdout(out):
            status = main(['agent', 'init', agent, '--authority', 'test', '--profile', 'development',
                           '--db', str(self.db), '--json', *args])
        result = json.loads(out.getvalue())
        self.assertEqual(status, 2 if code else 0, result)
        self.assertEqual(result.get('code'), code)
        return result

    def record(self, name='example-agent'):
        return AgentRegistry(self.db, read_only=True).get_agent(self.scope, name)

    def test_collect_register_read_back_and_rename(self):
        self.enterContext(patch('opena2a.registry.collect.sys.platform', 'linux'))
        receipt = self.invoke('example-agent', '--description', '工作说明', '--alias', 'helper',
                              '--alias', 'second', '--environment', 'local')
        record = receipt['record']
        self.assertEqual(receipt['result'], 'SUCCESS')
        self.assertEqual(record, self.record().to_dict())
        self.assertEqual([record[key] for key in ('project', 'workspace', 'worktree_id', 'worktree_path',
                                                 'branch', 'tab_title', 'orca_session_id', 'execution_host_id',
                                                 'brand', 'model', 'effort')],
                         ['Project A', 'Workspace A', 'tree-a', '/synthetic/tree',
                          'branch-a', 'Visual title', 'session-fixture', 'local', 'codex', 'codex-test', 'high'])
        self.assertEqual(set(record['binding_diagnostics']), DIAGNOSTICS)
        self.assertEqual(record['binding_diagnostics']['surface'], 'terminal')
        self.assertEqual(record['binding_diagnostics']['bindingState'], 'live')
        self.assertEqual({row['alias'] for row in record['aliases']}, {'example-agent', 'helper', 'second'})
        self.assertEqual(receipt['collected_sources']['model'], 'cmdline')
        self.assertEqual(receipt['collected_sources']['orca_session_id'], 'orca')
        self.assertTrue(receipt['tab_renamed'])
        self.assertTrue(receipt['communication_ready'])
        self.assertIsNone(receipt['rename_error'])
        self.assertIn(('terminal', 'rename', '--terminal', 'term_old', '--title', 'example-agent',
                       '--environment', 'local', '--json'), self.topology.calls)

    def test_rename_failure_keeps_committed_record(self):
        self.topology.fail_rename = True
        receipt = self.invoke()
        self.assertFalse(receipt['tab_renamed'])
        self.assertIsInstance(receipt['rename_error'], str)
        self.assertEqual(receipt['record'], self.record().to_dict())

    def test_explicit_overrides_and_idempotent_refresh_preserve_existing_metadata(self):
        first = self.invoke('example-agent', '--brand', 'OpenAI-Codex', '--model', 'custom-model',
                            '--effort', 'xhigh', '--role', 'operator', '--description', 'Details',
                            '--no-rename')
        self.assertFalse(first['tab_renamed'])
        self.assertIsNone(first['rename_error'])
        self.assertEqual(first['record']['brand'], 'codex')
        for key in ('brand', 'model', 'effort'):
            self.assertEqual(first['collected_sources'][key], 'explicit')
        self.metadata.return_value = (None, None, None)
        self.topology.agents.clear()
        second = self.invoke('example-agent', '--no-rename')
        self.assertFalse(second['communication_ready'])
        for key in ('binding_ref', 'binding_generation', 'role', 'description', 'model', 'effort',
                    'orca_session_id'):
            self.assertEqual(first['record'][key], second['record'][key], key)
        self.assertEqual(second['collected_sources']['model'], 'none')
        self.assertFalse(any(call[:2] == ('terminal', 'rename') for call in self.topology.calls))

    def test_invalid_override_and_missing_terminal(self):
        self.invoke('example-agent', '--model', 'two words', code='invalid_model')
        self.invoke('example-agent', '--effort', 'maybe', code='invalid_effort')
        with patch.dict('os.environ', ORCA_TERMINAL_HANDLE=''):
            self.invoke(code='current_terminal_missing')
        for terminal in ('  ', 'term_old\0'):
            with self.subTest(terminal=terminal):
                self.invoke('example-agent', '--terminal', terminal, code='invalid_terminal')
        self.assertFalse(self.topology.calls)
        self.assertFalse(self.db.exists())

    def test_rebind_requires_flag_and_advances_generation(self):
        first = self.invoke()['record']
        self.invoke('example-agent', '--terminal', 'term_new', code='name_binding_differs')
        second = self.invoke('example-agent', '--terminal', 'term_new', '--rebind')['record']
        self.assertEqual(second['binding_generation'], first['binding_generation'] + 1)
        self.assertNotEqual(second['binding_ref'], first['binding_ref'])
        self.assertEqual(second['binding_diagnostics']['terminalHandle'], 'term_new')

    def test_rootorc_rejects_moving_or_claiming_even_with_rebind(self):
        self.invoke('example-agent', '--role', 'rootorc')
        for flag in ((), ('--rebind',)):
            with self.subTest(flag=flag):
                moved = self.invoke('example-agent', '--terminal', 'term_new', *flag,
                                    code='rootorc_takeover_required')
                stolen = self.invoke('other-agent', *flag, code='rootorc_takeover_required')
                for receipt in (moved, stolen):
                    self.assertIn('opena2a rootorc takeover --agent example-agent', receipt['hint'])
        self.assertEqual(self.record().binding_generation, 1)
        self.assertIsNone(self.record('other-agent'))

    def test_terminal_claim_rebind_stales_the_previous_owner(self):
        self.invoke()
        self.invoke('other-agent', code='terminal_already_registered')
        self.invoke('other-agent', '--rebind')
        self.assertEqual(self.record().binding_diagnostics['bindingState'], 'stale')
        self.assertEqual(self.record('other-agent').binding_diagnostics['bindingState'], 'live')

    def test_read_back_mismatch_is_reported_before_rename(self):
        with patch('opena2a.registry.store.AgentRegistry.get_agent', return_value=None):
            self.invoke(code='registry_read_back_mismatch')
        self.assertEqual(self.record().agent_name, 'example-agent')
        self.assertFalse(any(call[:2] == ('terminal', 'rename') for call in self.topology.calls))
