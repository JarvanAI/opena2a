from contextlib import redirect_stdout
from datetime import UTC, datetime
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import os
import unittest
from unittest.mock import Mock, patch

from opena2a.cli_rootorc import main
from opena2a.daemon.service import DaemonConfig
from opena2a.directory import read_directory
from opena2a.ops.coordination import CoordinationError, bind_registry, registry_matches, registry_record
from opena2a.ops.rootorc_handoff import RootorcHost
from opena2a.registry import AgentObservation, AgentRegistry, AliasObservation
from opena2a.registry.schema import DIAGNOSTICS

HANDLE = 'term_fixture'
RUNTIME = 'runtime-fixture'
RUN = 'run-fixture'
IDENTITY = ['authority-fixture', 'profile-fixture', 'agent-fixture']


def seed_coordinator(directory, database, row, **metadata):
    directory['schema_version'] = 2
    directory.pop('ao_cli')
    directory['sources'][0]['db'] = str(database)
    identity = [row[key] for key in ('authority_id', 'profile_id', 'agent_name')]
    binding = dict(tabId='source-tab', leafId='source-leaf', bindingState='live')
    binding.update(row['binding_diagnostics'])
    registry = AgentRegistry(database)
    registry.observe(AgentObservation(
        *identity, row['brand'], datetime(2025, 1, 1, tzinfo=UTC), role=row['role'],
        description='Authored description', aliases=(AliasObservation('Registry alias', 'fixture'),),
        binding_diagnostics=binding, **metadata))
    return registry


class RootorcBindTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.bindings = self.root / 'bindings.json'
        self.directory = dict(
            schema_version=1, ao_cli='fixture-ao', current_host_id='fixture-host',
            sources=[dict(authority_id=IDENTITY[0], profile_id=IDENTITY[1],
                          db=None, host_map={}, local_only=True)],
            bindings_file=str(self.bindings),
        )
        self.endpoint = SimpleNamespace(handle=HANDLE, incarnation='inc-fixture',
                                        workspace='workspace-fixture', path=str(self.root))
        self.row = dict(
            zip(('authority_id', 'profile_id', 'agent_name'), IDENTITY),
            brand='claude', role='rootorc',
            binding_diagnostics=dict(runtimeId=RUNTIME, terminalHandle=HANDLE,
                                     incarnationId=self.endpoint.incarnation,
                                     worktreeId=self.endpoint.workspace, worktreePath=self.endpoint.path),
        )
        self.run = dict(id=RUN, coordinator_handle=HANDLE, objective='Synthetic objective\nMore detail')
        self.reader = SimpleNamespace(
            runtime_id=RUNTIME, query=Mock(side_effect=self.query), run=Mock(side_effect=self.registry)
        )
        with patch('opena2a.ops.agy_switch_host.load_daemon_config',
                   return_value=DaemonConfig(directory=self.directory, runtime_id=RUNTIME)):
            self.host = RootorcHost(home=self.root)
        self.enterContext(patch.object(self.host, 'reader', return_value=self.reader))
        self.enterContext(patch.object(self.host, 'endpoint', return_value=({}, self.endpoint)))
        self.enterContext(patch('opena2a.cli_rootorc.RootorcHost', return_value=self.host))
        self.enterContext(patch('opena2a.cli_rootorc._agyw_base_home', return_value=None))
        self.enterContext(patch.dict('os.environ', OPENA2A_DATA_DIR=str(self.root / 'data'),
                                     OPENA2A_CONFIG_DIR=str(self.root / 'config')))

    def query(self, *args):
        self.assertEqual(args, ('orchestration', 'run-current', '--from', HANDLE, '--full'))
        return {'run': self.run}

    def registry(self, argv, *, timeout):
        self.assertEqual(argv, ['fixture-ao', 'agent-registry', '--authority', IDENTITY[0],
                                '--profile', IDENTITY[1], 'list'])
        return json.dumps({'view': 'current-diagnostic', 'agents': [self.row]})

    def invoke(self, *options, project='fixture-project'):
        with redirect_stdout(StringIO()) as output:
            status = main(['bind', '--terminal', HANDLE, '--project', project, *options])
        return status, json.loads(output.getvalue())

    def read(self):
        return json.loads(self.bindings.read_text(encoding='utf-8'))

    def test_preview_then_bind_creates_private_file_and_registry_membership(self):
        fields = dict(project_id='fixture-project', run_id=RUN, agent=IDENTITY, changed=True)
        self.assertEqual(self.invoke('--dry-run'), (0, dict(code='preview', **fields)))
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(self.invoke(), (0, dict(code='bound', unresolved_assignments=0, **fields)))
        if os.name == 'posix':
            self.assertEqual(self.bindings.stat().st_mode & 0o777, 0o600)
        data = self.read()
        self.assertEqual(data['projects'], [{'project_id': 'fixture-project', 'name': 'fixture-project'}])
        self.assertEqual(data['runs'][0]['title'], 'Synthetic objective')
        self.assertEqual(data['runs'][0]['origin_ref'], f'orca:run:{RUN}')
        self.assertEqual(self.host.registry_identity(self.reader, self.endpoint, run=RUN), IDENTITY)
        before = self.bindings.stat().st_ino
        with patch('opena2a.ops.rootorc_bind.atomic_private_text', side_effect=AssertionError('unexpected rewrite')):
            self.assertFalse(self.invoke()[1]['changed'])
        self.assertEqual(self.bindings.stat().st_ino, before)
        self.assertEqual(self.read(), data)

    def test_native_directory_supports_rootorc_bind_without_ao(self):
        seed_coordinator(self.directory, self.root / 'registry.sqlite3', self.row)
        self.assertEqual(self.invoke()[1]['code'], 'bound')
        self.assertEqual(self.host.registry_identity(self.reader, self.endpoint, run=RUN), IDENTITY)
        self.reader.run.assert_not_called()

    def test_native_bind_compares_endpoint_and_brand_then_replays_without_writing(self):
        db = self.root / 'registry.sqlite3'
        seed_coordinator(self.directory, db, self.row, project='Old project', model='sonnet', effort='low')
        old = self.row['binding_diagnostics']
        new = dict(old, terminalHandle='term_successor', incarnationId='inc-successor',
                   tabId='successor-tab', leafId='successor-leaf')
        current = registry_record(self.directory, IDENTITY, self.reader)
        self.assertEqual(current['view'], 'current-diagnostic')
        self.assertTrue(registry_matches(current, {'worktree_id': old['worktreeId'],
                                                   'worktreePath': old['worktreePath']}))
        for original, brand in ((dict(old, worktreePath='/fixture/wrong'), 'claude'), (old, 'codex')):
            with self.subTest(brand=brand), self.assertRaisesRegex(CoordinationError, 'registry_binding_conflict'):
                bind_registry(self.directory, IDENTITY, self.reader, original, new, 'codex', original_brand=brand)
            self.assertEqual(registry_record(self.directory, IDENTITY, self.reader), current)

        trace = []
        connect = sqlite3.connect

        def traced_connect(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.set_trace_callback(trace.append)
            return conn

        with patch('opena2a.registry.store.sqlite3.connect', side_effect=traced_connect):
            bind_registry(self.directory, IDENTITY, self.reader, old, new, 'codex',
                          original_brand='claude', metadata={'branch': 'fixture-branch'})
        self.assertEqual(trace.count('BEGIN IMMEDIATE'), 1)
        updated = registry_record(self.directory, IDENTITY, self.reader)
        self.assertEqual(updated['brand'], 'codex')
        self.assertEqual(updated['binding_generation'], current['binding_generation'] + 1)
        self.assertTrue(registry_matches(updated, dict(new, surface='terminal', bindingState='live')))
        self.assertEqual(updated['description'], current['description'])
        self.assertEqual(updated['aliases'], current['aliases'])
        self.assertEqual(updated['role'], 'rootorc')
        self.assertEqual(updated['branch'], 'fixture-branch')
        self.assertTrue(all(updated[key] is None for key in ('project', 'model', 'effort')))
        bind_registry(self.directory, IDENTITY, self.reader, old, new, 'codex',
                      original_brand='claude', metadata={'branch': 'other-branch'})
        self.assertEqual(registry_record(self.directory, IDENTITY, self.reader), updated)
        self.reader.run.assert_not_called()

    def test_native_cas_refuses_a_concurrent_binding_change_after_preflight(self):
        registry = seed_coordinator(self.directory, self.root / 'registry.sqlite3', self.row)
        old = self.row['binding_diagnostics']
        new = dict(old, terminalHandle='term_successor', incarnationId='inc-successor',
                   tabId='successor-tab', leafId='successor-leaf')
        other = dict(new, terminalHandle='term_other', incarnationId='inc-other', bindingState='live')
        compare = AgentRegistry.compare_and_bind

        def race(writer, observation, **kwargs):
            self.assertLessEqual(set(observation.binding_diagnostics), DIAGNOSTICS)
            compare(registry, AgentObservation(*IDENTITY, 'codex', datetime.now(UTC),
                                              binding_diagnostics=other),
                    expected_binding=dict(old, tabId='source-tab', leafId='source-leaf'),
                    expected_brand='claude', rootorc_takeover=True)
            return compare(writer, observation, **kwargs)

        with patch.object(AgentRegistry, 'compare_and_bind', race):
            with self.assertRaisesRegex(CoordinationError, 'registry_binding_conflict'):
                bind_registry(self.directory, IDENTITY, self.reader, old, new, 'codex', original_brand='claude')
        self.assertTrue(registry_matches(registry_record(self.directory, IDENTITY, self.reader), other))

    def test_merges_with_existing_projects_tasks_and_unresolved_assignments(self):
        self.run['objective'] = '  '
        old_run = dict(source='orca', session_ref=RUNTIME, run_id='other-run')
        data = dict(schema_version=1, projects=[dict(project_id='other', name='Other')],
                    runs=[dict(old_run, project_id='other', title='Other Run', origin_ref='fixture-ref')],
                    tasks=[dict(old_run, task_id='other-task', title='Other Task', origin_ref='fixture-ref')],
                    assignments=[dict(agent=dict(authority_id=IDENTITY[0], profile_id=IDENTITY[1],
                                                 agent_name='absent-agent'),
                                      project_id='other', run=old_run, task_id='other-task',
                                      worktree_path=None, origin_ref='fixture-ref')])
        self.bindings.write_text(json.dumps(data), encoding='utf-8')
        status, view = self.invoke('--project-name', 'Fixture Project')
        self.assertEqual((status, view['unresolved_assignments']), (0, 1))
        merged = self.read()
        for field in ('projects', 'runs', 'tasks', 'assignments'):
            self.assertEqual(merged[field][:len(data[field])], data[field])
        self.assertEqual(merged['runs'][-1]['title'], 'Fixture Project')
        self.assertFalse(self.invoke()[1]['changed'])
        self.assertEqual(self.read(), merged)
        self.assertEqual(self.invoke('--project-name', 'Different'), (2, {'code': 'bindings_conflict'}))
        self.assertEqual(self.invoke(project='new-project'), (2, {'code': 'bindings_conflict'}))
        self.assertEqual(self.read(), merged)
        snapshot = read_directory(self.directory, runner=self.reader.run, private_binding=True)
        self.assertEqual(snapshot['agents'][0]['memberships'][0]['run']['key'], ['orca', RUNTIME, RUN])

    def test_invalid_bindings_and_symlinks_are_never_written(self):
        for content in ('{ invalid', '{"schema_version": 2}'):
            with self.subTest(content=content):
                self.bindings.write_text(content, encoding='utf-8')
                self.assertEqual(self.invoke(), (2, {'code': 'bindings_invalid'}))
                self.assertEqual(self.bindings.read_text(encoding='utf-8'), content)
        original = self.root / 'original.json'
        self.bindings.rename(original)
        self.bindings.symlink_to(original)
        self.assertEqual(self.invoke(), (2, {'code': 'bindings_invalid'}))
        self.assertTrue(self.bindings.is_symlink())
        self.assertEqual(original.read_text(encoding='utf-8'), '{"schema_version": 2}')

    def test_missing_bindings_config_is_rejected(self):
        self.directory['bindings_file'] = None
        self.assertEqual(self.invoke(), (2, {'code': 'registry_unverified', 'reason': 'bindings_error'}))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_invalid_project_and_wrong_run_coordinator_fail_closed(self):
        self.assertEqual(self.invoke(project='../invalid'), (2, {'code': 'invalid_arguments'}))
        self.run['coordinator_handle'] = 'term_other'
        self.assertEqual(self.invoke(), (2, {'code': 'run_unverified'}))
        self.assertFalse(self.bindings.exists())

    def test_run_is_verified_after_acquiring_the_bindings_lock(self):
        from contextlib import contextmanager

        @contextmanager
        def wait_for_lock(*args):
            self.run['coordinator_handle'] = 'term_other'
            yield

        with patch('opena2a.ops.rootorc_bind.private_lock', side_effect=wait_for_lock):
            self.assertEqual(self.invoke(), (2, {'code': 'run_unverified'}))
        self.assertFalse(self.bindings.exists())

    def test_bind_requires_a_verified_local_rootorc_before_writing(self):
        self.row['role'] = 'worker'
        self.assertEqual(self.invoke(), (2, {'code': 'registry_unverified', 'reason': 'role_not_rootorc'}))
        self.row['role'] = 'retired'
        self.assertEqual(self.invoke(), (2, {'code': 'registry_unverified', 'reason': 'record_missing'}))
        self.row['role'] = 'rootorc'
        self.row['binding_diagnostics']['incarnationId'] = 'other-incarnation'
        self.assertEqual(self.invoke(), (2, {'code': 'registry_unverified', 'reason': 'binding_mismatch'}))
        self.assertFalse(self.bindings.exists())
