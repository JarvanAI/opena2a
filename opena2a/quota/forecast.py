"""Estimate quota exhaustion from recent observations of the same pool and period."""

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
import tomllib

from ..timeutil import format_utc, utc_now
from .collect import OBSERVATION_ORDER

_RULES_PATH = Path(__file__).resolve().parent.parent / 'data' / 'rules' / 'quota.toml'


@dataclass
class QuotaRules:
    max_age_minutes: int
    lookback_hours: float
    min_span_minutes: float
    reset_drop_points: float


def load_quota_rules(path: Path | None = None) -> QuotaRules:
    with (path or _RULES_PATH).open('rb') as handle:
        data = tomllib.load(handle)
    rules = data['forecast']
    return QuotaRules(data['max_age_minutes'], rules['lookback_hours'],
                      rules['min_span_minutes'], rules['reset_drop_points'])


@dataclass
class Forecast:
    status: str
    rate_per_hour: float | None = None
    exhausts_at: str | None = None
    unused_at_reset: float | None = None
    basis_minutes: float | None = None
    sample_count: int = 0


def load_samples(conn, account: str, pool: str, period: str, since: str) -> list[tuple[str, float]]:
    return [
        (row['observed_at'], row['used_percent'])
        for row in conn.execute(f"""
            WITH ranked AS (
                SELECT observed_at, used_percent,
                       row_number() OVER (PARTITION BY observed_at ORDER BY {OBSERVATION_ORDER}) AS rank
                FROM quota_observations JOIN quota_runs ON quota_runs.id = run_id
                WHERE quota_runs.ok = 1 AND account = ? AND pool = ? AND period = ? AND observed_at >= ?
            )
            SELECT observed_at, used_percent FROM ranked WHERE rank = 1 ORDER BY observed_at
        """, (account, pool, period, since))
    ]


def forecast(
    samples: list[tuple[str, float]], resets_at: str | None, now: str, rules: QuotaRules,
) -> Forecast:
    if samples and samples[-1][1] >= 100:
        return Forecast('exhausted', sample_count=len(samples))
    current_time = utc_now(now)
    reset = utc_now(resets_at) if resets_at is not None else None
    if reset is not None and reset <= current_time:
        return Forecast('reset_passed', sample_count=len(samples))

    start = 0
    for i in range(1, len(samples)):
        if samples[i - 1][1] - samples[i][1] > rules.reset_drop_points:
            start = i
    cutoff = current_time - timedelta(hours=rules.lookback_hours)
    recent = [(utc_now(at), used) for at, used in samples[start:] if utc_now(at) >= cutoff]
    count = len(recent)
    if count < 2:
        return Forecast('insufficient', sample_count=count)

    first_at, first_used = recent[0]
    last_at, last_used = recent[-1]
    span = (last_at - first_at).total_seconds() / 60
    if span <= 0 or span < rules.min_span_minutes:
        return Forecast('insufficient', basis_minutes=span, sample_count=count)
    rate = (last_used - first_used) / (span / 60)
    if rate <= 0:
        return Forecast('idle', rate_per_hour=0.0, basis_minutes=span, sample_count=count)

    out = last_at + timedelta(hours=(100 - last_used) / rate)
    unused = None
    if reset is None:
        status = 'exhausts'
    elif out < reset:
        status = 'exhausts_before_reset'
    else:
        status = 'lasts_to_reset'
        hours_to_reset = (reset - last_at).total_seconds() / 3600
        unused = max(0.0, 100 - (last_used + rate * hours_to_reset))
    return Forecast(status, rate, format_utc(out), unused, span, count)
