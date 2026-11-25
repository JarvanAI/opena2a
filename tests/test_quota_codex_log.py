from datetime import datetime
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from opena2a.quota.codex_log import latest_codex_log_limits

FIXTURES = Path(__file__).parent / 'fixtures' / 'quota'
NOW = '2026-09-09T10:30:00Z'
EPOCH = datetime.fromisoformat(NOW).timestamp()


class CodexLogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.sessions = Path(temp.name)
        self.newest = self.copy('new', EPOCH - 60)
        self.copy('old', EPOCH - 120)

    def copy(self, name, mtime):
        dest = self.sessions / 'year' / f'{name}.jsonl'
        dest.parent.mkdir(exist_ok=True)
        shutil.copyfile(FIXTURES / f'codex-session-{name}.jsonl', dest)
        os.utime(dest, (mtime, mtime))
        return dest

    def test_codex_log_latest_line_wins(self):
        result = latest_codex_log_limits(self.sessions, NOW)
        self.assertEqual(result.plan_type, 'plus')
        self.assertEqual(result.observed_at, '2026-09-09T10:00:00Z')
        self.assertEqual(result.windows, [('5h', 30.0, None), ('weekly', 15.0, '1970-01-01T01:00:00Z')])

    def test_codex_log_ignores_old_files(self):
        old = EPOCH - 25 * 3600
        for path in self.sessions.rglob('*.jsonl'):
            os.utime(path, (old, old))
        self.assertIsNone(latest_codex_log_limits(self.sessions, NOW))

    def test_codex_log_bad_lines_skipped(self):
        self.newest.write_text('not json\n[]\n{"type":"event_msg","payload":9}\n', encoding='utf-8')
        result = latest_codex_log_limits(self.sessions, NOW)
        self.assertEqual(result.windows, [('5h', 53.0, None)])
