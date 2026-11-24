"""Read outcome, speed, and cache evidence for advisory routing comparisons."""

from collections import defaultdict
from datetime import timedelta
import json
from statistics import median

from ..quota.cache_stats import hit_rate
from ..timeutil import format_utc, utc_now
from .records import decision_candidate


def _quality_counts(conn, task_kind, since, now):
    overall, task = defaultdict(list), defaultdict(list)
    for row in conn.execute('''
        SELECT d.task_kind, d.role, d.payload, o.candidate_id, o.status, o.human_rating,
               l.agent, l.model, l.effort
        FROM outcomes o JOIN decisions d USING (route_id)
        LEFT JOIN dispatch_links l USING (route_id, target_role)
        WHERE o.finished_at BETWEEN ? AND ?
    ''', (since, now)):
        if row['candidate_id'] == 'deviation':
            if row['agent'] is None:
                continue
            key = (row['agent'], row['model'], row['effort'])
        else:
            candidate = decision_candidate(json.loads(row['payload']), row['role'], row['candidate_id']).data
            key = (candidate['agent'], candidate['model'], candidate['effort'])
        result = row['status'], row['human_rating'] == 'negative'
        overall[key].append(result)
        if row['task_kind'] == task_kind:
            task[key].append(result)
    return overall, task


def _normalized(model):
    return model.strip().casefold()


def load_telemetry(conn, catalog_rows, *, task_kind, days=30, cache_days=7, now=None):
    """Key metrics by (agent, model, effort, cli_model_id) for the supplied shortlist."""
    current = utc_now(now)
    overall, task = _quality_counts(conn, task_kind, format_utc(current - timedelta(days=days)), format_utc(current))
    cache = defaultdict(list)
    local_date = current.astimezone().date()
    for model, *counts in conn.execute(
        'SELECT model, input_tokens, cache_read_tokens, cache_write_tokens FROM cache_stats WHERE date BETWEEN ? AND ?',
        ((local_date - timedelta(days=cache_days - 1)).isoformat(), local_date.isoformat()),
    ):
        cache[_normalized(model)].append(counts)

    rows = {(row['agent'], row['model'], row['effort'], row['cli_model_id']): row for row in catalog_rows}
    speeds = [row['tok_per_sec'] for row in rows.values() if row.get('tok_per_sec') is not None]
    slow_threshold = median(speeds) / 2 if speeds else None
    result = {}
    for key, row in rows.items():
        task_samples = task[key[:3]]
        samples = task_samples if len(task_samples) >= 5 else overall[key[:3]]
        total = len(samples)
        completed = sum(status == 'completed' for status, _ in samples)
        failed = sum(status == 'failed' for status, _ in samples)
        rework = sum(status in ('rework', 'rejected') for status, _ in samples)
        negative = sum(rating for _, rating in samples)
        bad = sum(status in ('failed', 'rework', 'rejected') or rating for status, rating in samples)

        models = {_normalized(row['cli_model_id']), _normalized(row['model'])}
        cache_samples = [sample for name in models for sample in cache.get(name, ())]
        counts = tuple(map(sum, zip(*cache_samples))) if cache_samples else (0, 0, 0)
        cache_tokens = sum(counts)
        cache_rate = hit_rate(*counts)
        speed = row.get('tok_per_sec')
        flags = []
        if total >= 5 and bad / total >= 0.30:
            flags.append('quality_degraded')
        if cache_tokens >= 100_000 and cache_rate < 0.30:
            flags.append('low_cache_hit')
        if speed is not None and speed < slow_threshold:
            flags.append('slow_speed')
        result[key] = {
            'total': total, 'completed': completed, 'failed': failed, 'rework_or_rejected': rework,
            'negative_ratings': negative, 'success_rate': completed / total if total else None,
            'tok_per_sec': speed, 'ttft_s': row.get('ttft_s'),
            'cache_tokens': cache_tokens, 'cache_hit_rate': cache_rate, 'advisory_flags': flags,
        }
    return result


def shadow_order(stats):
    flags = stats['advisory_flags']
    quality = stats['success_rate']
    speed, ttft = stats['tok_per_sec'], stats['ttft_s']
    cache_rate = stats['cache_hit_rate']
    return (
        'quality_degraded' in flags, -quality if quality is not None else 1,
        'slow_speed' in flags, -speed if speed is not None else 0, ttft if ttft is not None else float('inf'),
        'low_cache_hit' in flags, -cache_rate if cache_rate is not None else 1,
    )
