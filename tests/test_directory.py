import copy
from datetime import UTC, datetime
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from cli_fixture import python_cli
from opena2a.directory import filter_agents, load_config, read_directory
from opena2a.registry import AgentObservation, AgentRegistry, AliasObservation, AuthorityScope

CLI = Path(__file__).resolve().parent / 'fixtures' / 'fake_ao.py'
PUBLIC_METADATA = dict(project='Fixture Project', workspace='Fixture Workspace', branch='feature/sample',
                       model='gpt-6.2-sol', effort='high', session_id='fixture-cli-session',
                       orca_session_id='fixture-session', binding_state='live')
PUBLIC_AGENT_KEYS = {'key', 'name', 'brand', 'role', 'description', 'observed_at', 'worktree_path',
                     'host_status', 'memberships', *PUBLIC_METADATA}
PRIVATE_BINDING = dict(runtimeId='fixture-runtime', terminalHandle='fixture-terminal',
                       incarnationId='fixture-incarnation', worktreeId='fixture-worktree',
                       tabId='fixture-tab', leafId='fixture-leaf', orcaSessionId='fixture-session',
                       surface='terminal')


def native_directory(config, db):
    return dict(schema_version=2, current_host_id=config['current_host_id'],
                sources=[dict(config['sources'][0], db=str(db) if db is not None else None)],
                bindings_file=config['bindings_file'])


def seed_native(db):
    db.parent.mkdir(mode=0o700, exist_ok=True)
    metadata = {key: value for key, value in PUBLIC_METADATA.items() if key != 'binding_state'}
    diagnostics = {key: value for key, value in PRIVATE_BINDING.items()
                   if key not in ('orcaSessionId', 'worktreeId')}
    AgentRegistry(db).observe(AgentObservation(
        'auth', 'profile', 'a', 'codex', datetime.now(UTC), worktree_id=PRIVATE_BINDING['worktreeId'],
        worktree_path=r'C:\work\a', execution_host_id='here', tab_title='PRIVATE TITLE',
        aliases=(AliasObservation('PRIVATE', 'fixture'),),
        binding_diagnostics=dict(diagnostics, bindingState='live'), **metadata))


class DirectoryImportTests(unittest.TestCase):
    def test_directory_and_registry_defer_runtime_imports(self):
        cases = {
            'opena2a.directory': ('opena2a.catalog.inventory', 'opena2a.registry', 'opena2a.router.launch'),
            'opena2a.registry': ('opena2a.router.launch', 'opena2a.quota.collect', 'urllib.request'),
        }
        for module, deferred in cases.items():
            with self.subTest(module=module):
                script = (f'import sys\nimport {module}\n'
                          f'print(*(name for name in {deferred!r} if name in sys.modules))')
                loaded = subprocess.check_output([sys.executable, '-c', script], text=True)
                self.assertEqual(loaded.split(), [])


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.rows = [self.agent('a', host='here', path='/work/a'), self.agent('b', host='away', path='/work/b'), self.agent('c', host=None, path='/work/c')]
        self.db = self.write('db.json', {'data': {'view': 'current-diagnostic', 'agents': self.rows}})
        self.config = {'schema_version': 1, 'ao_cli': python_cli(CLI, directory=self.root),
                       'current_host_id': 'machine', 'sources': [self.source(self.db)], 'bindings_file': None}

    def test_external_source_reads_pipes_without_a_selector_on_windows(self):
        with (patch('opena2a.directory.is_posix', return_value=False),
              patch('opena2a.directory.selectors.DefaultSelector', side_effect=AssertionError('pipe selector'))):
            snapshot = read_directory(self.config)
            self.assertEqual(snapshot['counts']['local_registered'], 1)
            with patch('opena2a.directory.MAX_SOURCE_BYTES', 16):
                self.assertEqual(read_directory(self.config)['sources'][0]['error_code'], 'source_invalid')
            self.write('db.json', {'mode': 'sleep'})
            with patch('opena2a.directory.SOURCE_TIMEOUT', 0.05):
                self.assertEqual(read_directory(self.config)['sources'][0]['error_code'], 'source_timeout')

    def write(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value), encoding='utf-8')
        return str(path)

    def source(self, db, authority='auth', profile='profile', local_only=False):
        return {'authority_id': authority, 'profile_id': profile, 'db': db, 'host_map': {'here': 'machine', 'away': 'other'}, 'local_only': local_only}

    def agent(self, name, host='here', path='/work/a', authority='auth', profile='profile'):
        return {'authority_id': authority, 'profile_id': profile, 'agent_name': name, 'brand': 'brand', 'role': None, 'description': None,
                'task_ref': None, 'task_title': None, 'last_observed_at': '2026-09-30T00:00:00Z',
                'binding_diagnostics': {'worktreePath': path, 'executionHostId': host, 'connected': False, 'writable': False,
                                        'providerSessionId': 'PRIVATE'}, 'preview': 'PRIVATE'}

    def bindings(self):
        runs = []
        tasks = []
        for project in ('p1', 'p2'):
            for run in ('r1', 'r2'):
                runs.append({'source': 'planner', 'session_ref': None, 'run_id': run + project, 'project_id': project, 'title': run, 'origin_ref': 'fixture:run'})
                tasks.append({'source': 'planner', 'session_ref': None, 'run_id': run + project, 'task_id': 'code', 'title': 'Code', 'origin_ref': 'fixture:task'})
        def assignment(agent, project, run, directory):
            return {'agent': {'authority_id': 'auth', 'profile_id': 'profile', 'agent_name': agent}, 'project_id': project,
                    'run': {'source': 'planner', 'session_ref': None, 'run_id': run + project}, 'task_id': 'code',
                    'worktree_path': directory, 'origin_ref': 'fixture:assignment'}
        return {'schema_version': 1, 'projects': [{'project_id': p, 'name': p} for p in ('p1', 'p2')], 'runs': runs, 'tasks': tasks,
                'assignments': [assignment('a', 'p1', 'r1', '/execution/a'), assignment('a', 'p1', 'r2', '/execution/b'), assignment('b', 'p1', 'r1', '/execution/c'), assignment('b', 'p2', 'r1', '/execution/c')]}

    def test_normal_snapshot_and_host_counts(self):
        result = read_directory(self.config)
        self.assertEqual(result['schema_version'], 1)
        self.assertEqual(result['classification'], {'status': 'not-configured', 'error_code': None})
        self.assertEqual(result['counts'], {'local_registered': 1, 'host_unknown': 1, 'remote_excluded': 1})
        self.assertEqual(result['sources'][0]['status'], 'ok')
        self.assertEqual([a['host_status'] for a in result['agents']], ['local', 'remote', 'unknown'])
        self.assertEqual(set(result['agents'][0]), PUBLIC_AGENT_KEYS)
        self.assertTrue(all(result['agents'][0][field] is None for field in PUBLIC_METADATA))
        self.assertNotIn('PRIVATE', json.dumps(result))
        self.assertEqual(result['agents'][0]['memberships'], [])
        self.assertFalse(self.rows[0]['binding_diagnostics']['connected'])

    def test_legacy_binding_states_outside_public_enum_do_not_reject_source(self):
        for row, state in zip(self.rows, ('ready', 'stale-export', 'live')):
            row['binding_diagnostics']['bindingState'] = state
        self.write('db.json', {'data': {'view': 'current-diagnostic', 'agents': self.rows}})

        result = read_directory(self.config)
        self.assertEqual(result['sources'][0]['status'], 'ok')
        self.assertEqual([agent['binding_state'] for agent in result['agents']], [None, None, 'live'])

    def test_reads_public_and_private_native_projections_without_subprocesses(self):
        db = self.root / 'native.sqlite3'
        seed_native(db)
        config = native_directory(self.config, db)
        self.assertEqual(load_config(self.write('v2.json', config)), config)
        with patch('opena2a.directory.subprocess.Popen', side_effect=AssertionError('subprocess')):
            public = read_directory(config)
            private = read_directory(config, private_binding=True)
        agent = public['agents'][0]
        self.assertEqual(set(agent), PUBLIC_AGENT_KEYS)
        self.assertEqual({key: agent[key] for key in PUBLIC_METADATA}, PUBLIC_METADATA)
        self.assertEqual(agent['worktree_path'], r'C:\work\a')
        self.assertEqual(agent['host_status'], 'local')
        self.assertEqual(private['agents'][0], dict(agent, orca_binding=PRIVATE_BINDING))

    def test_native_default_path_and_stale_projection_strip_private_and_old_fields(self):
        with patch.dict('os.environ', OPENA2A_DATA_DIR=str(self.root)):
            from opena2a.registry import default_database_path

            db = default_database_path(AuthorityScope('auth', 'profile'))
            db.parent.parent.mkdir(mode=0o700)
            seed_native(db)
            config = native_directory(self.config, None)
            previous = read_directory(config, private_binding=True)
            previous['agents'][0].update(source_task={'ref': 'PRIVATE'}, tab_title='PRIVATE')
            db.unlink()
            stale = read_directory(config, previous)
            self.assertEqual(stale['sources'][0]['status'], 'stale')
            self.assertEqual(stale['sources'][0]['error_code'], 'source_unavailable')
            self.assertEqual(set(stale['agents'][0]), PUBLIC_AGENT_KEYS)
            self.assertEqual(stale['agents'][0]['model'], PUBLIC_METADATA['model'])
            self.assertFalse(db.exists())
            db.write_text('invalid database', encoding='utf-8')
            self.assertEqual(read_directory(config)['sources'][0]['error_code'], 'source_invalid')

    def test_v2_config_rejects_ao_cli_and_backend_keys(self):
        config = native_directory(self.config, None)
        for key in ('ao_cli', 'backend'):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'config_invalid'):
                read_directory(dict(config, **{key: 'builtin'}))

    def test_bindings_and_filter_semantics(self):
        self.config['bindings_file'] = self.write('bindings.json', self.bindings())
        result = read_directory(self.config)
        self.assertEqual(result['classification']['status'], 'ok')
        self.assertEqual(len(result['agents'][0]['memberships']), 2)
        self.assertEqual({a['name'] for a in filter_agents(result['agents'], 'p1', ['planner', None, 'r1p1'])}, {'a', 'b'})
        self.assertEqual(result['agents'][0]['memberships'][0], {'project': {'id': 'p1', 'name': 'p1'}, 'run': {'key': ['planner', None, 'r1p1'], 'title': 'r1'}, 'task': {'key': ['planner', None, 'r1p1', 'code'], 'title': 'Code'}, 'worktree_path': '/execution/a', 'origin_ref': 'fixture:assignment'})
        self.assertEqual(len(filter_agents(result['agents'], 'p1', ['planner', None, 'r1p1'], '/work/a')), 1)
        self.assertEqual(filter_agents(result['agents'], 'p1', ['planner', None, 'r1p1'], '/execution/a'), [])
        self.assertEqual(filter_agents(result['agents'], 'p2', ['planner', None, 'r1p1']), [])

    def test_duplicate_identical_and_private_fields_ignored(self):
        clone = copy.deepcopy(self.rows[0]); clone['preview'] = 'OTHER PRIVATE'
        self.rows.append(clone)
        self.write('db.json', {'data': {'view': 'current-diagnostic', 'agents': self.rows}})
        self.assertEqual(len(read_directory(self.config)['agents']), 3)

    def test_duplicate_visible_conflict(self):
        clone = copy.deepcopy(self.rows[0]); clone['last_observed_at'] = 'later'
        self.rows.append(clone)
        self.write('db.json', {'data': {'view': 'current-diagnostic', 'agents': self.rows}})
        result = read_directory(self.config)
        self.assertEqual(result['sources'][0]['error_code'], 'source_conflict')
        self.assertEqual(result['agents'], [])

    def test_duplicate_host_id_conflicts_even_if_both_map_local(self):
        self.config['sources'][0]['host_map']['also_here'] = 'machine'
        clone = copy.deepcopy(self.rows[0])
        clone['binding_diagnostics']['executionHostId'] = 'also_here'
        self.rows.append(clone)
        self.write('db.json', {'data': {'view': 'current-diagnostic', 'agents': self.rows}})
        self.assertEqual(read_directory(self.config)['sources'][0]['error_code'], 'source_conflict')

    def test_source_failure_and_stale(self):
        previous = read_directory(self.config)
        self.write('db.json', {'mode': 'error'})
        first = read_directory(self.config)
        self.assertEqual((first['sources'][0]['status'], first['sources'][0]['error_code']), ('error', 'source_unavailable'))
        self.assertEqual(first['agents'], [])
        self.assertNotIn('SECRET STDERR', json.dumps(first))
        stale = read_directory(self.config, previous)
        self.assertEqual(stale['sources'][0]['status'], 'stale')
        self.assertEqual(stale['sources'][0]['last_success_at'], previous['sources'][0]['last_success_at'])
        self.assertEqual(stale['agents'], previous['agents'])

    def test_source_invalid_and_timeout(self):
        self.write('db.json', {'mode': 'raw', 'data': '{bad'})
        self.assertEqual(read_directory(self.config)['sources'][0]['error_code'], 'source_invalid')
        self.write('db.json', {'mode': 'sleep', 'data': {'view': 'current-diagnostic', 'agents': []}})
        with patch('opena2a.directory.SOURCE_TIMEOUT', 0.05):
            self.assertEqual(read_directory(self.config)['sources'][0]['error_code'], 'source_timeout')

    def test_source_rejects_wrong_scope_and_shape(self):
        self.rows[0]['authority_id'] = 'other'
        self.write('db.json', {'data': {'view': 'current-diagnostic', 'agents': self.rows}})
        self.assertEqual(read_directory(self.config)['sources'][0]['error_code'], 'source_invalid')
        self.write('db.json', {'data': {'view': 'bad', 'agents': []}})
        self.assertEqual(read_directory(self.config)['sources'][0]['error_code'], 'source_invalid')

    def test_missing_host_and_local_only_conflict(self):
        self.config['sources'][0]['local_only'] = True
        result = read_directory(self.config)
        self.assertEqual([a['host_status'] for a in result['agents']], ['local', 'unknown', 'local'])
        self.rows[2]['binding_diagnostics']['executionHostId'] = 'unmapped'
        self.write('db.json', {'data': {'view': 'current-diagnostic', 'agents': self.rows}})
        self.assertEqual(read_directory(self.config)['agents'][2]['host_status'], 'unknown')

    def test_different_scope_same_name(self):
        other = self.agent('a', authority='auth2')
        db2 = self.write('db2.json', {'data': {'view': 'current-diagnostic', 'agents': [other]}})
        self.config['sources'].append(self.source(db2, authority='auth2'))
        result = read_directory(self.config)
        self.assertEqual(len(result['agents']), 4)
        self.assertEqual(result['counts']['local_registered'], 2)

    def test_bad_bindings_preserves_registry(self):
        bindings = self.bindings(); bindings['assignments'][0]['task_id'] = 'missing'
        self.config['bindings_file'] = self.write('bindings.json', bindings)
        result = read_directory(self.config)
        self.assertEqual(result['classification'], {'status': 'error', 'error_code': 'bindings_invalid'})
        self.assertEqual(len(result['agents']), 3)
        self.assertTrue(all(not a['memberships'] for a in result['agents']))

    def test_failed_classification_drops_old_memberships(self):
        self.config['bindings_file'] = self.write('bindings.json', self.bindings())
        previous = read_directory(self.config)
        self.assertTrue(previous['agents'][0]['memberships'])
        self.write('db.json', {'mode': 'error'})
        self.write('bindings.json', {'schema_version': 1, 'projects': []})
        result = read_directory(self.config, previous)
        self.assertEqual(result['sources'][0]['status'], 'stale')
        self.assertEqual(result['classification']['status'], 'error')
        self.assertEqual(result['agents'][0]['memberships'], [])

    def test_oversized_source_is_invalid(self):
        self.write('db.json', {'mode': 'raw', 'data': 'x' * (8 * 1024 * 1024 + 1)})
        self.assertEqual(read_directory(self.config)['sources'][0]['error_code'], 'source_invalid')

    def test_unknown_assignment_only_unresolved(self):
        bindings = self.bindings(); bindings['assignments'][0]['agent']['agent_name'] = 'unregistered'
        bindings['assignments'].append(copy.deepcopy(bindings['assignments'][0]))
        self.config['bindings_file'] = self.write('bindings.json', bindings)
        result = read_directory(self.config)
        self.assertEqual(result['unresolved_assignments'], 1)
        self.assertEqual(len(result['agents']), 3)

    def test_assignment_project_run_mismatch(self):
        bindings = self.bindings(); bindings['assignments'][0]['project_id'] = 'p2'
        self.config['bindings_file'] = self.write('bindings.json', bindings)
        self.assertEqual(read_directory(self.config)['classification']['error_code'], 'bindings_invalid')

    def test_config_validation(self):
        path = self.write('config.json', self.config)
        self.assertEqual(load_config(path), self.config)
        broken = copy.deepcopy(self.config); broken['private'] = 'SECRET'; broken['sources'][0]['local_only'] = 'yes'
        self.write('config.json', broken)
        with self.assertRaisesRegex(ValueError, '^config_invalid$'):
            load_config(path)

    def test_nul_in_command_or_configured_paths_is_config_invalid(self):
        cases = (
            ('ao_cli', 'bad\0cli'),
            ('bindings_file', '/tmp/bad\0bindings.json'),
            ('source.authority_id', 'bad\0authority'),
            ('source.profile_id', 'bad\0profile'),
            ('source.db', '/tmp/bad\0db.json'),
        )
        for field, value in cases:
            with self.subTest(field=field):
                config = copy.deepcopy(self.config)
                if field.startswith('source.'):
                    config['sources'][0][field.split('.')[1]] = value
                else:
                    config[field] = value
                path = self.write('config.json', config)
                with self.assertRaisesRegex(ValueError, '^config_invalid$'):
                    load_config(path)
                with self.assertRaisesRegex(ValueError, '^config_invalid$'):
                    read_directory(config)

    def test_deep_json_is_reported_as_invalid(self):
        deep = '[' * 10000 + ']' * 10000
        self.write('db.json', {'mode': 'raw', 'data': deep})
        self.assertEqual(read_directory(self.config)['sources'][0]['error_code'], 'source_invalid')
        self.write('db.json', {'data': {'view': 'current-diagnostic', 'agents': self.rows}})
        bindings_path = self.root / 'bindings.json'
        bindings_path.write_text(deep, encoding='utf-8')
        self.config['bindings_file'] = str(bindings_path)
        self.assertEqual(read_directory(self.config)['classification']['error_code'], 'bindings_invalid')
        config_path = self.root / 'config.json'
        config_path.write_text(deep, encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '^config_invalid$'):
            load_config(config_path)

    def test_windows_absolute_worktree_is_displayable(self):
        self.rows[0]['binding_diagnostics']['worktreePath'] = 'C:\\work\\agent'
        self.write('db.json', {'data': {'view': 'current-diagnostic', 'agents': self.rows}})
        bindings = self.bindings()
        bindings['assignments'][0]['worktree_path'] = 'D:\\run\\agent'
        self.config['bindings_file'] = self.write('bindings.json', bindings)
        result = read_directory(self.config)
        self.assertEqual(result['sources'][0]['status'], 'ok')
        self.assertEqual(result['classification']['status'], 'ok')
        self.assertEqual(result['agents'][0]['worktree_path'], 'C:\\work\\agent')
        self.assertEqual(result['agents'][0]['memberships'][0]['worktree_path'], 'D:\\run\\agent')

    def test_missing_bindings_file_is_error(self):
        self.config['bindings_file'] = str(self.root / 'missing.json')
        self.assertEqual(read_directory(self.config)['classification']['error_code'], 'bindings_unavailable')
