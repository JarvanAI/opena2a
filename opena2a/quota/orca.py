"""Normalize the active providers' Orca rate limits."""

from ..timeutil import from_epoch
from .accounts import SINGLE_ACCOUNT_AGENTS, Account
from .model import (
    AGY_GROUP_POOLS,
    CURSOR_BUCKET_POOLS,
    Observation,
    ParseResult,
    QuotaSourceError,
    ResetCredits,
    period_for_minutes,
    valid_percent,
)

_PROVIDERS = ('claude', 'codex', 'antigravity', 'grok', 'cursor')


def _epoch(value: int | float) -> str:
    if type(value) not in (int, float):
        raise ValueError
    return from_epoch(value, millis=True)


def _windows(agent: str, limits: dict, warnings: list[str]):
    if agent in ('antigravity', 'cursor'):
        buckets = limits.get('buckets')
        if not isinstance(buckets, list) or not buckets:
            if agent == 'cursor':
                warnings.append('orca_cursor_no_buckets')
            return
        key, pools = (
            ('group', AGY_GROUP_POOLS) if agent == 'antigravity'
            else ('name', CURSOR_BUCKET_POOLS)
        )
        for bucket in buckets:
            name = bucket.get(key) if isinstance(bucket, dict) else None
            pool = pools.get(name) if isinstance(name, str) else None
            if pool is None:
                warnings.append('orca_unknown_bucket')
            else:
                yield pool, None, bucket
        return

    fields = ('weekly',) if agent == 'grok' else ('session', 'weekly', 'monthly')
    if agent == 'claude':
        yield 'default', '5h', limits.get('session')
        yield 'default', 'weekly', limits.get('weekly')
    else:
        for field in fields:
            yield 'default', None, limits.get(field)


def _credits(limits: dict, account: str, observed_at: str, result: ParseResult) -> None:
    block = limits.get('rateLimitResetCredits')
    if not isinstance(block, dict):
        return
    available = block.get('availableCount')
    if type(available) is not int or available < 0:
        return
    expiries = []
    credits = block.get('credits')
    for credit in credits if isinstance(credits, list) else []:
        if not isinstance(credit, dict) or credit.get('status') != 'available':
            continue
        if credit.get('expiresAt') is None:
            continue
        try:
            expiries.append(_epoch(credit['expiresAt']))
        except (ValueError, OverflowError, OSError):
            result.warnings.append('orca_codex_invalid_time')
    result.credits.append(ResetCredits(account, observed_at, available, tuple(sorted(expiries))))


def parse_orca(payload: dict, accounts: list[Account], active: dict[str, str]) -> ParseResult:
    envelope = payload.get('result') if isinstance(payload, dict) and payload.get('ok') is True else None
    providers = envelope.get('rateLimits') if isinstance(envelope, dict) else None
    if not isinstance(providers, dict):
        raise QuotaSourceError('schema')

    result = ParseResult()
    for agent in _PROVIDERS:
        if agent not in providers:
            continue
        limits = providers[agent]
        if not isinstance(limits, dict) or limits.get('status') != 'ok':
            result.warnings.append(f'orca_{agent}_unavailable')
            continue
        candidates = [account.id for account in accounts if account.agent == agent and account.tracked]
        account = active.get(agent)
        if agent in SINGLE_ACCOUNT_AGENTS and len(candidates) == 1:
            account = candidates[0]
        if account not in candidates:
            result.warnings.append(f'orca_{agent}_unattributed')
            continue
        try:
            observed_at = _epoch(limits.get('updatedAt'))
        except (ValueError, OverflowError, OSError):
            result.warnings.append(f'orca_{agent}_invalid_time')
            continue
        result.active[agent] = account
        for pool, period, window in _windows(agent, limits, result.warnings):
            if not isinstance(window, dict):
                continue
            period = period or period_for_minutes(window.get('windowMinutes'))
            if period is None:
                result.warnings.append('window_unknown')
                continue
            used = window.get('usedPercent')
            if not valid_percent(used):
                result.warnings.append('percent_out_of_range')
                continue
            resets = window.get('resetsAt')
            try:
                resets_at = _epoch(resets) if resets is not None else None
            except (ValueError, OverflowError, OSError):
                result.warnings.append(f'orca_{agent}_invalid_time')
                continue
            result.observations.append(Observation(account, agent, pool, period, float(used), resets_at, observed_at))
        if agent == 'codex':
            _credits(limits, account, observed_at, result)
    return result
