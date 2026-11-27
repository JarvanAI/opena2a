from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.registry import AuthorityScope, default_database_path

from test_registry_collect import Topology
from test_registry_store import DIAGNOSTICS, FIRST, make_v1


class RegistryCliTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        config = self.root / 'config'
        config.mkdir()
        self.config = config
        env = patch.dict('os.environ', OPENA2A_CONFIG_DIR=str(config), OPENA2A_DATA_DIR=str(self.root / 'data'))
        env.start()
        self.addCleanup(env.stop)
        self.db = self.root / 'fixture.sqlite3'
        self.scope_args = ('--authority', 'local', '--profile', 'test', '--db', str(self.db))
        self.obs = dict(agent_name='test-agent', brand='openai-codex', observed_at=FIRST,
                        description='描述', role='operator', project='Test project', branch='main',
                        model='codex-test', binding_diagnostics=DIAGNOSTICS,
                        aliases=[{'alias': 'fixture', 'source': 'manual'}])

    def invoke(self, *args, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch('sys.stdin', io.StringIO(stdin or '')):
            try:
                status = main(['registry', *args])
            except SystemExit as exc:
                status = exc.code
        self.assertEqual(err.getvalue(), '')
        return status, out.getvalue()

    def test_help_lists_registry_commands(self):
        status, help_text = self.invoke('--help')
        self.assertEqual(status, 0)
        for command in ('observe', 'list', 'show', 'binding', 'resolve', 'refresh', 'doctor', 'audit',
                        'recover', 'rebind', 'remove', 'prune', 'migrate'):
            self.assertIn(command, help_text)

    def test_remove_and_prune_use_scoped_cli_and_default_to_preview(self):
        status, _ = self.invoke('observe', *self.scope_args, '--input', '-', stdin=json.dumps(self.obs))
        self.assertEqual(status, 0)
        status, output = self.invoke('remove', 'test-agent', *self.scope_args)
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(output)['mode'], 'dry-run')
        status, output = self.invoke('prune', '--prefix', 'missing-', '--prefix', 'test-', '--force',
                                     *self.scope_args)
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(output)['mode'], 'dry-run')
        self.assertEqual(json.loads(output)['candidateCount'], 1)
        status, output = self.invoke('remove', 'test-agent', '--dry-run', '--apply', *self.scope_args)
        self.assertEqual(status, 2)
        self.assertEqual(json.loads(output), {'error': 'invalid_arguments'})

    def test_prune_applies_with_configured_environment_and_pinned_runtime(self):
        source = {'authority_id': 'local', 'profile_id': 'test', 'db': str(self.db)}
        (self.config / 'ao-directory.json').write_text(json.dumps({'schema_version': 2, 'sources': [source]}), encoding='utf-8')
        (self.config / 'daemon.toml').write_text(
            'orca_environment = "fixture-environment"\nruntime_id = "wrong-runtime"\n', encoding='utf-8')
        status, _ = self.invoke('observe', '--input', '-', stdin=json.dumps(self.obs))
        self.assertEqual(status, 0)
        topology = Topology(listed=[])
        with patch('opena2a.daemon.orca.resolve_orca', return_value='synthetic-orca'), \
                patch('opena2a.daemon.orca.RuntimeReader.run', side_effect=topology):
            status, output = self.invoke('prune', '--dead', '--apply')
            self.assertEqual(status, 2)
            self.assertEqual(json.loads(output), {'error': 'orca_runtime_changed'})
            status, output = self.invoke('prune', '--stale-only', '--retired', '--dead',
                                         '--prefix', 'test-', '--environment', 'other-fixture', '--apply')
        self.assertEqual(status, 0)
        self.assertEqual(topology.calls[0][-3:], ('--environment', 'fixture-environment', '--json'))
        self.assertEqual(topology.calls[-1][-3:], ('--environment', 'other-fixture', '--json'))
        self.assertEqual(json.loads(output)['removed'], ['test-agent'])
        status, output = self.invoke('remove', 'test-agent')
        self.assertEqual(status, 2)
        self.assertEqual(json.loads(output), {'error': 'agent_not_found'})

    def test_prune_include_old_runtimes_opts_in_to_matching_historical_local_records(self):
        observation = dict(self.obs, binding_diagnostics=dict(DIAGNOSTICS, runtimeId='runtime-old'))
        status, _ = self.invoke('observe', *self.scope_args, '--input', '-', stdin=json.dumps(observation))
        self.assertEqual(status, 0)
        topology = Topology()
        with patch('opena2a.daemon.orca.resolve_orca', return_value='synthetic-orca'), \
                patch('opena2a.daemon.orca.RuntimeReader.run', side_effect=topology):
            status, output = self.invoke('prune', '--dead', *self.scope_args)
            self.assertEqual(status, 0)
            self.assertEqual(json.loads(output)['skipped'], [
                {'agentName': 'test-agent', 'reason': 'recorded_runtime_mismatch'},
            ])
            status, output = self.invoke('prune', '--dead', '--include-old-runtimes', *self.scope_args)
            self.assertEqual(status, 0)
            self.assertEqual([(row['agentName'], row['reason']) for row in json.loads(output)['candidates']],
                             [('test-agent', 'old_local_runtime')])

    def test_input_readback_listing_lookup_and_doctor(self):
        status, output = self.invoke(*self.scope_args, 'observe', '--input', '-', stdin=json.dumps(self.obs))
        self.assertEqual(status, 0)
        self.assertIn('描述', output)
        receipt = json.loads(output)
        self.assertTrue(receipt['readBackVerified'])
        self.assertEqual(receipt['record']['binding_diagnostics']['worktreeId'], DIAGNOSTICS['worktreeId'])
        status, table = self.invoke('list', *self.scope_args)
        self.assertEqual(status, 0)
        self.assertEqual(table.splitlines()[0].split(), ['NAME', 'BRAND', 'MODEL', 'ROLE', 'PROJECT', 'BRANCH', 'STATE'])
        self.assertIn('codex-test', table)
        status, result = self.invoke('list', *self.scope_args, '--json', '--role', 'operator', '--brand',
                                     'openai-codex', '--project', 'Test project', '--state', 'live')
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(result)['agents'][0]['agent_name'], 'test-agent')
        status, result = self.invoke('list', *self.scope_args, '--json', '--state', 'stale')
        self.assertEqual(json.loads(result)['agents'], [])
        status, result = self.invoke('show', *self.scope_args, 'test-agent')
        self.assertEqual(json.loads(result)['view'], 'current-diagnostic')
        status, result = self.invoke('binding', *self.scope_args, '--agent-name', 'test-agent')
        self.assertEqual(json.loads(result)['view'], 'current-binding-diagnostic')
        self.assertNotIn('description', json.loads(result))
        status, result = self.invoke('resolve', *self.scope_args, '--alias', 'fixture')
        self.assertEqual(json.loads(result)['candidates'][0]['agent_name'], 'test-agent')
        status, result = self.invoke('doctor', *self.scope_args)
        self.assertTrue(json.loads(result)['healthy'])

    def test_scope_inference_direct_single_source_and_ambiguous_error(self):
        path = self.config / 'ao-directory.json'
        source = {'authority_id': 'local', 'profile_id': 'test', 'db': str(self.db)}
        path.write_text(json.dumps({'schema_version': 2, 'sources': [source]}), encoding='utf-8')
        status, output = self.invoke('observe', '--input', '-', stdin=json.dumps(self.obs))
        self.assertEqual(status, 0)
        self.assertTrue(self.db.is_file())

        path.write_text(json.dumps({'schema_version': 2, 'sources': [source, dict(source, profile_id='other')]}), encoding='utf-8')
        status, output = self.invoke('list', '--authority', 'local', '--json')
        self.assertNotEqual(status, 0)
        self.assertEqual(json.loads(output)['error'], 'scope_required')
        status, output = self.invoke('list', *self.scope_args, '--json')
        self.assertEqual(status, 0)

    def test_scope_inference_daemon_pointer_uses_native_default_for_legacy_config(self):
        directory = self.config / 'source.json'
        old = self.root / 'version-one.sqlite'
        make_v1(old)
        directory.write_text(json.dumps({'schema_version': 1, 'sources': [
            {'authority_id': 'local', 'profile_id': 'test', 'db': str(old)}]}), encoding='utf-8')
        (self.config / 'daemon.toml').write_text('registry_config = "source.json"\n', encoding='utf-8')
        status, output = self.invoke('observe', '--input', '-', stdin=json.dumps(self.obs))
        self.assertEqual(status, 0)
        self.assertEqual(Path(json.loads(output)['database']), default_database_path(AuthorityScope('local', 'test')))
        self.assertNotEqual(Path(json.loads(output)['database']), old)

    def test_migration_preview_apply_and_errors_never_print_input_values(self):
        old = self.root / 'fixture-private-source.sqlite'
        make_v1(old)
        status, output = self.invoke('migrate', *self.scope_args, '--from', str(old))
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(output)['mode'], 'dry-run')
        self.assertNotIn(str(old), output)
        self.assertFalse(self.db.exists())
        status, output = self.invoke('migrate', *self.scope_args, '--from', str(old), '--apply')
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(output)['imported'], 97)
        status, output = self.invoke('migrate', *self.scope_args, '--from', str(self.root / 'missing'))
        self.assertNotEqual(status, 0)
        self.assertNotIn(str(self.root), output)
        self.assertIn('error', json.loads(output))

    def test_bad_inputs_return_json_error(self):
        status, output = self.invoke('observe', *self.scope_args, '--input', '-', stdin='not-json')
        self.assertNotEqual(status, 0)
        self.assertEqual(json.loads(output)['error'], 'registry_input_invalid')
        status, output = self.invoke('show', *self.scope_args)
        self.assertNotEqual(status, 0)
        self.assertIn('error', json.loads(output))


if __name__ == '__main__':
    unittest.main()
