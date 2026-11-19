from datetime import datetime, timezone
import http.client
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
        saved_count = save_snapshot(
            self.conn,
            5,
            page1['data'] + page2['data'],
            '2026-11-19T00:00:00Z',
        )
        self.assertEqual(saved_count, 4)
        meta, models = latest_snapshot(self.conn)
        self.assertEqual(meta['fetched_at'], '2026-11-19T00:00:00Z')
        self.assertEqual(meta['ii_version'], 5)
        self.assertEqual(meta['model_count'], 4)
        self.assertIn('synth-delta', models)
        self.assertEqual(models['synth-alpha']['ii'], 62.5)
        self.assertEqual(models['synth-alpha']['cost_per_task'], 4.25)

    def _make_rows(self, n: int, prefix: str = 'model'):
        return [
            {
                'slug': f'{prefix}-{i}',
                'name': f'Model {prefix} {i}',
                'evaluations': {'artificial_analysis_intelligence_index': 50.0},
            }
            for i in range(n)
        ]

    def test_budget_reserves_estimated_pages_with_previous_snapshot(self):
        # Previous snapshot has 250 models -> ceil(250/200) = 2 estimated pages.
        save_snapshot(self.conn, 5, self._make_rows(250), '2026-11-18T00:00:00Z')
        now = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
        for _ in range(89):
            self.conn.execute(
                'INSERT INTO aa_requests (at, status) VALUES (?, ?)',
                ('2026-11-19T11:00:00Z', 200),
            )
        self.conn.commit()
        called = 0

        def fake_opener(req, timeout=30):
            nonlocal called
            called += 1
            return _FakeResponse((FIXTURES / 'aa_page1.json').read_bytes())

        with self.assertRaises(AAError) as ctx:
            fetch_models('some-key', conn=self.conn, opener=fake_opener, now=now)
        self.assertEqual(ctx.exception.code, 'budget')
        self.assertEqual(called, 0)

    def test_budget_blocks_before_page2_when_no_previous_snapshot(self):
        # No previous snapshot -> estimated 1 page (89 + 1 <= 90), page 1 runs,
        # then total_pages=2 needs 1 more page (90 + 1 > 90) -> blocks before page 2.
        now = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
        for _ in range(89):
            self.conn.execute(
                'INSERT INTO aa_requests (at, status) VALUES (?, ?)',
                ('2026-11-19T11:00:00Z', 200),
            )
        # Older than 24h rows must not count against budget.
        self.conn.execute(
            'INSERT INTO aa_requests (at, status) VALUES (?, ?)',
            ('2026-11-18T11:59:59Z', 200),
        )
        self.conn.commit()
        called = 0
        page1 = (FIXTURES / 'aa_page1.json').read_bytes()
        page2 = (FIXTURES / 'aa_page2.json').read_bytes()

        def fake_opener(req, timeout=30):
            nonlocal called
            called += 1
            if req.full_url.endswith('?page=1'):
                return _FakeResponse(page1)
            return _FakeResponse(page2)

        with self.assertRaises(AAError) as ctx:
            fetch_models('some-key', conn=self.conn, opener=fake_opener, now=now)
        self.assertEqual(ctx.exception.code, 'budget')
        self.assertEqual(called, 1)

    def test_budget_blocks_multi_page_after_page1_without_wasting_middle_pages(self):
        # 87 used, no prev snapshot, page 1 reports total_pages=4 -> 88 + 3 > 90 -> stop at 1 call.
        now = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
        for _ in range(87):
            self.conn.execute(
                'INSERT INTO aa_requests (at, status) VALUES (?, ?)',
                ('2026-11-19T11:00:00Z', 200),
            )
        self.conn.commit()
        called = 0
        page1_4pages = json.dumps({
            'intelligence_index_version': 5,
            'pagination': {'page': 1, 'total_pages': 4},
            'data': self._make_rows(1),
        }).encode('utf-8')

        def fake_opener(req, timeout=30):
            nonlocal called
            called += 1
            return _FakeResponse(page1_4pages)

        with self.assertRaises(AAError) as ctx:
            fetch_models('some-key', conn=self.conn, opener=fake_opener, now=now)
        self.assertEqual(ctx.exception.code, 'budget')
        self.assertEqual(called, 1)

    def test_http_401_429_and_network_errors(self):
        secret = 'aa_fake_secret_value_999'
        for status in (401, 429):
            def make_opener(code):
                def _opener(req, timeout=30):
                    raise urllib.error.HTTPError(
                        req.full_url,
                        code,
                        f'err {secret}',
                        hdrs={},
                        fp=io.BytesIO(b'err'),
                    )
                return _opener

            with self.assertRaises(AAError) as ctx:
                fetch_models(secret, conn=self.conn, opener=make_opener(status))
            self.assertEqual(ctx.exception.code, f'http_{status}')
            self.assertNotIn(secret, str(ctx.exception))
            self.assertNotIn(secret, repr(ctx.exception))

        def url_err_opener(req, timeout=30):
            raise urllib.error.URLError('dns failed')

        with self.assertRaises(AAError) as ctx:
            fetch_models(secret, conn=self.conn, opener=url_err_opener)
        self.assertEqual(ctx.exception.code, 'network')

        def incomplete_read_opener(req, timeout=30):
            raise http.client.IncompleteRead(b'partial')

        with self.assertRaises(AAError) as ctx:
            fetch_models(secret, conn=self.conn, opener=incomplete_read_opener)
        self.assertEqual(ctx.exception.code, 'network')

    def test_missing_evaluations_is_schema_error(self):
        with self.assertRaises(AAError) as ctx:
            normalize({'slug': 's-1', 'name': 'Model 1'})
        self.assertEqual(ctx.exception.code, 'schema')

        payload = json.dumps({
            'intelligence_index_version': 5,
            'pagination': {'page': 1, 'total_pages': 1},
            'data': [{'slug': 's-1', 'name': 'Model 1'}],
        }).encode('utf-8')
        with self.assertRaises(AAError) as ctx:
            fetch_models('some-key', conn=self.conn, opener=lambda req, timeout=30: _FakeResponse(payload))
        self.assertEqual(ctx.exception.code, 'schema')

    def test_shrunk_boundary_50_accepted_49_rejected_keeps_old_snapshot(self):
        save_snapshot(self.conn, 5, self._make_rows(100, prefix='old'), '2026-11-18T00:00:00Z')

        with self.assertRaises(AAError) as ctx:
            save_snapshot(self.conn, 5, self._make_rows(49, prefix='bad'), '2026-11-19T00:00:00Z')
        self.assertEqual(ctx.exception.code, 'shrunk')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM aa_snapshots').fetchone()[0], 1)

        meta, models = latest_snapshot(self.conn)
        self.assertEqual(meta['fetched_at'], '2026-11-18T00:00:00Z')
        self.assertEqual(meta['model_count'], 100)
        self.assertIn('old-0', models)
        self.assertNotIn('bad-0', models)

        saved_count = save_snapshot(self.conn, 5, self._make_rows(50, prefix='half'), '2026-11-19T01:00:00Z')
        self.assertEqual(saved_count, 50)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM aa_snapshots').fetchone()[0], 2)
        meta2, models2 = latest_snapshot(self.conn)
        self.assertEqual(meta2['model_count'], 50)
        self.assertIn('half-0', models2)


if __name__ == '__main__':
    unittest.main()
