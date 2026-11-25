from contextlib import closing, redirect_stderr, redirect_stdout
import errno
from io import StringIO
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

import opena2a
from opena2a import cli_agy, cli_daemon, paths, runner, store, strategy_config, strategy_review
from opena2a.daemon import delivery, service
from opena2a.quota import deepseek
from opena2a.registry import AgentRegistry, collect


class PlatformTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / 'home'
        self.env = self.enterContext(patch.dict(os.environ))
        for name in ('OPENA2A_CONFIG_DIR', 'OPENA2A_DATA_DIR', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME',
                     'APPDATA', 'LOCALAPPDATA', 'ORCA_CLI_COMMAND'):
            self.env.pop(name, None)
        self.enterContext(patch.object(Path, 'home', return_value=self.home))

    def test_native_paths_and_precedence(self):
        roaming, local = self.root / 'roaming', self.root / 'local'
        xdg_config, xdg_data = self.root / 'xdg-config', self.root / 'xdg-data'
        self.env.update(APPDATA=str(roaming), LOCALAPPDATA=str(local),
                        XDG_CONFIG_HOME=str(xdg_config), XDG_DATA_HOME=str(xdg_data))
        support = self.home / 'Library' / 'Application Support' / 'opena2a'
        cases = {
            'win32': (roaming / 'opena2a', local / 'opena2a'),
            'darwin': (support / 'config', support / 'data'),
            'linux': (xdg_config / 'opena2a', xdg_data / 'opena2a'),
        }
        for platform, expected in cases.items():
            with self.subTest(platform=platform), patch.object(sys, 'platform', platform):
                self.assertEqual((paths.config_dir(), paths.data_dir()), expected)
                with patch.dict(os.environ, OPENA2A_CONFIG_DIR=str(local), OPENA2A_DATA_DIR=str(roaming)):
                    with paths.use_path_home(self.root):
                        self.assertEqual((paths.config_dir(), paths.data_dir()), (local, roaming))
        with patch.object(sys, 'platform', 'linux'), paths.use_path_home(self.root):
            self.assertEqual(paths.config_dir(), self.root / '.config' / 'opena2a')
            self.assertEqual(paths.data_dir(), self.root / '.local' / 'share' / 'opena2a')

    def test_windows_fallback_and_linux_ignores_relative_xdg(self):
        self.env.update(APPDATA='', LOCALAPPDATA='', XDG_CONFIG_HOME='relative', XDG_DATA_HOME='relative')
        with patch.object(sys, 'platform', 'win32'):
            self.assertEqual(paths.config_dir(), self.home / 'AppData' / 'Roaming' / 'opena2a')
            self.assertEqual(paths.data_dir(), self.home / 'AppData' / 'Local' / 'opena2a')
        with patch.object(sys, 'platform', 'linux'):
            self.assertEqual(paths.config_dir(), self.home / '.config' / 'opena2a')
            self.assertEqual(paths.data_dir(), self.home / '.local' / 'share' / 'opena2a')

    def test_private_helpers_preserve_posix_checks_and_windows_type_checks(self):
        from opena2a import platform_compat as compat

        folder = SimpleNamespace(st_uid=7, st_mode=stat.S_IFDIR | 0o700)
        foreign_file = SimpleNamespace(st_uid=8, st_mode=stat.S_IFREG | 0o600)
        wide_file = SimpleNamespace(st_uid=7, st_mode=stat.S_IFREG | 0o644)
        posix = SimpleNamespace(name='posix', getuid=lambda: 7, chmod=Mock(), fchmod=Mock())
        with patch.object(compat, 'os', posix), patch.object(sys, 'platform', 'linux'):
            self.assertTrue(compat.is_linux())
            self.assertTrue(compat.private_dir_ok(folder))
            self.assertFalse(compat.private_file_ok(foreign_file))
            self.assertFalse(compat.private_file_ok(wide_file))
            self.assertTrue(compat.private_mode_ok(wide_file, 0o022))
            compat.chmod_private(self.root, 0o700)
            compat.fchmod_private(3, 0o600)
            posix.chmod.assert_called_once_with(self.root, 0o700)
            posix.fchmod.assert_called_once_with(3, 0o600)

        with patch.object(compat, 'os', SimpleNamespace(name='nt')), patch.object(sys, 'platform', 'win32'):
            self.assertTrue(compat.is_windows())
            self.assertFalse(compat.is_posix())
            self.assertTrue(compat.private_file_ok(foreign_file))
            self.assertTrue(compat.private_file_ok(wide_file))
            self.assertTrue(compat.private_owner_ok(SimpleNamespace()))
            self.assertFalse(compat.private_file_ok(folder))
            self.assertFalse(compat.private_dir_ok(wide_file))
            compat.chmod_private(self.root, 0o700)
            compat.fchmod_private(3, 0o600)

    @unittest.skipUnless(os.name == 'posix', 'requires POSIX flock')
    def test_posix_lock_contention_and_release(self):
        from opena2a import platform_compat as compat

        target = self.root / 'lock'
        with target.open('w+b') as first, target.open('r+b') as second:
            compat.file_lock(first.fileno())
            with self.assertRaises(BlockingIOError):
                compat.file_lock(second.fileno(), blocking=False)
            compat.file_unlock(first.fileno())
            compat.file_lock(second.fileno(), blocking=False)
            compat.file_unlock(second.fileno())

    def test_windows_lock_preserves_position_and_translates_contention(self):
        from opena2a import platform_compat as compat

        with TemporaryFile(mode='w+b') as file:
            fd = file.fileno()
            positions = []

            def locking(actual_fd, option, count):
                self.assertEqual((actual_fd, count), (fd, 1))
                positions.append(os.lseek(fd, 0, os.SEEK_CUR))

            msvcrt = SimpleNamespace(LK_LOCK=1, LK_NBLCK=2, LK_UNLCK=0, locking=Mock(side_effect=locking))
            os.lseek(fd, 10, os.SEEK_SET)
            with patch.object(compat, 'os', SimpleNamespace(name='nt', lseek=os.lseek,
                                                           SEEK_SET=os.SEEK_SET, SEEK_CUR=os.SEEK_CUR)):
                with patch.dict(sys.modules, msvcrt=msvcrt):
                    compat.file_lock(fd)
                    compat.file_lock(fd, blocking=False)
                    compat.file_unlock(fd)
                    self.assertEqual(msvcrt.locking.call_args_list, [call(fd, mode, 1) for mode in (1, 2, 0)])
                    self.assertEqual(positions, [0, 0, 0])
                    msvcrt.locking.side_effect = OSError(errno.EACCES, 'locked')
                    with self.assertRaises(BlockingIOError):
                        compat.file_lock(fd, blocking=False)
                    msvcrt.locking.side_effect = OSError(errno.EBADF, 'bad descriptor')
                    with self.assertRaises(OSError) as raised:
                        compat.file_lock(fd, blocking=False)
                    self.assertEqual(raised.exception.errno, errno.EBADF)
            self.assertEqual(os.lseek(fd, 0, os.SEEK_CUR), 10)

    def test_every_module_imports_without_posix_only_stdlib(self):
        package = Path(opena2a.__file__).parent
        modules = sorted('.'.join((package.name, *file.relative_to(package).with_suffix('').parts))
                         .removesuffix('.__init__') for file in package.rglob('*.py'))
        script = """
import importlib
import importlib.abc
import os
import signal
import sys

class BlockPosixModules(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in ('pwd', 'grp', 'fcntl'):
            raise ModuleNotFoundError(fullname, name=fullname)

for name in ('pwd', 'grp', 'fcntl'):
    sys.modules.pop(name, None)
sys.meta_path.insert(0, BlockPosixModules())
sys.platform = 'win32'
for module, name in ((os, 'getuid'), (os, 'fchmod'), (signal, 'pidfd_send_signal')):
    if hasattr(module, name):
        delattr(module, name)
for name in sys.argv[1:]:
    importlib.import_module(name)
"""
        result = subprocess.run([sys.executable, '-c', script, *modules], cwd=package.parent,
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(os.name == 'posix', 'simulates both platforms using POSIX fixture files')
    def test_service_store_credentials_and_config_on_windows_and_macos(self):
        from opena2a import platform_compat as compat

        credentials = self.home / '.dsh' / '.credentials.yaml'
        credentials.parent.mkdir(parents=True)
        credentials.write_text('refs:\n  DEEPSEEK_API_KEY: fixture-dsh\n', encoding='utf-8')
        config = self.root / 'config'
        config.mkdir()
        self.env['OPENA2A_CONFIG_DIR'] = str(config)
        secrets = config / 'secrets.env'
        secrets.write_text('DEEPSEEK_API_KEY=fixture-file\n', encoding='utf-8')
        daemon_config = config / 'daemon.toml'
        daemon_config.write_text('human_channel = "file"\n', encoding='utf-8')
        strategy_toml = config / 'strategy-expectations.toml'
        strategy_toml.write_text('[fixture]\n', encoding='utf-8')
        default_config = self.home / '.codex' / 'config.toml'
        default_config.parent.mkdir()
        default_config.write_text('model = "fixture-model"\nmodel_reasoning_effort = "high"\n', encoding='utf-8')
        for platform in ('win32', 'darwin'):
            windows = platform == 'win32'
            folder = self.root / platform
            folder.mkdir(mode=0o755)
            for file in (credentials, secrets, daemon_config, strategy_toml):
                file.chmod(0o644 if windows else 0o600)
            with (self.subTest(platform=platform), patch.object(sys, 'platform', platform),
                  patch.object(compat, 'is_posix', return_value=not windows),
                  redirect_stderr(StringIO()) as stderr, redirect_stdout(StringIO()) as stdout):
                with closing(store.open_db(folder / 'data.sqlite')) as conn:
                    self.assertGreater(conn.execute('PRAGMA user_version').fetchone()[0], 0)
                self.assertEqual(bool(stderr.getvalue()), not windows)
                self.assertEqual(service.load_daemon_config().human_channel, 'file')
                self.assertEqual(len(service._service_secret(folder)), 32)
                AgentRegistry(folder / 'registry' / 'agents.sqlite3')
                review = folder / 'review'
                review.mkdir(mode=0o755 if windows else 0o700)
                strategy_review.private_directory(review)
                self.assertEqual(deepseek.read_dsh_key(), 'fixture-dsh')
                self.assertEqual(strategy_review._file_credential('DEEPSEEK_API_KEY'), 'fixture-file')
                self.assertEqual(strategy_config._private_toml(strategy_toml, optional=False)[0], {'fixture': {}})
                self.assertEqual(cli_agy.main(['switch', '--to', 'fixture', '--plan', '--json']), 2)
                self.assertEqual(json.loads(stdout.getvalue()), {'code': 'unsupported_platform'})
                if windows:
                    self.assertEqual(collect._config_metadata('codex'), ('fixture-model', 'high'))

    def test_daemon_lock_releases_windows_lock_on_error(self):
        from opena2a import platform_compat as compat

        msvcrt = SimpleNamespace(LK_LOCK=1, LK_NBLCK=2, LK_UNLCK=0, locking=Mock())
        with patch.object(compat, 'is_posix', return_value=False), patch.dict(sys.modules, msvcrt=msvcrt):
            with self.assertRaisesRegex(ValueError, 'fixture'):
                with service.private_lock(self.root / 'lock', blocking=False):
                    raise ValueError('fixture')
        self.assertEqual([args[1] for args, _ in msvcrt.locking.call_args_list], [2, 0])

        msvcrt.locking.side_effect = OSError(errno.EDEADLK, 'locked')
        with (patch.object(compat, 'is_posix', return_value=False), patch.dict(sys.modules, msvcrt=msvcrt),
              self.assertRaisesRegex(service.LockBusy, '^lock_busy$'), service.private_lock(self.root / 'lock')):
            self.fail('acquired a contended lock')

    def test_desktop_notification_uses_native_transport(self):
        command = Mock()
        channel = delivery.HumanChannel(self.root, runner=command, env={'DISPLAY': ':77'})
        with patch.object(sys, 'platform', 'win32'):
            self.assertEqual(channel._publish({'event_id': 'win'}, 'Title', 'Message'), 'recorded')
            command.assert_not_called()
        with patch.object(sys, 'platform', 'darwin'):
            self.assertEqual(channel._publish({'event_id': 'mac'}, 'Title', 'Message'), 'recorded')
            argv = command.call_args.args[0]
            self.assertEqual(argv[0], 'osascript')
            self.assertEqual(argv[-2:], ['Title', 'Message'])

    def test_daemon_runs_when_sigterm_is_unavailable(self):
        signals = SimpleNamespace(signal=Mock())
        with (patch.object(cli_daemon, 'signal', signals),
              patch.object(cli_daemon, 'load_accounts', return_value=[]),
              patch.object(cli_daemon, 'serve', return_value=None) as serve):
            self.assertEqual(cli_daemon.main(['--once', '--dry-run']), 0)
        signals.signal.assert_not_called()
        self.assertTrue(serve.call_args.kwargs['once'])

    def test_resolves_windows_orca_command_extension(self):
        target = str(self.root / 'orca.cmd')
        with (patch.object(sys, 'platform', 'win32'),
              patch.object(runner.shutil, 'which', side_effect=lambda name: target if name == 'orca.cmd' else None)):
            self.assertEqual(runner.resolve_orca(), target)

    def test_windows_timeout_kills_only_the_process(self):
        from opena2a import platform_compat as compat

        with (patch.object(compat, 'os', SimpleNamespace(name='nt')),
              patch.object(subprocess, 'Popen') as popen):
            process = popen.return_value.__enter__.return_value
            process.communicate.side_effect = subprocess.TimeoutExpired(['fixture'], 1)
            with self.assertRaisesRegex(runner.CommandError, '^timeout$'):
                runner.run_command(['fixture'], timeout=1)
        self.assertFalse(popen.call_args.kwargs['start_new_session'])
        process.kill.assert_called_once_with()
        process.wait.assert_called_once_with()
