import contextlib
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import stat
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from opena2a.__main__ import main
from opena2a.bundle import BundleError, export_bundle, import_bundle
from opena2a.directory import load_config


class BundleTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / 'source-config'
        self.data = self.root / 'source-data'
        self.target_config = self.root / 'target-config'
        self.target_data = self.root / 'target-data'
        self.archive = self.root / 'bundle.zip'

    def write(self, root, name, content):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
        return path

    def export(self, path=None):
        return export_bundle(path or self.archive, config_root=self.config, data_root=self.data)

    def restore(self, path=None, **options):
        return import_bundle(path or self.archive, config_root=self.target_config, data_root=self.target_data,
                             **options)

    def assert_private(self, path):
        if os.name == 'posix':
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def make_zip(self, entries, *, manifest=None):
        if manifest is None:
            manifest = self.manifest([(name, data) for name, data in entries if isinstance(name, str)])
        with zipfile.ZipFile(self.archive, 'w') as archive:
            archive.writestr('manifest.json', json.dumps(manifest))
            for name, data in entries:
                archive.writestr(name, data)

    @staticmethod
    def manifest(entries):
        return {'schema_version': 1, 'exported_at': '2030-01-01T00:00:00Z', 'source_platform': 'linux',
                'files': [{'path': name, 'sha256': sha256(data).hexdigest()} for name, data in entries]}

    def test_export_includes_only_portable_files_in_both_formats(self):
        portable = ('accounts.toml', 'account-labels.toml', 'labels.toml', 'purchase-prices.toml',
                    'rsi.toml', 'strategy-expectations.toml', 'rules/selection.toml')
        private = ('secrets.env', 'settings.env', 'auth.json', 'private.key', 'agent.pem', 'data.sqlite',
                   'data.sqlite-wal', 'ao-bindings.json', 'ao-directory.json', 'daemon.toml', 'daemon-health.json',
                   'private-markers.txt', 'environment.toml', 'rules/db.sqlite.toml', 'rules/deep/more.toml')
        for name in portable + private:
            self.write(self.config, name, '# private or portable fixture\n')
        self.write(self.data, 'strategy/decisions/choice.md', '# Decision\n')
        self.write(self.data, 'strategy/decisions/private.env', '# Private\n')
        self.write(self.data, 'strategy/other.md', '# Outside decisions\n')
        expected = {f'config/{name}' for name in portable} | {'data/strategy/decisions/choice.md'}
        for name in ('bundle.zip', 'bundle.tar.gz', 'bundle'):
            with self.subTest(name=name):
                path = self.root / name
                self.export(path)
                self.assert_private(path)
                response = self.restore(path)
                manifest = response['manifest']
                self.assertEqual(manifest['schema_version'], 1)
                self.assertTrue(manifest['exported_at'])
                self.assertTrue(manifest['source_platform'])
                self.assertEqual({row['path'] for row in manifest['files']}, expected)

    def test_export_refuses_secret_tokens_without_echoing_them(self):
        for token in ('sk-' + 'example-secret', 'ghp_' + 'example-secret', 'Bearer ' + 'example-secret'):
            with self.subTest(token=token):
                self.write(self.config, 'accounts.toml', f'key = "{token}"\n')
                with self.assertRaises(BundleError) as raised:
                    self.export()
                self.assertEqual(raised.exception.code, 'secret_detected')
                self.assertNotIn(token, str(raised.exception))
                self.assertFalse(self.archive.exists())

    def test_export_does_not_follow_source_symlinks(self):
        private = self.write(self.root, 'private.txt', 'not an allowed source')
        self.config.mkdir()
        try:
            (self.config / 'accounts.toml').symlink_to(private)
        except OSError:
            self.skipTest('OS does not permit symlinks for this user')
        self.export()
        self.assertEqual(self.restore()['manifest']['files'], [])

    def test_dry_run_and_apply_honor_existing_files_and_set_local_registry(self):
        self.write(self.config, 'accounts.toml', '# imported account')
        self.write(self.config, 'rules/example.toml', 'enabled = true')
        self.write(self.config, 'ao-directory.json', 'foreign config')
        self.write(self.data, 'strategy/decisions/example.md', 'a decision')
        self.export()
        existing = self.write(self.target_config, 'accounts.toml', '# existing account')
        response = self.restore()
        self.assertEqual(response['mode'], 'dry-run')
        self.assertFalse(response['applied'])
        self.assertIn(str(existing), response['skipped_existing'])
        self.assertIn(str(self.target_config / 'rules/example.toml'), response['would_write'])
        self.assertIn(str(self.target_config / 'ao-directory.json'), response['would_write'])
        self.assertFalse(self.target_data.exists())
        self.assertFalse((self.target_config / 'rules').exists())

        response = self.restore(apply=True)
        self.assertTrue(response['applied'])
        self.assertEqual(response['mode'], 'apply')
        self.assertEqual(existing.read_text(encoding='utf-8'), '# existing account')
        decision = self.target_data / 'strategy/decisions/example.md'
        self.assertEqual(decision.read_text(encoding='utf-8'), 'a decision')
        directory = self.target_config / 'ao-directory.json'
        source, = load_config(directory)['sources']
        self.assertEqual(source['db'], str(self.target_data / 'registry/scope-local/scope-default.sqlite3'))
        self.assert_private(directory)
        self.assert_private(decision)

        response = self.restore(apply=True, overwrite=True)
        self.assertEqual(existing.read_text(encoding='utf-8'), '# imported account')
        backup, = existing.parent.glob('accounts.toml.bak-*')
        self.assertEqual(backup.read_text(encoding='utf-8'), '# existing account')
        self.assert_private(backup)
        self.assert_private(existing)
        self.assertEqual(load_config(directory)['sources'], [source])
        self.assertEqual(list(directory.parent.glob('ao-directory.json.bak-*')), [])
        self.assertIn(str(backup), response['backups'])

    def test_import_rejects_bad_names_before_writing_anything(self):
        for name in ('/config/accounts.toml', '../accounts.toml', 'config/rules/../../accounts.toml',
                     'config//accounts.toml', 'C:/config/accounts.toml', 'config\\accounts.toml',
                     'config/secrets.env', 'config/rules/local.sqlite.toml', 'data/strategy/decisions/NUL.md',
                     'config/rules/tampered:stream.toml'):
            with self.subTest(name=name):
                self.make_zip([('config/accounts.toml', b'x'), (name, b'y')])
                with self.assertRaises(BundleError):
                    self.restore(apply=True)
                self.assertFalse(self.target_config.exists())
                self.assertFalse(self.target_data.exists())

    def test_import_rejects_zip_symlink_and_tar_links(self):
        info = zipfile.ZipInfo('config/accounts.toml')
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        self.make_zip([(info, b'/outside')], manifest=self.manifest([(info.filename, b'/outside')]))
        with self.assertRaises(BundleError):
            self.restore(apply=True)
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
            with self.subTest(kind=kind):
                path = self.root / 'links.tar.gz'
                with tarfile.open(path, 'w:gz') as tar:
                    entry = tarfile.TarInfo('config/accounts.toml')
                    entry.type = kind
                    entry.linkname = '/outside'
                    tar.addfile(entry)
                with self.assertRaises(BundleError):
                    self.restore(path, apply=True)
        self.assertFalse(self.target_config.exists())

    def test_import_rejects_oversized_and_unlisted_files(self):
        name = 'config/accounts.toml'
        for content, manifest in ((b'x' * (1024 * 1024 + 1), None), (b'x', self.manifest([]))):
            with self.subTest(size=len(content)):
                self.make_zip([(name, content)], manifest=manifest)
                with self.assertRaises(BundleError):
                    self.restore(apply=True)
                self.assertFalse(self.target_config.exists())

    def test_import_rejects_digest_mismatch_in_both_modes(self):
        name = 'config/accounts.toml'
        self.make_zip([(name, b'modified')], manifest=self.manifest([(name, b'original')]))
        for apply in (False, True):
            with self.subTest(apply=apply), self.assertRaises(BundleError) as raised:
                self.restore(apply=apply)
                self.assertEqual(raised.exception.code, 'digest_mismatch')
        self.assertFalse(self.target_config.exists())

    def test_import_rejects_case_collisions(self):
        self.make_zip([('config/rules/foo.toml', b'1'), ('config/rules/FOO.toml', b'2')])
        with self.assertRaises(BundleError):
            self.restore(apply=True)
        self.assertFalse(self.target_config.exists())

    def test_import_rejects_target_symlink(self):
        self.write(self.config, 'rules/switch.toml', 'enabled = true')
        self.export()
        self.target_config.mkdir()
        outside = self.root / 'outside'
        outside.mkdir()
        try:
            (self.target_config / 'rules').symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest('OS does not permit symlinks for this user')
        with self.assertRaises(BundleError):
            self.restore(apply=True, overwrite=True)
        self.assertEqual(list(outside.iterdir()), [])

    def test_cli_export_and_import_share_the_json_contract(self):
        self.write(self.config, 'accounts.toml', '# portable')
        with patch.dict(os.environ, {'OPENA2A_CONFIG_DIR': str(self.config), 'OPENA2A_DATA_DIR': str(self.data)}):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(['bundle', 'export', '--out', str(self.archive), '--json']), 0)
            self.assertEqual(json.loads(output.getvalue())['manifest']['schema_version'], 1)
        with patch.dict(os.environ, {'OPENA2A_CONFIG_DIR': str(self.target_config),
                                     'OPENA2A_DATA_DIR': str(self.target_data)}):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(['bundle', 'import', '--from', str(self.archive), '--json']), 0)
            self.assertFalse(json.loads(output.getvalue())['applied'])
        self.assertFalse(self.target_config.exists())


if __name__ == '__main__':
    unittest.main()
