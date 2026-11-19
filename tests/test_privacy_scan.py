import contextlib
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / 'scripts' / 'privacy_scan.py'


def _load_scanner():
    if not SCRIPT.is_file():
        raise ModuleNotFoundError(f'Missing scanner script: {SCRIPT}')
    spec = importlib.util.spec_from_file_location('privacy_scan', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class PrivacyScanTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_scanner()

    def test_finds_aa_key(self):
        self.assertEqual(self.mod.scan_text('key=aa_' + 'A' * 32, []), [(1, 'aa-key')])

    def test_finds_openai_and_github_tokens(self):
        openai_key = 'sk-' + 'a1B2' * 6
        gh_token = 'ghp_' + 'Z' * 36
        self.assertEqual(self.mod.scan_text(f'a={openai_key}\nb={gh_token}', []), [
            (1, 'openai-key'),
            (2, 'github-token'),
        ])

    def test_marker_is_case_insensitive(self):
        self.assertEqual(
            self.mod.scan_text('x\nswitch to FooBar', ['foobar']),
            [(2, 'private-marker')],
        )

    def test_allowlisted_email_passes(self):
        self.assertEqual(
            self.mod.scan_text('Co-Authored-By: Claude <noreply@anthropic.com>', []),
            [],
        )
        self.assertEqual(
            self.mod.scan_text('author <12345+dev@users.noreply.github.com>\ntest@example.com', []),
            [],
        )

    def test_non_allowlisted_email_detected(self):
        addr = 'person' + '@' + 'private-domain.org'
        self.assertEqual(
            self.mod.scan_text(f'contact: {addr}', []),
            [(1, 'email')],
        )

    def test_email_followed_by_period_or_wrapped_in_underscores_detected(self):
        addr = 'alice' + '@' + 'corp.com'
        self.assertEqual(
            self.mod.scan_text(f'contact {addr}.', []),
            [(1, 'email')],
        )
        self.assertEqual(
            self.mod.scan_text(f'_{addr}_', []),
            [(1, 'email')],
        )
        # Allowlisted emails remain allowed even with trailing period or underscore wrapping.
        self.assertEqual(
            self.mod.scan_text('see noreply@anthropic.com. and _test@example.com_', []),
            [],
        )

    def test_git_ssh_address_not_flagged_as_email(self):
        self.assertEqual(
            self.mod.scan_text('git clone git@github.com:org/repo.git', []),
            [],
        )
        self.assertEqual(
            self.mod.scan_text('remote = ssh://git@gitlab.com/team/proj.git', []),
            [],
        )

    def test_staged_output_never_echoes_secret(self):
        secret = 'aa_' + 'B' * 32
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / 'cfg'
            cfg.mkdir()
            repo = root / 'repo'
            repo.mkdir()
            subprocess.run(['git', 'init'], cwd=repo, check=True, capture_output=True)
            (repo / 'leak.txt').write_text(f'token={secret}\n', encoding='utf-8')
            subprocess.run(['git', 'add', 'leak.txt'], cwd=repo, check=True, capture_output=True)

            old_cwd = os.getcwd()
            stdout = io.StringIO()
            try:
                os.chdir(repo)
                with patch.dict(os.environ, {'OPENA2A_CONFIG_DIR': str(cfg)}), \
                     contextlib.redirect_stdout(stdout):
                    code = self.mod.main(['--staged'])
            finally:
                os.chdir(old_cwd)

            output = stdout.getvalue()
            self.assertEqual(code, 1)
            self.assertIn('leak.txt:1 aa-key', output)
            self.assertNotIn(secret, output)


if __name__ == '__main__':
    unittest.main()
