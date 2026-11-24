import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from opena2a.registry import AgentRegistry, AuthorityScope, RegistryError, observation_from_mapping
from opena2a.registry.recovery import audit_registry, recover_registry, refresh_registry

from test_registry_collect import RUNTIME, Topology, live_terminal


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / 'agents.sqlite'
        self.store = AgentRegistry(self.db)
        self.scope = AuthorityScope('local', 'fixture')
        executable = patch('opena2a.daemon.orca.resolve_orca', return_value='synthetic-orca')
        executable.start()
        self.addCleanup(executable.stop)
        self.enterContext(patch('opena2a.registry.collect._PROC', self.db.parent / 'missing-proc'))
        self.enterContext(patch('opena2a.registry.collect.default_home', return_value=self.db.parent))

    def record(self, terminal, name='agent-one', role=None, state='live', **extras):
        diag = {k: terminal[k] for k in ('incarnationId', 'tabId', 'leafId', 'worktreeId', 'worktreePath',
                                        'executionHostId')}
        diag.update(runtimeId=RUNTIME, terminalHandle=terminal['handle'], bindingState=state)
        return self.store.observe(observation_from_mapping(self.scope, dict(
            dict(agent_name=name, brand='codex', observed_at='2025-01-01T00:00:00Z',
                 role=role, binding_diagnostics=diag, project='Previous project'), **extras)))

    def test_refresh_matches_incarnation_and_keeps_historical_binding_state(self):
        exact = live_terminal()
        old = self.record(exact, state='stale')
        offline = self.record(live_terminal('term_offline'), name='agent-offline')
        reused = self.record(live_terminal('term_reused', 'inc-before'), name='agent-reused')
        topology = Topology([exact, live_terminal('term_reused', 'inc-after')])
        preview = refresh_registry(self.db, self.scope, runner=topology)
        self.assertFalse(preview['applied'])
        self.assertEqual(self.store.get_agent(self.scope, old.agent_name), old)

        report = refresh_registry(self.db, self.scope, apply=True, runner=topology)
        self.assertEqual(report['counts']['refresh'], 1)
        self.assertTrue(report['readBackVerified'])
        updated = self.store.get_agent(self.scope, old.agent_name)
        self.assertEqual((updated.project, updated.branch, updated.tab_title),
                         ('Project A', 'branch-a', 'Visual title'))
        self.assertEqual(updated.binding_diagnostics, old.binding_diagnostics)
        self.assertEqual((updated.binding_ref, updated.binding_generation), (old.binding_ref, old.binding_generation))
        self.assertEqual(self.store.get_agent(self.scope, offline.agent_name), offline)
        self.assertEqual(self.store.get_agent(self.scope, reused.agent_name), reused)

    def test_same_endpoint_refresh_and_reconfirm_preserve_unobserved_metadata(self):
        endpoint = live_terminal(branch=None)
        metadata = {'model': 'fixture-model', 'effort': 'high', 'orca_session_id': 'session-before'}
        record = self.record(endpoint, state='stale', **metadata)
        for operation in (refresh_registry, recover_registry):
            with self.subTest(operation=operation.__name__):
                report = operation(self.db, self.scope, apply=True, runner=Topology([endpoint]))
                self.assertTrue(report['readBackVerified'])
                refreshed = self.store.get_agent(self.scope, record.agent_name)
                self.assertEqual({key: getattr(refreshed, key) for key in metadata}, metadata)
                self.assertEqual(refreshed.binding_generation, record.binding_generation)

    def test_replacement_uses_visual_tab_title_and_clears_old_metadata(self):
        old = self.record(live_terminal('term_lost'), name='lost-agent', model='fixture-old', effort='high',
                          orca_session_id='session-old')
        replacement = live_terminal('term_new', 'inc-new', title='Generic PTY title')
        topology = Topology([replacement], tab_title='Codex lost-agent')
        result = recover_registry(self.db, self.scope, apply=True, runner=topology)
        self.assertEqual(result['counts']['switch'], 1)
        record = self.store.get_agent(self.scope, old.agent_name)
        self.assertEqual(record.binding_generation, old.binding_generation + 1)
        self.assertEqual((record.model, record.effort, record.orca_session_id), (None, None, None))

    def test_bulk_collection_reuses_listed_worktree_metadata(self):
        terminal = live_terminal(branch=None)
        old = self.record(terminal)
        topology = Topology([terminal], worktrees=[{'id': old.worktree_id, 'repoId': 'repo-a',
                                                  'displayName': 'Listed workspace', 'branch': 'listed-branch'}])
        report = refresh_registry(self.db, self.scope, apply=True, runner=topology)
        self.assertEqual(report['counts']['refresh'], 1)
        self.assertFalse(any(call[:2] == ('worktree', 'show') for call in topology.calls))
        record = self.store.get_agent(self.scope, old.agent_name)
        self.assertEqual((record.project, record.workspace, record.branch),
                         ('Project A', 'Listed workspace', 'listed-branch'))

    def test_audit_and_recover_apply_use_same_plans(self):
        exact = live_terminal()
        self.record(exact, state='stale', role='rootorc')
        moved = self.record(live_terminal('term_moved'), name='moved-agent')
        lost = self.record(live_terminal('term_lost'), name='lost-agent')
        replacement = live_terminal('term_new', 'inc-new', title='Codex moved-agent')
        topology = Topology([exact, replacement])
        audit = audit_registry(self.store, self.scope, runner=topology)
        report = recover_registry(self.db, self.scope, runner=topology)
        self.assertEqual(report['plans'], audit['plans'])
        self.assertEqual(report['counts'], {'reconfirm': 1, 'switch': 1, 'mark-stale': 1, 'skip': 0})
        self.assertEqual(self.store.get_agent(self.scope, lost.agent_name), lost)

        written = recover_registry(self.db, self.scope, runner=topology, apply=True)
        self.assertTrue(written['doctor']['healthy'])
        self.assertTrue(written['readBackVerified'])
        self.assertEqual(self.store.get_agent(self.scope, 'agent-one').role, 'rootorc')
        self.assertEqual(self.store.get_agent(self.scope, 'agent-one').binding_diagnostics['bindingState'], 'live')
        self.assertEqual(self.store.get_agent(self.scope, lost.agent_name).binding_diagnostics['bindingState'], 'stale')
        updated = self.store.get_agent(self.scope, moved.agent_name)
        self.assertEqual((updated.binding_ref, updated.binding_generation, updated.project),
                         (f'orca:{RUNTIME}:term_new:inc-new', 2, 'Project A'))

    def test_recover_never_claims_rootorc_replacement_or_other_registered_terminal(self):
        root = self.record(live_terminal('term_root'), name='root-orc', role='rootorc')
        other = live_terminal('term_other', title='other-agent')
        self.record(other, name='other-agent')
        replaced = self.record(live_terminal('term_lost'), name='lost-agent')
        topology = Topology([other, live_terminal('term_possible', title='Codex root-orc')])
        report = recover_registry(self.db, self.scope, runner=topology, apply=True)
        self.assertEqual(self.store.get_agent(self.scope, root.agent_name), root)
        self.assertEqual(next(p for p in report['plans'] if p['agentName'] == root.agent_name)['reason'],
                         'rootorc_takeover_required')

        # Even a matching name is insufficient if another record owns this endpoint.
        recover_registry(self.db, self.scope, runner=Topology([dict(other, title='lost-agent')]),
                         apply=True, agent_name='lost-agent')
        self.assertEqual(self.store.get_agent(self.scope, replaced.agent_name).binding_ref, replaced.binding_ref)

    def test_recover_rejects_unscoped_terminal_snapshot(self):
        old = self.record(live_terminal('term_lost'), name='lost-agent')
        elsewhere = live_terminal('term_other', title='lost-agent', worktreeId='another-worktree')
        with self.assertRaisesRegex(RegistryError, 'orca_topology_invalid'):
            recover_registry(self.db, self.scope, runner=Topology([elsewhere]), apply=True)
        self.assertEqual(self.store.get_agent(self.scope, old.agent_name), old)

    def test_partial_topology_and_runtime_change_do_not_write(self):
        original = self.record(live_terminal(), state='stale')
        topology = Topology([live_terminal()])
        topology.truncated = ('worktree', 'list')
        with self.assertRaisesRegex(RegistryError, 'orca_topology_incomplete'):
            recover_registry(self.db, self.scope, runner=topology, apply=True)
        topology.truncated = None
        topology.changed_runtime_at = ('terminal', 'show')
        with self.assertRaisesRegex(RegistryError, 'orca_runtime_changed'):
            recover_registry(self.db, self.scope, runner=topology, apply=True)
        self.assertEqual(self.store.get_agent(self.scope, original.agent_name), original)


if __name__ == '__main__':
    unittest.main()
