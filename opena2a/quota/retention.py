"""Prune collection history while preserving the evidence quota readers use."""

from dataclasses import dataclass
from datetime import timedelta
import json

from ..timeutil import format_utc, utc_now
from .collect import OBSERVATION_ORDER, _LATEST_ORDER

_BATCH = 500

# Keep the last dated reading per window and one previous monthly boundary for projection.
_OBSERVATIONS = f"""
    WITH ranked AS (
        SELECT quota_observations.rowid AS observation_id, account, pool, period, resets_at,
               row_number() OVER (PARTITION BY account, pool, period ORDER BY {OBSERVATION_ORDER}) AS rank
        FROM quota_observations JOIN quota_runs ON quota_runs.id = run_id
        WHERE quota_runs.ok = 1 AND account IN (SELECT value FROM json_each(:accounts))
    ), dated AS (
        SELECT observation_id, account, pool, period, resets_at,
               first_value(resets_at) OVER (PARTITION BY account, pool, period ORDER BY rank) AS latest_reset,
               row_number() OVER (PARTITION BY account, pool, period, resets_at ORDER BY rank) AS sample
        FROM ranked WHERE resets_at IS NOT NULL
    ), boundaries AS (
        SELECT observation_id, period,
               row_number() OVER (PARTITION BY account, pool, period ORDER BY resets_at DESC) AS boundary
        FROM dated WHERE sample = 1 AND resets_at <= latest_reset
    )
    SELECT rowid FROM quota_observations
    WHERE observed_at < :cutoff AND rowid NOT IN (
        SELECT observation_id FROM ranked WHERE rank = 1
        UNION ALL
        SELECT observation_id FROM boundaries WHERE boundary = 1 OR (period = 'monthly' AND boundary = 2)
    )
    LIMIT :batch
"""

_CREDITS = f"""
    WITH ranked AS (
        SELECT reset_credits.rowid AS credit_id,
               row_number() OVER (PARTITION BY account ORDER BY {_LATEST_ORDER}, reset_credits.rowid DESC) AS rank
        FROM reset_credits JOIN quota_runs ON quota_runs.id = run_id
        WHERE quota_runs.ok = 1 AND account IN (SELECT value FROM json_each(:accounts))
    )
    SELECT rowid FROM reset_credits
    WHERE observed_at < :cutoff AND rowid NOT IN (SELECT credit_id FROM ranked WHERE rank = 1)
      AND NOT (account IN (SELECT value FROM json_each(:accounts))
               AND EXISTS (SELECT 1 FROM json_each(reset_credits.expiries) WHERE value > :now))
    LIMIT :batch
"""

_RUNS = """
    WITH latest_attempts AS (
        SELECT id, row_number() OVER (PARTITION BY source ORDER BY started_at DESC, id DESC) AS rank
        FROM quota_runs
    ), latest_activation AS (
        SELECT run_id, row_number() OVER (PARTITION BY source, agent ORDER BY started_at DESC, id DESC) AS rank
        FROM quota_active_accounts JOIN quota_runs ON id = run_id
    )
    SELECT id FROM quota_runs
    WHERE started_at < :cutoff
      AND id NOT IN (SELECT id FROM latest_attempts WHERE rank = 1)
      AND id NOT IN (SELECT run_id FROM latest_activation WHERE rank = 1)
      AND NOT EXISTS (SELECT 1 FROM quota_observations WHERE run_id = quota_runs.id)
      AND NOT EXISTS (SELECT 1 FROM reset_credits WHERE run_id = quota_runs.id)
    LIMIT :batch
"""


@dataclass(frozen=True)
class PruneResult:
    observations: int = 0
    credits: int = 0
    runs: int = 0


def _delete_batches(conn, table, selection, values):
    count = 0
    while True:
        conn.execute('BEGIN IMMEDIATE')
        with conn:
            deleted = conn.execute(f'DELETE FROM {table} WHERE rowid IN ({selection})', values).rowcount
        count += deleted
        if deleted < _BATCH:
            return count


def prune_quota_history(
    conn, *, accounts, now, retention_days=45, forecast_lookback_hours=24,
) -> PruneResult:
    if not accounts:
        return PruneResult()
    tracked = [account.id for account in accounts if account.tracked]
    age = max(timedelta(days=retention_days), timedelta(hours=forecast_lookback_hours))
    values = {'cutoff': format_utc(utc_now(now) - age), 'now': format_utc(now),
              'accounts': json.dumps(tracked), 'batch': _BATCH}
    credits = _delete_batches(conn, 'reset_credits', _CREDITS, values)
    observations = _delete_batches(conn, 'quota_observations', _OBSERVATIONS, values)
    runs = _delete_batches(conn, 'quota_runs', _RUNS, values)
    return PruneResult(observations, credits, runs)
