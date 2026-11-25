import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from opena2a import installer_ui

ROOT = Path(__file__).resolve().parents[1]
PROBE = {
    'tools': {
        'orca': {'installed': False, 'reusable': False},
        'claude': {'installed': True, 'reusable': True},
        'codex': {'installed': True, 'reusable': True},
        'agy': {'installed': True, 'reusable': True},
        'grok-switch': {'installed': True, 'reusable': True},
    },
}


class SetupControllerTests(unittest.TestCase):
    def setUp(self):
        self.commands = []

    def runner(self, command, *, log=None):
        self.commands.append(command)
        payload = PROBE if '--probe' in command else {'verification': {'config': 'ok'}}
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), '')

    def invoke(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = installer_ui.main(args, runner=self.runner)
        return code, json.loads(output.getvalue())

    def test_build_install_plan_translates_choices_to_setup_flags(self):
        plan = installer_ui.build_install_plan(
            init_config=False, register_mcp=True, install_service=True,
            bundle=Path('my bundle.zip'), dry_run=True,
        )
        self.assertEqual(
            plan,
            ['setup', '--apply', '--json', '--non-interactive', '--no-init-config',
             '--register-mcp', '--install-service', '--bundle', 'my bundle.zip', '--dry-run'],
        )

    def test_probe_summary_reports_reusable_and_optional_tools(self):
        summary = installer_ui.format_probe_summary(PROBE)
        self.assertIn('Orca', summary)
        self.assertIn('Orca  未安装（可选）', summary)
        self.assertIn('Antigravity  已安装并复用', summary)
        self.assertIn('grok-switch  已安装并复用', summary)
        for name in ('agentsview', 'Claude', 'Codex', 'Antigravity', 'Grok', 'DSH', 'grok-switch'):
            self.assertIn(name, summary)
        self.assertIn('Web', summary)
        self.assertIn('MCP', summary)

    def test_cli_and_controller_share_the_setup_commands(self):
        code, result = self.invoke('--cli', '--non-interactive', '--register-mcp', '--json')
        self.assertEqual(code, 0)
        self.assertEqual(result['probe'], PROBE)
        self.assertEqual(result['apply']['verification'], {'config': 'ok'})
        prefix = [sys.executable, '-m', 'opena2a']
        self.assertEqual(self.commands, [
            [*prefix, 'setup', '--probe', '--json'],
            [*prefix, 'setup', '--apply', '--json', '--non-interactive', '--register-mcp'],
        ])

    def test_dry_run_is_forwarded_to_the_setup_engine(self):
        code, _ = self.invoke('--dry-run', '--json')
        self.assertEqual(code, 0)
        self.assertIn('--dry-run', self.commands[-1])

    def test_probe_failure_prevents_apply(self):
        def runner(command, *, log=None):
            self.commands.append(command)
            return subprocess.CompletedProcess(command, 2, '', 'probe failed')

        code, result = installer_ui.run_setup_cli(runner=runner)
        self.assertEqual(code, 2)
        self.assertEqual(result['error'], 'probe failed')
        self.assertEqual(len(self.commands), 1)

    def test_apply_failure_preserves_engine_status_and_verification(self):
        def runner(command, *, log=None):
            if '--probe' in command:
                return self.runner(command, log=log)
            payload = {'verification': {'service': 'failed'}}
            return subprocess.CompletedProcess(command, 1, json.dumps(payload), 'service failed')

        code, result = installer_ui.run_setup_cli(runner=runner)
        self.assertEqual(code, 1)
        self.assertEqual(result['error'], 'service failed')
        self.assertEqual(result['apply']['verification'], {'service': 'failed'})

    def test_structured_engine_error_has_a_displayable_message(self):
        payload = {'error': {'code': 'mcp_config_invalid'}}

        def runner(command, *, log=None):
            if '--probe' in command:
                return self.runner(command, log=log)
            return subprocess.CompletedProcess(command, 2, json.dumps(payload), '')

        code, result = installer_ui.run_setup_cli(runner=runner)
        self.assertEqual(code, 2)
        self.assertEqual(result['error'], 'mcp_config_invalid')
        self.assertEqual(result['apply'], payload)

    def test_missing_tkinter_falls_back_to_cli(self):
        errors = io.StringIO()
        output = io.StringIO()
        with patch.dict(sys.modules, {'tkinter': None}), \
                contextlib.redirect_stderr(errors), contextlib.redirect_stdout(output):
            code = installer_ui.main([], runner=self.runner)
        self.assertEqual(code, 0)
        self.assertIn('CLI', errors.getvalue())
        self.assertEqual(len(self.commands), 2)

    def test_module_import_does_not_require_tkinter(self):
        subprocess.run(
            [sys.executable, '-c',
             'import sys; sys.modules["tkinter"] = None; import opena2a.installer_ui'],
            cwd=ROOT, check=True, capture_output=True, text=True,
        )

    def test_subprocess_collects_json_and_forwards_progress_lines(self):
        log = []
        process = installer_ui._run_process(
            [sys.executable, '-c', 'import sys; print("working", file=sys.stderr); print("{}")'],
            log=log.append,
        )
        self.assertEqual(log, ['working'])
        self.assertEqual(json.loads(process.stdout), {})
        self.assertEqual(process.returncode, 0)


class DistributionTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('bash'), 'bash is required for Unix installer syntax checks')
    def test_unix_shell_syntax(self):
        for platform in ('linux', 'macos'):
            with self.subTest(platform=platform):
                subprocess.run(['bash', '-n', f'packaging/{platform}/install.sh'], cwd=ROOT, check=True)

    @unittest.skipUnless(os.name == 'posix' and shutil.which('bash'), 'requires Unix bash')
    def test_unix_dry_run_previews_install_and_setup_in_both_wrappers(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            uv = work / 'uv'
            uv.write_text('#!/bin/sh\n[ "$*" = "tool dir --bin" ] || exit 2\nprintf "%s\\n" "$TEST_BIN"\n', encoding='utf-8')
            uv.chmod(0o755)
            wheel = work / 'release files' / 'opena2a-1.0-py3-none-any.whl'
            wheel.parent.mkdir()
            wheel.touch()
            env = {**os.environ, 'PATH': str(work) + os.pathsep + os.environ['PATH'],
                   'TEST_BIN': str(work / 'missing-bin')}
            for platform in ('linux', 'macos'):
                with self.subTest(platform=platform):
                    result = subprocess.run(
                        ['bash', f'packaging/{platform}/install.sh', '--wheel', str(wheel),
                         '--non-interactive', '--register-mcp', '--install-service', '--dry-run'],
                        cwd=ROOT, env=env, text=True, capture_output=True, check=True,
                    )
                    self.assertIn('uv tool install', result.stdout)
                    self.assertIn('setup --apply --non-interactive --register-mcp --install-service', result.stdout)
            self.assertFalse((work / 'missing-bin').exists())

    def test_launch_agents_are_valid_and_use_distinct_labels(self):
        directory = ROOT / 'opena2a' / 'data' / 'launchd'
        for service in ('daemon', 'web'):
            with self.subTest(service=service):
                label = f'ai.jarvan.opena2a.{service}'
                plist = plistlib.loads((directory / f'{label}.plist').read_bytes())
                self.assertEqual(plist['Label'], label)
                self.assertEqual(plist['ProgramArguments'][0], '__OPENA2A_EXECUTABLE__')
                self.assertTrue(plist['RunAtLoad'])
                self.assertIs(plist['KeepAlive']['SuccessfulExit'], False)

    def test_windows_distribution_entry_points(self):
        directory = ROOT / 'packaging' / 'windows'
        powershell = (directory / 'install.ps1').read_text(encoding='utf-8')
        for option in ('WheelPath', 'SourcePath', 'Gui', 'NonInteractive', 'RegisterMcp',
                       'InstallService', 'BundlePath', 'DryRun'):
            self.assertIn(f'${option}', powershell)
        self.assertIn('opena2a.installer_ui', powershell)
        self.assertIn('OpenA2A Setup Wizard.lnk', powershell)
        inno = (directory / 'opena2a.iss').read_text(encoding='utf-8')
        for entry in ('[Setup]', '[Files]', '[Run]', 'WheelPath', 'install.ps1', 'README.md',
                      'WizardSilent', '-NonInteractive', 'postinstall', 'skipifsilent'):
            self.assertIn(entry, inno)


if __name__ == '__main__':
    unittest.main()
