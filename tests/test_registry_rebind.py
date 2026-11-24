from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.registry import AgentRegistry, AuthorityScope, observation_from_mapping
from opena2a.registry.rebind import rebind_registry

from test_registry_collect import RUNTIME, Topology, live_terminal


OLD_RUNTIME = 'runtime-before-restart'


class RegistryRebindTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = root / 'agents.sqlite'
        self.registry = AgentRegistry(self.db)
        self.scope = AuthorityScope('local', 'fixture')
        self.enterContext(patch('opena2a.daemon.orca.resolve_orca', return_value='synthetic-orca'))
        self.enterContext(patch('opena2a.registry.collect._PROC', root / 'missing-proc'))
        self.enterContext(patch('opena2a.registry.collect.default_home', return_value=root))
        self.enterContext(patch('opena2a.cli_registry.config_dir', return_value=root))

    def record(self, terminal, name='agent-one', *, runtime=OLD_RUNTIME, **fields):
        diag = {key: terminal[key] for key in ('incarnationId', 'tabId', 'leafId', 'worktreeId', 'worktreePath',
                                               'executionHostId')}
        diag.update(runtimeId=runtime, terminalHandle=terminal['handle'], bindingState='live')
        if diag['leafId'] is None:
            diag.update(bindingState='unavailable')
        return self.registry.observe(observation_from_mapping(self.scope, dict(
            agent_name=name, brand='codex', observed_at='2025-01-01T00:00:00Z', binding_diagnostics=diag, **fields)))

    def current(self, record):
        return AgentRegistry(self.db, read_only=True).get_agent(self.scope, record.agent_name)

    def rebind(self, *rows, **options):
        return rebind_registry(self.registry, self.scope, 'local', runner=Topology(rows), **options)

    def test_dry_run_previews_same_leaf_with_new_runtime_and_leaves_registry_untouched(self):
        old = self.record(live_terminal())
        replacement = live_terminal('term_new', 'inc-new', leafId=old.binding_diagnostics['leafId'])
        report = self.rebind(replacement, live_terminal('term_other'))
        self.assertEqual(report['mode'], 'dry-run')
        self.assertFalse(report['applied'])
        self.assertEqual(report['plans'][0]['action'], 'rebind')
        self.assertEqual(report['plans'][0]['selectedTerminalHandle'], replacement['handle'])
        self.assertEqual(self.current(old), old)

    def test_apply_verifies_readback_and_preserves_role_description_aliases_and_unobserved_metadata(self):
        old = self.record(live_terminal(), role='operator', description='Pane description', model='codex-test',
                          effort='high', orca_session_id='session-before', aliases=[{'alias': 'one', 'source': 'manual'}])
        replacement = live_terminal('term_new', 'inc-new', leafId=old.binding_diagnostics['leafId'])
        report = self.rebind(replacement, apply=True)
        self.assertTrue(report['applied'])
        self.assertTrue(report['readBackVerified'])
        self.assertTrue(report['doctor']['healthy'])
        fresh = self.current(old)
        self.assertEqual(fresh.binding_ref, f'orca:{RUNTIME}:term_new:inc-new')
        self.assertEqual(fresh.binding_generation, old.binding_generation + 1)
        self.assertEqual(report['writes'][0]['bindingRef'], fresh.binding_ref)
        self.assertEqual(fresh.binding_diagnostics['bindingState'], 'live')
        for field in ('role', 'description', 'aliases', 'model', 'effort', 'orca_session_id'):
            self.assertEqual(getattr(fresh, field), getattr(old, field), field)
        self.assertEqual(fresh.project, 'Project A')

    def test_already_current_is_skipped(self):
        terminal = live_terminal()
        old = self.record(terminal, runtime=RUNTIME)
        report = self.rebind(terminal, apply=True)
        self.assertEqual(report['plans'][0]['reason'], 'already_current')
        self.assertEqual(report['writes'], [])
        self.assertEqual(self.current(old), old)

    def test_absent_tab_is_untouched(self):
        old = self.record(live_terminal())
        report = self.rebind(live_terminal('term_new', tabId='tab-other'), apply=True)
        self.assertEqual(report['plans'][0]['reason'], 'tab_not_live')
        self.assertEqual(self.current(old), old)

    def test_conflicting_brand_or_agent_identity_is_skipped(self):
        old = self.record(live_terminal())
        for fields in ({'agentIdentity': 'claude'}, {'brand': 'claude'}):
            with self.subTest(fields=fields):
                report = self.rebind(live_terminal('term_new', **fields), apply=True)
                self.assertEqual(report['plans'][0]['reason'], 'brand_mismatch')
                self.assertEqual(self.current(old), old)

    def test_missing_leaf_falls_back_to_unique_tab_in_the_same_worktree(self):
        old = self.record(live_terminal(leafId=None))
        replacement = live_terminal('term_new', 'inc-new', agentIdentity=None)
        report = self.rebind(replacement, apply=True)
        self.assertEqual(report['counts']['rebind'], 1)
        self.assertEqual(self.current(old).binding_diagnostics['leafId'], replacement['leafId'])

    def test_ambiguous_multi_pane_tab_is_skipped(self):
        old = self.record(live_terminal())
        report = self.rebind(live_terminal('term_first'), live_terminal('term_second'), apply=True)
        self.assertEqual(report['plans'][0]['reason'], 'ambiguous_tab_candidates')
        self.assertEqual(self.current(old), old)

    def test_same_tab_post_restart_rootorc_repair(self):
        old = self.record(live_terminal(), name='root-orc', role='rootorc')
        report = self.rebind(live_terminal('term_new', 'inc-new'), apply=True)
        self.assertEqual(report['counts']['rebind'], 1)
        fresh = self.current(old)
        self.assertEqual(fresh.role, 'rootorc')
        self.assertEqual(fresh.binding_ref, f'orca:{RUNTIME}:term_new:inc-new')
        self.assertEqual(fresh.binding_diagnostics['tabId'], old.binding_diagnostics['tabId'])

    def test_rootorc_refuses_different_tab_even_with_same_leaf_and_title(self):
        old = self.record(live_terminal(), name='root-orc', role='rootorc')
        replacement = live_terminal('term_new', tabId='tab-other', title='root-orc',
                                    leafId=old.binding_diagnostics['leafId'])
        report = self.rebind(replacement, apply=True)
        self.assertEqual(report['plans'][0]['reason'], 'tab_not_live')
        self.assertEqual(self.current(old), old)

    def test_same_runtime_does_not_rebind_a_different_handle(self):
        for role in ('operator', 'rootorc'):
            with self.subTest(role=role):
                old = self.record(live_terminal(tabId=f'tab-{role}', incarnation=f'inc-{role}'), name=role,
                                  runtime=RUNTIME, role=role)
                report = self.rebind(live_terminal('term_new', tabId=f'tab-{role}'), apply=True, agent_name=role)
                self.assertEqual(report['plans'][0]['reason'], 'runtime_unchanged')
                self.assertEqual(self.current(old), old)

    def test_rootorc_requires_an_unambiguous_tab_even_with_a_matching_leaf(self):
        old = self.record(live_terminal(), name='root-orc', role='rootorc')
        replacement = live_terminal('term_new', leafId=old.binding_diagnostics['leafId'])
        report = self.rebind(replacement, live_terminal('term_second'), apply=True)
        self.assertEqual(report['plans'][0]['reason'], 'ambiguous_tab_candidates')
        self.assertEqual(self.current(old), old)

    def test_two_old_records_cannot_both_claim_the_same_restarted_pane(self):
        first = self.record(live_terminal())
        second = self.record(live_terminal('term_second'), name='agent-two')
        report = self.rebind(live_terminal('term_new'), apply=True)
        self.assertEqual({plan['reason'] for plan in report['plans']}, {'ambiguous_registry_claim'})
        self.assertEqual(self.current(first), first)
        self.assertEqual(self.current(second), second)

    def test_filtered_rebind_does_not_take_a_terminal_already_claimed_by_another_record(self):
        old = self.record(live_terminal())
        replacement = live_terminal('term_new')
        owner = self.record(replacement, name='agent-other', runtime=RUNTIME)
        report = self.rebind(replacement, apply=True, agent_name=old.agent_name)
        self.assertEqual(report['plans'][0]['reason'], 'terminal_already_registered')
        self.assertEqual(self.current(owner), owner)
        self.assertEqual(self.current(old), old)

    def test_agent_filter_leaves_other_records_untouched_and_retired_records_are_skipped(self):
        retired = self.record(live_terminal(), name='agent-retired', role='retired')
        active = self.record(live_terminal('term_other', tabId='tab-other'), name='agent-active')
        report = self.rebind(live_terminal('term_new'), apply=True, agent_name='AGENT-RETIRED')
        self.assertEqual([plan['agentName'] for plan in report['plans']], [retired.agent_name])
        self.assertEqual(report['plans'][0]['reason'], 'retired')
        self.assertEqual(self.current(retired), retired)
        self.assertEqual(self.current(active), active)

    def test_cli_default_and_apply_emit_json_and_use_selected_environment(self):
        old = self.record(live_terminal())
        (self.db.parent / 'daemon.toml').write_text(
            f'orca_environment = "fixture-environment"\nruntime_id = "{OLD_RUNTIME}"\n', encoding='utf-8')
        (self.db.parent / 'ao-directory.json').write_text(json.dumps({'schema_version': 2, 'sources': [
            {'authority_id': 'local', 'profile_id': 'fixture', 'db': str(self.db)}
        ]}), encoding='utf-8')
        topology = Topology([live_terminal('term_new', 'inc-new')])
        args = ['registry', '--authority', 'local', '--profile', 'fixture', '--db', str(self.db),
                'rebind', '--environment', 'fixture-environment', '--agent-name', old.agent_name]
        with patch('opena2a.daemon.orca.RuntimeReader.run', side_effect=topology):
            for flags, mode in (([], 'dry-run'), (['--apply'], 'apply')):
                with self.subTest(mode=mode):
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        status = main([*args, *flags])
                    self.assertEqual(status, 0, out.getvalue())
                    self.assertEqual(err.getvalue(), '')
                    self.assertEqual(json.loads(out.getvalue())['mode'], mode)
                    self.assertEqual(self.current(old) == old, mode == 'dry-run')
        self.assertTrue(all('fixture-environment' in call for call in topology.calls))
        self.assertTrue(any(call[:2] == ('terminal', 'list') and '1000' in call for call in topology.calls))
