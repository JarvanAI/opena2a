from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

from opena2a.catalog.aa import (
    AAError,
    AA_URL,
    fetch_models,
    latest_snapshot,
    normalize,
    save_snapshot,
)
from opena2a.store import open_db

FIXTURES = Path(__file__).parent / 'fixtures'


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200):
        self._body = body
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class CatalogAATests(unittest.TestCase):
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

    def test_fetch_all_pages(self):
        page1 = (FIXTURES / 'aa_page1.json').read_bytes()
        page2 = (FIXTURES / 'aa_page2.json').read_bytes()
        calls = []

        def fake_opener(req, timeout=30):
            calls.append(req)
            if req.full_url.endswith('?page=1'):
                return _FakeResponse(page1)
            if req.full_url.endswith('?page=2'):
                return _FakeResponse(page2)
            raise AssertionError(f'Unexpected URL: {req.full_url}')

        ii_version, rows = fetch_models(
            'test-secret-key',
            conn=self.conn,
            opener=fake_opener,
            now=datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(ii_version, 5)
        self.assertEqual(len(rows), 4)
        self.assertEqual([r.full_url for r in calls], [f'{AA_URL}?page=1', f'{AA_URL}?page=2'])
        for req in calls:
            headers = {k.lower(): v for k, v in req.header_items()}
            self.assertEqual(headers.get('x-api-key'), 'test-secret-key')
        req_count = self.conn.execute('SELECT COUNT(*) FROM aa_requests').fetchone()[0]
        self.assertEqual(req_count, 2)

    def test_http_error_hides_key(self):
        secret = 'aa_not_a_real_key_12345'

        def fake_opener(req, timeout=30):
            raise urllib.error.HTTPError(
                req.full_url,
                403,
                f'Forbidden for {secret}',
                hdrs={},
                fp=io.BytesIO(b'denied'),
            )

        with self.assertRaises(AAError) as ctx:
            fetch_models(secret, conn=self.conn, opener=fake_opener)
        self.assertEqual(ctx.exception.code, 'http_403')
        self.assertNotIn(secret, str(ctx.exception))
        self.assertNotIn(secret, repr(ctx.exception))

    def test_budget_blocks_before_request(self):
        now = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
        for _ in range(90):
            self.conn.execute(
                'INSERT INTO aa_requests (at, status) VALUES (?, ?)',
                ('2026-11-19T11:00:00Z', 200),
            )
        self.conn.commit()
        called = 0

        def fake_opener(req, timeout=30):
            nonlocal called
            called += 1
            return _FakeResponse(b'{}')

        with self.assertRaises(AAError) as ctx:
            fetch_models('some-key', conn=self.conn, opener=fake_opener, now=now)
        self.assertEqual(ctx.exception.code, 'budget')
        self.assertEqual(called, 0)

    def test_no_key_rejected(self):
        with self.assertRaises(AAError) as ctx:
            fetch_models('', conn=self.conn)
        self.assertEqual(ctx.exception.code, 'no_key')

    def test_missing_pagination_is_schema_error(self):
        payload = json.dumps({
            'intelligence_index_version': 5,
            'data': [],
        }).encode('utf-8')

        def fake_opener(req, timeout=30):
            return _FakeResponse(payload)

        with self.assertRaises(AAError) as ctx:
            fetch_models('some-key', conn=self.conn, opener=fake_opener)
        self.assertEqual(ctx.exception.code, 'schema')

    def test_normalize_missing_cost_is_none(self):
        page1 = json.loads((FIXTURES / 'aa_page1.json').read_text(encoding='utf-8'))
        gamma = normalize(page1['data'][2])
        self.assertEqual(gamma['slug'], 'synth-gamma-low')
        self.assertEqual(gamma['ii'], 41.0)
        self.assertIsNone(gamma['cost_per_task'])
        self.assertIsNone(gamma['price_cache_hit'])
        self.assertEqual(gamma['tok_per_sec'], 140.0)

        with self.assertRaises(AAError) as ctx:
            normalize({'name': 'No Slug', 'evaluations': {}})
        self.assertEqual(ctx.exception.code, 'schema')

    def test_shrunk_snapshot_refused(self):
        def make_rows(n):
            return [
                {
                    'slug': f'model-{i}',
                    'name': f'Model {i}',
                    'evaluations': {'artificial_analysis_intelligence_index': 50.0},
                }
                for i in range(n)
            ]

        save_snapshot(self.conn, 5, make_rows(100), '2026-11-18T00:00:00Z')
        with self.assertRaises(AAError) as ctx:
            save_snapshot(self.conn, 5, make_rows(10), '2026-11-19T00:00:00Z')
        self.assertEqual(ctx.exception.code, 'shrunk')
        count = self.conn.execute('SELECT COUNT(*) FROM aa_snapshots').fetchone()[0]
        self.assertEqual(count, 1)

    def test_latest_snapshot_returns_newest(self):
        self.assertIsNone(latest_snapshot(self.conn))
        page1 = json.loads((FIXTURES / 'aa_page1.json').read_text(encoding='utf-8'))
        page2 = json.loads((FIXTURES / 'aa_page2.json').read_text(encoding='utf-8'))
        save_snapshot(self.conn, 4, page1['data'], '2026-11-18T00:00:00Z')
        snap2 = save_snapshot(
            self.conn,
            5,
            page1['data'] + page2['data'],
            '2026-11-19T00:00:00Z',
        )
        meta, models = latest_snapshot(self.conn)
        self.assertEqual(meta['id'], snap2)
        self.assertEqual(meta['fetched_at'], '2026-11-19T00:00:00Z')
        self.assertEqual(meta['ii_version'], 5)
        self.assertEqual(meta['model_count'], 4)
        self.assertIn('synth-delta', models)
        self.assertEqual(models['synth-alpha']['ii'], 62.5)
        self.assertEqual(models['synth-alpha']['cost_per_task'], 4.25)


if __name__ == '__main__':
    unittest.main()
