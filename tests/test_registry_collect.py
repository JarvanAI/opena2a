import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from opena2a.registry import RegistryError
from opena2a.registry.collect import OrcaCollector, parse_agent_argv, read_pane_metadata


RUNTIME = 'runtime-test'
WORKTREE = {'id': 'tree-a', 'path': '/synthetic/tree', 'repoId': 'repo-a', 'displayName': 'Workspace A',
            'branch': 'branch-a'}


def live_terminal(handle='term_old', incarnation='inc-old', **extra):
    return dict(dict(handle=handle, incarnationId=incarnation, worktreeId=WORKTREE['id'],
                     worktreePath=WORKTREE['path'], tabId='tab-a', leafId=f'leaf-{handle}',
                     ptyId='pty-test', executionHostId='local', connected=True, writable=True,
                     orphaned=False, title='Terminal title', agentIdentity='openai-codex'), **extra)


class Topology:
    def __init__(self, terminals=(), agents=(), *, listed=None, worktrees=None):
        self.terminals = list(terminals)
        self.agents = list(agents)
        self.worktrees = [WORKTREE] if worktrees is None else worktrees
        self.listed = self.terminals if listed is None else listed
        self.calls = []
        self.changed_runtime_at = None
        self.truncated = None

    def __call__(self, argv, *, timeout):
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
                    {'tabId': 'tab-a', 'title': 'Visual title', 'panes': {'type': 'leaf'}}
                ]}}
            ]}
        elif (command, action) == ('worktree', 'show'):
            result = {'worktree': WORKTREE}
        elif (command, action) == ('worktree', 'list'):
            result = {'worktrees': self.worktrees}
        elif (command, action) == ('repo', 'list'):
            result = {'repos': [{'id': 'repo-a', 'displayName': 'Project A'}]}
        elif (command, action) == ('agent', 'list'):
            result = {'agents': self.agents}
        else:
            raise AssertionError(argv)
        if self.truncated == (command, action):
            result['truncated'] = True
        runtime = 'runtime-other' if self.changed_runtime_at == (command, action) else RUNTIME
        return json.dumps({'ok': True, 'result': result, '_meta': {'runtimeId': runtime}})


class CollectorTest(unittest.TestCase):
    def collector(self, topology, **kwargs):
        # The injected runner supplies the exact Orca JSON envelope.
        with patch('opena2a.daemon.orca.resolve_orca', return_value='synthetic-orca'):
            return OrcaCollector('local', runner=topology, **kwargs)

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

    def test_process_collection_checks_tty_uid_foreground_and_pid_stability(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)

            def process(pid, parent, group, fg, cmd, *, start=10, tty=7):
                path = proc / str(pid)
                path.mkdir(exist_ok=True)
                fields = ['S', parent, group, 100, tty, fg, *([0] * 13), start]
                (path / 'stat').write_text(f"{pid} ({cmd[0]}) " + ' '.join(map(str, fields)))
                (path / 'cmdline').write_bytes(b'\0'.join(value.encode() for value in cmd) + b'\0')
                return path

            process(100, 1, 100, 101, ['shell'])
            agent = process(101, 100, 101, 101, ['codex', '-m', 'fixture-model'], start=11)
            process(102, 100, 102, 101, ['claude', '--model', 'background'], start=11)
            self.assertEqual(read_pane_metadata(100, 'codex', proc=proc), ('codex', 'fixture-model', None))
            self.assertEqual(read_pane_metadata(100, 'claude', proc=proc), (None, None, None))
            with patch('opena2a.registry.collect.os.getuid', return_value=agent.stat().st_uid + 1):
                self.assertEqual(read_pane_metadata(100, 'codex', proc=proc), (None, None, None))
            with patch('opena2a.registry.collect._read_argv', side_effect=PermissionError):
                self.assertEqual(read_pane_metadata(100, 'codex', proc=proc), (None, None, None))
            def replace_pid(path):
                if path == agent:
                    process(101, 100, 101, 101, ['codex', '-m', 'replacement'], start=99)
                return ('codex', '-m', 'fixture-model')
            with patch('opena2a.registry.collect._read_argv', side_effect=replace_pid):
                self.assertEqual(read_pane_metadata(100, 'codex', proc=proc), (None, None, None))
            (agent / 'stat').unlink()
            self.assertEqual(read_pane_metadata(100, 'codex', proc=proc), (None, None, None))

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
        terminal = live_terminal(ptyPid=1234)
        for listed_pid, calls in ((1234, 1), (5678, 0)):
            with self.subTest(listed_pid=listed_pid), patch('opena2a.registry.collect.read_pane_metadata',
                                                            return_value=('codex', 'fixture-model', 'high')) as read:
                data = self.collector(Topology([terminal], listed=[dict(terminal, ptyPid=listed_pid)])) \
                    .collect_terminal(terminal['handle'])
                self.assertEqual(read.call_count, calls)
                self.assertEqual(data['model'], 'fixture-model' if calls else None)

    def test_pane_change_during_proc_read_rejects_collection(self):
        row = live_terminal(ptyPid=120)
        topology = Topology([row])

        def race(pid, brand):
            topology.terminals = [dict(row, incarnationId='inc-replaced')]
            return 'codex', 'fixture-model', 'high'

        with patch('opena2a.registry.collect.read_pane_metadata', side_effect=race):
            with self.assertRaisesRegex(RegistryError, 'orca_terminal_changed'):
                self.collector(topology).collect_terminal(row['handle'])


if __name__ == '__main__':
    unittest.main()
