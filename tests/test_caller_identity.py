"""Caller authorization against synthetic Linux process and Orca evidence."""

from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest
from unittest.mock import patch

from opena2a.daemon.orca import _registry_owners
from opena2a.daemon.service import DaemonConfig
from opena2a.ops.agy_switch_host import LocalHost
from test_daemon_orca import SyntheticRuntime


@unittest.skipUnless(sys.platform == 'linux', 'Linux host process evidence')
class CallerIdentityTests(unittest.TestCase):
    def setUp(self):
        self.proc = Path(self.enterContext(TemporaryDirectory()))
        self.runtime = SyntheticRuntime()
        self.row, self.other = self.runtime.terminals[:2]
        for i, row in enumerate(self.runtime.terminals):
            row.update(tabId=f'tab-{i}', leafId=f'leaf-{i}')
        self.directory = self.runtime.directory()
        self.enterContext(patch('opena2a.daemon.orca.resolve_orca', return_value='fixture-orca'))
        self.enterContext(patch('opena2a.ops.agy_switch_host.read_directory', return_value=self.directory))
        self.enterContext(patch('opena2a.ops.agy_switch_host.load_daemon_config',
                                return_value=DaemonConfig(directory={}, runtime_id='runtime-test')))
        self.host = LocalHost(proc=self.proc, runner=self.runtime, home=self.proc)
        self.process(50, 1, 'orca-agents', 50, 0, row=None)
        self.process(100, 50, 'zsh', 100, 15)

    def process(self, pid, parent, name, session, tty, *, row=True, start=None, pane_var='ORCA_PANE_KEY'):
        folder = self.proc / str(pid)
        folder.mkdir(exist_ok=True)
        fields = ['S', str(parent), str(pid), str(session), str(tty), str(pid), *(['0'] * 13), str(start or pid)]
        (folder / 'stat').write_text(f"{pid} ({name}) {' '.join(fields)}\n", encoding='utf-8')
        selected = self.row if row is True else row
        env = '' if selected is None else (
            f"ORCA_TERMINAL_HANDLE={selected['handle']}\0{pane_var}={selected['tabId']}:{selected['leafId']}\0")
        (folder / 'environ').write_bytes(env.encode())

    def assert_caller(self, pid, root):
        terminal = self.row['handle'], self.row['incarnationId'], (root, root)
        self.assertEqual(self.host.terminal(pid, 'runtime-test'), terminal)
        identity = tuple(self.directory['agents'][0]['key'])
        self.assertEqual(self.host.operator(pid, 'runtime-test'), (identity, *terminal))

    def assert_denied(self, pid):
        self.assertIsNone(self.host.terminal(pid, 'runtime-test'))
        self.assertIsNone(self.host.operator(pid, 'runtime-test'))

    def test_wrapped_claude_tool_uses_detached_agent_session(self):
        for root_pid in (None, 100):
            with self.subTest(root_pid=root_pid):
                self.row['rootProcessId'] = root_pid
                self.process(200, 1, 'claude', 200, 16, pane_var='ORCA_AGENT_PANE')
                self.process(201, 200, 'zsh', 201, 0)
                self.process(202, 201, 'opena2a', 201, 0)
                self.assert_caller(202, 200)

    def test_unwrapped_claude_tool_uses_orca_shell_session(self):
        self.process(101, 100, 'claude', 100, 15)
        self.process(102, 101, 'zsh', 102, 0)
        self.process(103, 102, 'opena2a', 102, 0)
        self.assert_caller(103, 100)

    def test_codex_tool_starts_its_own_ttyless_session(self):
        self.process(101, 100, 'codex', 100, 15)
        self.process(102, 101, 'python3', 102, 0)
        self.assert_caller(102, 100)

    def test_nested_agy_tool_uses_orca_shell_session(self):
        self.row['rootProcessId'] = 100
        self.process(101, 100, 'agy', 100, 15)
        self.process(102, 101, 'bash', 102, 16)
        self.process(103, 102, 'python3', 102, 16)
        self.assert_caller(103, 100)

    def test_unreadable_ttyless_ancestor_allows_direct_and_nested_callers(self):
        self.row['rootProcessId'] = 100
        self.process(10, 1, 'systemd', 10, 0, row=None)
        self.process(50, 10, 'orca-agents', 50, 0, row=None)
        self.process(101, 100, 'agy', 100, 15)
        self.process(102, 101, 'bash', 102, 16)
        self.process(103, 102, 'opena2a', 102, 16)
        real_env = self.host.environment

        def env_with_unreadable_systemd(process):
            if process.pid == 10:
                raise PermissionError(13, 'Permission denied', '/proc/10/environ')
            return real_env(process)

        with patch.object(self.host, 'environment', side_effect=env_with_unreadable_systemd):
            self.assert_caller(103, 100)

    def test_unreadable_ttyless_ancestor_allows_wrapped_caller(self):
        self.row['rootProcessId'] = 100
        self.process(10, 1, 'systemd', 10, 0, row=None)
        self.process(50, 10, 'orca-agents', 50, 0, row=None)
        self.process(200, 10, 'claude', 200, 16, pane_var='ORCA_AGENT_PANE')
        self.process(201, 200, 'opena2a', 201, 0)
        real_env = self.host.environment

        def env_with_unreadable_systemd(process):
            if process.pid == 10:
                raise PermissionError(13, 'Permission denied', '/proc/10/environ')
            return real_env(process)

        with patch.object(self.host, 'environment', side_effect=env_with_unreadable_systemd):
            self.assert_caller(201, 200)

    def test_unreadable_process_below_root_or_with_tty_is_rejected(self):
        real_env = self.host.environment

        def deny_pid(blocked):
            def read_env(process):
                if process.pid == blocked:
                    raise PermissionError(13, 'Permission denied', f'/proc/{blocked}/environ')
                return real_env(process)
            return read_env

        # Below root: even a ttyless unreadable process fails closed.
        self.process(101, 100, 'claude', 100, 15)
        self.process(102, 101, 'helper', 102, 0)
        self.process(103, 102, 'opena2a', 102, 0)
        with patch.object(self.host, 'environment', side_effect=deny_pid(102)):
            self.assert_denied(103)

        # Above root with a controlling tty: fails closed.
        self.process(10, 1, 'login', 10, 17, row=None)
        self.process(50, 10, 'orca-agents', 50, 0, row=None)
        self.process(104, 100, 'opena2a', 100, 15)
        with patch.object(self.host, 'environment', side_effect=deny_pid(10)):
            self.assert_denied(104)

        # Foreign handle above an unreadable ttyless bridge is still rejected,
        # even when terminals only lists the claimed pane.
        self.process(50, 1, 'orca-agents', 50, 0, row=None)
        self.process(150, 50, 'zsh', 150, 17, row=self.other)
        self.process(151, 150, 'helper', 151, 0, row=None)
        self.process(200, 151, 'zsh', 200, 16)
        self.process(201, 200, 'opena2a', 201, 0)
        with patch.object(self.host, 'environment', side_effect=deny_pid(151)):
            self.assert_denied(201)
            self.assertIsNone(self.host._pane_binding(201, self.host.processes(), (self.row,)))

    def test_direct_shell_command_still_uses_its_session_leader(self):
        self.process(101, 100, 'opena2a', 100, 15)
        self.assert_caller(101, 100)
        self.assertIsNone(self.host.terminal(101, 'other-runtime'))

    def test_cloned_environment_in_another_terminal_is_rejected(self):
        self.process(150, 50, 'zsh', 150, 17, row=self.other)
        self.process(151, 150, 'script', 150, 17)
        self.process(200, 151, 'zsh', 200, 16)
        self.process(201, 200, 'opena2a', 201, 0)
        self.assert_denied(201)
        self.process(101, 100, 'opena2a', 100, 15)
        self.assert_denied(101)

    def test_foreign_handle_below_agent_root_is_rejected(self):
        self.process(101, 100, 'claude', 100, 15)
        for tty in (0, 16):
            with self.subTest(tty=tty):
                self.process(102, 101, 'zsh', 102, tty, row=self.other)
                self.process(103, 102, 'opena2a', 102, tty)
                self.assert_denied(103)

    def test_three_matching_session_leaders_are_ambiguous(self):
        self.process(200, 1, 'claude', 200, 16)
        self.process(300, 1, 'codex', 300, 17)
        self.process(201, 200, 'opena2a', 201, 0)
        self.assert_denied(201)

    def test_matching_session_leader_outside_pane_tree_is_rejected(self):
        self.process(101, 100, 'opena2a', 100, 15)
        self.process(200, 1, 'zsh', 200, 16)
        self.assert_denied(101)

    def test_parallel_nested_tool_pty_under_same_root_is_allowed(self):
        self.row['rootProcessId'] = 100
        self.process(101, 100, 'agy', 100, 15)
        self.process(102, 101, 'bash', 102, 16)
        self.process(103, 102, 'opena2a', 102, 16)
        self.process(104, 101, 'bash', 104, 17)
        self.process(105, 104, 'python3', 104, 17)
        self.assert_caller(103, 100)
        self.assert_caller(105, 100)
        # Excluded sibling PTY should not even have its environ read.
        real_env = self.host.environment

        def deny_sibling(process):
            if process.pid == 104:
                raise PermissionError(13, 'Permission denied', '/proc/104/environ')
            return real_env(process)

        with patch.object(self.host, 'environment', side_effect=deny_sibling):
            self.assert_caller(103, 100)

    def test_wrapped_caller_ignores_nested_pty_under_its_orca_shell(self):
        self.row['rootProcessId'] = 100
        self.process(102, 100, 'bash', 102, 17)
        self.process(200, 1, 'claude', 200, 16, pane_var='ORCA_AGENT_PANE')
        self.process(201, 200, 'opena2a', 201, 0)
        self.assert_caller(201, 200)

    def test_detached_agent_root_must_be_at_least_as_new_as_orca_shell(self):
        self.process(200, 1, 'claude', 200, 16, start=75)
        self.process(201, 200, 'opena2a', 201, 0)
        self.assert_denied(201)

    def test_terminal_root_pid_when_reported_must_match_orca_shell(self):
        self.row['rootProcessId'] = 500
        self.process(200, 1, 'claude', 200, 16)
        self.process(201, 200, 'opena2a', 201, 0)
        self.assert_denied(201)

    def test_parent_newer_than_its_child_is_rejected(self):
        self.process(101, 100, 'codex', 100, 15, start=103)
        self.process(102, 101, 'opena2a', 102, 0)
        self.assert_denied(102)

    def test_parent_key_changed_since_census_is_rejected(self):
        self.process(101, 100, 'codex', 100, 15)
        self.process(102, 101, 'opena2a', 102, 0)
        census = self.host.processes()
        self.process(101, 100, 'codex', 100, 15, start=102)
        with patch.object(self.host, 'processes', return_value=census):
            self.assert_denied(102)

    def test_changed_endpoint_is_rejected(self):
        self.process(101, 100, 'opena2a', 100, 15)
        self.runtime.changed_terminal = True
        self.assert_denied(101)

    def test_operator_rejects_non_coordinator_and_incomplete_registry_binding(self):
        self.process(101, 100, 'opena2a', 100, 15)
        other_owner = self.directory['agents'].pop()
        binding = self.directory['agents'][0]['orca_binding']
        binding.pop('terminalHandle')
        reader = self.host.reader()
        with patch('opena2a.ops.agy_switch_host._runs') as runs:
            runs.return_value = {'run-1': {'coordinator_handle': 'term_someone-else'}}
            self.assertIsNone(self.host.operator(101, reader.runtime_id))
            self.assertEqual(self.host.terminal(101, reader.runtime_id),
                             (self.row['handle'], self.row['incarnationId'], (100, 100)))
            codes = set()
            self.assertEqual(_registry_owners(reader, reader.config, self.directory, {}, {}, codes), {})
            self.assertEqual(codes, {'registry_owner_conflict'})
            runs.return_value = {'run-1': {'coordinator_handle': self.row['handle']}}
            self.assertIsNone(self.host.operator(101, reader.runtime_id))
            binding['terminalHandle'] = self.row['handle']
            self.assert_caller(101, 100)
            self.directory['agents'].append(other_owner)
            runs.return_value['run-2'] = {'coordinator_handle': self.other['handle']}
            self.assert_caller(101, 100)
            other_binding = other_owner['orca_binding']
            other_handle = other_binding.pop('terminalHandle')
            self.assertIsNone(self.host.operator(101, reader.runtime_id))
            other_binding['terminalHandle'] = other_handle
            self.directory['agents'].append(dict(self.directory['agents'][0], key=['duplicate']))
            self.assertIsNone(self.host.operator(101, reader.runtime_id))
