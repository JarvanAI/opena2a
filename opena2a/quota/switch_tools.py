"""Read the Codex usage cache and normalize switch-tool quota responses."""

import json
from pathlib import Path

from ..timeutil import from_epoch, parse_iso
from .accounts import Account
from .model import (
    AGY_GROUP_POOLS,
    Observation,
    ParseResult,
    QuotaSourceError,
    ResetCredits,
    period_for_minutes,
    valid_percent,
)


def _read_json(path: Path) -> dict:
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError('schema')
    return data


def read_codex_auth(codex_home: Path) -> tuple[dict[str, dict], str | None, list[str]]:
    accounts_dir = codex_home / 'accounts'
    profiles = accounts_dir / 'profiles'
    current_path = accounts_dir / 'current_profile'
    usages = {}
    current = None
    warnings = []
    if accounts_dir.is_symlink():
        return usages, current, warnings

    if not profiles.is_symlink():
        for path in sorted(profiles.glob('*/usage.json')):
            if path.is_symlink() or path.parent.is_symlink():
                continue
            try:
                usages[path.parent.name] = _read_json(path)
            except (ValueError, OSError):
                warnings.append('codex_auth_bad_cache')
    try:
        if not current_path.is_symlink():
            current = current_path.read_text(encoding='utf-8').strip() or None
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        warnings.append('codex_auth_bad_cache')
    return usages, current, warnings


def _configured(accounts: list[Account], agent: str) -> dict[str, Account]:
    return {account.source_key: account for account in accounts if account.agent == agent and account.source_key}


def parse_codex_auth(usages: dict[str, dict], current_profile: str | None, accounts: list[Account]) -> ParseResult:
    result = ParseResult()
    configured = _configured(accounts, 'codex')
    unknown = len(usages.keys() - configured.keys())
    if unknown:
        result.warnings.append(f'codex_auth_unconfigured={unknown}')

    for profile, account in configured.items():
        if not account.tracked:
            continue
        if profile == current_profile:
            result.active['codex'] = account.id
        usage = usages.get(profile)
        if usage is None:
            continue
        limits = usage.get('rate_limit')
        if not isinstance(limits, dict):
            result.warnings.append(f'codex_auth_no_rate_limit:{account.id}')
            continue
        try:
            observed = parse_iso(usage.get('fetchedAt'))
        except (ValueError, OverflowError):
            result.warnings.append(f'codex_auth_invalid_time:{account.id}')
            continue

        for key in ('primary_window', 'secondary_window'):
            window = limits.get(key)
            if not isinstance(window, dict):
                continue
            seconds = window.get('limit_window_seconds')
            period = period_for_minutes(seconds / 60) if type(seconds) in (int, float) else None
            if period is None:
                result.warnings.append('window_unknown')
                continue
            used = window.get('used_percent')
            if not valid_percent(used):
                result.warnings.append('percent_out_of_range')
                continue
            reset = window.get('reset_at')
            try:
                if reset is not None and type(reset) not in (int, float):
                    raise ValueError
                resets_at = from_epoch(reset, millis=False) if reset is not None else None
            except (ValueError, OverflowError, OSError):
                result.warnings.append(f'codex_auth_invalid_time:{account.id}')
                continue
            result.observations.append(Observation(account.id, 'codex', 'default', period, float(used), resets_at, observed))

        credits = usage.get('rate_limit_reset_credits')
        available = credits.get('available_count') if isinstance(credits, dict) else None
        if type(available) is int and available >= 0:
            result.credits.append(ResetCredits(account.id, observed, available, ()))
    return result


def _observation(
    result: ParseResult, account: Account, pool: str, period: str, used: float,
    reset: str | None, observed: str, source: str,
) -> None:
    if not valid_percent(used):
        result.warnings.append('percent_out_of_range')
        return
    try:
        resets_at = parse_iso(reset) if reset is not None else None
    except (ValueError, OverflowError):
        result.warnings.append(f'{source}_invalid_time:{account.id}')
        return
    result.observations.append(Observation(account.id, account.agent, pool, period, float(used), resets_at, observed))


def parse_agy_auth(payload: dict, accounts: list[Account]) -> ParseResult:
    if not isinstance(payload, dict):
        raise QuotaSourceError('schema')
    version = payload.get('schema_version')
    if type(version) is not int or version != 1:
        raise QuotaSourceError('schema_version')
    data = payload.get('data')
    entries = data.get('accounts') if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise QuotaSourceError('schema')

    result = ParseResult()
    configured = _configured(accounts, 'antigravity')
    unknown = 0
    active_entries = 0
    active_account = None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        is_active = entry.get('active') is True
        active_entries += is_active
        matches = {
            configured[key] for key in (entry.get('alias'), entry.get('id'))
            if isinstance(key, str) and key in configured
        }
        if not matches:
            unknown += 1
            continue
        if len(matches) > 1:
            result.warnings.append('agy_ambiguous_account')
            continue
        account, = matches
        if not account.tracked:
            continue
        if is_active:
            active_account = account.id
        if entry.get('usage_error'):
            result.warnings.append(f'agy_usage_error:{account.id}')
            continue

        try:
            observed = parse_iso(entry.get('updated_at'))
        except (ValueError, OverflowError):
            result.warnings.append(f'agy_invalid_time:{account.id}')
            continue
        groups = entry.get('groups')
        for group in groups if isinstance(groups, list) else []:
            name = group.get('name') if isinstance(group, dict) else None
            pool = AGY_GROUP_POOLS.get(name) if isinstance(name, str) else None
            if pool is None:
                result.warnings.append('agy_unknown_group')
                continue
            buckets = group.get('buckets')
            for bucket in buckets if isinstance(buckets, list) else []:
                if not isinstance(bucket, dict):
                    continue
                period = bucket.get('window')
                if period not in ('5h', 'weekly'):
                    result.warnings.append('window_unknown')
                    continue
                remaining = bucket.get('remaining_percent')
                if remaining is None:
                    fraction = bucket.get('remaining_fraction')
                    if type(fraction) in (int, float) and 0 <= fraction <= 1:
                        remaining = fraction * 100
                if not valid_percent(remaining):
                    result.warnings.append('percent_out_of_range')
                    continue
                _observation(result, account, pool, period, 100 - remaining, bucket.get('reset_time'), observed, 'agy')
    if unknown:
        result.warnings.append(f'agy_unconfigured={unknown}')
    if active_entries > 1:
        result.warnings.append('agy_ambiguous_active')
    elif active_account is not None:
        result.active['antigravity'] = active_account
    return result


def parse_grok_switch(payload: dict, accounts: list[Account], now: str) -> ParseResult:
    quotas = payload.get('quotas') if isinstance(payload, dict) else None
    if not isinstance(quotas, dict):
        raise QuotaSourceError('schema')
    active = payload.get('activeAccountId')
    result = ParseResult()
    configured = _configured(accounts, 'grok')
    unknown = len(quotas.keys() - configured.keys())
    if unknown:
        result.warnings.append(f'grok_unconfigured={unknown}')
    for key, account in configured.items():
        if not account.tracked:
            continue
        if key == active:
            result.active['grok'] = account.id
        quota = quotas.get(key)
        if not isinstance(quota, dict):
            continue
        if quota.get('error'):
            result.warnings.append(f'grok_usage_error:{account.id}')
            continue
        if quota.get('periodType') != 'USAGE_PERIOD_TYPE_WEEKLY':
            result.warnings.append('window_unknown')
            continue
        _observation(result, account, 'default', 'weekly', quota.get('usedPercent'), quota.get('resetAt'), now, 'grok')
    return result
