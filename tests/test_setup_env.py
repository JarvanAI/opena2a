import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.bundle import export_bundle
from opena2a.daemon.service import load_daemon_config
from opena2a.directory import load_config
from opena2a.setup_env import SetupError, apply_setup, probe_environment


class SetupTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.config = self.home / '.config' / 'opena2a'
        self.data = self.home / '.local' / 'share' / 'opena2a'
        self.env = patch.dict(os.environ)
        self.env.start()
        self.addCleanup(self.env.stop)
        for var in ('OPENA2A_CONFIG_DIR', 'OPENA2A_DATA_DIR'):
            os.environ.pop(var, None)
        os.environ['APPDATA'] = str(self.home / 'AppData' / 'Roaming')
        self.executable = str(self.home / "some user's %PATH% $ tools" / 'opena2a')
        self.options = {'home': self.home, 'which': {'opena2a': self.executable}.get}
        self.claude = self.home / '.claude.json'
        self.codex = self.home / '.codex' / 'config.toml'
        self.agy = self.home / '.gemini' / 'config' / 'mcp_config.json'
        self.isolated_agy = self.home / '.agyw' / 'homes' / 'example' / '.gemini' / 'config' / 'mcp_config.json'

    def write(self, path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')

    def assert_mode(self, path, mode):
        if os.name == 'posix':
            self.assertEqual(path.stat().st_mode & 0o777, mode)

    def test_probe_resolves_tools_and_discovers_existing_configs_read_only(self):
        self.write(self.config / 'accounts.toml', '')
        self.write(self.codex, '')
        self.write(self.isolated_agy, '{}')
        found = {'uv': '/opt/bin/uv', 'orca-ide': '/opt/bin/orca-ide', 'codex': '/opt/bin/codex'}
        result = probe_environment(home=self.home, which=found.get, platform='linux')
        tools = result['tools']
        self.assertEqual(set(tools), {'python', 'uv', 'orca', 'agentsview', 'claude', 'codex', 'agy',
                                      'grok', 'cursor-agent', 'dsh', 'codex-auth', 'agy-auth', 'grok-switch', 'agyw',
                                      'node'})
        self.assertEqual(tools['python']['tier'], 'required')
        self.assertEqual(tools['python']['version'], '.'.join(map(str, sys.version_info[:3])))
        self.assertEqual(tools['orca']['tier'], 'orchestration')
        self.assertEqual(tools['agyw']['tier'], 'linux_only')
        for name in ('uv', 'orca', 'codex'):
            self.assertTrue(tools[name]['installed'])
            self.assertTrue(tools[name]['reusable'])
            self.assertEqual(tools[name]['path'], found['orca-ide' if name == 'orca' else name])
        self.assertEqual(tools['agentsview']['tier'], 'optional')
        self.assertIsNone(tools['agentsview']['path'])
        self.assertFalse(tools['agentsview']['reusable'])
        self.assertEqual(result['config_files'], {'accounts.toml': str(self.config / 'accounts.toml')})
        self.assertEqual(result['mcp_configs'], {'claude': [], 'codex': [str(self.codex)], 'grok': [],
                                                 'antigravity': [str(self.isolated_agy)]})
        self.assertFalse(self.data.exists())
        self.assertFalse(self.claude.exists())

    def test_missing_orca_keeps_standalone_setup_available(self):
        for platform in ('linux', 'win32', 'darwin'):
            with self.subTest(platform=platform):
                result = probe_environment(**self.options, platform=platform)
                orca = result['tools']['orca']
                self.assertFalse(orca['installed'])
                for capability in ('routing', 'quota', 'cost', 'session', 'mcp', 'web', 'standalone'):
                    self.assertIn(capability, orca['impact'].lower())

    def test_orca_alias_and_linux_screen_reader(self):
        for platform, path, installed in (
            ('linux', '/opt/bin/orca', True), ('darwin', '/opt/bin/orca', True),
            ('linux', '/usr/bin/orca', False), ('win32', r'C:\Tools\orca.exe', True),
        ):
            with self.subTest(platform=platform, path=path):
                result = probe_environment(home=self.home, which={'orca': path}.get, platform=platform)
                self.assertEqual(result['tools']['orca']['installed'], installed)
                self.assertEqual(result['tools']['orca']['path'], path if installed else None)

    def test_apply_is_idempotent_and_refreshes_environment(self):
        apply_setup(**self.options, platform='linux')
        for root in (self.config, self.data):
            self.assert_mode(root, 0o700)
        accounts = self.config / 'accounts.toml'
        directory = self.config / 'ao-directory.json'
        daemon = self.config / 'daemon.toml'
        environment = self.config / 'environment.toml'
        for path in (accounts, directory, daemon, environment):
            self.assert_mode(path, 0o600)
        self.assertIn('account', tomllib.loads(accounts.read_text(encoding='utf-8')))
        self.assertEqual(load_daemon_config(daemon).environment, 'local')
        config = load_config(directory)
        self.assertEqual(config['schema_version'], 2)
        self.assertEqual(config['sources'][0]['db'],
                         str(self.data / 'registry' / 'scope-local' / 'scope-default.sqlite3'))
        accounts.write_text('# Existing private settings', encoding='utf-8')
        original = {path: path.read_bytes() for path in (accounts, directory, daemon)}
        found = {'codex': str(self.home / 'installed' / 'codex')}
        result = apply_setup(home=self.home, which=found.get, platform='darwin')
        self.assertTrue(result['applied'])
        self.assertEqual(original, {path: path.read_bytes() for path in original})
        saved = tomllib.loads(environment.read_text(encoding='utf-8'))
        self.assertEqual(saved['platform'], 'darwin')
        self.assertEqual(saved['tools']['codex']['path'], found['codex'])
        self.assertTrue(saved['tools']['codex']['reusable'])

    def test_setup_respects_config_and_data_overrides(self):
        config = self.home / 'custom-config'
        data = self.home / 'custom-data'
        os.environ.update(OPENA2A_CONFIG_DIR=str(config), OPENA2A_DATA_DIR=str(data))
        apply_setup(**self.options)
        source, = load_config(config / 'ao-directory.json')['sources']
        self.assertEqual(Path(source['db']).parents[2], data)
        self.assertTrue(data.is_dir())
        self.assertFalse(self.config.exists())

    def test_no_init_config_still_registers_mcp_and_generates_services(self):
        result = apply_setup(**self.options, init_config=False, register_mcp=True,
                             install_service=True, platform='win32')
        self.assertTrue(result['applied'])
        self.assertEqual([path.name for path in self.config.iterdir()], ['environment.toml'])
        self.assertTrue(self.claude.is_file())
        self.assertEqual(len(result['service']['files']), 2)
        self.assertTrue(all(Path(path).is_file() for path in result['service']['files']))

    def test_cli_bundle_previews_and_imports_before_starter_templates(self):
        source = self.home / 'old-config'
        portable_accounts = '# Migrated account settings\n'
        self.write(source / 'accounts.toml', portable_accounts)
        archive = self.home / 'migration.zip'
        export_bundle(archive, config_root=source, data_root=self.home / 'old-data')

        env = {'OPENA2A_CONFIG_DIR': str(self.config), 'OPENA2A_DATA_DIR': str(self.data)}
        command = ['setup', '--apply', '--bundle', str(archive), '--json']
        accounts = self.config / 'accounts.toml'
        with patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main([*command, '--dry-run']), 0)
            preview = json.loads(output.getvalue())
        self.assertEqual(preview['bundle']['mode'], 'dry-run')
        self.assertEqual(preview['would_write'].count(str(accounts)), 1)
        self.assertIn(str(self.config / 'daemon.toml'), preview['would_write'])
        self.assertFalse(self.config.exists())
        self.assertFalse(self.data.exists())

        with patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main([*command, '--no-init-config']), 0)
            result = json.loads(output.getvalue())
        self.assertTrue(result['bundle']['applied'])
        self.assertEqual(accounts.read_text(encoding='utf-8'), portable_accounts)
        self.assertFalse((self.config / 'daemon.toml').exists())
        self.assertTrue((self.config / 'environment.toml').is_file())
        self.assertTrue((self.config / 'ao-directory.json').is_file())

    def test_bundle_is_applied_before_missing_defaults_are_created(self):
        source = self.home / 'old-config'
        self.write(source / 'accounts.toml', '# Migrated account settings')
        archive = self.home / 'migration.tar.gz'
        export_bundle(archive, config_root=source, data_root=self.home / 'old-data')

        result = apply_setup(**self.options, bundle_path=archive)
        self.assertEqual((self.config / 'accounts.toml').read_text(encoding='utf-8'), '# Migrated account settings')
        self.assertTrue((self.config / 'daemon.toml').is_file())
        self.assertTrue(result['bundle']['applied'])

    def test_invalid_bundle_leaves_setup_roots_untouched(self):
        archive = self.home / 'invalid.tar.gz'
        self.write(archive, 'Not an archive')
        with self.assertRaises(SetupError) as raised:
            apply_setup(**self.options, bundle_path=archive)
        self.assertEqual(raised.exception.code, 'archive_unreadable')
        self.assertFalse(self.config.exists())
        self.assertFalse(self.data.exists())

    def test_dry_run_leaves_files_untouched(self):
        self.write(self.claude, '{"mcpServers":{}}')
        result = apply_setup(**self.options, register_mcp=True, install_service=True,
                             platform='win32', dry_run=True)
        self.assertFalse(result['applied'])
        self.assertIn(str(self.claude), result['would_write'])
        self.assertIn(str(self.data / 'service' / 'start-opena2a.ps1'), result['would_write'])
        self.assertEqual(self.claude.read_text(encoding='utf-8'), '{"mcpServers":{}}')
        self.assertFalse(self.config.exists())
        self.assertFalse(self.data.exists())
        self.assertEqual(list(self.home.glob('*.bak-*')), [])

    def test_register_mcp_preserves_existing_servers_and_makes_private_backups(self):
        json_text = '{"mcpServers":{"codegraph":{"command":"other","args":["preserve"]}},"outside":true}'
        toml_text = '# preserve this comment\n[mcp_servers.codegraph]\ncommand = "other"\nargs = ["preserve"]\n'
        for target in (self.claude, self.agy, self.isolated_agy):
            self.write(target, json_text)
        self.write(self.codex, toml_text)
        apply_setup(**self.options, register_mcp=True)
        for target in (self.claude, self.codex, self.agy, self.isolated_agy):
            original = toml_text if target == self.codex else json_text
            backup, = target.parent.glob(target.name + '.bak-*')
            self.assertEqual(backup.read_text(encoding='utf-8'), original)
            self.assert_mode(backup, 0o600)
            self.assert_mode(target, 0o600)
            content = target.read_text(encoding='utf-8')
            if target == self.codex:
                self.assertTrue(content.startswith(toml_text))
                servers = tomllib.loads(content)['mcp_servers']
            else:
                decoded = json.loads(content)
                self.assertTrue(decoded['outside'])
                servers = decoded['mcpServers']
            self.assertEqual(servers['codegraph'], {'command': 'other', 'args': ['preserve']})
            self.assertEqual(servers['opena2a'], {'command': self.executable, 'args': ['mcp', '--serve']})
        apply_setup(**self.options, register_mcp=True)
        for target in (self.claude, self.codex, self.agy, self.isolated_agy):
            self.assertEqual(len(list(target.parent.glob(target.name + '.bak-*'))), 1)

    def test_register_mcp_creates_in_existing_directories_only(self):
        self.codex.parent.mkdir()
        self.isolated_agy.parent.mkdir(parents=True)
        apply_setup(home=self.home, which=lambda _: None, register_mcp=True)
        exist = [self.claude, self.codex, self.isolated_agy]
        for path in exist:
            self.assertTrue(path.is_file())
            self.assertEqual(list(path.parent.glob(path.name + '.bak-*')), [])
        self.assertFalse(self.agy.parent.exists())
        registration = json.loads(self.claude.read_text(encoding='utf-8'))['mcpServers']['opena2a']
        self.assertEqual(registration, {'command': sys.executable, 'args': ['-m', 'opena2a', 'mcp', '--serve']})

    def test_register_mcp_updates_inline_toml_server_and_preserves_settings(self):
        self.write(self.codex, 'mcp_servers = {openA2A = {command = "other"}, opena2a = {command = "old", enabled = true}}\n')
        apply_setup(**self.options, register_mcp=True)
        servers = tomllib.loads(self.codex.read_text(encoding='utf-8'))['mcp_servers']
        self.assertEqual(servers['openA2A'], {'command': 'other'})
        self.assertEqual(servers['opena2a'], {'command': self.executable, 'args': ['mcp', '--serve'],
                                             'enabled': True})

    def test_invalid_client_config_causes_no_edits_or_secret_output(self):
        self.write(self.claude, '{}')
        invalid = 'unknown syntax with private information'
        self.write(self.codex, invalid)
        with self.assertRaises(SetupError) as raised:
            apply_setup(**self.options, register_mcp=True)
        self.assertEqual(raised.exception.code, 'mcp_config_invalid')
        self.assertNotIn(invalid, str(raised.exception))
        self.assertEqual(self.codex.read_text(encoding='utf-8'), invalid)
        self.assertEqual(self.claude.read_text(encoding='utf-8'), '{}')
        self.assertFalse(self.config.exists())

    def test_register_mcp_accepts_empty_antigravity_config(self):
        self.write(self.agy, '')
        result = apply_setup(**self.options, register_mcp=True)
        self.assertTrue(result['applied'])
        written = json.loads(self.agy.read_text(encoding='utf-8'))
        self.assertEqual(written['mcpServers']['opena2a']['args'], ['mcp', '--serve'])

    def test_register_mcp_refuses_duplicate_json_keys(self):
        invalid = '{"mcpServers":{"codegraph":{}},"mcpServers":{}}'
        self.write(self.claude, invalid)
        with self.assertRaises(SetupError) as raised:
            apply_setup(**self.options, register_mcp=True)
        self.assertEqual(raised.exception.code, 'mcp_config_invalid')
        self.assertEqual(self.claude.read_text(encoding='utf-8'), invalid)
        self.assertFalse(self.config.exists())

    def test_windows_service_supports_custom_web_port(self):
        result = apply_setup(**self.options, install_service=True, web_port=48765, platform='win32')
        launch = (self.data / 'service' / 'start-opena2a.ps1').read_text(encoding='utf-8-sig')
        self.assertIn("'--port', '48765', '--no-open'", launch)
        self.assertEqual(result['service']['status'], 'available')
        with self.assertRaises(SetupError) as raised:
            apply_setup(**self.options, install_service=True, web_port=70000, platform='win32')
        self.assertEqual(raised.exception.code, 'invalid_web_port')

    def test_linux_service_generates_both_units_without_dbus(self):
        systemd = self.home / '.config' / 'systemd' / 'user'
        systemd.mkdir(parents=True)
        result = apply_setup(**self.options, install_service=True, platform='linux')
        daemon = (systemd / 'opena2a.service').read_text(encoding='utf-8')
        web = (systemd / 'opena2a-web.service').read_text(encoding='utf-8')
        executable = json.dumps(self.executable.replace('%', '%%'), ensure_ascii=False)
        self.assertIn(f'ExecStart=:env -- {executable} "daemon"', daemon)
        self.assertIn(executable, web)
        self.assertIn('daemon', daemon)
        self.assertIn(json.dumps(str(self.config / 'ao-directory.json'), ensure_ascii=False), web)
        self.assertIn('--no-open', web)
        self.assertIn('systemctl --user enable --now opena2a.service opena2a-web.service',
                      result['service']['next_steps'])

    def test_windows_service_scripts_schedule_daemon_and_web(self):
        executable = r"C:\Users\An example user\opena2a.exe"
        which = {'opena2a': executable, 'codex': r'C:\Tools\codex.exe'}.get
        result = apply_setup(home=self.home, which=which, install_service=True, platform='win32')
        root = self.data / 'service'
        launch = (root / 'start-opena2a.ps1').read_text(encoding='utf-8-sig')
        register = (root / 'register-tasks.ps1').read_text(encoding='utf-8-sig')
        self.assertIn(f"$DaemonExe = '{executable}'", launch)
        self.assertIn("$DaemonArgs = @('daemon')", launch)
        self.assertIn("'--no-open'", launch)
        self.assertIn('CreateNoWindow = $true', launch)
        self.assertIn('JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE', launch)
        self.assertIn('AssignProcessToJobObject', launch)
        self.assertIn('GetCurrentProcess().Handle', launch)
        self.assertIn("\n'@ -ErrorAction Stop", launch)
        self.assertIn('supervisor.log', launch)
        self.assertIn("ValidateSet('All', 'Daemon', 'Web')", launch)
        self.assertIn(r"System32\conhost.exe", register)
        self.assertIn(r"System32\taskkill.exe", register)
        self.assertIn('--headless "{0}"', register)
        self.assertIn('-File "{1}" -Mode All', register)
        self.assertIn('-ExecutionTimeLimit (New-TimeSpan -Seconds 0)', register)
        self.assertIn('-RestartCount 3', register)
        self.assertIn("-TaskName 'OpenA2A'", register)
        self.assertIn("('OpenA2A-Daemon', 'OpenA2A-Web', 'OpenA2A')", register)
        self.assertIn('Unregister-ScheduledTask', register)
        self.assertIn('taskkill.exe', register)
        self.assertIn('/T /F', register)
        self.assertEqual(register.count('Register-ScheduledTask '), 1)
        self.assertEqual(result['tools']['codex']['path'], which('codex'))
        self.assertEqual(len(result['service']['files']), 2)

    def test_mac_service_plists_have_correct_argument_arrays(self):
        launchagents = self.home / 'Library' / 'LaunchAgents'
        apply_setup(**self.options, install_service=True, platform='darwin', service_dir=launchagents)
        plists = {v['Label']: v for p in launchagents.glob('*.plist')
                  for v in [plistlib.loads(p.read_bytes())]}
        self.assertEqual(plists['opena2a']['ProgramArguments'], [self.executable, 'daemon'])
        self.assertEqual(plists['opena2a-web']['ProgramArguments'],
                         [self.executable, '--config', str(self.config / 'ao-directory.json'), '--no-open'])
        self.assertTrue(plists['opena2a']['RunAtLoad'])

    def test_cli_defaults_to_probe_and_accepts_noninteractive_apply(self):
        env = {'OPENA2A_CONFIG_DIR': str(self.config), 'OPENA2A_DATA_DIR': str(self.data)}
        with patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(['setup', '--register-mcp', '--install-service', '--json']), 0)
            self.assertEqual(json.loads(output.getvalue())['mode'], 'probe')
            self.assertFalse(self.config.exists())
        with patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(['setup', '--apply', '--non-interactive', '--dry-run', '--json']), 0)
            self.assertEqual(json.loads(output.getvalue())['mode'], 'dry-run')
        self.assertFalse(self.config.exists())


if __name__ == '__main__':
    unittest.main()
