"""Estimate quota exhaustion from recent observations of the same pool and period."""

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
import tomllib

from ..paths import config_dir
from ..timeutil import format_utc, utc_now
from .collect import NETWORK_SOURCES, OBSERVATION_ORDER
from .model import ResetCredits

_RULES_PATH = Path(__file__).resolve().parent.parent / 'data' / 'rules' / 'quota.toml'
_WINDOW_MINUTES = {'weekly': 10080, 'monthly': 43200}


@dataclass
class QuotaRules:
    max_age_minutes: int
    lookback_hours: float
    min_span_minutes: float
    reset_drop_points: float
    min_delta_points: float
    min_window_minutes: float
    reset_match_minutes: float
    inactive_poll_minutes: int = 60
    network_interval_minutes: int | None = None
    local_interval_minutes: int | None = None

    def age_minutes(self, source):
        interval = self.network_interval_minutes if source in NETWORK_SOURCES else self.local_interval_minutes
        return self.max_age_minutes if interval is None else interval


def load_quota_rules(path: Path | None = None) -> QuotaRules:
    if path is None:
        local = config_dir() / 'quota.toml'
        target = local if local.is_file() else _RULES_PATH
    else:
        target = Path(path)
    with target.open('rb') as handle:
        data = tomllib.load(handle)
    rules = data['forecast']
    return QuotaRules(
        max_age_minutes=data['max_age_minutes'],
        lookback_hours=rules['lookback_hours'],
        min_span_minutes=rules['min_span_minutes'],
        reset_drop_points=rules['reset_drop_points'],
        min_delta_points=rules['min_delta_points'],
        min_window_minutes=rules['min_window_minutes'],
        reset_match_minutes=rules['reset_match_minutes'],
        inactive_poll_minutes=data.get('inactive_poll_minutes', 60),
        network_interval_minutes=data.get('network_interval_minutes'),
        local_interval_minutes=data.get('local_interval_minutes'),
    )


@dataclass
class Forecast:
    status: str
    rate_per_hour: float | None = None
    exhausts_at: str | None = None
    unused_at_reset: float | None = None
    basis_minutes: float | None = None
    sample_count: int = 0


def valid_reset_credits(credits: ResetCredits | None, now: str, rules: QuotaRules) -> int:
    if credits is None:
        return 0
    age = utc_now(now) - utc_now(credits.observed_at)
    if not timedelta() <= age <= timedelta(minutes=rules.age_minutes('codex-auth')):
        return 0
    return min(credits.available, sum(expiry > now for expiry in credits.expiries))


def load_samples(
    conn, account: str, pool: str, period: str, since: str, source: str, resets_at: str | None = None,
) -> list[tuple[str, float]]:
    earliest_reset = latest_reset = None
    if resets_at is not None:
        reset = utc_now(resets_at)
        tolerance = timedelta(minutes=load_quota_rules().reset_match_minutes)
        earliest_reset = format_utc(reset - tolerance)
        latest_reset = format_utc(reset + tolerance)
    return [
        (row['observed_at'], row['used_percent'])
        for row in conn.execute(f"""
            WITH ranked AS (
                SELECT observed_at, used_percent,
                       row_number() OVER (PARTITION BY observed_at ORDER BY {OBSERVATION_ORDER}) AS rank
                FROM quota_observations JOIN quota_runs ON quota_runs.id = run_id
                WHERE quota_runs.ok = 1 AND account = ? AND pool = ? AND period = ? AND observed_at >= ?
                  AND source = ? AND (? IS NULL OR resets_at BETWEEN ? AND ?)
            )
            SELECT observed_at, used_percent FROM ranked WHERE rank = 1 ORDER BY observed_at
        """, (account, pool, period, since, source, resets_at, earliest_reset, latest_reset))
    ]


def forecast(
    samples: list[tuple[str, float]], resets_at: str | None, now: str, rules: QuotaRules,
    period: str | None = None,
) -> Forecast:
    current_time = utc_now(now)
    reset = utc_now(resets_at) if resets_at is not None else None
    if reset is not None and reset <= current_time:
        return Forecast('reset_passed', sample_count=len(samples))
    if not samples:
        return Forecast('insufficient')
    if samples[-1][1] >= 100:
        return Forecast('exhausted', sample_count=len(samples))

    start = 0
    if reset is None:
        for i in range(1, len(samples)):
            if samples[i - 1][1] - samples[i][1] > rules.reset_drop_points:
                start = i
    cutoff = current_time - timedelta(hours=rules.lookback_hours)
    observations = ((utc_now(at), used) for at, used in samples[start:])
    recent = [(at, used) for at, used in observations if at >= cutoff]
    count = len(recent)
    min_span = rules.min_span_minutes
    span = None
    if count >= 2:
        first_at, first_used = recent[0]
        last_at, last_used = recent[-1]
        span = (last_at - first_at).total_seconds() / 60
        delta = last_used - first_used
        if span > 0 and span >= min_span and delta <= 0:
            return Forecast('idle', rate_per_hour=0.0, basis_minutes=span, sample_count=count)

    if reset is not None and period in _WINDOW_MINUTES:
        window_start = reset - timedelta(minutes=_WINDOW_MINUTES[period])
        last_at = utc_now(samples[-1][0])
        last_used = samples[-1][1]
        span = (last_at - window_start).total_seconds() / 60
        delta = last_used
        count = 1
        min_span = rules.min_window_minutes
    elif span is None:
        return Forecast('insufficient', sample_count=count)

    if span <= 0 or span < min_span:
        return Forecast('insufficient', basis_minutes=span, sample_count=count)
    if delta <= 0:
        return Forecast('idle', rate_per_hour=0.0, basis_minutes=span, sample_count=count)
    if delta < rules.min_delta_points:
        return Forecast('insufficient', basis_minutes=span, sample_count=count)

    rate = delta / (span / 60)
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
