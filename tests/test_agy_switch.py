"""Agy switching with synthetic process and Orca evidence only."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import date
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
        for action in ('switch', 'rollback', 'refresh'):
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

    def complete_exit(self, plan):
        plan.request('exit', pid=8, tab='tab-1')
        self.host.census = replace(self.host.census, panes=(plan.census.panes[1],))
        self.host.shell_foreground = True
        self.assertEqual(plan.request('check-exit', pid=8, tab='tab-1')['code'], 'exited')

    def test_account_steps_require_all_exits_and_order_stale_import_before_switch(self):
        plan = self.approved_plan()
        self.host.stale = True
        self.assertEqual(plan.request('switch', pid=8)['code'], 'sessions_remaining')
        self.assertEqual(plan.request('exit', pid=8, tab='tab-1')['code'], 'approval_required')
        plan.request('approve', pid=8, action='import')
        self.complete_exit(plan)
        self.assertEqual(plan.request('switch', pid=8)['code'], 'import_required')
        self.assertEqual(plan.request('import', pid=8)['code'], 'imported')
        self.assertEqual(plan.request('import', pid=8)['code'], 'imported')
        self.assertEqual(plan.request('switch', pid=8)['code'], 'switched')
        self.assertEqual(plan.request('verify', pid=8)['code'], 'verified')
        self.assertEqual([item[0] for item in self.host.writes], ['exit', 'import', 'switch'])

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

    def test_import_never_activates_and_rejects_changed_registry(self):
        from opena2a.ops.agy_switch_accounts import AgyAccounts
        from unittest.mock import patch

        with TemporaryDirectory() as root:
            home = Path(root)
            config = home / 'accounts.toml'
            config.write_text('[[account]]\nid = "<agy-free>"\nagent = "antigravity"\n'
                              'agy_account = "fixture-free"\nagyw_profile = "fixture-free"\n')
            path = home / '.agyw/homes/fixture-free/.gemini/antigravity-cli/antigravity-oauth-token'
            path.parent.mkdir(parents=True)
            path.write_text('fixture only')
            path.chmod(0o600)
            before = {'fixture-free-id': {'id': 'fixture-free-id', 'alias': 'fixture-free'}}
            calls = []
            accounts = AgyAccounts(home, config, lambda argv, **kwargs: calls.append(argv) or '{}')
            with (patch.object(accounts, 'registry', side_effect=[before, dict(before, unexpected={})]),
                  patch.object(accounts, 'active_account', return_value='<agy-pro>'),
                  patch.object(accounts, 'isolated_identity', return_value=True),
                  patch.object(accounts, 'require_versions')):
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

    def test_rollback_after_partial_restore_requires_reattached_process_to_exit(self):
        plan = self.ready_to_restore()
        self.bring_back(plan)
        self.assertEqual(plan.request('rollback', pid=8)['code'], 'sessions_remaining')
        self.assertEqual(plan.request('exit-restored', pid=8, tab='tab-1')['code'], 'exit_sent')
        self.host.census = replace(self.host.census, panes=(plan.census.panes[1],))
        self.assertEqual(plan.request('check-exit', pid=8, tab='tab-1')['code'], 'exited')
        self.assertEqual(plan.request('rollback', pid=8)['code'], 'rolled_back')
        self.assertEqual(plan.request('restore', pid=8, tab='tab-1')['code'], 'restore_sent')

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

    def test_all_agy_preserves_target_isolated_session_and_pauses_routing(self):
        plan = self.make_plan()
        default, isolated = plan.census.panes
        other = replace(isolated, account='<agy-ultra>')
        keep = replace(isolated, handle='fixture-target-tab', process=(200, 130), account='<agy-free>')
        self.host.census = replace(self.host.census, panes=(default, other, keep))
        plan = type(plan)(self.host, plan.target, 'all-agy', pause_until=date(2090, 1, 2), clock=plan.clock)
        self.assertEqual([row['tab'] for row in plan.view()['tabs']], ['tab-1', 'tab-2'])
        self.assertEqual(plan.request('confirm', pid=8)['code'], 'confirmed')
        for action in ('switch', 'rollback', 'refresh', 'routes'):
            plan.request('approve', pid=8, action=action)
        self.assertEqual(plan.request('routes', pid=8)['code'], 'sessions_remaining')
        self.assertEqual(plan.request('exit', pid=8, tab='tab-1')['code'], 'exit_sent')
        self.assertEqual(plan.request('exit', pid=8, tab='tab-2')['code'], 'operator_exit')
        self.host.census = replace(self.host.census, panes=(keep,))
        self.host.shell_foreground = True
        for tab in ('tab-1', 'tab-2'):
            self.assertEqual(plan.request('check-exit', pid=8, tab=tab)['code'], 'exited')
        self.assertEqual(plan.request('switch', pid=8)['code'], 'routes_required')
        self.assertEqual(plan.request('routes', pid=8)['code'], 'routes_applied')
        self.assertEqual(plan.request('switch', pid=8)['code'], 'switched')
        self.assertEqual(plan.request('verify', pid=8)['code'], 'verified')
        self.host.route_receipt = 'routes_refresh_failed'
        self.assertEqual(plan.request('routes', pid=8)['code'], 'routes_refresh_failed')
        self.assertEqual(plan.view()['routing'], 'applied')
        self.host.route_receipt = 'routes_verified'
        self.assertEqual(plan.request('routes', pid=8)['code'], 'routes_verified')
        self.assertEqual(plan.request('restore', pid=8, tab='tab-2')['code'], 'notify_only')
        self.assertEqual([record[0] for record in self.host.writes], ['exit', 'dates', 'switch', 'routes', 'routes'])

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
            path.write_text(source)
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
            self.assertIn('  # original pause', path.read_text())
            routing.apply(changes, post_revision, rollback=True)
            self.assertEqual(path.read_text(), source)

    def test_route_edit_refuses_concurrent_config_change(self):
        from opena2a.ops.agy_switch import SwitchError
        from opena2a.ops.agy_switch_routes import AgyRouting
        from hashlib import sha256

        with TemporaryDirectory() as root:
            path = Path(root) / 'accounts.toml'
            path.write_text('[[account]]\nid = "<agy-free>"\nagent = "antigravity"\n')
            routing = AgyRouting(path)
            revision = sha256(path.read_bytes()).hexdigest()
            changes = routing.preview('<agy-free>', date(2090, 1, 2), revision)
            path.write_text(path.read_text() + '# concurrent\n')
            with self.assertRaisesRegex(SwitchError, '^inventory_changed$'):
                routing.apply(changes, revision)
            self.assertTrue(path.read_text().endswith('# concurrent\n'))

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

    def prepare_accounts(self, target, panes):
        return self.active, self.stale

    def active_account(self):
        return self.active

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

    def continue_mail(self, original, current, operator, text, nonce, *, attested=False):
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
