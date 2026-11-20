"""Agy switching with synthetic process and Orca evidence only."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from opena2a.__main__ import main


class AgySwitchTests(unittest.TestCase):
    def test_public_command_is_available_and_invalid_values_are_redacted(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            with self.assertRaises(SystemExit) as help_result:
                main(['agy', 'switch', '--help'])
            code = main(['agy', 'switch', '--to', 'fixture-private-selector', '--plan'])
        self.assertEqual(help_result.exception.code, 0)
        self.assertIn('--confirm', out.getvalue())
        self.assertEqual(code, 2)
        self.assertNotIn('fixture-private-selector', out.getvalue() + err.getvalue())

    def make_plan(self, **changes):
        from opena2a.ops.agy_switch import Census, Pane, Plan

        pane = Pane('fixture-private-tab', 'fixture-private-incarnation', 'fixture-shell-1',
                    (102, 500), 'default', 'idle', 'fixture-observation', True,
                    ('agy', '--conversation', 'fixture-private-conversation'), '/fixture/private')
        isolated = replace(pane, handle='fixture-isolated-tab', process=(103, 501), home='isolated')
        census = replace(Census('fixture-runtime', 'fixture-revision', (pane, isolated)), **changes)
        self.host = FakeHost(census)
        self.clock = [0]
        return Plan(self.host, '<agy-free>', 'default-home', clock=lambda: self.clock[0])

    def test_preview_includes_only_public_references_and_writes_nothing(self):
        plan = self.make_plan()
        view = plan.view()
        self.assertEqual(view['tabs'], [{'tab': 'tab-1', 'home': 'default', 'state': 'idle',
                                         'operator_required': False}])
        self.assertEqual(view['ready'], True)
        self.assertNotIn('fixture-private', json.dumps(view))
        self.assertEqual(self.host.calls, [])

    def test_confirm_is_scoped_to_verified_operator_and_current_inventory(self):
        plan = self.make_plan()
        self.assertEqual(plan.request('confirm', pid=7)['code'], 'operator_required')
        self.assertEqual(plan.request('confirm', pid=8)['code'], 'confirmed')
        self.assertEqual(plan.request('confirm', pid=8)['code'], 'already_confirmed')
        self.assertEqual(plan.request('status', pid=8)['approved'], ['exit'])
        self.host.census = replace(self.host.census, revision='different-config')
        self.assertEqual(plan.request('approve', pid=8, action='switch')['code'], 'inventory_changed')

    def test_busy_timeout_and_unknown_home_block_confirmation(self):
        plan = self.make_plan()
        busy = replace(plan.census.panes[0], state='busy')
        self.host.census = replace(self.host.census, panes=(busy,))
        self.assertEqual(plan.request('confirm', pid=8)['code'], 'waiting_idle')
        self.clock[0] = 1801
        self.assertEqual(plan.request('confirm', pid=8)['code'], 'plan_expired')
        plan = self.make_plan(codes=('account_home_unknown',))
        self.assertEqual(plan.request('confirm', pid=8)['code'], 'inventory_blocked')

    def test_visual_idle_check_is_bound_to_tab_and_observation(self):
        plan = self.make_plan()
        pane = replace(plan.census.panes[0], state='observe')
        self.host.census = replace(self.host.census, panes=(pane,))
        self.assertEqual(plan.request('check-idle', pid=7, tab='tab-1', evidence='timer')['code'],
                         'operator_required')
        self.assertEqual(plan.request('check-idle', pid=8, tab='tab-2', evidence='timer')['code'],
                         'tab_unknown')
        self.assertEqual(plan.request('check-idle', pid=8, tab='tab-1', evidence='timer')['code'], 'idle')
        self.host.census = replace(self.host.census, panes=(replace(pane, observation='new-output'),))
        self.assertEqual(plan.request('confirm', pid=8)['code'], 'waiting_idle')

    def test_process_reuse_cannot_authorize_a_different_process(self):
        plan = self.make_plan()
        self.host.census = replace(self.host.census, panes=(replace(plan.census.panes[0], process=(102, 502)),))
        self.assertEqual(plan.request('confirm', pid=8)['code'], 'inventory_changed')

    def test_proc_parser_and_parent_chain_require_the_controlling_shell(self):
        from opena2a.ops.agy_switch_host import Process, process_chain, read_process

        with TemporaryDirectory() as root:
            proc = Path(root) / '101'
            proc.mkdir()
            (proc / 'stat').write_text('101 (agy (fixture)) S 100 101 100 15 101 '
                                      + '0 ' * 13 + '81 0', encoding='utf-8')
            child = read_process(proc)
        shell = Process(100, 50, 100, 100, 15, 101, 80, 'shell')
        self.assertEqual(child, Process(101, 100, 101, 100, 15, 101, 81, 'agy (fixture)'))
        self.assertEqual(process_chain(child, {100: shell, 101: child}), (child, shell))
        self.assertEqual(process_chain(child, {100: replace(shell, tty=16), 101: child}), ())

    def test_control_uses_kernel_peer_and_same_plan(self):
        from opena2a.cli_agy import control_socket, receive_request, send_request
        import os

        plan = self.make_plan()
        self.host.operator = lambda pid, runtime: 'fixture-root-operator' if pid == os.getpid() else None
        with TemporaryDirectory() as root:
            endpoint = Path(root) / 'control'
            with control_socket(endpoint) as listener:
                server = Thread(target=receive_request, args=(listener, plan))
                server.start()
                try:
                    reply = send_request(endpoint, {'step': 'confirm'})
                finally:
                    server.join(timeout=5)
                self.assertFalse(server.is_alive())
            self.assertFalse(endpoint.exists())
        self.assertEqual(reply['plan_id'], plan.id)
        self.assertEqual(reply['code'], 'confirmed')

    def approved_plan(self, *, protected=False):
        plan = self.make_plan()
        if protected:
            self.host.census = replace(self.host.census, panes=(
                replace(plan.census.panes[0], dispatched=False), plan.census.panes[1]))
            plan = type(plan)(self.host, plan.target, plan.scope, clock=plan.clock)
        plan.request('confirm', pid=8)
        for action in ('switch', 'rollback'):
            plan.request('approve', pid=8, action=action)
        return plan

    def test_exit_requires_checkpoint_and_account_approvals(self):
        plan = self.make_plan()
        self.assertEqual(plan.request('exit', pid=8, tab='tab-1')['code'], 'approval_required')
        plan.request('confirm', pid=8)
        self.assertEqual(plan.request('exit', pid=8, tab='tab-1')['code'], 'approval_required')
        self.assertEqual(self.host.writes, [])

    def test_protected_exit_is_operator_only_and_process_is_rechecked(self):
        plan = self.approved_plan(protected=True)
        self.assertEqual(plan.request('exit', pid=8, tab='tab-1')['code'], 'operator_exit')
        self.assertEqual(self.host.writes, [])
        self.assertEqual(plan.request('check-exit', pid=8, tab='tab-1')['code'], 'exit_unverified')
        self.host.census = replace(self.host.census, panes=(plan.census.panes[1],))
        self.host.shell_foreground = True
        self.assertEqual(plan.request('check-exit', pid=8, tab='tab-1')['code'], 'exited')
        self.assertEqual(plan.view()['tabs'][0]['state'], 'exited')

    def test_ambiguous_exit_is_claimed_once(self):
        plan = self.approved_plan()
        self.host.exit_result = 'exit_unknown'
        for _ in range(2):
            self.assertEqual(plan.request('exit', pid=8, tab='tab-1')['code'], 'exit_unknown')
        self.assertEqual([item[0] for item in self.host.writes], ['exit'])
        self.assertEqual(plan.request('approve', pid=8, action='import')['code'], 'approval_window_closed')

    def test_only_composer_status_crosses_the_process_boundary(self):
        from opena2a.ops.agy_switch_host import composer_state

        screen = {'handle': 'fixture-pane', 'source': 'screen', 'status': 'running',
                  'truncated': False, 'tail': ['›']}
        for draft, expected in (('', 'empty'), ('fixture private draft', 'draft'),
                                ('[Pasted text #1 +9 lines]', 'folded_paste')):
            with self.subTest(expected=expected):
                self.assertEqual(composer_state(dict(screen, draft=draft), 'fixture-pane'), expected)
        self.assertEqual(composer_state(screen, 'fixture-pane'), 'input_unknown')
        self.assertEqual(composer_state(dict(screen, draft='', tail=['Do you trust the files in this folder?', '›']),
                                        'fixture-pane'), 'input_unknown')


class FakeHost:
    def __init__(self, census):
        self.census = census
        self.calls = []
        self.writes = []
        self.exit_result = 'exit_sent'
        self.shell_foreground = False

    def scan(self):
        return self.census

    def operator(self, pid, runtime):
        return 'fixture-root-operator' if pid == 8 and runtime == self.census.runtime else None

    def record(self, plan):
        self.calls.append(plan.view())

    def exit(self, pane, nonce):
        self.writes.append(('exit', pane, nonce))
        return self.exit_result

    def exited(self, pane):
        return self.shell_foreground and all(item.process != pane.process for item in self.census.panes)
