from dataclasses import replace
from contextlib import redirect_stderr
from datetime import date
import io
from pathlib import Path
import shlex
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.quota.accounts import Account

from opena2a.router import launch


AGY = Account('<agy-a>', 'antigravity', 'ultra', 'fixture-account-source', None, True, 'Test_Profile-23')


class LaunchTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch('opena2a.ops.agy_switch_host.default_home', return_value=home))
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
        with patch('opena2a.router.launch.load_accounts', return_value=[AGY]), patch('os.execvp') as execute:
            self.assertEqual(main(['agy-launch', '--account', AGY.id, '--model', 'fixture model-high',
                                   '--effort', 'high']), 0)
        execute.assert_called_once_with('agyw', ['agyw', 'exec', AGY.agyw_profile,
            '--dangerously-skip-permissions', '--model', 'fixture model-high', '--effort', 'high'])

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
