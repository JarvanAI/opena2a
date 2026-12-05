import json
import os
import tempfile
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from opena2a.registry import RegistryError
from opena2a.registry.collect import (
    OrcaCollector, _caller_pane_pid, parse_agent_argv, parse_agent_session_id, read_pane_metadata, read_pane_session_id,
)


RUNTIME = 'runtime-test'
WORKTREE = {'id': 'tree-a', 'path': '/synthetic/tree', 'repoId': 'repo-a', 'displayName': 'Workspace A',
            'branch': 'branch-a'}


def live_terminal(handle='term_old', incarnation='inc-old', **extra):
    return dict(dict(handle=handle, incarnationId=incarnation, worktreeId=WORKTREE['id'],
                     worktreePath=WORKTREE['path'], tabId='tab-a', leafId=f'leaf-{handle}',
                     ptyId='pty-test', executionHostId='local', connected=True, writable=True,
                     orphaned=False, title='Terminal title', agentIdentity='openai-codex'), **extra)


class Topology:
    def __init__(self, terminals=(), agents=(), *, listed=None, worktrees=None, tab_title='Visual title',
                 repos=None, environments=()):
        self.terminals = list(terminals)
        self.agents = list(agents)
        self.worktrees = [WORKTREE] if worktrees is None else worktrees
        self.listed = self.terminals if listed is None else listed
        self.calls = []
        self.changed_runtime_at = None
        self.truncated = None
        self.tab_title = tab_title
        self.repos = [{'id': 'repo-a', 'displayName': 'Project A'}] if repos is None else repos
        self.environments = environments

    def __call__(self, argv, *, timeout=5):
        command, action, *args = argv[1:]
        self.calls.append((command, action, *args))
        if (command, action) == ('status', '--environment'):
            result = {'runtime': {'state': 'ready', 'reachable': True, 'runtimeId': RUNTIME}}
        elif (command, action) == ('terminal', 'show'):
            (terminal,) = (row for row in self.terminals if row['handle'] == args[1])
            result = {'terminal': terminal}
        elif (command, action) == ('terminal', 'list'):
            result = {'terminals': self.listed, 'visualLayouts': [
                {'worktreeId': WORKTREE['id'], 'root': {'type': 'group', 'tabs': [
                    {'tabId': 'tab-a', 'title': self.tab_title, 'panes': {'type': 'leaf'}}
                ]}}
            ]}
        elif (command, action) == ('worktree', 'show'):
            result = {'worktree': WORKTREE}
        elif (command, action) == ('worktree', 'list'):
            result = {'worktrees': self.worktrees}
        elif (command, action) == ('repo', 'list'):
            result = {'repos': self.repos}
        elif (command, action) == ('environment', 'list'):
            return json.dumps({'ok': True, 'result': {'environments': self.environments}})
        elif (command, action) == ('agent', 'list'):
            result = {'agents': self.agents}
        else:
            raise AssertionError(argv)
        if self.truncated == (command, action):
            result['truncated'] = True
        runtime = 'runtime-other' if self.changed_runtime_at == (command, action) else RUNTIME
        return json.dumps({'ok': True, 'result': result, '_meta': {'runtimeId': runtime}})


def proc_process(proc, pid, parent, group, fg, cmd, *, start=10, tty=7, session=100):
    path = proc / str(pid)
    path.mkdir(exist_ok=True)
    fields = ['S', parent, group, session, tty, fg, *([0] * 13), start]
    (path / 'stat').write_text(f"{pid} ({cmd[0]}) " + ' '.join(map(str, fields)), encoding='utf-8')
    (path / 'cmdline').write_bytes(b'\0'.join(value.encode() for value in cmd) + b'\0')
    return path


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('opena2a.registry.collect._PROC', Path('/synthetic/proc')))
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.default_home = self.enterContext(patch('opena2a.registry.collect.default_home',
                                                    return_value=self.home))

    def collector(self, topology, environment='local', **kwargs):
        # The injected runner supplies the exact Orca JSON envelope.
        with patch('opena2a.daemon.orca.resolve_orca', return_value='synthetic-orca'):
            return OrcaCollector(environment, runner=topology, **kwargs)

    def test_injected_runner_works_without_an_installed_orca(self):
        with patch('opena2a.daemon.orca.resolve_orca', return_value=None):
            self.assertEqual(OrcaCollector(runner=Topology()).runtime_id, RUNTIME)

    def test_collects_only_live_same_pane_and_exact_agent_projection(self):
        terminal = live_terminal()
        agents = [
            dict(kind='terminal', paneKey='tab-a:leaf-term_old', worktreeId='elsewhere', agent='cursor',
                 orcaSessionId='orca_session_id:wrong'),
            dict(kind='chat', paneKey='tab-a:leaf-term_old', worktreeId='tree-a', agent='cursor',
                 orcaSessionId='orca_session_id:chat'),
            dict(kind='terminal', paneKey='tab-a:leaf-term_old', worktreeId='tree-a', agent='codex',
                 orcaSessionId='session-fixture', workspace='Projected workspace', runId='run-private')
        ]
        topology = Topology([terminal], agents)
        data = self.collector(topology).collect_terminal('term_old')
        self.assertEqual((data['project'], data['workspace'], data['branch'], data['tab_title']),
                         ('Project A', 'Projected workspace', 'branch-a', 'Visual title'))
        self.assertEqual((data['brand'], data['orca_session_id'], data['execution_host_id']),
                         ('codex', 'session-fixture', 'local'))
        self.assertEqual(data['binding_diagnostics']['runtimeId'], RUNTIME)
        self.assertEqual(data['binding_diagnostics']['bindingState'], 'live')
        self.assertNotIn('runId', json.dumps(data))
        self.assertNotIn('worktreeId', data['binding_diagnostics'])
        self.assertTrue(any(call[:2] == ('terminal', 'list') and '--include-visual-layouts' in call
                            for call in topology.calls))

    def test_racy_topology_runtime_drift_and_truncation_are_rejected(self):
        terminal = live_terminal()
        changed = Topology([terminal], listed=[live_terminal(incarnation='inc-replaced')])
        with self.assertRaisesRegex(RegistryError, 'orca_terminal_changed'):
            self.collector(changed).collect_terminal('term_old')
        changed = Topology([terminal])
        changed.changed_runtime_at = ('agent', 'list')
        with self.assertRaisesRegex(RegistryError, 'orca_runtime_changed'):
            self.collector(changed).collect_terminal('term_old')
        changed.changed_runtime_at = None
        changed.truncated = ('terminal', 'list')
        with self.assertRaisesRegex(RegistryError, 'orca_topology_incomplete'):
            self.collector(changed).collect_terminal('term_old')

    def test_antigravity_uses_valid_orca_title_header_when_no_cmdline_model(self):
        self.enterContext(patch('opena2a.registry.collect.sys.platform', 'linux'))
        terminal = live_terminal(agentIdentity='agy', ptyPid=100, title='[Gemini 4 Neon (High)] Terminal')
        agent = dict(kind='terminal', paneKey='tab-a:leaf-term_old', worktreeId='tree-a', agent='agy')
        cases = [
            ('[Gemini 4 Pro (XHigh)] Agent', ('antigravity', None, None),
             ('gemini-4-pro', 'xhigh', 'orca_title', 'orca_title')),
            ('[Gemini 4 Pro (Unknown)] Agent', ('antigravity', None, 'low'),
             ('gemini-4-neon', 'low', 'orca_title', 'cmdline')),
            ('[Gemini 4 Pro (XHigh)] Agent', ('antigravity', 'process-model', None),
             ('process-model', None, 'cmdline', 'none')),
        ]
        for title, proc, expected in cases:
            with self.subTest(title=title, proc=proc), patch(
                    'opena2a.registry.collect.read_pane_metadata', return_value=proc):
                data = self.collector(Topology([terminal], [dict(agent, title=title)])) \
                    .collect_terminal(terminal['handle'], include_sources=True)
                sources = data['collected_sources']
                self.assertEqual((data['model'], data['effort'], sources['model'], sources['effort']), expected)

        terminal.update(title='[invalid/model (High)] Terminal')
        data = self.collector(Topology([terminal])).collect_terminal(terminal['handle'])
        self.assertEqual((data['model'], data['effort']), (None, None))

    def test_codex_config_fills_only_missing_cmdline_metadata(self):
        self.enterContext(patch('opena2a.registry.collect.sys.platform', 'linux'))
        config = self.home / '.codex' / 'config.toml'
        config.parent.mkdir()
        config.write_text('model = "fixture-config"\nmodel_reasoning_effort = "xhigh"\n', encoding='utf-8')
        terminal = live_terminal(ptyPid=100)
        cases = (
            (('codex', None, None), ('fixture-config', 'xhigh', 'config', 'config')),
            (('codex', 'process-model', None), ('process-model', 'xhigh', 'cmdline', 'config')),
            (('codex', None, 'low'), ('fixture-config', 'low', 'config', 'cmdline')),
            (('codex', 'process-model', 'low'), ('process-model', 'low', 'cmdline', 'cmdline')),
        )
        for proc, expected in cases:
            with self.subTest(proc=proc), patch('opena2a.registry.collect.read_pane_metadata', return_value=proc):
                data = self.collector(Topology([terminal])).collect_terminal(terminal['handle'], include_sources=True)
                sources = data['collected_sources']
                self.assertEqual((data['model'], data['effort'], sources['model'], sources['effort']), expected)

    def test_provider_configs_require_local_environment_and_host(self):
        for brand in ('codex', 'claude'):
            for environment, host in (('local', 'ssh-test'), ('ssh-test', 'local')):
                terminal = live_terminal(agentIdentity=brand, executionHostId=host)
                with self.subTest(brand=brand, environment=environment, host=host):
                    data = self.collector(Topology([terminal]), environment).collect_terminal(terminal['handle'])
                    self.assertEqual((data['model'], data['effort']), (None, None))
        self.default_home.assert_not_called()

    def test_claude_config_fallback_and_invalid_provider_config(self):
        config = self.home / '.claude' / 'settings.json'
        config.parent.mkdir()
        config.write_text('{"model": "fixture-claude", "effort": "high"}', encoding='utf-8')
        terminal = live_terminal(agentIdentity='claude')
        data = self.collector(Topology([terminal])).collect_terminal(terminal['handle'], include_sources=True)
        self.assertEqual((data['model'], data['effort'], data['collected_sources']['model']),
                         ('fixture-claude', None, 'config'))

        codex_config = self.home / '.codex' / 'config.toml'
        codex_config.parent.mkdir()
        for brand, path, invalid_values in (
                ('claude', config, ('{', '[]', '{"model": "two words"}', '{"model": 3}')),
                ('codex', codex_config, ('model = [', 'model = 3\nmodel_reasoning_effort = "unknown"'))):
            for invalid in invalid_values:
                with self.subTest(brand=brand, invalid=invalid):
                    path.write_text(invalid, encoding='utf-8')
                    terminal = live_terminal(agentIdentity=brand)
                    data = self.collector(Topology([terminal])).collect_terminal(terminal['handle'])
                    self.assertEqual((data['model'], data['effort']), (None, None))

    def test_project_falls_back_to_agent_repo_then_worktree_basename(self):
        terminal = live_terminal()
        agent = dict(kind='terminal', paneKey='tab-a:leaf-term_old', worktreeId='tree-a', agent='codex')
        for repos in ([], [{'id': 'repo-a', 'displayName': ' '}]):
            for repo, expected in (('Projected repo', 'Projected repo'), (' ', 'tree')):
                with self.subTest(repos=repos, repo=repo):
                    topology = Topology([terminal], [dict(agent, repo=repo)], repos=repos)
                    data = self.collector(topology).collect_terminal(terminal['handle'])
                    self.assertEqual(data['project'], expected)

    def test_project_is_unknown_for_unlabeled_root_worktree(self):
        terminal = live_terminal(worktreePath='/')
        data = self.collector(Topology([terminal], repos=[])).collect_terminal(terminal['handle'])
        self.assertIsNone(data['project'])

    def test_argv_for_five_brands_and_positional_boundaries(self):
        cases = (
            (('claude', '--model', 'claude-test', '--effort=high', '--', '--model', 'ignored'),
             ('claude', 'claude-test', 'high')),
            (('node', '/synthetic/codex.js', '-m', 'codex-test', '-c', 'model_reasoning_effort="xhigh"',
              'initial prompt', '-c', 'model=ignored'), ('codex', 'codex-test', 'xhigh')),
            (('agy', '-m', 'gemini-4-neon-high'), ('antigravity', 'gemini-4-neon', 'high')),
            (('agy', '-m', 'gemini-4-neon-high', '--effort=20'), ('antigravity', 'gemini-4-neon-high', None)),
            (('grok', '--model=grok-test', '--effort', 'medium'), ('grok', 'grok-test', 'medium')),
            (('cursor-agent', '--model', 'cursor-test'), ('cursor', 'cursor-test', None)),
            (('claude', '--plugin-dir', '/synthetic/plugin', '--resume', 'session-fixture',
              '--model', 'claude-test', '--effort', 'high'), ('claude', 'claude-test', 'high')),
            (('codex', '-a', 'never', '-s', 'workspace-write', '-C', '/synthetic/tree',
              '-m', 'codex-test', '--effort=medium'), ('codex', 'codex-test', 'medium')),
            (('codex', '-m', 'codex-test', '--', '--managed-daemon'), ('codex', 'codex-test', None)),
            (('agy', '-m', 'gemini-4-neon-high', '--effort'), ('antigravity', 'gemini-4-neon-high', None)),
            (('codex', '-c', 'model_reasoning_effort=40', '--model', 'some prompt text'),
             ('codex', None, None)),
            (('codex', 'initial', '--model', 'secret-like'), ('codex', None, None)),
            (('codex', '--model', '--effort', 'prompt'), ('codex', None, None)),
        )
        for args, result in cases:
            with self.subTest(provider=args[0]):
                self.assertEqual(parse_agent_argv(args), result)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux host process evidence')
    def test_process_collection_checks_tty_uid_foreground_and_pid_stability(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)

            proc_process(proc, 100, 1, 100, 101, ['shell'])
            agent = proc_process(proc, 101, 100, 101, 101, ['codex', '-m', 'fixture-model'], start=11)
            proc_process(proc, 102, 100, 102, 101, ['claude', '--model', 'background'], start=11)
            self.assertEqual(read_pane_metadata(100, 'codex', proc=proc), ('codex', 'fixture-model', None))
            self.assertEqual(read_pane_metadata(100, 'claude', proc=proc), (None, None, None))
            with patch('opena2a.registry.collect.os.getuid', return_value=agent.stat().st_uid + 1):
                self.assertEqual(read_pane_metadata(100, 'codex', proc=proc), (None, None, None))
            with patch('opena2a.registry.collect._read_argv', side_effect=PermissionError):
                self.assertEqual(read_pane_metadata(100, 'codex', proc=proc), (None, None, None))
            def replace_pid(path):
                if path == agent:
                    proc_process(proc, 101, 100, 101, 101, ['codex', '-m', 'replacement'], start=99)
                return ('codex', '-m', 'fixture-model')
            with patch('opena2a.registry.collect._read_argv', side_effect=replace_pid):
                self.assertEqual(read_pane_metadata(100, 'codex', proc=proc), (None, None, None))
            (agent / 'stat').unlink()
            self.assertEqual(read_pane_metadata(100, 'codex', proc=proc), (None, None, None))

    @unittest.skipUnless(sys.platform == 'linux', 'Linux host process evidence')
    def test_caller_in_nested_pty_uses_outer_orca_session(self):
        terminal = live_terminal()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'ORCA_TERMINAL_HANDLE': terminal['handle'], 'ORCA_PANE_KEY': 'tab-a:leaf-term_old',
            'ORCA_WORKTREE_ID': WORKTREE['id'],
        }), patch('opena2a.registry.collect.os.getpid', return_value=201):
            proc = Path(tmp)
            proc_process(proc, 100, 1, 100, 101, ['shell'])
            proc_process(proc, 101, 100, 101, 101, ['codex', '-m', 'fixture-model'], start=11)
            proc_process(proc, 200, 101, 200, 200, ['tool-shell'], start=12, session=200, tty=8)
            proc_process(proc, 201, 200, 200, 200, ['python'], start=13, session=200, tty=8)
            self.assertEqual(_caller_pane_pid(terminal, proc=proc), 100)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux host process evidence')
    def test_absent_orca_pid_uses_unique_same_uid_session_markers(self):
        terminal = live_terminal()
        topology = Topology([terminal])
        matching = b'ORCA_TERMINAL_HANDLE=term_old\0ORCA_AGENT_PANE=tab-a:leaf-term_old\0'
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'term_caller'}):
            proc = Path(tmp)
            outside = proc_process(proc, 300, 1, 300, 300, ['shell'], session=300, tty=9)
            (outside / 'environ').write_bytes(b'OTHER_MARKER=ORCA_TERMINAL_HANDLE=term_old\0'
                                             b'ORCA_AGENT_PANE=tab-a:leaf-term_old\0')
            root = proc_process(proc, 100, 1, 100, 101, ['shell'])
            proc_process(proc, 101, 100, 101, 101, ['codex', '-m', 'fixture-model', '--effort=high'], start=11)
            nested = proc_process(proc, 200, 101, 200, 200, ['tool-shell'], start=12, session=200, tty=8)
            (nested / 'environ').write_bytes(matching)
            (root / 'environ').write_bytes(b'UNRELATED=fixture-private-value\0' + matching)
            with patch('opena2a.registry.collect._PROC', proc):
                collector = self.collector(topology)
                data = collector.collect_terminal(terminal['handle'])
                self.assertEqual((data['model'], data['effort']), ('fixture-model', 'high'))
                self.assertNotIn('fixture-private-value', json.dumps(data))
                (outside / 'environ').write_bytes(matching)
                self.assertIsNone(collector.collect_terminal(terminal['handle'])['model'])
                (outside / 'environ').unlink()
                (nested / 'environ').unlink()
                with patch('opena2a.registry.collect.os.getuid', return_value=root.stat().st_uid + 1):
                    self.assertIsNone(collector.collect_terminal(terminal['handle'])['model'])
                (root / 'environ').write_bytes(matching + b'UNRELATED=' + b'x' * 65537)
                self.assertIsNone(collector.collect_terminal(terminal['handle'])['model'])

    def test_nonlocal_nonlinux_and_missing_process_evidence_skip_proc(self):
        for platform, host, has_pid in [('linux', 'ssh-test', True), ('darwin', 'local', True),
                                        ('linux', 'local', False)]:
            row = live_terminal(executionHostId=host)
            if has_pid:
                row['ptyPid'] = 1234
            with self.subTest(platform=platform, host=host), patch('opena2a.registry.collect.sys.platform', platform), \
                    patch('opena2a.registry.collect.read_pane_metadata') as read:
                data = self.collector(Topology([row])).collect_terminal(row['handle'])
                self.assertEqual((data['model'], data['effort']), (None, None))
                read.assert_not_called()

    def test_local_pane_pid_must_match_both_orca_observations(self):
        self.enterContext(patch('opena2a.registry.collect.sys.platform', 'linux'))
        terminal = live_terminal(ptyPid=1234)
        for listed_pid, calls in ((1234, 1), (5678, 0)):
            with self.subTest(listed_pid=listed_pid), patch('opena2a.registry.collect.read_pane_metadata',
                                                            return_value=('codex', 'fixture-model', 'high')) as read:
                data = self.collector(Topology([terminal], listed=[dict(terminal, ptyPid=listed_pid)])) \
                    .collect_terminal(terminal['handle'])
                self.assertEqual(read.call_count, calls)
                self.assertEqual(data['model'], 'fixture-model' if calls else None)

    def test_pane_change_during_proc_read_rejects_collection(self):
        self.enterContext(patch('opena2a.registry.collect.sys.platform', 'linux'))
        row = live_terminal(ptyPid=120)
        topology = Topology([row])

        def race(pid, brand, **kwargs):
            topology.terminals = [dict(row, incarnationId='inc-replaced')]
            return 'codex', 'fixture-model', 'high'

        with patch('opena2a.registry.collect.read_pane_metadata', side_effect=race):
            with self.assertRaisesRegex(RegistryError, 'orca_terminal_changed'):
                self.collector(topology).collect_terminal(row['handle'])

    def test_parse_agent_session_id_covers_all_brands(self):
        cases = (
            (('agy', '--dangerously-skip-permissions', '--conversation', '00000000-0000-4000-8000-000000000001'),
             'antigravity', '00000000-0000-4000-8000-000000000001'),
            (('agy', '--conversation=00000000-0000-4000-8000-000000000002'),
             'antigravity', '00000000-0000-4000-8000-000000000002'),
            (('claude', '--resume', '00000000-0000-4000-8000-000000000003', '--model', 'opus'),
             'claude', '00000000-0000-4000-8000-000000000003'),
            (('claude', '--session-id=00000000-0000-4000-8000-000000000004'),
             'claude', '00000000-0000-4000-8000-000000000004'),
            (('grok', '--permission-mode', 'bypassPermissions', '--resume', '00000000-0000-4000-8000-000000000005'),
             'grok', '00000000-0000-4000-8000-000000000005'),
            (('codex', '-m', 'gpt-6.2-sol', 'resume', '00000000-0000-4000-8000-000000000006'),
             'codex', '00000000-0000-4000-8000-000000000006'),
            (('codex', 'exec', 'prompt'), 'codex', None),
        )
        for argv, brand, expected in cases:
            with self.subTest(brand=brand, argv=argv):
                self.assertEqual(parse_agent_session_id(argv, brand), expected)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux host process evidence')
    def test_read_pane_session_id_prefers_live_fd_and_claude_session_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = root / 'proc'
            proc.mkdir()
            proc_process(proc, 100, 1, 100, 101, ['shell'])

            # Antigravity: presence/<uuid>.lock overrides stale --conversation in argv.
            agy = proc_process(proc, 101, 100, 101, 101,
                               ['agy', '--conversation', '00000000-0000-4000-8000-000000000000'], start=11)
            (agy / 'fd').mkdir()
            live_lock = root / 'presence' / '00000000-0000-4000-8000-0000000000aa.lock'
            live_lock.parent.mkdir()
            live_lock.write_text('', encoding='utf-8')
            (agy / 'fd' / '3').symlink_to(live_lock)
            self.assertEqual(read_pane_session_id(100, 'antigravity', proc=proc),
                             '00000000-0000-4000-8000-0000000000aa')

            # Claude: reads CLAUDE_CONFIG_DIR/sessions/<pid>.json.
            claude_dir = root / 'claude-cfg'
            (claude_dir / 'sessions').mkdir(parents=True)
            (claude_dir / 'sessions' / '101.json').write_text(
                json.dumps({'pid': 101, 'sessionId': '00000000-0000-4000-8000-0000000000bb'}), encoding='utf-8')
            claude = proc_process(proc, 101, 100, 101, 101, ['claude', '--model', 'opus'], start=12)
            (claude / 'environ').write_bytes(f'CLAUDE_CONFIG_DIR={claude_dir}\0'.encode())
            self.assertEqual(read_pane_session_id(100, 'claude', proc=proc),
                             '00000000-0000-4000-8000-0000000000bb')

            # Grok: reads /sessions/<cwd>/<uuid>/events.jsonl fd.
            grok = proc_process(proc, 101, 100, 101, 101, ['grok', '-m', 'grok-4.7-build-fast'], start=13)
            for existing in (grok / 'fd').iterdir():
                existing.unlink()
            events = root / 'sessions' / 'repo' / '00000000-0000-4000-8000-0000000000cc' / 'events.jsonl'
            events.parent.mkdir(parents=True)
            events.write_text('', encoding='utf-8')
            (grok / 'fd' / '4').symlink_to(events)
            self.assertEqual(read_pane_session_id(100, 'grok', proc=proc),
                             '00000000-0000-4000-8000-0000000000cc')

            # Codex: reads /thread-writer-locks/<uuid>.lock fd.
            codex = proc_process(proc, 101, 100, 101, 101, ['codex', '-m', 'gpt-6.2-sol'], start=14)
            for existing in (codex / 'fd').iterdir():
                existing.unlink()
            codex_lock = root / 'thread-writer-locks' / '00000000-0000-4000-8000-0000000000dd.lock'
            codex_lock.parent.mkdir()
            codex_lock.write_text('', encoding='utf-8')
            (codex / 'fd' / '5').symlink_to(codex_lock)
            self.assertEqual(read_pane_session_id(100, 'codex', proc=proc),
                             '00000000-0000-4000-8000-0000000000dd')


if __name__ == '__main__':
    unittest.main()
