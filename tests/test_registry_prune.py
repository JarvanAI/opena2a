from contextlib import closing
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
import stat
import tempfile
import os
import unittest
from unittest.mock import patch

from opena2a.registry import AgentRegistry, AuthorityScope, RegistryError, observation_from_mapping
from opena2a.registry import prune
from opena2a.runner import CommandError

from test_registry_collect import RUNTIME, Topology, live_terminal


class RegistryPruneTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(folder).resolve() / 'agents.sqlite'
        self.store = AgentRegistry(self.db)
        self.scope = AuthorityScope('local', 'fixture')
        self.enterContext(patch('opena2a.daemon.orca.resolve_orca', return_value='synthetic-orca'))

    def record(self, name, *, terminal=None, role='worker', state='live', runtime_id=RUNTIME,
               scope=None, surface='terminal', observed_at='2025-01-01T00:00:00Z'):
        if surface == 'terminal':
            terminal = terminal if terminal is not None else live_terminal(
                f'term_{name}', tabId=f'tab-{name}')
            diag = {key: terminal[key] for key in ('incarnationId', 'tabId', 'leafId', 'worktreeId',
                                                   'worktreePath', 'executionHostId')}
            diag['terminalHandle'] = terminal['handle']
        else:
            diag = {}
        diag.update(surface=surface, runtimeId=runtime_id, bindingState=state)
        return self.store.observe(observation_from_mapping(scope or self.scope, {
            'agent_name': name, 'brand': 'codex', 'role': role, 'project': 'Project A',
            'observed_at': observed_at, 'binding_diagnostics': diag,
            'orca_session_id': 'fixture-chat' if surface == 'chat' else None,
            'aliases': [{'alias': f'alias-{name}', 'source': 'manual'}],
        }))

    def backups(self):
        return list(self.db.parent.glob(f'{self.db.name}.bak-*'))

    def test_remove_preview_and_apply_preserve_other_scope_and_backup_aliases(self):
        target = self.record('agent-one')
        other_scope = AuthorityScope('local', 'other')
        other = self.record('agent-one', scope=other_scope)
        initial = self.db.read_bytes(), self.db.stat().st_mtime_ns

        preview = prune.remove_agent(self.db, self.scope, 'agent-one')
        self.assertEqual(preview, {
            'mode': 'dry-run', 'recordCount': 1, 'applied': False, 'skipped': [],
            'candidates': [{'agentName': 'agent-one', 'brand': 'codex', 'role': 'worker',
                            'project': 'Project A', 'bindingState': 'live', 'reason': 'explicit_remove'}],
        })
        self.assertEqual((self.db.read_bytes(), self.db.stat().st_mtime_ns), initial)
        self.assertEqual(self.backups(), [])

        report = prune.remove_agent(self.db, self.scope, 'agent-one', apply=True)
        self.assertEqual(report['mode'], 'apply')
        self.assertTrue(report['applied'])
        self.assertEqual(report['removed'], ['agent-one'])
        self.assertEqual(report['doctor'], self.store.doctor(self.scope))
        self.assertTrue(report['doctor']['healthy'])
        self.assertIsNone(self.store.get_agent(self.scope, 'agent-one'))
        self.assertFalse(self.store.resolve_alias(self.scope, 'alias-agent-one').candidates)
        self.assertEqual(self.store.get_agent(other_scope, 'agent-one'), other)
        path = Path(report['backupPath'])
        self.assertEqual(self.backups(), [path])
        self.assertRegex(path.name, r'^agents\.sqlite\.bak-\d{8}T\d{6}Z$')
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        snapshot = AgentRegistry(path, read_only=True)
        self.assertEqual(snapshot.get_agent(self.scope, 'agent-one'), target)
        self.assertTrue(snapshot.resolve_alias(self.scope, 'alias-agent-one').candidates)

    def test_remove_rejects_missing_name_and_alias(self):
        self.record('agent-one')
        for name in ('missing', 'alias-agent-one'):
            with self.subTest(name=name), self.assertRaisesRegex(RegistryError, '^agent_not_found$'):
                prune.remove_agent(self.db, self.scope, name, apply=True)
        self.assertEqual(self.backups(), [])

    def test_remove_requires_force_for_live_or_unverifiable_rootorc(self):
        terminal = live_terminal()
        root = self.record('root-agent', role='rootorc', terminal=terminal, state='stale')
        down = Topology()
        down.changed_runtime_at = ('terminal', 'list')
        for topology in (Topology([terminal]), down):
            with self.subTest(topology=topology), self.assertRaisesRegex(
                    RegistryError, '^live_rootorc_remove_requires_force$'):
                prune.remove_agent(self.db, self.scope, root.agent_name, runner=topology)
        self.assertEqual(self.backups(), [])
        self.assertEqual(self.store.get_agent(self.scope, root.agent_name), root)
        self.assertEqual(prune.remove_agent(self.db, self.scope, root.agent_name, runner=Topology())[
            'candidates'][0]['agentName'], root.agent_name)
        forced = Topology()
        forced.changed_runtime_at = ('terminal', 'list')
        report = prune.remove_agent(self.db, self.scope, root.agent_name, apply=True, force=True, runner=forced)
        self.assertEqual(report['removed'], [root.agent_name])
        self.assertEqual(forced.calls, [])

    def test_remove_protects_rootorc_when_a_new_handle_is_live_in_the_recorded_tab(self):
        terminal = live_terminal()
        root = self.record('root-agent', role='rootorc', terminal=terminal, state='stale')
        replacement = dict(terminal, handle='term_replacement', incarnationId='inc-replacement')
        topology = Topology([replacement])

        with self.assertRaisesRegex(RegistryError, '^live_rootorc_remove_requires_force$'):
            prune.remove_agent(self.db, self.scope, root.agent_name, apply=True, runner=topology)
        self.assertEqual(self.store.get_agent(self.scope, root.agent_name), root)
        self.assertEqual(self.backups(), [])

    def test_remove_requires_force_for_chat_rootorc_without_querying_orca(self):
        root = self.record('chat-root', role='rootorc', surface='chat', state='stale')
        topology = Topology()
        with self.assertRaisesRegex(RegistryError, '^live_rootorc_remove_requires_force$'):
            prune.remove_agent(self.db, self.scope, root.agent_name, apply=True, runner=topology)
        self.assertEqual(self.store.get_agent(self.scope, root.agent_name), root)
        self.assertEqual(self.backups(), [])

        forced = prune.remove_agent(self.db, self.scope, root.agent_name, apply=True, force=True, runner=topology)
        self.assertEqual(forced['removed'], [root.agent_name])
        self.assertEqual(topology.calls, [])

    def test_store_removes_sorted_existing_rows_in_one_transaction(self):
        self.record('agent-z')
        self.record('agent-a')
        other = AuthorityScope('local', 'other')
        self.record('agent-a', scope=other)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("""CREATE TRIGGER abort_delete BEFORE DELETE ON agent_registry_records
                            WHEN OLD.agent_name = 'agent-z' BEGIN SELECT RAISE(ABORT, 'fixture'); END""")
        with self.assertRaisesRegex(RegistryError, '^registry_database_error$'):
            self.store.remove_agents(self.scope, ['agent-z', 'agent-a'])
        self.assertEqual([row.agent_name for row in self.store.list_agents(self.scope)], ['agent-a', 'agent-z'])
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('DROP TRIGGER abort_delete')
        removed = self.store.remove_agents(self.scope, ['agent-z', 'missing', 'agent-a', 'agent-z'])
        self.assertEqual(removed, ['agent-a', 'agent-z'])
        self.assertEqual([row.agent_name for row in self.store.list_agents(other)], ['agent-a'])

    def test_dead_uses_one_runtime_census_and_skips_foreign_and_chat_records(self):
        self.record('dead-agent')
        self.record('dead-unpinned', state='unavailable')
        with closing(sqlite3.connect(self.db)) as conn, conn:
            # A migrated record can retain an opaque binding ref without a runtime ID.
            conn.execute("""UPDATE agent_registry_records
                            SET binding_diagnostics_json = json_remove(binding_diagnostics_json, '$.runtimeId')
                            WHERE agent_name = 'dead-unpinned'""")
        current = live_terminal('term_current', tabId='tab-current')
        self.record('live-tab', terminal=dict(current, handle='term_replaced'))
        self.record('live-handle', terminal=dict(current, tabId='tab-older'))
        self.record('foreign-agent', runtime_id='runtime-foreign')
        self.record('chat-agent', surface='chat', state='stale')
        topology = Topology([current])
        before = self.db.read_bytes(), self.db.stat().st_mtime_ns, set(self.db.parent.iterdir())

        report = prune.prune_registry(self.db, self.scope, dead=True, runner=topology, runtime_id=RUNTIME,
                                      environment='fixture-environment')

        self.assertEqual(report['mode'], 'dry-run')
        self.assertFalse(report['applied'])
        self.assertEqual(report['recordCount'], 6)
        self.assertEqual(report['candidateCount'], 2)
        self.assertEqual([row['agentName'] for row in report['candidates']], ['dead-agent', 'dead-unpinned'])
        self.assertEqual({row['agentName']: row['reason'] for row in report['skipped']}, {
            'chat-agent': 'non_terminal_surface', 'foreign-agent': 'recorded_runtime_mismatch',
            'live-handle': 'live_terminal_protected', 'live-tab': 'live_terminal_protected',
        })
        self.assertEqual([call[:2] for call in topology.calls], [('status', '--environment'), ('terminal', 'list')])
        self.assertEqual(topology.calls[-1][-3:], ('--environment', 'fixture-environment', '--json'))
        self.assertEqual((self.db.read_bytes(), self.db.stat().st_mtime_ns, set(self.db.parent.iterdir())), before)

    def test_old_runtimes_include_dead_local_records_and_protect_live_and_remote(self):
        runtime = 'runtime-old'
        present_handle = live_terminal('term_live-handle', tabId='tab-now')
        present_tab = live_terminal('term_now', tabId='tab-still-live')
        self.record('old-local', runtime_id=runtime)
        self.record('old-no-host', runtime_id=runtime,
                    terminal=live_terminal('term_unset', tabId='tab-unset', executionHostId=None))
        self.record('explicit-remote', runtime_id=runtime, role='retired', terminal=live_terminal(
            'term_remote', tabId='tab-remote', executionHostId='ssh-example'))
        self.record('paired-runtime', runtime_id='runtime-paired')
        self.record('live-handle', runtime_id=runtime,
                    terminal=dict(present_handle, tabId='tab-before'))
        self.record('live-root', runtime_id=runtime, role='rootorc',
                    terminal=dict(present_tab, handle='term_previous'))
        topology = Topology([present_handle, present_tab], environments=[
            {'id': 'local'},
            {'id': 'ssh-example', 'runtimeId': 'runtime-paired'},
        ])

        report = prune.prune_registry(self.db, self.scope, dead=True, include_old_runtimes=True, retired=True,
                                      force=True, runner=topology, apply=True)

        self.assertEqual(report['removed'], ['old-local', 'old-no-host'])
        self.assertEqual({row['agentName']: row['reason'] for row in report['skipped']}, {
            'explicit-remote': 'recorded_runtime_mismatch', 'paired-runtime': 'recorded_runtime_mismatch',
            'live-handle': 'live_terminal_protected', 'live-root': 'live_rootorc_protected',
        })
        self.assertEqual(topology.calls.count(('environment', 'list', '--json')), 1)

    def test_old_runtimes_skip_when_paired_inventory_is_unavailable_or_invalid(self):
        self.record('old-local', runtime_id='runtime-old')
        self.record('old-other', runtime_id='runtime-other')
        self.record('current')
        for response in (
                CommandError('orca_unavailable'),
                '{',
                '{"ok": false}',
                '{"ok": true, "result": {"environments": {}}}',
                json.dumps({'ok': True, 'result': {'environments': [None]}}),
                json.dumps({'ok': True, 'result': {'environments': [{'id': 'ssh-example'}]}}),
                json.dumps({'ok': True, 'result': {'environments': [{'id': 'ssh-example', 'runtimeId': 1}]}}),
                json.dumps({'ok': True, 'result': {'environments': [{'id': 'ssh-example', 'runtimeId': ' '}]}}),
        ):
            with self.subTest(response=response):
                topology = Topology()
                inventory_calls = []

                def runner(argv, *, timeout):
                    if argv[1:3] == ['environment', 'list']:
                        inventory_calls.append(argv)
                        if isinstance(response, CommandError):
                            raise response
                        return response
                    return topology(argv, timeout=timeout)

                report = prune.prune_registry(self.db, self.scope, dead=True, include_old_runtimes=True,
                                              runner=runner)
                self.assertEqual([(row['agentName'], row['reason']) for row in report['candidates']],
                                 [('current', 'dead_terminal')])
                self.assertEqual(report['skipped'], [
                    {'agentName': name, 'reason': 'recorded_runtime_mismatch'} for name in ('old-local', 'old-other')
                ])
                self.assertEqual(len(inventory_calls), 1)

    def test_old_runtimes_require_dead_selector_and_current_local_orca(self):
        self.record('old-local', runtime_id='runtime-old')
        topology = Topology()

        for selectors in (dict(dead=True, environment='ssh-example'), dict(prefixes=('old-',))):
            with self.subTest(selectors=selectors):
                report = prune.prune_registry(self.db, self.scope, include_old_runtimes=True,
                                              runner=topology, **selectors)
                self.assertEqual(report['candidates'], [])
                self.assertEqual(report['skipped'], [
                    {'agentName': 'old-local', 'reason': 'recorded_runtime_mismatch'},
                ])

    def test_selectors_union_and_prefix_intersection(self):
        for name, role, state in (
                ('old-stale', 'worker', 'stale'), ('old-unavailable', 'worker', 'unavailable'),
                ('old-retired', 'retired', 'live'), ('old-fresh', 'worker', 'live'),
                ('keep-retired', 'retired', 'live')):
            self.record(name, role=role, state=state)
        cases = (
            ({'stale_only': True}, ['old-stale', 'old-unavailable']),
            ({'retired': True}, ['keep-retired', 'old-retired']),
            ({'prefixes': ('old-f', 'keep-')}, ['keep-retired', 'old-fresh']),
            ({'stale_only': True, 'retired': True, 'prefixes': ('old-',)},
             ['old-retired', 'old-stale', 'old-unavailable']),
            ({'dead': True, 'stale_only': True, 'retired': True, 'prefixes': ('old-',)},
             ['old-fresh', 'old-retired', 'old-stale', 'old-unavailable']),
        )
        for selectors, expected in cases:
            with self.subTest(selectors=selectors):
                report = prune.prune_registry(self.db, self.scope, runner=Topology(), **selectors)
                self.assertEqual([row['agentName'] for row in report['candidates']], expected)
        with self.assertRaisesRegex(RegistryError, '^prune_selector_required$'):
            prune.prune_registry(self.db, self.scope)

    def test_dead_preserves_retired_matches_from_chat_and_other_runtimes(self):
        self.record('chat-retired', role='retired', surface='chat')
        self.record('foreign-retired', role='retired', runtime_id='runtime-foreign')
        self.record('foreign-worker', runtime_id='runtime-foreign')
        self.record('dead-worker')

        report = prune.prune_registry(self.db, self.scope, dead=True, retired=True, apply=True, runner=Topology())

        self.assertEqual(report['removed'], ['chat-retired', 'dead-worker', 'foreign-retired'])
        self.assertEqual(report['skipped'], [{'agentName': 'foreign-worker', 'reason': 'recorded_runtime_mismatch'}])
        self.assertIsNotNone(self.store.get_agent(self.scope, 'foreign-worker'))

    def test_dead_preserves_stale_chat_matches_and_protects_chat_rootorc(self):
        self.record('chat-worker', surface='chat', state='stale')
        root = self.record('chat-root', role='rootorc', surface='chat', state='stale')
        for dead in (False, True):
            with self.subTest(dead=dead):
                report = prune.prune_registry(self.db, self.scope, dead=dead, stale_only=True, runner=Topology())
                self.assertEqual([row['agentName'] for row in report['candidates']], ['chat-worker'])
                self.assertEqual(report['skipped'], [{'agentName': root.agent_name, 'reason': 'live_rootorc_protected'}])

        forced = prune.prune_registry(self.db, self.scope, dead=True, stale_only=True, force=True, runner=Topology())
        self.assertEqual([row['agentName'] for row in forced['candidates']], ['chat-root', 'chat-worker'])

    def test_live_protection_force_and_explicit_retired_exception(self):
        handles = [live_terminal(f'term_{name}', tabId=f'tab-{name}', writable=False)
                   for name in ('worker', 'rootorc', 'retired')]
        for role, terminal in zip(('worker', 'rootorc', 'retired'), handles):
            self.record(f'agent-{role}', role=role, terminal=terminal, state='stale')
        for selectors in ({'dead': True}, {'prefixes': ('agent-',)}, {'stale_only': True}):
            with self.subTest(selectors=selectors):
                report = prune.prune_registry(self.db, self.scope, runner=Topology(handles), **selectors)
                self.assertEqual(report['candidates'], [])
                self.assertEqual({row['agentName']: row['reason'] for row in report['skipped']}, {
                    'agent-rootorc': 'live_rootorc_protected', 'agent-retired': 'live_terminal_protected',
                    'agent-worker': 'live_terminal_protected',
                })
        retired = prune.prune_registry(self.db, self.scope, dead=True, retired=True, runner=Topology(handles))
        self.assertEqual([row['agentName'] for row in retired['candidates']], ['agent-retired'])
        forced = prune.prune_registry(self.db, self.scope, dead=True, force=True, runner=Topology(handles))
        self.assertEqual(forced['candidates'], [])
        forced = prune.prune_registry(self.db, self.scope, stale_only=True, force=True, runner=Topology(handles))
        self.assertEqual(forced['candidateCount'], 3)

    def test_incomplete_or_unavailable_runtime_cannot_authorize_apply(self):
        self.record('agent-one', state='stale')
        partial = Topology()
        partial.truncated = ('terminal', 'list')
        with self.assertRaisesRegex(RegistryError, '^orca_topology_incomplete$'):
            prune.prune_registry(self.db, self.scope, dead=True, force=True, apply=True, runner=partial)

        def unavailable(argv, *, timeout):
            raise CommandError('orca_unavailable')

        with self.assertRaisesRegex(RegistryError, '^orca_unavailable$'):
            prune.prune_registry(self.db, self.scope, stale_only=True, apply=True, runner=unavailable)
        self.assertIsNotNone(self.store.get_agent(self.scope, 'agent-one'))
        self.assertEqual(self.backups(), [])

    def test_apply_empty_creates_no_backup_and_apply_returns_healthy_doctor(self):
        self.record('batch-z')
        self.record('batch-a')
        survivor = self.record('stay-agent')
        empty = prune.prune_registry(self.db, self.scope, prefixes=('missing-',), apply=True)
        self.assertEqual(empty['removedCount'], 0)
        self.assertEqual(empty['removed'], [])
        self.assertIsNone(empty['backupPath'])
        self.assertEqual(self.backups(), [])
        report = prune.prune_registry(self.db, self.scope, prefixes=('batch-',), apply=True, runner=Topology())
        self.assertEqual(report['removedCount'], 2)
        self.assertEqual(report['removed'], ['batch-a', 'batch-z'])
        self.assertTrue(report['applied'])
        self.assertTrue(report['doctor']['healthy'])
        self.assertEqual(self.store.list_agents(self.scope), [survivor])
        backup = Path(report['backupPath'])
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertEqual(AgentRegistry(backup, read_only=True).doctor(self.scope)['agentCount'], 3)

    def test_apply_rejects_unhealthy_doctor(self):
        self.record('agent-one')
        with patch.object(AgentRegistry, 'doctor', return_value={'healthy': False}):
            with self.assertRaisesRegex(RegistryError, '^registry_doctor_failed$'):
                prune.remove_agent(self.db, self.scope, 'agent-one', apply=True)
        self.assertEqual(len(self.backups()), 1)

    def test_backup_collision_preserves_previous_backup_and_remaining_record(self):
        self.record('agent-one')
        second = self.record('agent-two')
        with patch('opena2a.registry.prune.datetime') as clock:
            clock.now.return_value = datetime(2025, 1, 1, tzinfo=UTC)
            report = prune.remove_agent(self.db, self.scope, 'agent-one', apply=True)
            backup = Path(report['backupPath'])
            before = backup.read_bytes()
            with self.assertRaisesRegex(RegistryError, '^registry_backup_exists$'):
                prune.remove_agent(self.db, self.scope, 'agent-two', apply=True)
        self.assertEqual(self.backups(), [backup])
        self.assertEqual(backup.read_bytes(), before)
        self.assertEqual(self.store.get_agent(self.scope, second.agent_name), second)

    def test_apply_rejects_changed_selection_before_backup_and_delete(self):
        self.record('agent-one', state='stale')
        topology = Topology()

        def runner(argv, *, timeout):
            if argv[1:3] == ['terminal', 'list']:
                self.record('agent-one', role='rootorc', observed_at='2025-01-02T00:00:00Z')
            return topology(argv, timeout=timeout)

        with self.assertRaisesRegex(RegistryError, '^registry_binding_conflict$'):
            prune.prune_registry(self.db, self.scope, dead=True, apply=True, runner=runner)
        self.assertEqual(self.store.get_agent(self.scope, 'agent-one').role, 'rootorc')
        self.assertEqual(self.backups(), [])


if __name__ == '__main__':
    unittest.main()
