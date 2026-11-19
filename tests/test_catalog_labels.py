from datetime import date
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opena2a.catalog.labels import (
    Label,
    LabelError,
    LabelSet,
    Resolution,
    load_labels,
    resolve,
    sync_history,
)
from opena2a.store import open_db


class CatalogLabelsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env_patch = patch.dict(
            os.environ,
            {
                'OPENA2A_DATA_DIR': str(self.root / 'data'),
                'OPENA2A_CONFIG_DIR': str(self.root / 'config'),
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.conn = open_db()
        self.addCleanup(self.conn.close)

    def _write(self, name: str, text: str) -> Path:
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return path

    def test_model_level_forbidden_beats_effort_recommended(self):
        p = self._write(
            'labels.toml',
            """
schema_version = 1

[[labels]]
id = "L-1"
agent = "antigravity"
model = "gemini-3.8-flash"
value = "forbidden"
reason = "overpriced"
evidence = "synthetic evidence"
source = "aa"
set_by = "human"
set_at = 2026-11-19
premise = "synthetic premise"

[[labels]]
id = "L-2"
agent = "antigravity"
model = "gemini-3.8-flash"
effort = "high"
value = "recommended"
reason = "other"
evidence = "synthetic"
source = "human"
set_by = "human"
set_at = 2026-11-19
premise = "synthetic"

[[defaults]]
agent = "antigravity"
model = "gemini-4-neon"
effort = "high"

[[specialties]]
agent = "antigravity"
model = "gemini-4-carbon"
tags = ["security"]
""",
        )
        ls = load_labels([p])
        res = resolve(ls, 'antigravity', 'gemini-3.8-flash', 'high', date(2026, 11, 19))
        self.assertIsInstance(res, Resolution)
        self.assertEqual(res.status, 'forbidden')
        self.assertEqual(len(res.applied), 2)
        self.assertEqual(res.expired, ())
        self.assertFalse(res.is_default)

        neon = resolve(ls, 'antigravity', 'gemini-4-neon', 'high', date(2026, 11, 19))
        self.assertEqual(neon.status, 'unlabeled')
        self.assertTrue(neon.is_default)

        carbon = resolve(ls, 'antigravity', 'gemini-4-carbon', 'high', date(2026, 11, 19))
        self.assertEqual(carbon.specialty, ('security',))

    def test_expired_label_ignored_and_reported(self):
        p = self._write(
            'expired.toml',
            """
schema_version = 1

[[labels]]
id = "L-EXP"
agent = "codex"
model = "gpt-6.2-astra"
effort = "low"
value = "forbidden"
reason = "lazy"
evidence = "synthetic"
source = "human"
set_by = "human"
set_at = 2026-11-01
premise = "synthetic"
expires = 2026-11-10
""",
        )
        ls = load_labels([p])
        res = resolve(ls, 'codex', 'gpt-6.2-astra', 'low', date(2026, 11, 19))
        self.assertEqual(res.status, 'unlabeled')
        self.assertEqual(res.applied, ())
        self.assertEqual(len(res.expired), 1)
        self.assertEqual(res.expired[0].id, 'L-EXP')

        on_day = resolve(ls, 'codex', 'gpt-6.2-astra', 'low', date(2026, 11, 10))
        self.assertEqual(on_day.status, 'forbidden')
        self.assertEqual(on_day.expired, ())

    def test_later_file_overrides_by_id(self):
        p1 = self._write(
            'public.toml',
            """
schema_version = 1

[[labels]]
id = "L-SHARED"
agent = "antigravity"
model = "gemini-4-neon"
effort = "xhigh"
value = "recommended"
reason = "other"
evidence = "old"
source = "aa"
set_by = "human"
set_at = 2026-11-18
premise = "old"
""",
        )
        p2 = self._write(
            'private.toml',
            """
schema_version = 1

[[labels]]
id = "L-SHARED"
agent = "antigravity"
model = "gemini-4-neon"
effort = "xhigh"
value = "discouraged"
reason = "knee"
evidence = "new"
source = "aa"
set_by = "human"
set_at = 2026-11-19
premise = "new"
""",
        )
        ls = load_labels([p1, self.root / 'missing.toml', p2])
        self.assertEqual(len(ls.labels), 1)
        self.assertEqual(ls.labels[0].value, 'discouraged')
        self.assertEqual(ls.labels[0].reason, 'knee')

    def test_invalid_value_reports_path_and_index(self):
        p = self._write(
            'bad.toml',
            """
schema_version = 1

[[labels]]
id = "L-BAD"
agent = "codex"
model = "gpt-6.2-sol"
value = "banned"
reason = "lazy"
evidence = "x"
source = "human"
set_by = "human"
set_at = 2026-11-19
premise = "x"
""",
        )
        with self.assertRaises(LabelError) as ctx:
            load_labels([p])
        self.assertEqual(ctx.exception.code, 'value')
        self.assertEqual(ctx.exception.path, p)
        self.assertEqual(ctx.exception.index, 0)
        self.assertIn(str(p), str(ctx.exception))

    def test_duplicate_default_rejected(self):
        p = self._write(
            'dup.toml',
            """
schema_version = 1

[[defaults]]
agent = "antigravity"
model = "gemini-4-neon"
effort = "high"

[[defaults]]
agent = "antigravity"
model = "gemini-4-neon"
effort = "medium"
""",
        )
        with self.assertRaises(LabelError) as ctx:
            load_labels([p])
        self.assertEqual(ctx.exception.code, 'duplicate_default')
        self.assertEqual(ctx.exception.index, 1)

    def test_history_set_once_then_removed(self):
        p = self._write(
            'hist.toml',
            """
schema_version = 1

[[labels]]
id = "L-HIST"
agent = "codex"
model = "gpt-6.1-sol"
effort = "max"
value = "discouraged"
reason = "superseded"
evidence = "newer gen exists"
source = "human"
set_by = "human"
set_at = 2026-11-19
premise = "until next gen"
""",
        )
        ls = load_labels([p])
        self.assertEqual(sync_history(self.conn, ls, '2026-11-19T12:00:00Z'), 1)
        self.assertEqual(sync_history(self.conn, ls, '2026-11-19T12:05:00Z'), 0)

        empty = LabelSet(labels=(), defaults=frozenset(), specialties={})
        self.assertEqual(sync_history(self.conn, empty, '2026-11-19T12:10:00Z'), 1)
        self.assertEqual(sync_history(self.conn, empty, '2026-11-19T12:15:00Z'), 0)

        rows = self.conn.execute(
            'SELECT label_key, change FROM label_history ORDER BY id'
        ).fetchall()
        self.assertEqual(
            [(r['label_key'], r['change']) for r in rows],
            [('L-HIST', 'set'), ('L-HIST', 'removed')],
        )

    def test_unknown_key_in_labels_defaults_and_specialties_rejected(self):
        p_label = self._write(
            'typo_label.toml',
            """
schema_version = 1

[[labels]]
id = "L-OK"
agent = "antigravity"
model = "gemini-4-neon"
effort = "high"
value = "recommended"
reason = "other"
evidence = "ok"
source = "human"
set_by = "human"
set_at = 2026-11-19
premise = "ok"

[[labels]]
id = "L-TYPO"
agent = "antigravity"
model = "gemini-4-neon"
efort = "low"
value = "forbidden"
reason = "lazy"
evidence = "x"
source = "human"
set_by = "human"
set_at = 2026-11-19
premise = "x"
""",
        )
        with self.assertRaises(LabelError) as ctx:
            load_labels([p_label])
        self.assertEqual(ctx.exception.code, 'field')
        self.assertEqual(ctx.exception.path, p_label)
        self.assertEqual(ctx.exception.index, 1)

        p_def = self._write(
            'typo_def.toml',
            """
schema_version = 1

[[defaults]]
agent = "antigravity"
model = "gemini-4-neon"
effort = "high"
extra = "nope"
""",
        )
        with self.assertRaises(LabelError) as ctx:
            load_labels([p_def])
        self.assertEqual(ctx.exception.code, 'field')
        self.assertEqual(ctx.exception.path, p_def)
        self.assertEqual(ctx.exception.index, 0)

        p_spec = self._write(
            'typo_spec.toml',
            """
schema_version = 1

[[specialties]]
agent = "antigravity"
model = "gemini-4-carbon"
tags = ["security"]
unknown_key = 1
""",
        )
        with self.assertRaises(LabelError) as ctx:
            load_labels([p_spec])
        self.assertEqual(ctx.exception.code, 'field')
        self.assertEqual(ctx.exception.path, p_spec)
        self.assertEqual(ctx.exception.index, 0)

    def test_cross_file_default_overrides_earlier_file(self):
        p1 = self._write(
            'def_pub.toml',
            """
schema_version = 1

[[defaults]]
agent = "antigravity"
model = "gemini-4-neon"
effort = "high"
""",
        )
        p2 = self._write(
            'def_priv.toml',
            """
schema_version = 1

[[defaults]]
agent = "antigravity"
model = "gemini-4-neon"
effort = "medium"
""",
        )
        ls = load_labels([p1, p2])
        self.assertIn(('antigravity', 'gemini-4-neon', 'medium'), ls.defaults)
        self.assertNotIn(('antigravity', 'gemini-4-neon', 'high'), ls.defaults)

    def test_error_codes_toml_schema_version_reason_source(self):
        p_toml = self._write('broken.toml', 'schema_version = [unclosed\n')
        with self.assertRaises(LabelError) as ctx:
            load_labels([p_toml])
        self.assertEqual(ctx.exception.code, 'toml')
        self.assertEqual(ctx.exception.path, p_toml)
        self.assertIsNone(ctx.exception.index)

        p_ver = self._write('bad_ver.toml', 'schema_version = 2\n')
        with self.assertRaises(LabelError) as ctx:
            load_labels([p_ver])
        self.assertEqual(ctx.exception.code, 'schema_version')
        self.assertEqual(ctx.exception.path, p_ver)

        p_reason = self._write(
            'bad_reason.toml',
            """
schema_version = 1

[[labels]]
id = "L-R"
agent = "codex"
model = "gpt-6.2-sol"
value = "forbidden"
reason = "not-a-reason"
evidence = "x"
source = "human"
set_by = "human"
set_at = 2026-11-19
premise = "x"
""",
        )
        with self.assertRaises(LabelError) as ctx:
            load_labels([p_reason])
        self.assertEqual(ctx.exception.code, 'reason')
        self.assertEqual(ctx.exception.path, p_reason)
        self.assertEqual(ctx.exception.index, 0)

        p_source = self._write(
            'bad_source.toml',
            """
schema_version = 1

[[labels]]
id = "L-S"
agent = "codex"
model = "gpt-6.2-sol"
value = "forbidden"
reason = "lazy"
evidence = "x"
source = "rumor"
set_by = "human"
set_at = 2026-11-19
premise = "x"
""",
        )
        with self.assertRaises(LabelError) as ctx:
            load_labels([p_source])
        self.assertEqual(ctx.exception.code, 'source')
        self.assertEqual(ctx.exception.path, p_source)
        self.assertEqual(ctx.exception.index, 0)


if __name__ == '__main__':
    unittest.main()
