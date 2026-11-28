"""Agy switching with synthetic process and Orca evidence only."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import date
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch

from opena2a.__main__ import main


COMPOSER_RULE = '─' * 32
AGY_STATUS_FOOTER = '[Model (XHigh)] [/project] [main] [21%] [title] [id:00000000]'


def composer_screen(pane, *body, prefix=(), suffix=('? [fixture]',), **updates):
    lines = [*prefix, COMPOSER_RULE, *body, COMPOSER_RULE, *suffix]
    return {'handle': pane.handle, 'source': 'screen', 'status': 'running',
            'truncated': True, 'limited': True, 'tail': lines,
            'tailRows': [{'wrapped': False, 'trailingSpaces': 0} for _ in lines], **updates}


@unittest.skipUnless(sys.platform == 'linux', 'Linux host process evidence')
class AgySwitchTests(unittest.TestCase):
    def setUp(self):
        # Failure reports go to the service database; keep them out of the real one.
        self.reported = self.enterContext(patch('opena2a.cli_agy.report_failure'))

    def test_public_command_is_available_and_invalid_values_are_redacted(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            with self.assertRaises(SystemExit) as help_result:
                main(['agy', 'switch', '--help'])
            code = main(['agy', 'switch', '--to', 'fixture-private-selector', '--plan'])
        self.assertEqual(help_result.exception.code, 0)
        self.assertIn('--confirm', out.getvalue())
        self.assertIn('--approved-by', out.getvalue())
        self.assertIn('--revoke', out.getvalue())
        self.assertNotIn('--action', out.getvalue())
        self.assertEqual(code, 2)
        self.assertNotIn('fixture-private-selector', out.getvalue() + err.getvalue())

    def test_preview_exposes_fixed_error_codes_without_private_details(self):
        from opena2a.quota.accounts import AccountError
        from opena2a.runner import CommandError

        for error, expected in (
            (CommandError('orca_worker_scope'), 'orca_worker_scope'),
            (AccountError('toml', Path('/fixture/private/accounts.toml'), 0), 'toml'),
            (ValueError('fixture private detail'), 'switch_unavailable'),
        ):
            with (self.subTest(expected=expected), patch('opena2a.cli_agy.sys.platform', 'linux'),
                  patch('opena2a.cli_agy.LocalHost') as host, redirect_stdout(io.StringIO()) as out):
                host.return_value.scan.side_effect = error
                code = main(['agy', 'switch', '--to', '<agy-pro>', '--plan', '--json'])
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(out.getvalue()), {'code': expected})
        self.reported.assert_called_once_with('agy_switch', 'switch_unavailable')

    def make_plan(self, **changes):
        from opena2a.ops.agy_switch import Census, Pane, Plan

        pane = Pane('fixture-private-tab', 'fixture-private-incarnation', 'fixture-shell-1',
                    (102, 500), 'default', 'idle', 'fixture-observation', True,
                    ('agy', '--conversation', 'fixture-private-conversation'), '/fixture/private',
                    dispatch=('fixture-dispatch', 'fixture-task', 'fixture-run'))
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

    def test_plan_view_lists_confirm_and_revoke_as_top_level_operations(self):
        view = self.make_plan().view()
        self.assertNotIn('confirm', view['steps'])
        self.assertNotIn('revoke', view['steps'])
        self.assertIn('release-hold', view['steps'])
        self.assertEqual(view['operations'], ['confirm', 'revoke'])

    def test_either_rootorc_can_approve_and_confirmation_is_bound_to_current_inventory(self):
        for pid in (8, 9):
            with self.subTest(pid=pid):
                plan = self.make_plan()
                self.assertEqual(plan.request('confirm', pid=7)['code'], 'operator_required')
                receipt = plan.request('confirm', pid=pid)
                self.assertEqual(receipt['code'], 'confirmed')
                self.assertEqual(receipt['approved_by'], 'rootorc')
                self.assertEqual(plan.request('confirm', pid=17 - pid)['code'], 'already_confirmed')
                self.host.census = replace(self.host.census, revision='different-config')
                self.assertEqual(plan.request('prepare', pid=pid)['code'], 'inventory_changed')

    def test_human_approval_is_recorded_privately_against_the_kernel_peer_terminal(self):
        from opena2a.ops.agy_switch_host import LocalHost

        plan = self.make_plan()
        self.assertEqual(plan.request('confirm', pid=6, approved_by='human')['code'], 'operator_required')
        self.assertEqual(plan.request('confirm', pid=7)['code'], 'operator_required')
        asked_at = '2025-01-01T00:00:00Z'
        with TemporaryDirectory() as directory:
            local = object.__new__(LocalHost)
            local.root = Path(directory)
            self.host.record = local.record
            receipt = plan.request('confirm', pid=7, approved_by='human', asked_at=asked_at)
            self.assertEqual(receipt['code'], 'confirmed')
            self.assertEqual(receipt['approved_by'], 'human')
            self.assertNotIn('fixture-requester', json.dumps(receipt))
            path = local.root / (plan.id + '.json')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            record = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(record['approval']['terminal'], 'fixture-requester')
            self.assertEqual(record['approval']['asked_at'], asked_at)
            self.assertEqual(plan.request('exit', pid=10, tab='tab-1')['code'], 'operator_required')
            self.assertEqual(plan.request('exit', pid=7, tab='tab-1')['code'], 'exit_sent')

    def test_cli_sends_human_approval_and_global_revocation_to_the_active_plan(self):
        plan = self.make_plan()
        with (patch('opena2a.cli_agy.send_request',
                    side_effect=lambda _, request: plan.request(pid=7, **request)) as send,
              redirect_stdout(io.StringIO()) as out):
            self.assertEqual(main(['agy', 'switch', '--confirm', plan.id, '--approved-by', 'human', '--json']), 0)
            self.assertEqual(main(['agy', 'switch', '--revoke', plan.id, '--json']), 0)
        approved, revoked = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(approved['approved_by'], 'human')
        self.assertTrue(revoked['revoked'])
        self.assertEqual(send.call_count, 2)

    def test_human_approval_requires_a_stored_receipt_before_forward_operations(self):
        plan = self.make_plan()
        with patch.object(self.host, 'record', side_effect=OSError):
            with self.assertRaises(OSError):
                plan.request('confirm', pid=7, approved_by='human')
        self.assertFalse(plan.confirmed)
        self.assertEqual(plan.request('exit', pid=8, tab='tab-1')['code'], 'approval_required')
        self.assertEqual(self.host.writes, [])

    def test_verified_plan_initiator_can_execute_after_rootorc_approval(self):
        plan = self.make_plan()
        plan = type(plan)(self.host, plan.target, plan.scope, pid=7, clock=plan.clock)
        self.assertEqual(plan.request('exit', pid=7, tab='tab-1')['code'], 'approval_required')
        self.assertEqual(plan.request('confirm', pid=9)['code'], 'confirmed')
        self.assertEqual(plan.request('exit', pid=7, tab='tab-1')['code'], 'exit_sent')
        self.host.terminal = lambda pid, runtime: ('fixture-requester', 'new-incarnation', (120, 100))
        self.assertEqual(plan.request('check-exit', pid=7, tab='tab-1')['code'], 'operator_required')

    def test_busy_timeout_and_unknown_home_block_confirmation(self):
        plan = self.make_plan()
        busy = replace(plan.census.panes[0], state='busy')
        self.host.census = replace(self.host.census, panes=(busy,))
        self.assertEqual(plan.request('confirm', pid=8)['code'], 'waiting_idle')
        self.clock[0] = 1801
        self.assertEqual(plan.request('confirm', pid=8)['code'], 'plan_expired')
        plan = self.make_plan(codes=('account_home_unknown',))
        self.assertEqual(plan.request('confirm', pid=8)['code'], 'inventory_blocked')
        self.host.census = replace(self.host.census, codes=())
        self.assertEqual(plan.request('confirm', pid=8)['code'], 'inventory_blocked')

    def test_scan_checks_only_affected_homes_and_waits_for_foreground_work(self):
        from opena2a.daemon.orca import _endpoint
        from opena2a.ops.agy_switch_host import LocalHost, Process
        from test_daemon_orca import terminal

        with TemporaryDirectory() as directory, patch.dict('os.environ', {'OPENA2A_CONFIG_DIR': directory}):
            home = Path(directory)
            host = LocalHost(home=home, proc=home / 'proc', account_path=home / 'accounts.toml')
            host.account_path.write_text('[[account]]\nid = "<agy-free>"\nagent = "antigravity"\n'
                                         'agy_account = "fixture-free"\nagyw_profile = "fixture-free"\n', encoding='utf-8')
            row = dict(terminal('default', 'antigravity'), tabId='tab-1', leafId='leaf-1')
            shell = Process(100, 50, 100, 100, 15, 102, 80, 'shell')
            default = Process(101, 100, 101, 100, 15, 102, 81, 'agy')
            foreground = Process(102, 101, 102, 100, 15, 102, 82, 'tool')
            isolated = Process(103, 50, 103, 103, 0, -1, 84, 'agy')
            processes = {process.pid: process for process in (shell, default, foreground, isolated)}
            path = host.proc / '101'
            path.mkdir(parents=True)
            (path / 'cmdline').write_bytes(b'agy\0--conversation\0fixture-conversation\0')
            (path / 'cwd').symlink_to(home)
            homes = {101: home, 103: home / '.agyw/homes/fixture-free'}
            reader = SimpleNamespace(runtime_id='runtime-test', query=Mock(return_value={
                'truncated': False, 'agents': [{'kind': 'terminal', 'worktreeId': row['worktreeId'],
                                                'paneKey': 'tab-1:leaf-1', 'state': 'idle'}]}))
            with (patch.object(host, 'reader', return_value=reader),
                  patch.object(host, '_terminals', return_value=[row]),
                  patch.object(host, '_verify_pane', return_value=(row, _endpoint(row))),
                  patch.object(host, 'processes', return_value=processes),
                  patch.object(host, 'environment', side_effect=lambda process: {
                      'HOME': str(homes.get(process.pid, home)), 'ORCA_PANE_KEY': 'tab-1:leaf-1',
                      'ORCA_TERMINAL_HANDLE': row['handle']}),
                  patch('opena2a.ops.agy_switch_host._runs', return_value={}),
                  patch('opena2a.ops.agy_switch_host._paged_workers', return_value=[]),
                  patch('opena2a.ops.agy_switch_host.read_process', return_value=default)):
                default_census = host.scan(scope='default-home', target='<agy-pro>')
                target_census = host.scan(scope='all-agy', target='<agy-free>')
                for census in (default_census, target_census):
                    self.assertEqual(census.codes, ())
                    self.assertEqual([pane.state for pane in census.panes], ['busy'])
                self.assertIn('orca_process_unbound', host.scan(scope='all-agy', target='<agy-pro>').codes)
                processes[100] = replace(shell, foreground=101)
                processes[101] = idle = replace(default, foreground=101)
                del processes[102]
                agents = reader.query.return_value['agents']
                agents[0]['state'] = 'waiting'
                with (patch.object(host, '_pane_binding_unchanged', return_value=True),
                      patch('opena2a.ops.agy_switch_host.read_process', return_value=idle)):
                    projected, = host.scan(scope='default-home', target='<agy-free>', operator_proxy=True).panes
                    agents.clear()
                    unprojected, = host.scan(scope='default-home', target='<agy-free>', operator_proxy=True).panes
                    manual, = host.scan(scope='default-home', target='<agy-free>').panes
                self.assertEqual([projected.state, unprojected.state, manual.state], ['observe'] * 3)
                self.assertEqual([projected.proxy_idle_candidate, unprojected.proxy_idle_candidate,
                                  manual.proxy_idle_candidate], [False, True, False])
                updater = Process(104, 101, 104, 104, 0, -1, 90, 'agy')
                processes[104] = updater
                update_path = host.proc / '104'
                update_path.mkdir()
                (update_path / 'cmdline').write_bytes(b'agy\0--bg-updater\0fixture\0')
                with (patch.object(host, '_pane_binding_unchanged', return_value=True),
                      patch('opena2a.ops.agy_switch_host.read_process',
                            side_effect=lambda path: processes[int(path.name)])):
                    census = host.scan(scope='default-home', target='<agy-free>', operator_proxy=True)
                    self.assertEqual(census.unmanaged, 0)
                    self.assertEqual([p.process for p in census.panes], [idle.key])
                    with (patch.object(host, '_bound_terminal',
                                       return_value=(_endpoint(row), processes[100], processes)),
                          patch.object(host, '_read_screen', return_value=composer_screen(census.panes[0], '>')),
                          patch.object(reader, 'version', '1.4.263', create=True),
                          patch.object(reader, 'capabilities', {'terminal.send-approval-guard.v1'}, create=True)):
                        self.assertEqual(host.proxy_idle(census.panes[0]), ('waiting_idle', 'child_process'))
                    (update_path / 'cmdline').write_bytes(b'agy\0--other\0')
                    census = host.scan(scope='default-home', target='<agy-free>', operator_proxy=True)
                    self.assertEqual(census.unmanaged, 1)
                del processes[104]
                homes[103] = home / 'unknown'
                with patch('opena2a.ops.agy_switch_host.read_process', return_value=idle):
                    self.assertIn('account_home_unknown', host.scan(scope='default-home', target='<agy-pro>').codes)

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
        operator = ('fixture-root', 'fixture-peer', 'fixture-inc', (120, 100))
        self.host.operator = lambda pid, runtime: operator if pid == os.getpid() else None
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

    def proxy_plan(self, *, scope='default-home', unmanaged=0):
        plan = self.make_plan()
        first = replace(plan.tabs['tab-1'], dispatched=False, dispatch=None)
        second = replace(first, handle='fixture-second-tab', process=(155, 510))
        isolated = replace(plan.census.panes[1], account='<agy-pro>')
        self.host.census = replace(self.host.census, panes=(first, second, isolated),
                                   unmanaged=unmanaged)
        return type(plan)(self.host, plan.target, scope, clock=plan.clock, operator_proxy=True,
                          pause_until=date(2099, 1, 1) if scope == 'all-agy' else None)

    def approve_proxy(self, plan):
        return plan.request('confirm', pid=7, approved_by='human', operator_proxy=True)['code']

    def proxy_step(self, plan, step, tab=None, evidence=None):
        return plan.request(step, pid=7, tab=tab, evidence=evidence)['code']

    def exit_proxy_first(self, plan):
        self.assertEqual(self.proxy_step(plan, 'exit', 'tab-1'), 'exit_sent')
        self.host.census = replace(self.host.census, panes=self.host.census.panes[1:])
        self.host.shell_foreground = True
        self.assertEqual(self.proxy_step(plan, 'check-exit', 'tab-1'), 'exited')

    def test_proxy_flag_requires_matching_plan_and_human_confirmation(self):
        from opena2a.cli_agy import _request_valid

        self.assertFalse(_request_valid({'step': 'confirm', 'operator_proxy': True}))
        self.assertFalse(_request_valid({'step': 'exit', 'operator_proxy': True}))
        self.assertFalse(_request_valid({'step': 'confirm', 'approved_by': 'human', 'operator_proxy': 1}))
        self.assertTrue(_request_valid({'step': 'confirm', 'approved_by': 'human', 'operator_proxy': True}))
        self.assertEqual(self.approve_proxy(self.make_plan()), 'invalid_arguments')
        plan = self.proxy_plan()
        self.assertEqual(plan.request('confirm', pid=8)['code'], 'invalid_arguments')
        self.assertEqual(plan.request('confirm', pid=7, approved_by='human')['code'], 'invalid_arguments')
        with (patch('opena2a.cli_agy.send_request',
                    side_effect=lambda _, request: plan.request(pid=7, **request)),
              redirect_stdout(io.StringIO()) as out):
            self.assertEqual(main(['agy', 'switch', '--confirm', plan.id, '--approved-by',
                                   'human', '--operator-proxy', '--json']), 0)
        self.assertEqual(json.loads(out.getvalue())['operator_proxy_tabs'], 2)

    def test_proxy_preview_and_first_check_report_every_draft_handle_without_input(self):
        plan = self.proxy_plan()
        self.host.proxy_states = {'fixture-private-tab': 'draft_unreadable',
                                  'fixture-second-tab': 'folded_paste'}
        with (patch('opena2a.cli_agy.LocalHost', return_value=self.host),
              patch.object(self.host, 'require_target', create=True),
              redirect_stdout(io.StringIO()) as out):
            self.assertEqual(main(['agy', 'switch', '--to', plan.target, '--plan',
                                   '--operator-proxy', '--json']), 0)
        view = json.loads(out.getvalue())
        self.assertFalse(view['ready'])
        self.assertTrue(view['operator_proxy'])
        self.assertEqual(view['operator_proxy_tabs'], 2)
        self.assertEqual(view['draft_unreadable_handles'], ['fixture-private-tab'])
        self.assertEqual(view['folded_paste_handles'], ['fixture-second-tab'])
        self.assertEqual([(row['state'], row['reason']) for row in view['tabs']],
                         [('draft_unreadable', 'draft_unreadable'), ('folded_paste', 'folded_paste')])
        self.assertEqual(self.approve_proxy(plan), 'folded_paste')
        self.host.proxy_states.clear()
        self.assertEqual(self.approve_proxy(plan), 'confirmed')
        self.host.proxy_states['fixture-second-tab'] = 'draft_unreadable'
        self.assertEqual(self.proxy_step(plan, 'exit', 'tab-1'), 'draft_unreadable')
        self.assertEqual(self.host.writes, [])

    def test_proxy_waits_for_all_tabs_and_refuses_unmanaged_processes(self):
        plan = self.proxy_plan()
        self.assertEqual(self.approve_proxy(plan), 'confirmed')
        self.host.proxy_states['fixture-second-tab'] = 'waiting_idle'
        self.assertEqual(self.proxy_step(plan, 'exit', 'tab-1'), 'waiting_idle')
        self.assertEqual([(row['state'], row['reason']) for row in plan.view(preview=True)['tabs']],
                         [('idle', 'idle'), ('waiting_idle', 'agent_state')])
        self.assertEqual(self.host.writes, [])
        self.host.census = replace(self.host.census, unmanaged=2)
        view = plan.request('exit', pid=7, tab='tab-1')
        self.assertEqual(view['code'], 'sessions_unmanaged')
        self.assertEqual(view['sessions_unmanaged_count'], 2)
        self.assertNotIn('fixture-private', json.dumps(view))
        self.assertEqual(self.host.writes, [])

    def test_proxy_menu_blocks_every_exit_and_reports_its_handle(self):
        plan = self.proxy_plan()
        self.assertEqual(self.approve_proxy(plan), 'confirmed')
        handle = plan.tabs['tab-2'].handle
        self.host.proxy_states[handle] = 'menu_open'
        view = plan.request('exit', pid=7, tab='tab-1')
        self.assertEqual(view['code'], 'menu_open')
        self.assertEqual(view['menu_open_handles'], [handle])
        self.assertEqual(self.host.writes, [])

    def test_proxy_preview_reports_menu_and_first_approved_check_closes_it_once(self):
        plan = self.proxy_plan()
        handle = plan.tabs['tab-2'].handle
        self.host.proxy_states[handle] = 'menu_closable'
        self.assertEqual(plan.request('check-idle', pid=8, tab='tab-1')['code'], 'menu_open')
        self.assertEqual(self.host.writes, [])
        with (patch('opena2a.cli_agy.LocalHost', return_value=self.host),
              patch.object(self.host, 'require_target', create=True),
              redirect_stdout(io.StringIO()) as out):
            self.assertEqual(main(['agy', 'switch', '--to', plan.target, '--plan',
                                   '--operator-proxy', '--json']), 0)
        preview = json.loads(out.getvalue())
        self.assertEqual((preview['tabs'][1]['state'], preview['tabs'][1]['reason']),
                         ('menu_open', 'menu_closable'))
        self.assertTrue(preview['ready'])
        self.assertEqual(self.host.writes, [])
        self.assertEqual(self.approve_proxy(plan), 'confirmed')
        self.assertEqual(self.host.writes, [('escape', handle)])
        self.assertEqual(self.proxy_step(plan, 'exit', 'tab-1'), 'exit_sent')

    def test_proxy_menu_failure_stops_exits_and_cannot_repeat_escape(self):
        for outcome in ('still_open', 'draft_changed'):
            with self.subTest(outcome=outcome):
                plan = self.proxy_plan()
                self.host.writes.clear()
                self.host.proxy_states.clear()
                self.assertEqual(self.approve_proxy(plan), 'confirmed')
                handle = plan.tabs['tab-2'].handle
                self.host.proxy_states[handle] = 'menu_closable'
                self.host.menu_outcome = outcome
                plan.request('status', pid=7)
                self.assertEqual(self.host.writes, [])
                view = plan.request('exit', pid=7, tab='tab-1')
                self.assertEqual(view['code'], 'menu_open')
                self.assertEqual(view['menu_open_handles'], [handle])
                other = plan.tabs['tab-1'].handle
                self.host.proxy_states[other] = 'menu_closable'
                view = plan.request('exit', pid=7, tab='tab-1')
                self.assertEqual(view['code'], 'menu_open')
                self.assertEqual(view['menu_open_handles'], [other, handle])
                self.assertEqual(self.host.writes, [('escape', handle)])

    def test_proxy_closes_only_a_bound_menu_and_checks_exact_draft(self):
        from opena2a.ops.agy_switch_host import LocalHost, Process

        pane = self.make_plan().tabs['tab-1']
        host = object.__new__(LocalHost)
        shell = Process(100, 1, 100, 100, 15, 102, 80, 'shell')
        process = Process(102, 100, 102, 100, 15, 102, 500, 'agy')
        endpoint = SimpleNamespace(incarnation=pane.incarnation, handle=pane.handle, workspace='fixture',
                                   path='/fixture', agent='antigravity', waiting=False, writable=True,
                                   last_output_at='fixture-time', output_revision=1000)
        reader = SimpleNamespace(version='1.4.263', capabilities={'terminal.send-approval-guard.v1'},
                                 query=Mock(return_value={'send': {'accepted': True}}))
        suffix = ('fixture option', '↑/↓')
        menu = composer_screen(pane, '> draft', '  continued', suffix=suffix)
        normal = composer_screen(pane, '> draft', '  continued', latestCursor='10')
        menu['tailRows'][1]['trailingSpaces'] = normal['tailRows'][1]['trailingSpaces'] = 2
        menu['tailRows'][2]['wrapped'] = normal['tailRows'][2]['wrapped'] = True
        with (patch.object(host, 'reader', return_value=reader),
              patch.object(host, '_bound_terminal', return_value=(endpoint, shell, {102: process})),
              patch.object(host, '_read_screen') as read,
              patch('opena2a.ops.agy_switch_host.draft_cli')):
            authorize = lambda action: action()
            read.return_value = menu
            self.assertEqual(host.proxy_idle(pane), ('menu_open', 'menu_closable'))
            self.assertEqual(host.exit(pane), 'menu_open')
            reader.query.assert_not_called()
            for before, after, state in (
                (menu, normal, 'idle'),
                (menu, menu, 'menu_open'),
                (menu, composer_screen(pane, '> different'), 'menu_open'),
                (menu, composer_screen(pane, '> draft', '  continued',
                                       prefix=('Do you want to run this command?',)), 'menu_open'),
                (composer_screen(pane, '>', suffix=suffix), composer_screen(pane, '>'), 'idle'),
            ):
                with self.subTest(state=state, after=after):
                    reader.query.reset_mock()
                    read.side_effect = [before, after]
                    self.assertEqual(host.proxy_idle(pane, close_menu=authorize).state, state)
                    reader.query.assert_called_once_with('terminal', 'send', '--terminal',
                                                         pane.handle, '--text', '\x1b')
            reader.query.reset_mock()
            read.side_effect = [menu, dict(normal, latestCursor=None)]
            self.assertEqual(host.exit(pane, close_menu=authorize), 'exit_unverified')
            reader.query.assert_called_once_with('terminal', 'send', '--terminal', pane.handle, '--text', '\x1b')
            read.side_effect = None
            for unsafe in (
                composer_screen(pane, '> [Pasted text #1 +9 lines]', suffix=suffix),
                composer_screen(pane, '>', suffix=('Press Esc to dismiss',)),
                composer_screen(pane, '>', prefix=('Do you want to run this command?',), suffix=suffix),
            ):
                reader.query.reset_mock()
                read.return_value = unsafe
                self.assertNotEqual(host.proxy_idle(pane, close_menu=authorize).state, 'idle')
                reader.query.assert_not_called()

    def test_proxy_batch_rechecks_unprojected_idle_tab(self):
        plan = self.proxy_plan()
        first, second, isolated = self.host.census.panes
        unprojected = replace(second, state='observe', agent_unprojected=True)
        self.host.census = replace(self.host.census, panes=(first, unprojected, isolated))
        self.assertEqual(self.approve_proxy(plan), 'confirmed')
        self.assertEqual(self.proxy_step(plan, 'check-idle', 'tab-2'), 'idle')
        self.assertEqual(plan.view(preview=True)['tabs'][1]['reason'], 'idle_without_agent_state')
        self.assertEqual(self.host.writes, [])

    def test_proxy_exits_switches_and_restores_in_order_without_continuation(self):
        plan = self.proxy_plan(scope='all-agy')
        self.host.readable_drafts[plan.tabs['tab-1'].handle] = 'fixture held draft'
        self.assertEqual(self.approve_proxy(plan), 'confirmed')
        self.assertEqual(self.proxy_step(plan, 'exit', 'tab-3'), 'notify_only')
        self.exit_proxy_first(plan)
        self.assertEqual(self.proxy_step(plan, 'exit', 'tab-2'), 'exit_sent')
        self.host.census = replace(self.host.census, panes=())
        for tab in ('tab-2', 'tab-3'):
            self.assertEqual(self.proxy_step(plan, 'check-exit', tab), 'exited')
        self.assertEqual(self.proxy_step(plan, 'routes'), 'routes_applied')
        self.assertEqual(self.proxy_step(plan, 'switch'), 'switched')
        self.assertEqual(self.proxy_step(plan, 'verify'), 'verified')
        self.host.active = '<agy-pro>'
        self.assertEqual(self.proxy_step(plan, 'restore', 'tab-1'), 'restore_unverified')
        self.host.active = plan.target
        for i, tab in enumerate(('tab-1', 'tab-2'), 200):
            self.assertEqual(self.proxy_step(plan, 'restore', tab), 'restore_sent')
            replacement = replace(plan.tabs[tab], process=(i, 800))
            self.host.census = replace(self.host.census, panes=(*self.host.census.panes, replacement))
            self.assertEqual(self.proxy_step(plan, 'check-restore', tab, 'history-ready'), 'restored')
            self.assertEqual(self.proxy_step(plan, 'continue', tab), 'notify_only')
        self.assertEqual(self.proxy_step(plan, 'restore', 'tab-3'), 'notify_only')
        self.assertEqual([call[0] for call in self.host.writes],
                         ['exit', 'exit', 'dates', 'switch', 'restore', 'paste', 'restore'])
        self.assertFalse(plan.has_drafts)
        self.assertNotIn('fixture held draft', json.dumps(self.host.calls))
        self.assertTrue(self.host.sampled_at)

    def test_executor_recovers_partial_exit_on_original_account_without_a_client(self):
        from opena2a.cli_agy import _serve
        from opena2a.ops.agy_switch import IDLE_TIMEOUT

        plan = self.proxy_plan()
        self.host.readable_drafts[plan.tabs['tab-1'].handle] = 'fixture held draft'
        self.assertEqual(self.approve_proxy(plan), 'confirmed')
        self.exit_proxy_first(plan)
        self.host.proxy_states['fixture-second-tab'] = 'waiting_idle'
        self.assertEqual(self.proxy_step(plan, 'exit', 'tab-2'), 'waiting_idle')
        replacement = replace(plan.tabs['tab-1'], process=(200, 800))
        self.clock[0] = IDLE_TIMEOUT

        def no_client(*args):
            if any(write[0] == 'restore' for write in self.host.writes):
                panes = self.host.census.panes
                if replacement not in panes:
                    self.host.census = replace(self.host.census, panes=(*panes, replacement))
            self.clock[0] += 1
            if self.clock[0] > IDLE_TIMEOUT + 10:
                self.fail('executor did not settle a verified recovery')
            raise TimeoutError

        with TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            self.host.root = Path(directory)
            with patch('opena2a.cli_agy.receive_request', side_effect=no_client):
                self.assertEqual(_serve(self.host, plan, machine=True, release_launches=lambda: None), 0)
        self.assertEqual(plan.restores, {'tab-1': 'restored'})
        self.assertEqual(plan.verified_account, '<agy-pro>')
        self.assertEqual([write[0] for write in self.host.writes], ['exit', 'restore', 'paste'])
        self.assertFalse(plan.has_drafts)

    def test_proxy_revocation_and_unknown_delivery_stop_human_tab_input(self):
        plan = self.proxy_plan()
        self.assertEqual(self.approve_proxy(plan), 'confirmed')
        self.host.exit_result = 'exit_unknown'
        self.assertEqual(self.proxy_step(plan, 'exit', 'tab-1'), 'exit_unknown')
        self.assertEqual(self.proxy_step(plan, 'exit', 'tab-2'), 'exit_unknown')
        self.assertEqual(len(self.host.writes), 1)

        plan = self.proxy_plan()
        self.assertEqual(self.approve_proxy(plan), 'confirmed')
        self.exit_proxy_first(plan)
        self.assertEqual(self.proxy_step(plan, 'revoke'), 'revoked')
        self.assertEqual(self.proxy_step(plan, 'verify-original'), 'verified')
        self.assertEqual(self.proxy_step(plan, 'restore', 'tab-1'), 'operator_restore')
        self.assertEqual([write[0] for write in self.host.writes], ['exit'])

    def test_readable_draft_is_preserved_and_uncertain_refill_is_never_resent(self):
        from opena2a.cli_agy import _serve
        from opena2a.quota.accounts import AccountError

        plan = self.proxy_plan()
        self.host.readable_drafts[plan.tabs['tab-1'].handle] = 'fixture private draft'
        self.assertEqual(self.approve_proxy(plan), 'confirmed')
        self.exit_proxy_first(plan)
        self.assertTrue(plan.has_drafts)
        self.assertNotIn('fixture private draft', json.dumps(self.host.calls))
        self.assertEqual(self.proxy_step(plan, 'verify-original'), 'verified')
        self.assertEqual(self.proxy_step(plan, 'restore', 'tab-1'), 'restore_sent')
        replacement = replace(plan.tabs['tab-1'], process=(200, 800))
        self.host.census = replace(self.host.census, panes=(*self.host.census.panes, replacement))
        self.host.draft_result = 'draft_restore_review'
        for _ in range(2):
            self.assertEqual(self.proxy_step(plan, 'check-restore', 'tab-1', 'history-ready'),
                             'draft_restore_review')
        self.assertEqual([write[0] for write in self.host.writes], ['exit', 'restore', 'paste'])
        self.assertTrue(plan.has_drafts)
        self.assertEqual(plan.view()['draft_restore_review_handles'], [replacement.handle])
        self.assertEqual(self.proxy_step(plan, 'revoke'), 'revoked')
        self.clock[0] = plan.deadline + 1
        self.assertEqual(self.proxy_step(plan, 'status'), 'status')

        def inspect_pending(listener, active):
            self.assertTrue(active.has_drafts)
            if self.host.draft_result != 'draft_restored':
                self.host.draft_result = 'draft_restored'
                raise KeyboardInterrupt
            self.assertEqual(self.proxy_step(active, 'check-restore', 'tab-1', 'history-ready'), 'restored')

        with TemporaryDirectory() as directory, redirect_stdout(io.StringIO()) as out:
            self.host.root = Path(directory)
            with (patch('opena2a.cli_agy.receive_request', side_effect=inspect_pending) as receive,
                  patch.object(plan, 'poll_recovery', side_effect=(AccountError('missing'), None, None))):
                self.assertEqual(_serve(self.host, plan, machine=True, release_launches=lambda: None), 1)
        self.assertEqual(receive.call_count, 2)
        self.reported.assert_called_once_with('agy_switch', 'plan_expired')
        self.assertIn('"code": "drafts_held"', out.getvalue())
        self.assertNotIn('fixture private draft', out.getvalue())
        self.assertFalse(plan.has_drafts)
        self.assertEqual([write[0] for write in self.host.writes], ['exit', 'restore', 'paste'])

    def test_proxy_restore_review_records_other_tabs_and_recovers_manual_draft(self):
        from opena2a.ops.agy_switch import SwitchError

        plan = self.proxy_plan()
        first, second = (plan.tabs[tab] for tab in ('tab-1', 'tab-2'))
        self.host.readable_drafts[second.handle] = 'fixture held draft'
        self.assertEqual(self.approve_proxy(plan), 'confirmed')
        self.exit_proxy_first(plan)
        self.assertEqual(self.proxy_step(plan, 'exit', 'tab-2'), 'exit_sent')
        self.host.census = replace(self.host.census, panes=())
        self.assertEqual(self.proxy_step(plan, 'check-exit', 'tab-2'), 'exited')
        self.assertEqual(self.proxy_step(plan, 'switch'), 'switched')
        self.assertEqual(self.proxy_step(plan, 'verify'), 'verified')
        with patch.object(self.host, 'restore', side_effect=SwitchError('shell_input_leak')) as restore:
            view = plan.request('restore', pid=7, tab='tab-1')
            self.assertEqual(view['code'], 'restore_review')
            self.assertEqual(view['tabs'][0]['reason'], 'shell_input_leak')
            self.assertEqual(self.proxy_step(plan, 'restore', 'tab-2'), 'operator_restore')
            self.assertEqual(plan.restores, {'tab-1': 'restore_review', 'tab-2': 'operator_restore'})
            self.assertEqual(restore.call_count, 1)
        # Accept both previously recorded and unrecorded manual starts.
        del plan.restores['tab-2']
        replacement = replace(second, process=(156, 512))
        for wrong in (replace(replacement, cwd='/fixture/different'),
                      replace(replacement, argv=(*replacement.argv, '--model', 'different'))):
            self.host.census = replace(self.host.census, panes=(wrong,))
            self.assertEqual(self.proxy_step(plan, 'status'), 'inventory_changed')
        self.host.census = replace(self.host.census, panes=(replace(first, process=(145, 890)), replacement))
        self.assertEqual(self.proxy_step(plan, 'status'), 'status')
        self.assertEqual(self.proxy_step(plan, 'check-restore', 'tab-2', 'draft-restored'), 'restored')
        self.assertEqual(self.proxy_step(plan, 'check-restore', 'tab-2', 'draft-restored'), 'restored')
        self.assertEqual(self.proxy_step(plan, 'check-restore', 'tab-1', 'history-ready'), 'restored')
        self.assertEqual([item[0] for item in self.host.writes], ['exit', 'exit', 'switch', 'paste'])
        self.assertFalse(plan.has_drafts)

    def test_revoke_lists_held_draft_and_recovery_command(self):
        from opena2a.cli_agy import _archived_status
        from opena2a.daemon.delivery import atomic_private_text

        plan = self.proxy_plan()
        pane = plan.tabs['tab-1']
        self.host.readable_drafts[pane.handle] = 'fixture held draft'
        self.assertEqual(self.approve_proxy(plan), 'confirmed')
        self.exit_proxy_first(plan)
        view = plan.request('revoke', pid=7)
        self.assertEqual(view['draft_restore_review_handles'], [pane.handle])
        self.assertEqual(view['draft_recovery']['tabs'], [{'tab': 'tab-1', 'handle': pane.handle}])
        self.assertIn('--step check-restore --tab <ref> --evidence draft-restored',
                      view['draft_recovery']['message'])
        self.assertIn('executor memory', view['draft_recovery']['message'])
        self.assertNotIn('fixture held draft', json.dumps(view))
        with TemporaryDirectory() as directory:
            root = Path(directory)
            atomic_private_text(root / (plan.id + '.json'), json.dumps({'view': view}))
            archived = _archived_status(root, plan.id)
        self.assertEqual(archived['draft_recovery']['tabs'], view['draft_recovery']['tabs'])
        self.assertIn('executor stopped', archived['draft_recovery']['message'])
        self.assertNotIn('--step check-restore', archived['draft_recovery']['message'])

    def approved_plan(self, *, protected=False):
        plan = self.make_plan()
        if protected:
            self.host.census = replace(self.host.census, panes=(
                replace(plan.census.panes[0], dispatched=False), plan.census.panes[1]))
            plan = type(plan)(self.host, plan.target, plan.scope, clock=plan.clock)
        self.assertEqual(plan.request('confirm', pid=8)['code'], 'confirmed')
        return plan

    def test_single_checkpoint_approval_covers_exit(self):
        plan = self.make_plan()
        self.assertEqual(plan.request('exit', pid=8, tab='tab-1')['code'], 'approval_required')
        plan.request('confirm', pid=8)
        self.assertEqual(self.host.writes, [])
        self.assertEqual(plan.request('exit', pid=8, tab='tab-1')['code'], 'exit_sent')

    def test_dispatched_exit_holds_and_restores_a_readable_draft(self):
        from opena2a.ops.agy_switch import ProxyCheck

        plan = self.approved_plan()
        pane = plan.tabs['tab-1']
        self.host.readable_drafts[pane.handle] = 'fixture held draft'
        self.complete_exit(plan)
        self.assertTrue(plan.has_drafts)
        self.assertEqual(plan.request('verify-original', pid=8)['code'], 'verified')
        self.assertEqual(plan.request('restore', pid=8, tab='tab-1')['code'], 'restore_sent')
        self.host.census = replace(self.host.census, panes=(replace(pane, process=(200, 800)),))
        self.clock[0] = plan.restore_idle_deadline + 1
        with patch.object(self.host, 'proxy_idle', return_value=ProxyCheck('waiting_idle', 'child_process')):
            self.assertEqual(plan.request('check-restore', pid=8, tab='tab-1')['code'], 'restore_pending')
        self.assertTrue(plan.has_drafts)
        self.assertEqual(plan.request('check-restore', pid=8, tab='tab-1')['code'], 'restored')
        self.assertFalse(plan.has_drafts)
        self.assertEqual([write[0] for write in self.host.writes], ['exit', 'restore', 'paste'])
        self.assertNotIn('fixture held draft', json.dumps(self.host.calls))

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

    def test_exit_review_stops_the_plan_even_after_the_process_disappears(self):
        plan = self.approved_plan()
        self.host.exit_result = 'exit_review'
        self.assertEqual(plan.request('exit', pid=8, tab='tab-1')['code'], 'exit_review')
        self.host.census = replace(self.host.census, panes=())
        self.host.shell_foreground = True
        self.assertEqual(plan.request('check-exit', pid=8, tab='tab-1')['code'], 'exit_review')
        self.assertEqual(plan.request('switch', pid=8)['code'], 'exit_review')
        self.assertEqual([item[0] for item in self.host.writes], ['exit'])

    def test_composer_uses_complete_bottom_frame_with_orca_row_metadata(self):
        from opena2a.ops.agy_switch_host import composer_state

        pane = self.make_plan().tabs['tab-1']

        def parse(screen):
            frame = composer_state(screen, pane)
            return frame.state, frame.draft

        self.assertEqual(parse(composer_screen(pane, '>')), ('empty', ''))
        self.assertEqual(parse(composer_screen(pane, '> fixture')), ('draft', 'fixture'))
        self.assertEqual(parse(composer_screen(pane, '>', '  fixture')), ('draft', '\nfixture'))
        self.assertEqual(parse(composer_screen(pane, '> [Pasted text #1 +9 lines]'))[0], 'folded_paste')
        self.assertEqual(parse(composer_screen(pane, '> fixture', draft='fixture')), ('draft', 'fixture'))

        # Orca labels the continuation row as wrapped. Padding is attached to
        # the row where it was removed, including before a hard line break.
        screen = composer_screen(pane, '> fixture', '  continuation', '  next')
        screen['tailRows'][1]['trailingSpaces'] = 2
        screen['tailRows'][2].update(wrapped=True, trailingSpaces=1)
        screen['tailRows'][3]['trailingSpaces'] = 2
        self.assertEqual(parse(screen), ('draft', 'fixture  continuation \nnext  '))

        menu = composer_screen(pane, '>', suffix=('fixture option', '↑/↓  ←/→', '? [fixture]'))
        self.assertEqual(parse(menu), ('menu_open', ''))

        for screen in (
            composer_screen(pane, '>', suffix=('? [fixture]', 'fixture later output')),
            composer_screen(pane, '>', incarnationId='different'),
            composer_screen(pane, '> fixture', draft='different'),
            composer_screen(pane, '>', source='stream'),
        ):
            self.assertEqual(parse(screen), ('input_unknown', None))

        for prefix in ([], ['─' * 12, 'fixture conversation']):
            screen = composer_screen(pane, '  continuation')
            screen['tail'] = [*prefix, *screen['tail'][1:]]
            screen['tailRows'] = [{'wrapped': False, 'trailingSpaces': 0} for _ in screen['tail']]
            self.assertEqual(parse(screen), ('input_unknown', None))

    def test_composer_footer_classification(self):
        from opena2a.ops.agy_draft_input import composer_frame

        pane = SimpleNamespace(handle='term_fixture')
        for prompt, suffix, expected in (
            ('>', ('? for shortcuts',), ('empty', '')),
            ('>', (AGY_STATUS_FOOTER,), ('empty', '')),
            ('> fixture draft', (AGY_STATUS_FOOTER,), ('draft', 'fixture draft')),
            ('>', ('[main]',), ('empty', '')),
            ('>', ('[↑/↓ to navigate]',), ('menu_open', '')),
            ('> fixture draft', ('? ←/→ to navigate',), ('menu_open', 'fixture draft')),
            ('>', ('[option one]', '[option two]'), ('menu_open', None)),
            ('>', ('fixture later output',), ('input_unknown', None)),
            ('>', ('? for shortcuts', 'fixture later output'), ('input_unknown', None)),
            ('>', ('[main]  [21%]',), ('input_unknown', None)),
            ('>', ('[main][21%]',), ('input_unknown', None)),
            ('>', ('[[main]]',), ('input_unknown', None)),
            ('>', ('[main] extra output',), ('input_unknown', None)),
        ):
            with self.subTest(prompt=prompt, suffix=suffix):
                frame = composer_frame(composer_screen(pane, prompt, suffix=suffix))
                self.assertEqual((frame.state, frame.draft), expected)

    def test_proxy_host_requires_positive_idle_and_never_submits_drafts(self):
        from opena2a.ops.agy_switch_host import LocalHost, Process

        pane = self.make_plan().tabs['tab-1']
        host = object.__new__(LocalHost)
        # No procfs entry or MCP configuration: every child is busy.
        host.proc = host.home = Path('/nonexistent-fixture')
        shell = Process(100, 1, 100, 100, 15, 102, 80, 'shell')
        process = Process(102, 100, 102, 100, 15, 102, 500, 'agy')
        endpoint = SimpleNamespace(incarnation=pane.incarnation, handle=pane.handle, workspace='fixture',
                                   path='/fixture', agent='antigravity', waiting=False, writable=True,
                                   last_output_at='fixture-time', output_revision=1000)
        reader = SimpleNamespace(version='1.4.263',
                                 capabilities={'terminal.send-approval-guard.v1', 'terminal.prompt-delivery.v1'},
                                 query=Mock(return_value={'send': {'accepted': True}}))
        screen = composer_screen(pane, '>')
        with (patch.object(host, 'reader', return_value=reader),
              patch.object(host, '_bound_terminal', return_value=(endpoint, shell, {102: process})) as bound,
              patch.object(host, '_read_screen') as read,
              patch('opena2a.ops.agy_switch_host.draft_cli')):
            for prefix, reason in (
                (('▸ fixture pending input',), 'activity_marker'),
                (('▸ first input', '▸ second input'), 'activity_marker'),
                (('1h timer running',), 'activity_marker'),
                (('1 background task running',), 'activity_marker'),
                (('Do you want to run this command?',), 'confirmation_marker'),
                (('▸ Thought for 2.1s', *('fixture transcript' for _ in range(27))), 'idle'),
                (('▸ fixture historical marker', 'fixture transcript'), 'idle'),
                (('1 background task running', '', 'fixture transcript'), 'idle'),
                (('▸ Thought for 2.1s',), 'idle'),
                (('▸ 2 commands (ctrl+o to expand)',), 'idle'),
                (('▸ Thought for 2.1s', '▸ fixture pending input'), 'activity_marker'),
            ):
                with self.subTest(prefix=prefix):
                    read.return_value = composer_screen(pane, '>', prefix=prefix)
                    self.assertEqual(host.proxy_idle(pane)[1], reason)
            read.return_value = composer_screen(pane, '>', prefix=('▸ fixture pending', 'input continuation'))
            read.return_value['tailRows'][1]['wrapped'] = True
            self.assertEqual(host.proxy_idle(pane), ('waiting_idle', 'activity_marker'))
            read.return_value = dict(screen, tail=screen['tail'][1:], tailRows=screen['tailRows'][1:])
            self.assertEqual(host.proxy_idle(pane), ('waiting_idle', 'input_unknown'))
            read.return_value = screen
            self.assertEqual(host.proxy_idle(replace(pane, state='observe')), ('waiting_idle', 'agent_state'))
            unprojected = replace(pane, state='observe', agent_unprojected=True)
            self.assertEqual(host.proxy_idle(unprojected), ('idle', 'idle_without_agent_state'))
            with patch.object(endpoint, 'last_output_at', None):
                self.assertEqual(host.proxy_idle(unprojected), ('waiting_idle', 'output_unavailable'))
            read.return_value = composer_screen(pane, '>', prefix=('▸ fixture queued input',))
            self.assertEqual(host.proxy_idle(unprojected), ('waiting_idle', 'activity_marker'))
            read.return_value = screen
            for waiting, state in ((True, 'waiting_confirmation'), (None, 'waiting_idle')):
                endpoint.waiting = waiting
                self.assertEqual(host.proxy_idle(pane), (state, 'endpoint_waiting'))
            endpoint.waiting = False
            with patch.object(reader, 'capabilities', set()):
                self.assertEqual(host.proxy_idle(pane), ('waiting_idle', 'capability_missing'))
            child = Process(103, 102, 102, 100, 15, 102, 600, 'tool')
            binding = endpoint, shell, {102: process}
            bound.side_effect = (binding, (endpoint, shell, {102: process, 103: child}))
            self.assertEqual(host.proxy_idle(pane), ('waiting_idle', 'child_process'))
            later = SimpleNamespace(**(vars(endpoint) | {'output_revision': 1001}))
            bound.side_effect = (binding, (later, shell, {102: process}))
            self.assertEqual(host.proxy_idle(unprojected), ('waiting_idle', 'output_changed'))
            bound.side_effect = None
            paste = composer_screen(pane, '> [Pasted text #1 +9 lines]')
            menu = composer_screen(pane, '>', suffix=('fixture option', '↑/↓'))
            for sample, state in ((paste, 'folded_paste'), (menu, 'menu_open')):
                read.return_value = sample
                self.assertEqual(host.exit(pane), state)
            read.return_value = composer_screen(pane, '> fixture private draft', latestCursor='10')
            self.assertEqual(host.exit(pane), 'draft_unreadable')
            reader.query.assert_not_called()
            self.assertEqual(bound.call_args.kwargs, {'require_foreground': True})

    def test_exit_signals_only_the_verified_process_and_checks_fresh_resume_output(self):
        import signal

        from opena2a.ops.agy_switch_host import LocalHost, Process

        pane = self.make_plan().tabs['tab-1']
        host = object.__new__(LocalHost)
        host.proc = Path('/fixture/proc')
        host.exit_shells = {}
        shell = Process(100, 1, 100, 100, 15, 102, 80, 'shell')
        process = Process(102, 100, 102, 100, 15, 102, 500, 'agy')
        bound = SimpleNamespace(incarnation=pane.incarnation, handle=pane.handle, workspace='fixture',
                                path='/fixture', agent='antigravity', waiting=False, writable=True,
                                last_output_at='fixture-time', output_revision=1000)
        shell_endpoint = SimpleNamespace(**(vars(bound) | {'agent': None, 'output_revision': 1001}))
        restored_shell = replace(shell, foreground=shell.group)
        reader = SimpleNamespace(version='1.4.263', capabilities={'terminal.send-approval-guard.v1'}, query=Mock())
        resume = 'agy --conversation=fixture-private-conversation'
        screen = composer_screen(pane, '> fixture private draft', latestCursor='10')
        stream = dict(handle=pane.handle, status='running', source='stream', truncated=False, limited=False, oldestCursor='0',
                      nextCursor='12', latestCursor='12', tail=['Resume with -c (or command below):', resume])
        with (patch.object(host, 'reader', return_value=reader),
              patch.object(host, '_bound_terminal') as binding,
              patch.object(host, '_read_screen', return_value=screen),
              patch('opena2a.ops.agy_switch_host.draft_cli'),
              patch('opena2a.ops.agy_switch_host._open_pidfd', return_value=40) as pidfd,
              patch('opena2a.ops.agy_switch_host.read_process') as proc,
              patch('opena2a.ops.agy_switch_host.signal.pidfd_send_signal', create=True) as send,
              patch('opena2a.ops.agy_switch_host.select.poll', create=True) as poll,
              patch('opena2a.ops.agy_switch_host.select.POLLIN', 1, create=True),
              patch('opena2a.ops.agy_switch_host.os.close') as close):
            remember = Mock()
            live = (bound, shell, {102: process})
            gone = (shell_endpoint, restored_shell, {})
            binding.side_effect = (live,) * 4
            proc.return_value = replace(process, start=501)
            self.assertEqual(host.exit(pane, remember=remember), 'exit_unverified')
            send.assert_not_called()
            close.assert_called_once_with(40)
            remember.reset_mock()

            proc.return_value = process
            poll.return_value.poll.return_value = [(40, 1)]
            binding.side_effect = (live,) * 4 + (gone, gone)
            reader.query.return_value = {'terminal': stream}
            self.assertEqual(host.exit(pane, remember=remember), 'exit_sent')
            remember.assert_called_once_with('fixture private draft')
            pidfd.assert_called_with(102)
            send.assert_called_once_with(40, signal.SIGTERM)
            self.assertTrue(all(call.args[:2] == ('terminal', 'read') and '--cursor' in call.args
                                for call in reader.query.call_args_list))
            live_id = '0123abcd-0000-4000-8000-00000000000a'
            with TemporaryDirectory() as home:
                host.home = Path(home)
                for lines in ([], ['agy --conversation=fixture-other'], [f'agy --conversation={live_id}'],
                              [resume, f'agy --conversation={live_id}']):
                    with self.subTest(lines=lines):
                        host.exit_shells.clear()
                        send.reset_mock()
                        binding.side_effect = (live,) * 4 + (gone, gone)
                        reader.query.return_value = {'terminal': dict(stream, tail=lines)}
                        self.assertEqual(host.exit(pane, remember=Mock()), 'exit_review')
                        send.assert_called_once_with(40, signal.SIGTERM)
                        self.assertEqual(host.exit_shells, {})
                conversations = host.home / '.gemini' / 'antigravity-cli' / 'conversations'
                conversations.mkdir(parents=True)
                (conversations / f'{live_id}.db').touch()
                host.exit_shells.clear()
                binding.side_effect = (live,) * 4 + (gone, gone)
                reader.query.return_value = {'terminal': dict(stream, tail=[f'agy --conversation={live_id}'])}
                self.assertEqual(host.exit(pane, remember=Mock()), 'exit_sent')
                self.assertEqual(host.exit_conversation(pane), live_id)
            send.reset_mock()
            binding.side_effect = (live,) * 4
            poll.return_value.poll.return_value = []
            self.assertEqual(host.exit(pane, remember=Mock()), 'exit_unknown')
            send.assert_called_once_with(40, signal.SIGTERM)

    def test_restore_requires_the_verified_shell_and_sends_clear_then_resume(self):
        from opena2a.ops.agy_switch import SwitchError, restore_argv
        from opena2a.ops.agy_switch_host import ExitShell, LocalHost, Process

        pane = self.make_plan().tabs['tab-1']
        host = object.__new__(LocalHost)
        shell = Process(100, 1, 100, 100, 15, 100, 80, 'shell')
        child = Process(105, 100, 105, 100, 15, 100, 600, 'fixture')
        endpoint = SimpleNamespace(incarnation=pane.incarnation, handle=pane.handle, workspace='fixture',
                                   path='/fixture', agent=None, waiting=False, writable=True, output_revision=1001)
        reader = SimpleNamespace(version='1.4.263', capabilities={'terminal.send-approval-guard.v1'},
                                 query=Mock(return_value={'send': {'accepted': True}}))
        host.exit_shells = {(pane.handle, pane.incarnation, pane.shell):
                            ExitShell('fixture-private-conversation', 1001, 12)}
        screen = dict(handle=pane.handle, status='running', source='screen', latestCursor='12',
                      tail=['agy --conversation=fixture-private-conversation', 'fixture%                    ✓'],
                      tailRows=[{'wrapped': False}] * 2)
        with (patch.object(host, 'reader', return_value=reader),
              patch.object(host, '_read_screen', return_value=screen) as read,
              patch.object(host, '_bound_terminal') as binding,
              patch.object(host, '_restore_launcher', return_value=('/fixture/bin/agy', (1, 2, 3, 4))) as launcher):
            for changes, processes in (({'agent': 'antigravity'}, {}), ({'output_revision': 1002}, {}),
                                       ({}, {105: child})):
                binding.return_value = (SimpleNamespace(**(vars(endpoint) | changes)), shell, processes)
                self.assertEqual(host.restore(pane, restore_argv(pane), 'fixture-nonce'), 'restore_review')
            binding.return_value = (endpoint, shell, {})
            launcher.return_value = None
            self.assertEqual(host.restore(pane, restore_argv(pane), 'fixture-nonce'), 'restore_review')
            launcher.return_value = ('/fixture/bin/agy', (1, 2, 3, 4))
            read.return_value = dict(screen, tail=[*screen['tail'], 'fixture later output'])
            self.assertEqual(host.restore(pane, restore_argv(pane), 'fixture-nonce'), 'restore_review')
            read.return_value = dict(screen, tail=[*screen['tail'], 'fixture wrapped prompt'],
                                     tailRows=[{'wrapped': False}, {'wrapped': False}, {'wrapped': True}])
            self.assertEqual(host.restore(pane, restore_argv(pane), 'fixture-nonce'), 'restore_review')
            read.return_value = dict(screen, latestCursor='14',
                                     tail=[screen['tail'][0], 'fixture extra output', 'fixture%'],
                                     tailRows=[{'wrapped': False}] * 3)
            binding.return_value = (SimpleNamespace(**(vars(endpoint) | {'output_revision': 1002})), shell, {})
            with self.assertRaisesRegex(SwitchError, '^shell_input_leak$'):
                host.restore(pane, restore_argv(pane), 'fixture-nonce')
            reader.query.assert_not_called()
            binding.return_value = (endpoint, shell, {})
            for prompt in ('fixture%                    ✗ [143]', 'user@fixture:~$ ',
                           '❯', 'fixture#          14:51', 'fixture%         ✓'):
                with self.subTest(prompt=prompt):
                    read.return_value = dict(screen, tail=[screen['tail'][0], prompt])
                    reader.query.reset_mock()
                    self.assertEqual(host.restore(pane, restore_argv(pane), 'fixture-nonce'), 'restore_sent')
                    self.assertEqual([call.args[4:] for call in reader.query.call_args_list], [
                        ('--text', '\x15'),
                        ('--text', 'cd -- /fixture/private && /fixture/bin/agy '
                         '--conversation fixture-private-conversation', '--enter', '--retry-request', 'fixture-nonce'),
                    ])
            reader.query.reset_mock()
            read.side_effect = (screen, dict(screen, tail=[screen['tail'][0], 'different%      ✓']))
            self.assertEqual(host.restore(pane, restore_argv(pane), 'fixture-nonce'), 'restore_review')
            reader.query.assert_called_once_with('terminal', 'send', '--terminal', pane.handle, '--text', '\x15')

    def test_restore_launcher_pins_the_shell_path_executable_of_any_version(self):
        from opena2a.ops.agy_switch_host import LocalHost, Process

        host = object.__new__(LocalHost)
        shell = Process(100, 1, 100, 100, 15, 100, 80, 'shell')
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            host.proc = root / 'proc'
            (host.proc / '100').mkdir(parents=True)
            (host.proc / '100' / 'cwd').symlink_to(root)
            launcher = root / 'bin' / 'agy'
            launcher.parent.mkdir()
            launcher.touch(mode=0o700)
            with (patch.object(host, 'environment', return_value={'PATH': 'bin'}),
                  patch.object(host, '_binary_key', return_value=(1, 2, 3, 4)) as key):
                self.assertEqual(host._restore_launcher(shell), (str(launcher), (1, 2, 3, 4)))
                key.assert_called_with(launcher)

    def test_configured_mcp_servers_do_not_count_as_busy_children(self):
        from opena2a.ops.agy_switch_host import LocalHost, Process

        host = object.__new__(LocalHost)
        agy = Process(102, 100, 102, 100, 15, 102, 90, 'agy')
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            host.proc, host.home = root / 'proc', root / 'home'
            config = host.home / '.gemini' / 'config' / 'mcp_config.json'
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps({'mcpServers': {'fixture': {'command': '/fixture/server', 'args': ['mcp', '--serve']}}}),
                              encoding='utf-8')

            def child(pid, *argv):
                (host.proc / str(pid)).mkdir(parents=True)
                (host.proc / str(pid) / 'cmdline').write_bytes(b'\0'.join(part.encode() for part in argv) + b'\0')
                return Process(pid, agy.pid, pid, 100, 0, 0, 95, 'child')

            server = child(103, '/usr/bin/python3', '/fixture/server', 'mcp', '--serve')
            tool = child(104, '/bin/sh', '-c', 'fixture tool call')
            self.assertFalse(host._busy_child(agy, {102: agy}))
            self.assertFalse(host._busy_child(agy, {102: agy, 103: server}))
            self.assertTrue(host._busy_child(agy, {102: agy, 103: server, 104: tool}))
            config.write_text('{}', encoding='utf-8')
            self.assertTrue(host._busy_child(agy, {102: agy, 103: server}))

    def test_bracketed_paste_strips_control_sequences_and_keeps_draft_out_of_os_argv(self):
        from shutil import which
        from subprocess import run
        from opena2a.ops.agy_draft_input import PRELOAD, paste_payload

        node = which('node')
        if node is None or not Path('/proc/self/cmdline').is_file():
            self.skipTest('requires Node and a Linux procfs')
        secret = 'fixture private draft'
        payload = paste_payload(secret + '\x00\x1b[201~\x85\n\t')
        self.assertEqual(payload, '\x1b[200~' + secret + '[201~\n\t\x1b[201~')
        with TemporaryDirectory() as root:
            script = Path(root) / 'cli.cjs'
            script.write_text("const fs = require('fs');\n"
                              "if (fs.readFileSync('/proc/self/cmdline').includes('fixture private draft')) "
                              "process.exit(2);\n"
                              "process.stdout.write(process.argv[process.argv.indexOf('--text') + 1]);\n", encoding='utf-8')
            completed = run([node, '--import', PRELOAD, str(script), 'terminal', 'send',
                             '--terminal', 'fixture-tab', '--text', '@stdin', '--environment', 'local', '--json'],
                            text=True, input=payload, capture_output=True, check=True)
        self.assertEqual(completed.stdout, payload)

    def test_proxy_draft_readback_requires_an_idle_process_and_checks_folded_line_count(self):
        from opena2a.ops.agy_switch_host import LocalHost, Process

        pane = self.make_plan().tabs['tab-1']
        host = object.__new__(LocalHost)
        shell = Process(100, 1, 100, 100, 15, 102, 80, 'shell')
        process = Process(102, 100, 102, 100, 15, 102, 500, 'agy')
        endpoint = SimpleNamespace(incarnation=pane.incarnation, handle=pane.handle, workspace='fixture',
                                   path='/fixture', agent='antigravity', waiting=False, writable=True,
                                   last_output_at='fixture-time', output_revision=1000)
        reader = SimpleNamespace(version='1.4.263', capabilities={'terminal.send-approval-guard.v1'})
        row = {'handle': pane.handle, 'worktreeId': 'fixture', 'tabId': 't', 'leafId': 'l'}
        screen = composer_screen(pane, '>')
        draft = 'fixture\nfixture\nfixture'
        with (patch.object(host, 'reader', return_value=reader),
              patch.object(host, '_bound_terminal', return_value=(endpoint, shell, {102: process})),
              patch.object(host, '_terminals', return_value=[row]),
              patch.object(host, '_agent_states', return_value={('fixture', 't:l'): 'idle'}) as activity,
              patch.object(host, '_read_screen') as read,
              patch('opena2a.ops.agy_switch_host.draft_cli') as transport,
              patch('opena2a.ops.agy_switch_host.send_draft') as send):
            read.side_effect = (screen, composer_screen(pane, '> [Pasted text #1 +3 lines]'))
            self.assertEqual(host.restore_draft(pane, draft, send=True), 'draft_restored')
            send.assert_called_once_with(reader, pane, draft, transport.return_value)
            read.side_effect = None
            read.return_value = composer_screen(pane, '> [Pasted text #2 +9 lines]')
            self.assertEqual(host.restore_draft(pane, draft, send=False), 'draft_restore_review')
            read.return_value = composer_screen(pane, '> fixture', '  fixture', '  fixture')
            unprojected = replace(pane, state='observe', agent_unprojected=True)
            activity.return_value = {}
            self.assertEqual(host.restore_draft(unprojected, draft, send=False), 'draft_restored')
            activity.return_value = {('fixture', 't:l'): 'running'}
            self.assertEqual(host.restore_draft(unprojected, draft, send=False), 'draft_restore_review')
            send.assert_called_once()

    def test_proxy_scan_counts_unbound_default_processes_without_mapping_them(self):
        from opena2a.ops.agy_switch_host import LocalHost, Process

        with TemporaryDirectory() as directory, patch.dict('os.environ', {'OPENA2A_CONFIG_DIR': directory}):
            home = Path(directory)
            host = LocalHost(home=home, proc=home / 'proc', account_path=home / 'accounts.toml')
            host.account_path.write_text('', encoding='utf-8')
            process = Process(101, 50, 101, 101, 0, -1, 81, 'agy')
            reader = SimpleNamespace(runtime_id='fixture-runtime',
                                     query=Mock(return_value={'truncated': False, 'agents': []}))
            with (patch.object(host, 'reader', return_value=reader),
                  patch.object(host, '_terminals', return_value=[]),
                  patch.object(host, 'processes', return_value={101: process}),
                  patch.object(host, 'environment', return_value={'HOME': str(home)}),
                  patch.object(host, '_pane_binding', return_value=None) as binding,
                  patch('opena2a.ops.agy_switch_host._runs', return_value={}),
                  patch('opena2a.ops.agy_switch_host._paged_workers', return_value=[])):
                census = host.scan(scope='default-home', target='<agy-free>', operator_proxy=True)
            binding.assert_called_once()
            self.assertEqual(census.unmanaged, 1)
            self.assertEqual(census.panes, ())

    def test_exited_distinguishes_a_reused_pid_from_the_original_process(self):
        from opena2a.ops.agy_switch_host import LocalHost, Process

        pane = self.make_plan().tabs['tab-1']
        host = object.__new__(LocalHost)
        shell = Process(100, 50, 100, 100, 15, 100, 80, 'shell')
        reused = Process(pane.process[0], 1, 102, 102, 0, -1, pane.process[1] + 1, 'other')
        for mode in ('isolated', 'default'):
            with (self.subTest(mode=mode),
                  patch.object(host, 'reader'),
                  patch.object(host, '_bound_terminal', return_value=(None, shell, {reused.pid: reused})),
                  patch.object(host, 'processes', return_value={reused.pid: reused})):
                self.assertTrue(host.exited(replace(pane, home=mode)))

    def complete_exit(self, plan):
        plan.request('exit', pid=8, tab='tab-1')
        self.host.census = replace(self.host.census, panes=(plan.census.panes[1],))
        self.host.shell_foreground = True
        self.assertEqual(plan.request('check-exit', pid=8, tab='tab-1')['code'], 'exited')

    def test_account_steps_require_all_exits_and_order_stale_import_before_switch(self):
        plan = self.approved_plan()
        self.host.stale = True
        self.assertEqual(plan.request('switch', pid=8)['code'], 'sessions_remaining')
        self.complete_exit(plan)
        self.assertEqual(plan.request('switch', pid=8)['code'], 'import_required')
        self.assertEqual(plan.request('import', pid=8)['code'], 'imported')
        self.assertEqual(plan.request('import', pid=8)['code'], 'imported')
        self.assertEqual(plan.request('switch', pid=8)['code'], 'switched')
        self.assertEqual(plan.request('verify', pid=8)['code'], 'verified')
        self.assertEqual([item[0] for item in self.host.writes], ['exit', 'import', 'switch'])

    def test_global_revocation_blocks_each_forward_step_and_cannot_be_reconfirmed(self):
        plan = self.all_agy_before_switch()
        self.assertEqual(plan.request('revoke', pid=10)['code'], 'operator_required')
        self.assertEqual(plan.request('revoke', pid=9)['code'], 'revoked')
        self.assertEqual(plan.request('confirm', pid=8)['code'], 'approval_required')
        writes = list(self.host.writes)
        for step in ('exit', 'import', 'switch', 'verify', 'routes', 'restore', 'continue'):
            with self.subTest(step=step):
                self.assertEqual(plan.request(step, pid=8, tab='tab-1')['code'], 'approval_required')
        self.assertEqual(self.host.writes, writes)

    def test_unknown_switch_is_never_resubmitted_and_rollback_requires_reconfirmation(self):
        plan = self.approved_plan()
        self.complete_exit(plan)
        self.host.ambiguous = True
        self.assertEqual(plan.request('switch', pid=8)['code'], 'switch_unknown')
        self.assertEqual(plan.request('switch', pid=8)['code'], 'switch_unknown')
        self.host.verification = 'quota_mismatch'
        self.assertEqual(plan.request('verify', pid=8)['code'], 'quota_mismatch')
        self.host.verification = 'verified'
        self.assertEqual(plan.request('rollback', pid=8)['code'], 'rolled_back')
        self.assertEqual(plan.request('switch', pid=8)['code'], 'new_plan_required')
        self.assertEqual([item[0] for item in self.host.writes], ['exit', 'switch', 'switch'])

    def test_switch_and_verify_refresh_expired_target_without_retrying_the_switch(self):
        from datetime import datetime, timedelta, timezone
        from opena2a.ops.agy_switch_accounts import AgyAccounts

        now = datetime(2032, 1, 1, tzinfo=timezone.utc)
        windows = {('gemini', 'weekly'): (92, now + timedelta(days=7))}
        plan = self.approved_plan()
        self.complete_exit(plan)
        accounts = AgyAccounts(Path('/fixture'), Path('/fixture/accounts.toml'), Mock(), now=lambda: now)
        plan.host.accounts = accounts
        original = {'id': 'fixture-original', 'email': 'a@example.com', 'active': True}
        target = {'id': 'fixture-target', 'email': 'b@example.com', 'active': True}
        active, expired = original, False

        def current():
            return {'email': active['email'], 'expired': expired}

        def switch(account):
            nonlocal active, expired
            self.assertEqual(account, plan.target)
            active, expired = target, True

        def tool(argv):
            nonlocal expired
            if argv == ['agy', 'models']:
                expired = False
                return 'fixture-neon-high\tNeon'
            self.assertIs(expired, False)
            self.assertEqual(argv[:3], ['agy', '-p', '/usage'])
            return 'unstructured usage'

        configured = [SimpleNamespace(id=alias, source_key=entry['id'])
                      for alias, entry in ((plan.original, original), (plan.target, target))]
        with (patch.object(accounts, '_json', side_effect=lambda _: {'current': active, 'accounts': [active]}),
              patch.object(accounts, '_current', side_effect=current),
              patch.object(accounts, '_configured', return_value=configured),
              patch.object(accounts, '_needed', return_value=windows),
              patch.object(accounts, '_snapshot'),
              patch.object(accounts, 'switch_account', side_effect=switch) as write,
              patch.object(accounts, 'tool', side_effect=tool) as probe,
              patch.object(accounts, 'credential_sample', return_value=(100, 'match')) as sample):
            self.assertEqual(plan.request('switch', pid=8)['code'], 'switched_token_stale')
            self.assertEqual(plan.request('switch', pid=8)['code'], 'switched_token_stale')
            self.assertIsNone(plan.verified_account)
            sample.assert_not_called()
            self.assertEqual(plan.request('verify', pid=8, evidence='quota-matches')['code'], 'verified')
            self.assertEqual(plan.verified_account, plan.target)
            write.assert_called_once_with(plan.target)
            self.assertEqual(probe.call_args_list[0].args, (['agy', 'models'],))

    def test_quota_windows_compare_percentages_and_future_not_fixed_reset(self):
        from opena2a.ops.agy_switch_accounts import compare_windows
        from datetime import datetime, timedelta, timezone

        now = datetime(2032, 1, 1, tzinfo=timezone.utc)
        one = {('gemini', 'weekly'): (92, now + timedelta(days=7))}
        two = {('gemini', 'weekly'): (92, now + timedelta(days=7, seconds=20))}
        self.assertTrue(compare_windows(one, two, now, require_available=True))
        self.assertFalse(compare_windows(one, {('gemini', 'weekly'): (92, now)}, now,
                                         require_available=True))
        self.assertFalse(compare_windows(one, {('gemini', 'weekly'): (12, two[('gemini', 'weekly')][1])},
                                         now, require_available=True))

    def test_usage_command_failure_cannot_be_overridden_by_operator_attestation(self):
        from datetime import datetime, timedelta, timezone
        from opena2a.ops.agy_switch_accounts import AgyAccounts
        from opena2a.runner import CommandError

        now = datetime(2032, 1, 1, tzinfo=timezone.utc)
        windows = {('gemini', 'weekly'): (92, now + timedelta(days=7))}
        plan = self.make_plan()
        pane = replace(plan.tabs['tab-1'], argv=('agy', '--model', 'fixture-neon-high'))
        accounts = AgyAccounts(Path('/fixture'), Path('/fixture/accounts.toml'), Mock(), now=lambda: now)
        with (patch.object(accounts, 'active_account', return_value=plan.target),
              patch.object(accounts, 'active_credential', return_value=(plan.target, False)),
              patch.object(accounts, '_account'),
              patch.object(accounts, '_snapshot'),
              patch.object(accounts, '_needed', return_value=windows),
              patch.object(accounts, 'tool') as tool):
            for attested in (False, True):
                tool.side_effect = ['fixture-neon-high\tNeon', CommandError('timeout')]
                self.assertEqual(accounts.verify_account(plan.target, (pane,), attested, require_available=True),
                                 'usage_probe_failed')
            tool.side_effect = ['fixture-neon-high\tNeon', 'unstructured usage']
            self.assertEqual(accounts.verify_account(plan.target, (pane,), False, require_available=True),
                             'quota_operator')
            split_model = replace(pane, argv=('agy', '--model', 'fixture-neon', '--effort', 'high'))
            tool.side_effect = ['fixture-neon-high\tNeon', 'unstructured usage']
            self.assertEqual(accounts.verify_account(plan.target, (split_model,), True, require_available=True),
                             'verified')

    def test_verify_reads_both_quotas_again_once_after_a_mismatch(self):
        from datetime import datetime, timedelta, timezone
        from opena2a.ops.agy_switch_accounts import AgyAccounts

        now = datetime(2032, 1, 1, tzinfo=timezone.utc)
        reset = now + timedelta(days=7)
        plan = self.make_plan()
        pane = replace(plan.tabs['tab-1'], argv=('agy', '--model', 'fixture-neon-high'))
        accounts = AgyAccounts(Path('/fixture'), Path('/fixture/accounts.toml'), Mock(), now=lambda: now)
        snapshot = [{('gemini', 'weekly'): (percent, reset)} for percent in (92, 80, 92, 92)]
        with (patch.object(accounts, 'active_account', return_value=plan.target),
              patch.object(accounts, 'active_credential', return_value=(plan.target, False)),
              patch.object(accounts, '_account'),
              patch.object(accounts, '_snapshot'),
              patch.object(accounts, '_needed', side_effect=snapshot),
              patch('opena2a.ops.agy_switch_accounts.parse_live_windows',
                    return_value={('gemini', 'weekly'): (80, reset)}),
              patch.object(accounts, 'tool', return_value='fixture-neon-high\tNeon')):
            self.assertEqual(accounts.verify_account(plan.target, (pane,), False, require_available=True),
                             'verified')
            self.assertEqual(accounts.verify_account(plan.target, (pane,), False, require_available=True),
                             'quota_mismatch')

    def test_import_never_activates_and_rejects_changed_registry(self):
        from opena2a.ops.agy_switch_accounts import AgyAccounts
        from unittest.mock import patch

        with TemporaryDirectory() as root:
            home = Path(root)
            config = home / 'accounts.toml'
            config.write_text('[[account]]\nid = "<agy-free>"\nagent = "antigravity"\n'
                              'agy_account = "fixture-free"\nagyw_profile = "fixture-free"\n', encoding='utf-8')
            path = home / '.agyw/homes/fixture-free/.gemini/antigravity-cli/antigravity-oauth-token'
            path.parent.mkdir(parents=True)
            path.write_text('fixture only', encoding='utf-8')
            path.chmod(0o600)
            before = {'fixture-free-id': {'id': 'fixture-free-id', 'alias': 'fixture-free'}}
            calls = []
            accounts = AgyAccounts(home, config, lambda argv, **kwargs: calls.append(argv) or '{}')
            with (patch.object(accounts, 'registry', side_effect=[before, dict(before, unexpected={})]),
                  patch.object(accounts, 'active_account', return_value='<agy-pro>'),
                  patch.object(accounts, 'isolated_identity', return_value=True)):
                self.assertEqual(accounts.import_target('<agy-free>', '<agy-pro>'), 'import_set_changed')
            self.assertEqual(calls, [['agy-auth', 'import', str(path), '--json']])

    def ready_to_restore(self, *, protected=False):
        plan = self.approved_plan(protected=protected)
        self.complete_exit(plan)
        plan.request('switch', pid=8)
        self.assertEqual(plan.request('verify', pid=8)['code'], 'verified')
        return plan

    def bring_back(self, plan, *, evidence='history-unfinished'):
        code = 'restore_sent' if plan.tabs['tab-1'].dispatched else 'operator_restore'
        self.assertEqual(plan.request('restore', pid=8, tab='tab-1')['code'], code)
        replacement = replace(plan.tabs['tab-1'], process=(144, 889))
        self.host.census = replace(self.host.census, panes=(replacement, plan.census.panes[1]))
        self.assertEqual(plan.request('check-restore', pid=8, tab='tab-1')['code'], 'restore_review')
        self.assertEqual(plan.request('check-restore', pid=8, tab='tab-1', evidence=evidence)['code'],
                         'restored')

    def test_restore_keeps_arguments_and_only_resumes_verified_unfinished_worker(self):
        plan = self.ready_to_restore()
        self.bring_back(plan)
        self.assertEqual(plan.request('continue', pid=8, tab='tab-1')['code'], 'mail_accepted')
        self.assertEqual(plan.request('continue', pid=8, tab='tab-1')['code'], 'mail_accepted')
        self.assertEqual([item[0] for item in self.host.writes], ['exit', 'switch', 'restore', 'mail'])
        self.assertIn(('--conversation', 'fixture-private-conversation'), self.host.restored_args)

    def test_restore_follows_the_conversation_agy_reported_at_exit(self):
        from opena2a.ops.agy_switch import restore_argv, resumed_in

        plan = self.approved_plan()
        self.host.exit_conversations['fixture-private-tab'] = 'fixture-live-conversation'
        self.complete_exit(plan)
        self.assertEqual(plan.tabs['tab-1'].conversation, 'fixture-live-conversation')
        plan.request('switch', pid=8)
        self.assertEqual(plan.request('verify', pid=8)['code'], 'verified')
        self.assertEqual(plan.request('restore', pid=8, tab='tab-1')['code'], 'restore_sent')
        self.assertEqual(self.host.restored_args, [('--conversation', 'fixture-live-conversation')])
        replacement = replace(plan.tabs['tab-1'], process=(144, 889), argv=restore_argv(plan.tabs['tab-1']))
        self.host.census = replace(self.host.census, panes=(replacement, plan.census.panes[1]))
        self.assertEqual(plan.request('check-restore', pid=8, tab='tab-1', evidence='history-ready')['code'],
                         'restored')
        launched = replace(plan.tabs['tab-1'], argv=('agy', '--x', '--conversation', 'old', '--conversation=old',
                                                     '--model', 'fixture-model'))
        self.assertEqual(resumed_in(launched, 'new').argv, ('agy', '--x', '--model', 'fixture-model'))

    def test_restore_argv_rejects_control_characters_before_terminal_delivery(self):
        from opena2a.ops.agy_switch import SwitchError, restore_argv

        pane = self.make_plan().tabs['tab-1']
        for value in ('\n', '\r', '\t', '\x1b', '\x7f'):
            with self.subTest(value=value):
                with self.assertRaisesRegex(SwitchError, '^restore_command_unverified$'):
                    restore_argv(replace(pane, cwd=pane.cwd + value))
                with self.assertRaisesRegex(SwitchError, '^restore_command_unverified$'):
                    restore_argv(replace(pane, argv=(*pane.argv, '--model', 'fixture' + value)))
        self.assertEqual(restore_argv(replace(pane, argv=(*pane.argv, '')))[-1], '')

    def test_manual_restore_accepts_verified_model_and_preserves_conversation_binding(self):
        for protected in (False, True):
            with self.subTest(protected=protected):
                plan = self.ready_to_restore(protected=protected)
                tab = plan.tabs['tab-1']
                self.assertEqual(plan.request('restore', pid=8, tab='tab-1')['code'],
                                 'operator_restore' if protected else 'restore_sent')
                conversation = tab.argv[2]
                replacement = replace(tab, process=(144, 889),
                                      argv=('/fixture/agy', '--model=fixture-new',
                                            f'--conversation={conversation}'))
                invalid = (replace(replacement, cwd='/fixture/different'),
                           replace(replacement, argv=('agy', '--conversation=another')),
                           replace(replacement, argv=(*replacement.argv, '--print')),
                           replace(replacement, argv=(*replacement.argv, '-pfixture')),
                           replace(replacement, argv=(*replacement.argv, '--model=fixture\nnew')))
                for pane in invalid:
                    self.host.census = replace(self.host.census, panes=(pane,))
                    self.assertEqual(plan.request('check-restore', pid=8, tab='tab-1',
                                                  evidence='history-ready')['code'], 'inventory_changed')
                self.host.census = replace(self.host.census, panes=(replacement,))
                self.host.models_available = Mock(side_effect=[False, True])
                self.assertEqual(plan.request('check-restore', pid=8, tab='tab-1',
                                              evidence='history-ready')['code'], 'models_unavailable')
                self.assertEqual(plan.request('check-restore', pid=8, tab='tab-1',
                                              evidence='history-ready')['code'], 'restored')

    def test_draft_or_protected_tab_never_receives_automated_continue(self):
        for protected, evidence in ((True, 'history-unfinished'), (False, 'draft-restored')):
            with self.subTest(protected=protected):
                plan = self.ready_to_restore(protected=protected)
                self.bring_back(plan, evidence=evidence)
                self.assertEqual(plan.request('continue', pid=8, tab='tab-1')['code'], 'notify_only')
                self.assertNotIn('mail', [item[0] for item in self.host.writes])

    def test_terminal_continue_requires_definitive_mail_failure_and_claims_once(self):
        for mail, next_code in (('mail_unknown', 'mail_unknown'), ('mail_failed', 'terminal_sent')):
            with self.subTest(mail=mail):
                plan = self.ready_to_restore()
                self.bring_back(plan)
                self.host.mail_result = mail
                self.assertEqual(plan.request('continue', pid=8, tab='tab-1')['code'], mail)
                self.assertEqual(plan.request('continue', pid=8, tab='tab-1')['code'], next_code)
                self.assertEqual(plan.request('continue', pid=8, tab='tab-1')['code'], next_code)
                expected = int(mail == 'mail_failed')
                self.assertEqual([item[0] for item in self.host.writes].count('terminal_continue'), expected)

    def test_terminal_fallback_requires_a_target_rejection_from_the_run_coordinators_mail(self):
        from opena2a.daemon.orca import _endpoint
        from opena2a.ops.agy_switch_host import LocalHost, Process
        from opena2a.runner import CommandError
        from test_daemon_orca import terminal

        plan = self.ready_to_restore()
        self.bring_back(plan)
        original = plan.tabs['tab-1']
        current = plan.restored['tab-1']
        dispatch_id, task_id, run_id = original.dispatch
        row = dict(terminal('worker', 'antigravity'), handle=original.handle, incarnationId=original.incarnation)
        pid, start = current.process
        process = Process(pid, 100, pid, 100, 15, pid, start, 'agy')
        shell = Process(100, 50, 100, 100, 15, pid, 80, 'shell')
        run = {'run': {'id': run_id, 'coordinator_handle': 'fixture-root-8'}}
        worker = {'terminal': row, 'worker': {'stage': 'idle'},
                  'observation': {'exactWorker': True, 'agentWait': None},
                  'dispatch': {'id': dispatch_id, 'taskId': task_id, 'runId': run_id,
                               'assigneeHandle': original.handle, 'processIncarnation': original.incarnation}}
        screen = composer_screen(original, '>')
        mail = Mock(side_effect=CommandError('sender_not_assignee'))

        def query(group, command, *args):
            self.assertEqual(group, 'orchestration')
            if command == 'run-show':
                return run
            if command == 'worker-show':
                return worker
            self.assertEqual(command, 'send')
            return mail(*args)

        host = object.__new__(LocalHost)
        self.host.continue_mail = host.continue_mail
        with (patch.object(host, 'reader', return_value=SimpleNamespace(query=query, version='1.4.263')),
              patch.object(host, '_bound_terminal', return_value=(_endpoint(row), shell, {pid: process})),
              patch.object(host, '_read_screen', return_value=screen),
              patch.object(self.host, 'continuation_input', wraps=self.host.continuation_input) as input_probe):
            screen['tail'].insert(0, 'Do you want to run this command?')
            screen['tailRows'].insert(0, {'wrapped': False, 'trailingSpaces': 0})
            self.assertEqual(host.continue_mail(original, current, 'fixture-root-8', 'fixture',
                                               'fixture-nonce', attested=True), 'mail_input_review')
            screen['tail'].pop(0)
            screen['tailRows'].pop(0)
            mail.assert_not_called()
            for _ in range(2):
                reply = plan.request('continue', pid=9, tab='tab-1')
                self.assertEqual(reply['code'], 'mail_coordinator_required')
                self.assertEqual(reply['continuations']['tab-1'], 'mail_coordinator_required')
            mail.assert_not_called()
            for rejection in ('sender_not_assignee', 'no_active_sender_terminal', 'consumer_fenced'):
                with self.subTest(rejection=rejection):
                    mail.side_effect = CommandError(rejection)
                    reply = plan.request('continue', pid=8, tab='tab-1')
                    self.assertEqual(reply['code'], 'mail_coordinator_required')
                    self.assertEqual(reply['continuations']['tab-1'], 'mail_coordinator_required')
            input_probe.assert_not_called()
            self.assertIsNone(plan.terminal_claim)

            mail.side_effect = CommandError('terminal_gone')
            self.assertEqual(plan.request('continue', pid=8, tab='tab-1')['code'], 'mail_failed')
            self.assertEqual(plan.request('continue', pid=8, tab='tab-1')['code'], 'terminal_sent')
            input_probe.assert_called_once_with(original, current)

    def test_continue_rechecks_exit_approval_before_mail_and_terminal_fallback(self):
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                plan = self.ready_to_restore()
                self.bring_back(plan)
                if fallback:
                    self.host.mail_result = 'mail_failed'
                    self.assertEqual(plan.request('continue', pid=8, tab='tab-1')['code'], 'mail_failed')
                self.host.writes.clear()
                self.assertEqual(plan.request('revoke', pid=8)['code'], 'revoked')
                self.assertEqual(plan.request('continue', pid=8, tab='tab-1')['code'], 'approval_required')
                self.assertEqual(self.host.writes, [])

    def test_continuation_without_prompt_delivery_preserves_claim_until_operator_confirmation(self):
        from opena2a.ops.agy_switch_host import LocalHost

        plan = self.ready_to_restore()
        self.bring_back(plan)
        plan.event = {'id': 'evt_' + 'e' * 32}
        self.host.mail_result = 'mail_failed'
        self.host.claim_terminal_continuation = Mock(return_value=True)
        host = object.__new__(LocalHost)
        self.host.continuation_input = host.continuation_input
        screen = composer_screen(plan.tabs['tab-1'], '>')
        with (patch.object(host, 'reader', return_value=SimpleNamespace(capabilities=(), version='1.4.263')),
              patch.object(host, '_continuation_target'),
              patch.object(host, '_read_screen', return_value=screen)):
            self.assertEqual(plan.request('continue', pid=8, tab='tab-1')['code'], 'mail_failed')
            self.assertEqual(plan.request('continue', pid=8, tab='tab-1')['code'], 'terminal_review')
            self.host.claim_terminal_continuation.assert_not_called()
            self.assertIsNone(plan.terminal_claim)
            screen['tail'][1] = '> fixture draft'
            screen['draft'] = 'fixture draft'
            self.assertEqual(plan.request('continue', pid=8, tab='tab-1',
                                          evidence='composer-empty')['code'], 'terminal_review')
            self.host.claim_terminal_continuation.assert_not_called()
            screen['tail'][1] = '>'
            screen['draft'] = ''
            self.assertEqual(plan.request('continue', pid=8, tab='tab-1',
                                          evidence='composer-empty')['code'], 'terminal_operator')
            self.host.claim_terminal_continuation.assert_called_once_with(plan.event['id'])
            self.assertNotIn('terminal_continue', [item[0] for item in self.host.writes])

    def test_rollback_after_partial_restore_requires_reattached_process_to_exit(self):
        plan = self.ready_to_restore()
        self.bring_back(plan)
        self.assertEqual(plan.request('rollback', pid=8)['code'], 'sessions_remaining')
        self.assertEqual(plan.request('revoke', pid=9)['code'], 'revoked')
        self.assertEqual(plan.request('exit-restored', pid=8, tab='tab-1')['code'], 'exit_sent')
        self.host.census = replace(self.host.census, panes=(plan.census.panes[1],))
        self.assertEqual(plan.request('check-exit', pid=8, tab='tab-1')['code'], 'exited')
        self.assertEqual(plan.request('rollback', pid=8)['code'], 'rolled_back')
        self.assertEqual(plan.request('restore', pid=8, tab='tab-1')['code'], 'restore_sent')

    def test_active_account_cross_checks_list_current_with_live_credential(self):
        from opena2a.ops.agy_switch import SwitchError
        from opena2a.ops.agy_switch_accounts import AgyAccounts

        entry = {'id': 'fixture-account', 'active': True, 'email': 'a@example.com'}
        listed = {'accounts': [entry], 'current': dict(entry)}
        live = {'email': 'A@example.com', 'expired': False, 'number': 0}
        with TemporaryDirectory() as directory:
            home = Path(directory)

            def runner(argv, **kwargs):
                command = argv[1]
                return json.dumps({'schema_version': 1, 'command': command, 'data': data[command]})

            accounts = AgyAccounts(home, home / 'accounts.toml', runner)
            configured = [SimpleNamespace(id='<agy-pro>', source_key=entry['id'])]
            with patch.object(accounts, '_configured', return_value=configured):
                data = {'list': listed, 'current': live}
                self.assertEqual(accounts.active_account(), '<agy-pro>')
                data['current'] = dict(live, id=entry['id'])
                self.assertEqual(accounts.active_account(), '<agy-pro>')
                for list_data, current_data in (
                    ({'accounts': [entry]}, live),
                    (dict(listed, current={'email': entry['email']}), live),
                    (dict(listed, accounts=[entry, entry]), live),
                    (dict(listed, accounts=[dict(entry, active=False)]), live),
                    (dict(listed, accounts=[dict(entry, email='b@example.com')]), live),
                    (listed, dict(live, email='b@example.com')),
                    (listed, dict(live, expired=True)),
                    (listed, {'email': live['email']}),
                    (listed, dict(live, id='fixture-different')),
                ):
                    with self.subTest(list_data=list_data, current_data=current_data):
                        data = {'list': list_data, 'current': current_data}
                        with self.assertRaisesRegex(SwitchError, '^identity_unverified$'):
                            accounts.active_account()

    def test_account_tool_refuses_an_overridden_credential_path(self):
        from opena2a.ops.agy_switch import SwitchError
        from opena2a.ops.agy_switch_accounts import AgyAccounts
        import os
        from unittest.mock import Mock, patch

        with TemporaryDirectory() as root:
            home = Path(root)
            runner = Mock()
            accounts = AgyAccounts(home, home / 'accounts.toml', runner)
            with patch.dict(os.environ, {'AGY_AUTH_AGY_TOKEN_FILE': str(home / 'elsewhere')}):
                with self.assertRaisesRegex(SwitchError, '^switch_scope_unverified$'):
                    accounts.tool(['agy-auth', 'current', '--json'])
            runner.assert_not_called()

    def all_agy_before_switch(self, *, target_already_active=False):
        plan = self.make_plan()
        if target_already_active:
            self.host.active = plan.target
        default, isolated = plan.census.panes
        other = replace(isolated, account='<agy-ultra>')
        keep = replace(isolated, handle='fixture-target-tab', process=(200, 130), account='<agy-free>')
        self.host.census = replace(self.host.census, panes=(default, other, keep))
        plan = type(plan)(self.host, plan.target, 'all-agy', pause_until=date(2090, 1, 2), clock=plan.clock)
        self.assertEqual([row['tab'] for row in plan.view()['tabs']], ['tab-1', 'tab-2'])
        self.assertEqual(plan.request('confirm', pid=8)['code'], 'confirmed')
        self.assertEqual(plan.request('routes', pid=8)['code'], 'sessions_remaining')
        self.assertEqual(plan.request('exit', pid=8, tab='tab-1')['code'], 'exit_sent')
        self.assertEqual(plan.request('exit', pid=8, tab='tab-2')['code'], 'operator_exit')
        self.host.census = replace(self.host.census, panes=(keep,))
        self.host.shell_foreground = True
        for tab in ('tab-1', 'tab-2'):
            self.assertEqual(plan.request('check-exit', pid=8, tab=tab)['code'], 'exited')
        self.assertEqual(plan.request('switch', pid=8)['code'], 'routes_required')
        self.assertEqual(plan.request('routes', pid=8)['code'], 'routes_applied')
        return plan

    def test_all_agy_preserves_target_isolated_session_and_pauses_routing(self):
        plan = self.all_agy_before_switch()
        self.assertEqual(plan.request('switch', pid=8)['code'], 'switched')
        self.assertEqual(plan.request('verify', pid=8)['code'], 'verified')
        self.host.route_receipt = 'routes_refresh_failed'
        self.assertEqual(plan.request('routes', pid=8)['code'], 'routes_refresh_failed')
        self.assertEqual(plan.view()['routing'], 'applied')
        self.host.route_receipt = 'routes_verified'
        self.assertEqual(plan.request('routes', pid=8)['code'], 'routes_verified')
        self.assertEqual(plan.request('restore', pid=8, tab='tab-2')['code'], 'notify_only')
        self.assertEqual([record[0] for record in self.host.writes], ['exit', 'dates', 'switch', 'routes', 'routes'])

    def test_global_revocation_allows_rollback_of_account_and_routes(self):
        plan = self.all_agy_before_switch()
        self.assertEqual(plan.request('switch', pid=8)['code'], 'switched')
        self.assertEqual(plan.request('revoke', pid=9)['code'], 'revoked')
        self.assertEqual(plan.request('rollback', pid=8)['code'], 'rolled_back')
        self.assertEqual(self.host.active, plan.original)
        self.assertEqual(plan.route_state, 'restored')
        self.assertEqual(plan.request('routes', pid=8)['code'], 'routes_verified')
        self.assertEqual(plan.request('restore', pid=8, tab='tab-1')['code'], 'restore_sent')

    def test_all_agy_route_rollback_failure_does_not_publish_verified_account(self):
        from opena2a.ops.agy_switch import SwitchError

        plan = self.all_agy_before_switch()
        self.assertEqual(plan.request('switch', pid=8)['code'], 'switched')
        with patch.object(self.host, 'apply', side_effect=SwitchError('routes_edit_review')):
            failed = plan.request('rollback', pid=8)
        self.assertEqual(failed['code'], 'routes_edit_review')
        self.assertIsNone(failed['verified_account'])
        self.assertEqual(failed['routing'], 'applied')
        self.assertEqual(plan.request('restore', pid=8, tab='tab-1')['code'], 'restore_unverified')
        self.assertFalse(any(view['routing'] == 'applied' and view['verified_account'] == plan.original
                             for view in self.host.calls))
        rolled_back = plan.request('rollback', pid=8)
        self.assertEqual(rolled_back['code'], 'rolled_back')
        self.assertEqual(rolled_back['verified_account'], plan.original)
        self.assertEqual(rolled_back['routing'], 'restored')
        self.assertEqual([item[0] for item in self.host.writes].count('switch'), 2)

    def test_verify_original_cannot_bypass_a_failed_route_rollback_before_switch(self):
        from opena2a.ops.agy_switch import SwitchError

        plan = self.all_agy_before_switch()
        with patch.object(self.host, 'apply', side_effect=SwitchError('routes_edit_review')):
            self.assertEqual(plan.request('rollback', pid=8)['code'], 'routes_edit_review')
        receipt = plan.request('verify-original', pid=8)
        self.assertEqual(receipt['code'], 'step_unavailable')
        self.assertIsNone(receipt['verified_account'])

    def test_all_agy_rollback_skips_account_write_when_already_on_original(self):
        plan = self.all_agy_before_switch(target_already_active=True)
        self.assertEqual(plan.request('switch', pid=8)['code'], 'switched')
        self.assertEqual(plan.request('rollback', pid=8)['code'], 'rolled_back')
        self.assertNotIn('switch', [item[0] for item in self.host.writes])

    def test_exit_restored_keeps_original_operator_protection(self):
        plan = self.ready_to_restore(protected=True)
        self.bring_back(plan)
        new = replace(self.host.census.panes[0], dispatched=True)
        self.host.census = replace(self.host.census, panes=(new,))
        self.host.writes.clear()
        self.assertEqual(plan.request('exit-restored', pid=8, tab='tab-1')['code'], 'operator_exit')
        self.assertEqual(self.host.writes, [])

    def test_route_edit_changes_only_pause_and_rolls_back_original_values(self):
        from opena2a.ops.agy_switch_routes import AgyRouting
        from opena2a.quota.accounts import load_accounts
        from datetime import datetime, timezone
        from hashlib import sha256

        source = ('# Preserve this header\n'
                  '[[account]]\nid = "<agy-free>"\nagent = "antigravity"\nagyw_profile = "fixture-target"\n'
                  '[[account]] # other\nid = "<agy-pro>"\nagent = "antigravity"\n'
                  'paused_until = "2030-01-02"  # original pause\nagyw_profile = "fixture-old"\n'
                  '[[account]]\nid = "<agy-ultra>"\nagent = "antigravity"\nagyw_profile = "fixture-other"\n')
        with TemporaryDirectory() as root:
            path = Path(root) / 'accounts.toml'
            path.write_text(source, encoding='utf-8')
            routing = AgyRouting(path, now=lambda: datetime(2030, 1, 1, tzinfo=timezone.utc))
            revision = sha256(path.read_bytes()).hexdigest()
            changes = routing.preview('<agy-free>', date(2030, 1, 3), revision)
            post_revision = routing.apply(changes, revision)
            target, old, other = load_accounts(path)
            self.assertIsNone(target.paused_until)
            self.assertTrue(old.is_paused(date(2030, 1, 2)))
            self.assertFalse(old.is_paused(date(2030, 1, 3)))
            self.assertEqual(old.agyw_profile, 'fixture-old')
            self.assertEqual(other.paused_until, date(2030, 1, 3))
            self.assertIn('  # original pause', path.read_text(encoding='utf-8'))
            routing.apply(changes, post_revision, rollback=True)
            self.assertEqual(path.read_text(encoding='utf-8'), source)

    def test_route_edit_refuses_concurrent_config_change(self):
        from opena2a.ops.agy_switch import SwitchError
        from opena2a.ops.agy_switch_routes import AgyRouting
        from hashlib import sha256

        with TemporaryDirectory() as root:
            path = Path(root) / 'accounts.toml'
            path.write_text('[[account]]\nid = "<agy-free>"\nagent = "antigravity"\n', encoding='utf-8')
            routing = AgyRouting(path)
            revision = sha256(path.read_bytes()).hexdigest()
            changes = routing.preview('<agy-free>', date(2090, 1, 2), revision)
            path.write_text(path.read_text(encoding='utf-8') + '# concurrent\n', encoding='utf-8')
            with self.assertRaisesRegex(SwitchError, '^inventory_changed$'):
                routing.apply(changes, revision)
            self.assertTrue(path.read_text(encoding='utf-8').endswith('# concurrent\n'))

    def test_observation_requires_a_full_hour_without_sampling_gaps(self):
        from opena2a.ops.agy_switch_watch import CredentialWatch

        clock = [0]
        watch = CredentialWatch('<agy-free>', clock=lambda: clock[0])
        sample = lambda expected: (100, 'match')
        watch.sample(sample)
        for at in range(300, 3600, 300):
            clock[0] = at
            watch.sample(sample)
        self.assertEqual(watch.view()['state'], 'observing')
        clock[0] = 3600
        watch.sample(lambda expected: (111, 'match'))
        self.assertEqual(watch.view()['state'], 'observed')
        self.assertEqual(watch.view()['mtime_changed'], True)
        late = CredentialWatch('<agy-free>', clock=lambda: clock[0])
        late.sample(sample)
        clock[0] += 3599
        late.sample(sample)
        self.assertEqual(late.view()['state'], 'observation_missing')

    def test_writeback_after_restores_is_recorded_and_fences_future_launches(self):
        plan = self.ready_to_restore()
        initial_samples = len(self.host.sampled_at)
        self.bring_back(plan)
        self.assertEqual(plan.request('finish', pid=8)['code'], 'finished')
        self.assertEqual(plan.view()['observation']['state'], 'observing')
        self.assertGreater(len(self.host.sampled_at), initial_samples)
        self.host.active = '<agy-pro>'
        self.clock[0] = 300
        self.assertEqual(plan.request('observe', pid=8)['code'], 'writeback')
        self.assertFalse(plan.view()['verified_account'])
        self.assertEqual(self.host.holds, [plan.scope])

    def test_finish_keeps_the_plan_open_when_its_sample_detects_writeback(self):
        plan = self.ready_to_restore()
        self.bring_back(plan)
        with patch.object(self.host, 'credential_sample', return_value=(101, 'mismatch')):
            receipt = plan.request('finish', pid=8)
        self.assertEqual(receipt['code'], 'writeback')
        self.assertFalse(receipt['finished'])
        self.assertEqual(plan.request('exit-restored', pid=8, tab='tab-1')['code'], 'exit_sent')

    def test_writeback_can_exit_restored_process_roll_back_and_release_persisted_hold(self):
        from opena2a.cli_agy import _archived_status
        from opena2a.daemon.service import LockBusy
        from opena2a.ops.agy_switch import SwitchError
        from opena2a.ops.agy_switch_host import LocalHost, launch_fence

        plan = self.ready_to_restore()
        with TemporaryDirectory() as directory, patch.dict('os.environ', {'OPENA2A_CONFIG_DIR': directory}):
            home = Path(directory)
            local = LocalHost(home=home, root=home / 'agy-switch')
            self.host.hold_launches = local.hold_launches
            self.host.record = local.record
            self.bring_back(plan)
            self.host.active = plan.original
            self.clock[0] = 300
            self.assertEqual(plan.request('observe', pid=8)['code'], 'writeback')
            with self.assertRaisesRegex(LockBusy, '^agy_writeback_blocked$'), launch_fence(home):
                self.fail('default HOME must be fenced')
            self.assertEqual(plan.request('rollback', pid=8)['code'], 'sessions_remaining')
            self.assertEqual(plan.request('exit-restored', pid=8, tab='tab-1')['code'], 'exit_sent')
            self.host.census = replace(self.host.census, panes=())
            self.assertEqual(plan.request('check-exit', pid=8, tab='tab-1')['code'], 'exited')
            self.assertEqual(plan.request('rollback', pid=8)['code'], 'rolled_back')
            archived = _archived_status(local.root, plan.id)
            self.assertEqual(archived['observation']['state'], 'observation_missing')
            self.assertTrue(archived['launches_held'])
            with (patch.object(local, 'reader', return_value=SimpleNamespace(runtime_id=plan.census.runtime)),
                  patch.object(local, 'operator', side_effect=self.host.operator),
                  patch.object(local.accounts, 'active_account', side_effect=self.host.active_account)):
                with self.assertRaisesRegex(SwitchError, '^operator_required$'):
                    local.release_launches(archived, 7)
                with self.assertRaisesRegex(SwitchError, '^hold_unverified$'):
                    local.release_launches(dict(archived, plan_id='f' * 32), 8)
                self.host.active = '<agy-ultra>'
                with self.assertRaisesRegex(SwitchError, '^hold_unverified$'):
                    local.release_launches(archived, 8)
                self.host.active = plan.original
                self.assertEqual(local.release_launches(archived, 8), 'hold_released')
            with launch_fence(home):
                pass

    def test_archived_interrupted_observation_never_claims_success(self):
        from opena2a.cli_agy import _archived_status
        from opena2a.daemon.delivery import atomic_private_text

        with TemporaryDirectory() as directory:
            root = Path(directory)
            plan_id = 'f' * 32
            atomic_private_text(root / (plan_id + '.json'), json.dumps({'view': {
                'plan_id': plan_id, 'finished': True, 'observation': {'state': 'observing'},
            }}))
            view = _archived_status(root, plan_id)
        self.assertEqual(view['observation']['state'], 'observation_missing')

    def test_executor_releases_launch_lock_before_observation_finishes(self):
        from opena2a.cli_agy import _serve
        from unittest.mock import patch

        plan = self.ready_to_restore()
        self.bring_back(plan)
        released = []

        def receive(listener, active):
            if not active.finished:
                self.assertEqual(active.request('finish', pid=8)['code'], 'finished')
            else:
                self.assertEqual(released, ['observing'])
                self.clock[0] += 300

        with TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            self.host.root = Path(directory)
            with patch('opena2a.cli_agy.receive_request', side_effect=receive):
                self.assertEqual(_serve(self.host, plan, machine=True, release_launches=lambda: released.append(
                    plan.view()['observation']['state'])), 0)
        self.assertEqual(plan.view()['observation']['state'], 'observed')

    def test_writeback_hold_blocks_only_launches_in_affected_scope(self):
        from opena2a.daemon.delivery import atomic_private_text
        from opena2a.daemon.service import LockBusy
        from opena2a.ops.agy_switch_host import launch_fence

        with TemporaryDirectory() as directory:
            home = Path(directory)
            marker = home / '.local/share/opena2a/agy-switch-hold.json'
            atomic_private_text(marker, json.dumps({'scope': 'default-home'}))
            with self.assertRaisesRegex(LockBusy, '^agy_writeback_blocked$'), launch_fence(home):
                self.fail('default HOME must be fenced')
            with launch_fence(home, isolated=True), launch_fence(home, maintenance=True):
                pass
            atomic_private_text(marker, json.dumps({'scope': 'all-agy'}))
            with self.assertRaisesRegex(LockBusy, '^agy_writeback_blocked$'), launch_fence(home, isolated=True):
                self.fail('isolated HOME must be fenced')

    def test_bound_event_claim_cannot_be_repeated_by_another_executor(self):
        from opena2a.ops.agy_switch_host import LocalHost
        from unittest.mock import patch

        with TemporaryDirectory() as directory:
            home = Path(directory)
            event = 'evt_' + 'e' * 32
            with patch.dict('os.environ', {'OPENA2A_CONFIG_DIR': str(home)}):
                first = LocalHost(home=home, root=home)
                later = LocalHost(home=home, root=home)
                self.assertTrue(first.claim_terminal_continuation(event))
                self.assertFalse(later.claim_terminal_continuation(event))
                self.assertFalse(later.claim_terminal_continuation('../fixture'))


class FakeHost:
    def __init__(self, census):
        self.census = census
        self.accounts = self
        self.routing = self
        self.calls = []
        self.writes = []
        self.exit_result = 'exit_sent'
        self.shell_foreground = False
        self.active = '<agy-pro>'
        self.stale = False
        self.ambiguous = False
        self.verification = 'verified'
        self.mail_result = 'mail_accepted'
        self.route_receipt = 'routes_verified'
        self.restored_args = []
        self.sampled_at = []
        self.holds = []
        self.proxy_states = {}
        self.menu_outcome = 'closed'
        self.readable_drafts = {}
        self.draft_result = 'draft_restored'
        self.exit_conversations = {}

    def scan(self, *, scope=None, target=None, operator_proxy=False):
        return self.census

    def proxy_idle(self, pane, *, close_menu=None):
        from opena2a.ops.agy_switch import ProxyCheck
        from opena2a.ops.agy_switch_host import InputProbe

        state = self.proxy_states.get(pane.handle, 'idle' if pane.proxy_idle_candidate else 'waiting_idle')
        if state == 'menu_closable':
            if close_menu is None:
                return ProxyCheck('menu_open', 'menu_closable')

            def press_escape():
                self.writes.append(('escape', pane.handle))
                if self.menu_outcome != 'still_open':
                    self.proxy_states.pop(pane.handle)
                if self.menu_outcome == 'closed':
                    return InputProbe('idle', '', 'idle')
                return InputProbe('menu_open', None, 'menu_open')

            probe = close_menu(press_escape) or InputProbe('menu_open', None, 'menu_open')
            return ProxyCheck(probe.state, probe.reason)
        reason = {'waiting_idle': 'agent_state'}.get(state, state)
        if state == 'idle' and pane.agent_unprojected:
            reason = 'idle_without_agent_state'
        return ProxyCheck(state, reason)

    def operator(self, pid, runtime):
        if pid in (8, 9) and runtime == self.census.runtime:
            return ('fixture-root', f'fixture-root-{pid}', 'fixture-inc', (pid + 120, 100))
        return None

    def terminal(self, pid, runtime):
        if pid in (7, 10) and runtime == self.census.runtime:
            return ('fixture-requester' if pid == 7 else 'fixture-unrelated', 'fixture-inc', (pid + 120, 100))
        return None

    def record(self, plan):
        self.calls.append(plan.view())

    def exit(self, pane, *, remember=None, attested=False, close_menu=None):
        self.writes.append(('exit', pane))
        if remember and pane.handle in self.readable_drafts:
            remember(self.readable_drafts.pop(pane.handle))
        return self.exit_result

    def exit_conversation(self, pane):
        return self.exit_conversations.get(pane.handle)

    def restore_draft(self, pane, draft, *, send):
        if send:
            self.writes.append(('paste', pane))
        return self.draft_result

    def exited(self, pane):
        return self.shell_foreground and all(item.process != pane.process for item in self.census.panes)

    def prepare_accounts(self, target, panes):
        return self.active, self.stale

    def active_account(self):
        return self.active

    def active_credential(self):
        return self.active_account(), False

    def import_target(self, target, original, panes=()):
        self.writes.append(('import', target))
        return 'imported'

    def switch_account(self, target):
        self.writes.append(('switch', target))
        self.active = target
        if self.ambiguous:
            from opena2a.runner import CommandError
            self.ambiguous = False
            raise CommandError('timeout')

    def verify_account(self, account, panes, attested, *, require_available):
        return self.verification

    def restore(self, pane, argv, nonce):
        self.restored_args.append(tuple(argv[1:]))
        self.writes.append(('restore', pane, nonce))
        return 'restore_sent'

    def continue_mail(self, original, current, sender, text, nonce, *, attested=False):
        self.writes.append(('mail', text, nonce))
        return self.mail_result

    def continuation_input(self, original, current):
        return 'empty'

    def continue_terminal(self, original, current, text, nonce):
        self.writes.append(('terminal_continue', text, nonce))
        return 'terminal_sent'

    def preview(self, target, until, revision):
        return (('<agy-ultra>', None, until),)

    def apply(self, changes, revision, *, rollback=False):
        next_revision = 'original-config' if rollback else 'paused-config'
        self.writes.append(('dates', changes, rollback))
        self.census = replace(self.census, revision=next_revision)
        return next_revision

    def verify_routes(self, account, revision, *, target_only):
        self.writes.append(('routes', account, target_only))
        return self.route_receipt

    def credential_sample(self, expected):
        self.sampled_at.append(expected)
        return 100, 'match' if self.active == expected else 'mismatch'

    def hold_launches(self, plan):
        self.holds.append(plan.scope)
