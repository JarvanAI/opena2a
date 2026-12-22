from dataclasses import replace
from contextlib import redirect_stderr
from datetime import date
import io
import json
import os
from pathlib import Path
import shlex
import stat
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.quota.accounts import Account

from opena2a.router import launch


AGY = Account('<agy-a>', 'antigravity', 'ultra', 'fixture-account-source', None, True, 'Test_Profile-23')


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch('opena2a.ops.agy_switch_host.default_home', return_value=self.home))
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.home)}))
        self.enterContext(patch('sys.platform', 'linux'))
        self.reported = self.enterContext(patch('opena2a.ops.repairs.report_failure'))
        self.candidate = SimpleNamespace(
            agent='antigravity', account=AGY.id, cli_model_id='fixture model-high', effort='high',
            covers=('suborc',),
        )

    def test_agy_launch_uses_isolated_home_and_no_model_with_terminal(self):
        spec = launch.launch_for(self.candidate, use_agyw=True)
        first = launch.launch_argv(spec, worktree='path:/fixture dir', spec_file='/fixture spec', account=AGY)
        self.assertEqual(first[:5], ['orca', 'terminal', 'create', '--worktree', 'path:/fixture dir'])
        self.assertEqual(shlex.split(first[first.index('--command') + 1]),
                         ['opena2a', 'agy-launch', '--account', AGY.id,
                          '--model', 'fixture model-high', '--effort', 'high'])
        self.assertNotIn(AGY.agyw_profile, repr(first))
        second = launch.launch_argv(
            spec, worktree='path:/fixture dir', spec_file='/fixture spec', terminal='term-fixture', account=AGY,
        )
        self.assertEqual(second, [
            'orca', 'orchestration', 'worker-start', '--terminal', 'term-fixture', '--spec-file', '/fixture spec',
        ])

    def test_launch_template_does_not_leak_private_profile(self):
        spec = launch.launch_for(self.candidate, use_agyw=True)
        self.assertIn(AGY.id, repr(spec.to_payload()))
        self.assertIn('opena2a agy-launch', repr(spec.to_payload()))
        self.assertNotIn(AGY.agyw_profile, repr(spec.to_payload()))
        self.assertNotIn(AGY.source_key, repr(spec.to_payload()))
        for account in (replace(AGY, id='<other>'), replace(AGY, agyw_profile='fixture/bad')):
            with self.assertRaises(launch.LaunchError) as caught:
                launch.launch_argv(spec, worktree='/fixture path', spec_file='/fixture task', account=account)
            self.assertNotIn('fixture', str(caught.exception))

    def test_private_profile_is_resolved_only_by_local_entrypoint(self):
        with (patch('opena2a.router.launch.load_accounts', return_value=[AGY]),
              patch('os.execvp') as execute, redirect_stderr(io.StringIO())):
            self.assertEqual(main(['agy-launch', '--account', AGY.id, '--model', 'fixture model-high',
                                   '--effort', 'high']), 0)
        execute.assert_called_once_with('agyw', ['agyw', 'exec', AGY.agyw_profile,
            '--dangerously-skip-permissions', '--model', 'fixture model-high', '--effort', 'high'])

    def test_agy_launch_resumes_a_conversation_copied_from_its_only_other_home(self):
        conversation = '0123abcd-0000-4000-8000-00000000000b'
        state = Path('.gemini/antigravity-cli')
        old = self.home / '.agyw' / 'homes' / 'fixture-old' / state
        for name, body in ((f'conversations/{conversation}.db', b'db'), (f'conversations/{conversation}.db-wal', b'wal'),
                           (f'annotations/{conversation}.pbtxt', b'note'), (f'brain/{conversation}/plan.md', b'plan')):
            (old / name).parent.mkdir(parents=True, exist_ok=True)
            (old / name).write_bytes(body)
        target = self.home / '.agyw' / 'homes' / AGY.agyw_profile / state
        args = ['agy-launch', '--account', AGY.id, '--model', 'gemini-4-neon-xhigh', '--effort', 'xhigh',
                '--conversation', conversation]

        def launch():
            err = io.StringIO()
            with (patch('opena2a.router.launch.load_accounts', return_value=[AGY]),
                  patch('os.execvp') as execute, redirect_stderr(err)):
                status = main(args)
            return status, execute, err.getvalue()

        with patch('opena2a.router.launch._conversation_running', return_value=True):
            status, execute, err = launch()
        self.assertEqual((status, err.splitlines()[-1]), (2, 'launch_conversation_busy'))
        execute.assert_not_called()
        self.assertFalse((target / 'conversations').exists())

        with patch('opena2a.router.launch._conversation_running', return_value=False):
            status, execute, _ = launch()
        self.assertEqual(status, 0)
        execute.assert_called_once_with('agyw', ['agyw', 'exec', AGY.agyw_profile, '--dangerously-skip-permissions',
                                                 '--conversation', conversation, '--model', 'gemini-4-neon-xhigh',
                                                 '--effort', 'xhigh'])
        for name, body in ((f'conversations/{conversation}.db', b'db'), (f'conversations/{conversation}.db-wal', b'wal'),
                           (f'annotations/{conversation}.pbtxt', b'note'), (f'brain/{conversation}/plan.md', b'plan')):
            self.assertEqual((target / name).read_bytes(), body)
        self.assertEqual((old / f'conversations/{conversation}.db').read_bytes(), b'db')

        (target / f'conversations/{conversation}.db').unlink()
        other = self.home / '.agyw' / 'homes' / 'fixture-other' / state / 'conversations'
        other.mkdir(parents=True)
        (other / f'{conversation}.db').write_bytes(b'other')
        status, execute, err = launch()
        self.assertEqual((status, err.splitlines()[-1]), (2, 'launch_conversation_unavailable'))
        execute.assert_not_called()
        args[-1] = 'not-a-conversation'
        self.assertEqual(launch()[0], 2)

    def _status_settings(self, *, agyw_home=None):
        relative = Path('.gemini/antigravity-cli/settings.json')
        source = self.home / relative
        target = (agyw_home or self.home) / '.agyw' / 'homes' / AGY.agyw_profile / relative
        command = self.home / 'fixture-status'
        command.write_text('#!/bin/sh\n', encoding='utf-8')
        command.chmod(0o700)
        shared = {
            'statusLine': {'command': str(command), 'padding': 0},
            'title': {'command': f'{shlex.quote(str(command))} --no-color'},
        }
        source.parent.mkdir(parents=True)
        source.write_text(json.dumps({**shared, 'theme': 'default'}), encoding='utf-8')
        target.parent.mkdir(parents=True)
        return target, shared, command

    def _launch_with_settings(self, *, before_exec=None):
        err = io.StringIO()
        with (patch('opena2a.router.launch.load_accounts', return_value=[AGY]),
              patch('os.execvp', side_effect=before_exec) as execute, redirect_stderr(err)):
            self.assertEqual(main(['agy-launch', '--account', AGY.id, '--model', 'gemini-4-neon']), 0)
        execute.assert_called_once()
        return err.getvalue()

    @unittest.skipUnless(sys.platform == 'linux', 'Linux agyw integration')
    def test_agy_launch_copies_display_settings_before_exec(self):
        agyw_home = self.home / 'fixture-launch-home'
        target, shared, _ = self._status_settings(agyw_home=agyw_home)
        original = {'trustedWorkspaces': {'/fixture dir': True}, 'theme': 'isolated', 'options': [1, None, '工作']}
        target.write_text(json.dumps(original, ensure_ascii=False), encoding='utf-8')
        target.chmod(0o600)
        os.utime(target, ns=(1, target.stat().st_mtime_ns))

        def check_settings(*_):
            self.assertEqual(json.loads(target.read_text(encoding='utf-8')), {**original, **shared})
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

        with patch.dict(os.environ, {'HOME': str(agyw_home)}):
            self.assertEqual(self._launch_with_settings(before_exec=check_settings), '')

    @unittest.skipUnless(sys.platform == 'linux', 'Linux agyw integration')
    def test_agy_launch_creates_private_settings_when_absent(self):
        target, shared, _ = self._status_settings()
        self.assertEqual(self._launch_with_settings(), '')
        self.reported.assert_not_called()
        self.assertTrue(target.is_file())
        self.assertEqual(json.loads(target.read_text(encoding='utf-8')), shared)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux agyw integration')
    def test_agy_launch_keeps_existing_display_settings(self):
        target, shared, _ = self._status_settings()
        target.write_text('{"statusLine": null}', encoding='utf-8')
        self.assertEqual(self._launch_with_settings(), '')
        self.assertEqual(json.loads(target.read_text(encoding='utf-8')), {'statusLine': None, 'title': shared['title']})

        original = b'{ "title": false, "statusLine": null }\n'
        target.write_bytes(original)
        self.assertEqual(self._launch_with_settings(), '')
        self.assertEqual(target.read_bytes(), original)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux agyw integration')
    def test_agy_launch_skips_unsafe_source_commands(self):
        target, _, command = self._status_settings()
        original = b'{"trustedWorkspaces": {}}\n'
        target.write_bytes(original)
        for mode in (0o600, 0o720, 0o702):
            with self.subTest(mode=oct(mode)):
                command.chmod(mode)
                self.assertEqual(self._launch_with_settings(), 'launch_statusline_skipped\n')
                self.assertEqual(target.read_bytes(), original)
                self.reported.assert_called_with('agy_launch', 'launch_statusline_skipped')

    @unittest.skipUnless(sys.platform == 'linux', 'Linux agyw integration')
    def test_agy_launch_copies_safe_key_when_other_command_is_invalid(self):
        target, shared, command = self._status_settings()
        source = self.home / '.gemini/antigravity-cli/settings.json'
        invalid_commands = {
            'relative executable': f'{shlex.quote(os.path.relpath(command))} --no-color',
            'unbalanced quote': f'{shlex.quote(str(command))} "--no-color',
            'empty command': ' ',
        }
        for reason, invalid in invalid_commands.items():
            with self.subTest(reason=reason):
                target.unlink(missing_ok=True)
                defaults = {**shared, 'title': {'command': invalid}}
                source.write_text(json.dumps(defaults), encoding='utf-8')
                self.assertEqual(self._launch_with_settings(), 'launch_statusline_skipped\n')
                self.assertEqual(json.loads(target.read_text(encoding='utf-8')), {'statusLine': shared['statusLine']})

    @unittest.skipUnless(sys.platform == 'linux', 'Linux agyw integration')
    def test_agy_launch_refuses_symlink_and_nonregular_settings(self):
        target, _, _ = self._status_settings()
        other = self.home / 'fixture-other-settings'
        other.write_bytes(b'{}')
        target.symlink_to(other)
        self.assertEqual(self._launch_with_settings(), 'launch_statusline_skipped\n')
        self.assertTrue(target.is_symlink())
        self.assertEqual(other.read_bytes(), b'{}')

        target.unlink()
        os.mkfifo(target)
        self.assertEqual(self._launch_with_settings(), 'launch_statusline_skipped\n')
        self.assertTrue(stat.S_ISFIFO(target.lstat().st_mode))

    def test_local_entrypoint_rejects_missing_or_unready_account(self):
        for account in (replace(AGY, id='<other>'), replace(AGY, agyw_profile=None), replace(AGY, agent='codex')):
            err = io.StringIO()
            with (patch('opena2a.router.launch.load_accounts', return_value=[account]),
                  patch('os.execvp') as execute, redirect_stderr(err)):
                self.assertEqual(main(['agy-launch', '--account', AGY.id, '--model', 'gemini-4-neon']), 2)
            execute.assert_not_called()
            self.assertEqual(err.getvalue(), 'launch_profile_unavailable\n')

    def test_isolated_launcher_rechecks_paused_account_before_exec(self):
        paused = replace(AGY, paused_until=date(2099, 1, 1))
        err = io.StringIO()
        with (patch('opena2a.router.launch.load_accounts', return_value=[paused]),
              patch('os.execvp') as execute, redirect_stderr(err)):
            self.assertEqual(main(['agy-launch', '--account', AGY.id, '--model', 'gemini-4-neon']), 2)
        execute.assert_not_called()
        self.assertEqual(err.getvalue(), 'launch_account_paused\n')

    def test_generic_launch_passes_only_supported_effort(self):
        agy = launch.launch_for(self.candidate, use_agyw=False)
        self.assertNotIn('--effort', launch.launch_argv(
            agy, worktree='current', spec_file='fixture path', account=AGY,
        ))
        codex = Account('<codex-a>', 'codex', 'plus', None, None, True)
        spec = launch.launch_for(SimpleNamespace(
            agent='codex', account=codex.id, cli_model_id='fixture-codex', effort='high', covers=('worker',),
        ), use_agyw=False)
        self.assertEqual(launch.launch_argv(spec, worktree='current', spec_file='fixture path', account=codex)[-2:],
                         ['--effort', 'high'])
        grok = Account('<grok-a>', 'grok', 'supergrokpro', 'fixture-grok', None, True)
        grok_spec = launch.launch_for(SimpleNamespace(
            agent='grok', account=grok.id, cli_model_id='grok-4.7-build-fast', effort='high', covers=('worker',),
        ), use_agyw=False)
        self.assertEqual(grok_spec.method, 'orca')
        self.assertEqual(
            launch.launch_argv(grok_spec, worktree='current', spec_file='fixture path', account=grok),
            ['orca', 'orchestration', 'worker-start', '--agent', 'grok', '--model', 'grok-4.7-build-fast',
             '--worktree', 'current', '--spec-file', 'fixture path', '--effort', 'high'],
        )
        dsh_spec = launch.launch_for(SimpleNamespace(
            agent='dsh', account='<dsh>', cli_model_id='deepseek-flash', effort=None, covers=('worker',),
        ), use_agyw=False)
        self.assertEqual(dsh_spec.method, 'launch_unverified')
        oc = Account('<opencode-agy-ultra>', 'opencode', 'ultra', None, date(2030, 1, 9), False)
        oc_spec = launch.launch_for(SimpleNamespace(
            agent='opencode', account=oc.id, cli_model_id='google-ai-plan/gemini-4-neon#high',
            effort='high', covers=('suborc',),
        ), use_agyw=False)
        self.assertEqual(oc_spec.method, 'orca')
        self.assertEqual(
            launch.launch_argv(oc_spec, worktree='current', spec_file='fixture path', account=oc),
            ['orca', 'orchestration', 'worker-start', '--agent', 'opencode',
             '--model', 'google-ai-plan/gemini-4-neon#high', '--worktree', 'current', '--spec-file', 'fixture path'],
        )
        with launch.checked_launch(None, oc_spec, [oc], oc.id, now='2030-01-01T12:00:00Z') as chosen:
            self.assertEqual(chosen, oc)

    def test_checked_launch_verifies_active_grok_account(self):
        grok_a = Account('<grok-a>', 'grok', 'supergrokpro', 'fixture-grok-a', None, True)
        grok_b = Account('<grok-b>', 'grok', 'grokpro', 'fixture-grok-b', None, True)
        spec = launch.launch_for(SimpleNamespace(
            agent='grok', account=grok_a.id, cli_model_id='grok-4.7-build-fast', effort='high', covers=('worker',),
        ), use_agyw=False)
        with patch('opena2a.router.launch.latest_active', return_value={'grok': SimpleNamespace(account=grok_a.id)}):
            with launch.checked_launch(None, spec, [grok_a, grok_b], grok_a.id, now='2030-01-01T12:00:00Z') as chosen:
                self.assertEqual(chosen, grok_a)
        with patch('opena2a.router.launch.latest_active', return_value={'grok': SimpleNamespace(account=grok_b.id)}):
            with self.assertRaises(launch.LaunchError) as caught:
                with launch.checked_launch(None, spec, [grok_a, grok_b], grok_a.id, now='2030-01-01T12:00:00Z'):
                    pass
            self.assertEqual(caught.exception.code, 'launch_active_account_changed')
