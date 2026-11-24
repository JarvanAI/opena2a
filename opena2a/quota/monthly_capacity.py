"""Summarize observed pool usage and comparable task costs by UTC calendar month."""

from collections import defaultdict
from itertools import groupby
from operator import itemgetter
from statistics import median

from ..catalog.inventory import AGENTS, EFFORTS
from ..router.launch import valid_model_id
from ..router.records import load_task_delta_samples, lookup_candidate
from ..router.rules import load_route_rules
from ..timeutil import format_utc, utc_now
from .accounts import is_account_id
from .forecast import load_quota_rules
from .model import POOLS

_MIN_DRIFT_SAMPLES = 3
_DRIFT_THRESHOLD = 20
_HISTORY_START = '0001-01-01T00:00:00Z'


def _task_samples(conn, since, now):
    pools = conn.execute("""
        SELECT DISTINCT account, pool FROM outcomes
        WHERE status = 'completed' AND finished_at BETWEEN ? AND ?
    """, (since, now)).fetchall()
    if not pools:
        return {}
    quota_rules, route_rules = load_quota_rules(), load_route_rules()
    groups = defaultdict(lambda: defaultdict(list))
    for account, pool in pools:
        if not is_account_id(account) or pool not in POOLS:
            continue
        # The last measured month may precede the requested output range.
        samples = load_task_delta_samples(
            conn, account, pool, _HISTORY_START, now, quota_rules=quota_rules, route_rules=route_rules,
        )
        for outcome, deltas in groupby(samples, key=itemgetter(0)):
            choice = lookup_candidate(conn, outcome['route_id'], outcome['candidate_id']).data
            agent, model, effort = (choice[key] for key in ('agent', 'model', 'effort'))
            if agent not in AGENTS or not valid_model_id(model, allow_space=True) or (
                effort is not None and effort not in EFFORTS
            ):
                continue
            for _, delta in deltas:
                if 0 < delta.points <= 100:
                    key = outcome['finished_at'][:7], agent, account, pool, delta.period
                    groups[key][model, effort].append(delta.points)
    return groups


def monthly_pool_capacity(conn, *, months=6, now=None):
    """Return newest-first evidence for the current UTC month and its predecessors.

    Utilization is shared by the pool. Months with readings and no comparable
    task samples have a pool-level row with no model or effort.
    """
    if months < 1:
        raise ValueError('months must be positive')
    current = utc_now(now)
    year, month_index = divmod(max(12, current.year * 12 + current.month - months), 12)
    first_month = f'{year:04d}-{month_index + 1:02d}'
    since = f'{first_month}-01T00:00:00Z'
    end = format_utc(current)
    windows = {
        (month, agent, account, pool, period): (count, max_used)
        for month, agent, account, pool, period, count, max_used in conn.execute("""
            SELECT substr(observed_at, 1, 7), agent, account, pool, period, count(*), max(used_percent)
            FROM quota_observations JOIN quota_runs ON quota_runs.id = run_id
            WHERE quota_runs.ok = 1 AND observed_at BETWEEN ? AND ? AND used_percent BETWEEN 0 AND 100
            GROUP BY substr(observed_at, 1, 7), agent, account, pool, period
        """, (since, end))
        if is_account_id(account) and agent in AGENTS and pool in POOLS
    }
    samples = _task_samples(conn, since, end)
    previous = {}
    rows = []
    for key in sorted(windows.keys() | samples.keys()):
        month, agent, account, pool, period = key
        count, max_used = windows.get(key, (0, None))
        model_samples = samples.get(key, {(None, None): ()})
        for (model, effort), points in sorted(model_samples.items(), key=lambda item: (
            item[0][0] or '', item[0][1] or '',
        )):
            identity = agent, account, pool, period, model, effort
            prior = previous.get(identity)
            typical = median(points) if points else None
            estimate = round(100.0 / typical, 1) if typical else None
            change, drift = None, 'insufficient'
            if typical and prior and prior['median_points_per_task']:
                change = 100 * (prior['median_points_per_task'] - typical) / typical
                if min(len(points), prior['sample_count']) >= _MIN_DRIFT_SAMPLES:
                    drift = ('shrunk' if change < -_DRIFT_THRESHOLD else
                             'expanded' if change > _DRIFT_THRESHOLD else 'stable')

            row = {
                'month': month, 'agent': agent, 'account': account, 'pool': pool, 'model': model,
                'effort': effort, 'period': period, 'sample_count': len(points), 'median_points_per_task': typical,
                'estimated_tasks_per_window': estimate, 'window_observation_count': count, 'max_used_percent': max_used,
                'previous_month_tasks_per_window': prior['estimated_tasks_per_window'] if prior else None,
                'capacity_change_percent': round(change, 1) if change is not None else None, 'drift': drift,
            }
            previous[identity] = row
            if month >= first_month:
                rows.append(row)
    return sorted(rows, key=lambda row: row['month'], reverse=True)
