"""Fetch, normalize, and snapshot Artificial Analysis free model facts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sqlite3
from typing import Any
import urllib.error
import urllib.request

AA_URL = 'https://artificialanalysis.ai/api/v2/language/models/free'
DAILY_BUDGET = 90
HTTP_TIMEOUT = 30


class AAError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _utc_now(now: datetime | str | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, str):
        dt = datetime.fromisoformat(now.replace('Z', '+00:00'))
    else:
        dt = now
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _recent_request_count(conn: sqlite3.Connection, now_dt: datetime) -> int:
    cutoff = now_dt - timedelta(hours=24)
    count = 0
    for row in conn.execute('SELECT at FROM aa_requests'):
        raw = row['at'] if isinstance(row, sqlite3.Row) else row[0]
        try:
            ts = _utc_now(raw)
        except ValueError:
            continue
        if ts >= cutoff:
            count += 1
    return count


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def normalize(row: dict[str, Any]) -> dict[str, Any]:
    """Normalize a single AA language model row into flat snapshot columns."""
    if not isinstance(row, dict):
        raise AAError('schema')
    slug = row.get('slug')
    name = row.get('name')
    if not isinstance(slug, str) or not slug.strip() or not isinstance(name, str) or not name.strip():
        raise AAError('schema')
    evaluations = row.get('evaluations')
    if not isinstance(evaluations, dict):
        raise AAError('schema')

    cost_obj = _dict(row.get('artificial_analysis_intelligence_index_cost'))
    cost_per_task = _dict(cost_obj.get('cost_per_task'))
    pricing = _dict(row.get('pricing'))
    performance = _dict(row.get('performance'))

    return {
        'slug': slug,
        'name': name,
        'ii': _num(evaluations.get('artificial_analysis_intelligence_index')),
        'cost_per_task': _num(cost_per_task.get('total_cost')),
        'price_in': _num(pricing.get('price_1m_input_tokens')),
        'price_out': _num(pricing.get('price_1m_output_tokens')),
        'price_cache_hit': _num(pricing.get('price_1m_cache_hit_tokens')),
        'price_cache_write': _num(pricing.get('price_1m_cache_write_tokens')),
        'tok_per_sec': _num(performance.get('median_output_tokens_per_second')),
        'ttft_s': _num(performance.get('median_time_to_first_token_seconds')),
    }


def _open_request(opener: Any, req: urllib.request.Request) -> Any:
    if opener is urllib.request.urlopen:
        return opener(req, timeout=HTTP_TIMEOUT)
    return opener(req)


def fetch_models(
    api_key: str,
    *,
    conn: sqlite3.Connection,
    opener: Any = urllib.request.urlopen,
    now: datetime | str | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """Fetch all pages from the AA free language models endpoint with 24h budget enforcement."""
    if not isinstance(api_key, str) or not api_key.strip():
        raise AAError('no_key')

    now_dt = _utc_now(now)
    page = 1
    total_pages = 1
    ii_version: int | None = None
    all_rows: list[dict[str, Any]] = []

    while page <= total_pages:
        if _recent_request_count(conn, now_dt) >= DAILY_BUDGET:
            raise AAError('budget')

        url = f'{AA_URL}?page={page}'
        req = urllib.request.Request(
            url,
            headers={
                'x-api-key': api_key.strip(),
                'User-Agent': 'opena2a',
            },
        )
        cur = conn.execute(
            'INSERT INTO aa_requests (at, status) VALUES (?, ?)',
            (_format_utc(now_dt), 0),
        )
        req_rowid = cur.lastrowid
        conn.commit()

        try:
            with _open_request(opener, req) as resp:
                status = getattr(resp, 'status', 200) or 200
                body = resp.read()
        except urllib.error.HTTPError as err:
            code = int(getattr(err, 'code', 0) or 0)
            conn.execute('UPDATE aa_requests SET status = ? WHERE rowid = ?', (code, req_rowid))
            conn.commit()
            raise AAError(f'http_{code}') from None
        except (urllib.error.URLError, OSError, TimeoutError):
            raise AAError('network') from None

        conn.execute('UPDATE aa_requests SET status = ? WHERE rowid = ?', (int(status), req_rowid))
        conn.commit()

        try:
            payload = json.loads(body.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise AAError('schema') from None

        if not isinstance(payload, dict):
            raise AAError('schema')

        pagination = payload.get('pagination')
        if not isinstance(pagination, dict):
            raise AAError('schema')
        tp = pagination.get('total_pages')
        if isinstance(tp, bool) or not isinstance(tp, int) or tp < 1:
            raise AAError('schema')
        total_pages = tp

        ver = payload.get('intelligence_index_version')
        if isinstance(ver, bool) or not isinstance(ver, (int, float)):
            raise AAError('schema')
        if ii_version is None:
            ii_version = int(ver)

        data = payload.get('data')
        if not isinstance(data, list):
            raise AAError('schema')
        for row in data:
            normalize(row)
            all_rows.append(row)

        page += 1

    assert ii_version is not None
    return ii_version, all_rows


def save_snapshot(
    conn: sqlite3.Connection,
    ii_version: int,
    rows: list[dict[str, Any]],
    fetched_at: str,
) -> int:
    """Normalize and store a complete AA snapshot atomically, refusing drastic shrinkage."""
    by_slug: dict[str, dict[str, Any]] = {}
    for row in rows:
        norm = normalize(row)
        by_slug[norm['slug']] = norm

    prev = conn.execute(
        'SELECT model_count FROM aa_snapshots ORDER BY id DESC LIMIT 1'
    ).fetchone()
    if prev is not None:
        prev_count = int(prev['model_count'])
        if len(by_slug) * 2 < prev_count:
            raise AAError('shrunk')

    if not by_slug:
        raise AAError('schema')

    with conn:
        cur = conn.execute(
            'INSERT INTO aa_snapshots (fetched_at, ii_version, model_count) VALUES (?, ?, ?)',
            (fetched_at, int(ii_version), len(by_slug)),
        )
        snapshot_id = int(cur.lastrowid)
        conn.executemany(
            """
            INSERT INTO aa_models (
                snapshot_id, slug, name, ii, cost_per_task,
                price_in, price_out, price_cache_hit, price_cache_write,
                tok_per_sec, ttft_s
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    snapshot_id,
                    m['slug'],
                    m['name'],
                    m['ii'],
                    m['cost_per_task'],
                    m['price_in'],
                    m['price_out'],
                    m['price_cache_hit'],
                    m['price_cache_write'],
                    m['tok_per_sec'],
                    m['ttft_s'],
                )
                for m in by_slug.values()
            ],
        )
    return snapshot_id


def latest_snapshot(conn: sqlite3.Connection) -> tuple[dict[str, Any], dict[str, dict[str, Any]]] | None:
    """Return (snapshot_meta, {slug: normalized_model_facts}) for the newest snapshot, or None."""
    snap = conn.execute(
        'SELECT id, fetched_at, ii_version, model_count FROM aa_snapshots ORDER BY id DESC LIMIT 1'
    ).fetchone()
    if snap is None:
        return None
    meta = {
        'id': snap['id'],
        'fetched_at': snap['fetched_at'],
        'ii_version': snap['ii_version'],
        'model_count': snap['model_count'],
    }
    models: dict[str, dict[str, Any]] = {}
    rows = conn.execute(
        """
        SELECT slug, name, ii, cost_per_task, price_in, price_out,
               price_cache_hit, price_cache_write, tok_per_sec, ttft_s
        FROM aa_models
        WHERE snapshot_id = ?
        """,
        (snap['id'],),
    )
    for row in rows:
        models[row['slug']] = dict(row)
    return meta, models
