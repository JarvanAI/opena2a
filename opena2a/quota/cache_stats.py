"""Collect per-model input and cache usage from agentsview's daily breakdown."""

from dataclasses import astuple, dataclass
from datetime import date, timedelta
import json

from ..runner import run_command
from ..timeutil import format_utc, utc_now
from .model import QuotaSourceError


@dataclass(frozen=True)
class CacheRow:
    date: str
    model: str
    input_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int


def parse_daily(payload: dict) -> list[CacheRow]:
    daily = payload.get('daily') if isinstance(payload, dict) else None
    if not isinstance(daily, list):
        raise QuotaSourceError('schema')
    rows = []
    for day in daily:
        if not isinstance(day, dict):
            raise QuotaSourceError('schema')
        try:
            calendar_date = date.fromisoformat(day.get('date')).isoformat()
        except (ValueError, TypeError):
            raise QuotaSourceError('schema') from None
        models = day.get('modelBreakdowns') or []
        if not isinstance(models, list):
            raise QuotaSourceError('schema')
        for model in models:
            if not isinstance(model, dict):
                raise QuotaSourceError('schema')
            name = model.get('modelName')
            counts = [model.get(key, 0) for key in ('inputTokens', 'cacheReadTokens', 'cacheCreationTokens')]
            if not isinstance(name, str) or not name or not all(type(n) is int and 0 <= n < 2**63 for n in counts):
                raise QuotaSourceError('schema')
            rows.append(CacheRow(calendar_date, name, *counts))
    return rows


def hit_rate(input_tokens: int, cache_read_tokens: int, cache_write_tokens: int) -> float | None:
    total = input_tokens + cache_read_tokens + cache_write_tokens
    return cache_read_tokens / total if total else None


def collect_cache_stats(conn, *, runner=run_command, days: int = 7, now: str | None = None) -> list[CacheRow]:
    current = utc_now(now)
    try:
        since = current.astimezone().date() - timedelta(days=days - 1)
    except OverflowError:
        raise QuotaSourceError('invalid_days') from None
    output = runner(
        ['agentsview', 'usage', 'daily', '--json', '--breakdown', '--since', since.isoformat(), '--no-sync'],
        timeout=120,
    )
    try:
        rows = parse_daily(json.loads(output))
    except json.JSONDecodeError:
        raise QuotaSourceError('bad_json') from None

    stamp = format_utc(current)
    with conn:
        conn.executemany("""
            INSERT INTO cache_stats (date, model, input_tokens, cache_read_tokens, cache_write_tokens, collected_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(date, model) DO UPDATE SET
                input_tokens = excluded.input_tokens,
                cache_read_tokens = excluded.cache_read_tokens,
                cache_write_tokens = excluded.cache_write_tokens,
                collected_at = excluded.collected_at
        """, ((*astuple(row), stamp) for row in rows))
    return rows


def summarize(rows: list[CacheRow]) -> list[dict]:
    totals = {}
    for row in rows:
        counts = totals.setdefault(row.model, [0, 0, 0])
        counts[0] += row.input_tokens
        counts[1] += row.cache_read_tokens
        counts[2] += row.cache_write_tokens
    return [
        {
            'model': model,
            'input_tokens': counts[0],
            'cache_read_tokens': counts[1],
            'cache_write_tokens': counts[2],
            'hit_rate': hit_rate(*counts),
        }
        for model, counts in sorted(totals.items(), key=lambda item: (-sum(item[1]), item[0]))
    ]
