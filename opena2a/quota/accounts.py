"""Load and validate the private per-account quota configuration (accounts.toml)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
import re
import tomllib
from typing import Any

from ..catalog.inventory import AGENTS
from ..paths import config_dir
from .model import POOLS

SOURCE_KEYS = {'codex': 'codex_profile', 'antigravity': 'agy_account', 'grok': 'grok_account'}
SINGLE_ACCOUNT_AGENTS = frozenset({'claude', 'cursor'})
_ID_RE = re.compile(r'^<[a-z0-9][a-z0-9-]*>$')
_AGYW_PROFILE_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,31}')
_BASE_KEYS = frozenset({
    'id', 'agent', 'plan', 'expires', 'tracked', 'agyw_profile', 'reserved_pools', 'paused_until', 'renews_on',
})
_ALL_SOURCE_KEYS = frozenset(SOURCE_KEYS.values())


class AccountError(Exception):
    def __init__(self, code: str, path: Path | None = None, index: int | None = None):
        parts = [code]
        if path is not None:
            parts.append(str(path))
        if index is not None:
            parts.append(f'index={index}')
        super().__init__(': '.join(parts))
        self.code = code
        self.path = path
        self.index = index

    def cli_message(self) -> str:
        entry = f' (account entry {self.index + 1})' if self.index is not None else ''
        return f'accounts_{self.code}{entry}'


@dataclass(frozen=True)
class Account:
    id: str
    agent: str
    plan: str | None
    source_key: str | None = field(repr=False)
    expires: date | None
    tracked: bool
    agyw_profile: str | None = field(default=None, repr=False)
    reserved_pools: tuple[str, ...] = field(default=(), repr=False)
    paused_until: date | None = None
    renews_on: date | None = None

    def is_paused(self, today: date) -> bool:
        return self.paused_until is not None and today < self.paused_until


def is_account_id(value: object) -> bool:
    return isinstance(value, str) and _ID_RE.fullmatch(value) is not None


def is_agyw_profile(value: object) -> bool:
    return isinstance(value, str) and _AGYW_PROFILE_RE.fullmatch(value) is not None


def _parse_account(item: Any, path: Path, idx: int) -> Account:
    if not isinstance(item, dict):
        raise AccountError('field', path, idx)
    keys = set(item)
    if keys - _BASE_KEYS - _ALL_SOURCE_KEYS:
        raise AccountError('unknown_key', path, idx)
    account_id = item.get('id')
    if not is_account_id(account_id):
        raise AccountError('id', path, idx)
    agent = item.get('agent')
    if agent not in AGENTS:
        raise AccountError('agent', path, idx)
    present_sources = keys & _ALL_SOURCE_KEYS
    allowed = SOURCE_KEYS.get(agent)
    if present_sources - {allowed}:
        raise AccountError('source_key', path, idx)
    source_key = item.get(allowed) if allowed else None
    if source_key is not None and (not isinstance(source_key, str) or not source_key.strip()):
        raise AccountError('source_key', path, idx)
    plan = item.get('plan')
    if plan is not None and (not isinstance(plan, str) or not plan.strip()):
        raise AccountError('field', path, idx)
    expires = item.get('expires')
    if expires is not None and (not isinstance(expires, date) or isinstance(expires, datetime)):
        raise AccountError('expires', path, idx)
    renews_on = item.get('renews_on')
    if renews_on is not None and (not isinstance(renews_on, date) or isinstance(renews_on, datetime)):
        raise AccountError('renews_on', path, idx)
    tracked = item.get('tracked', True)
    if not isinstance(tracked, bool):
        raise AccountError('field', path, idx)
    agyw_profile = item.get('agyw_profile')
    if agyw_profile is not None and (agent != 'antigravity' or not is_agyw_profile(agyw_profile)):
        raise AccountError('agyw_profile', path, idx)
    reserved_pools = item.get('reserved_pools', [])
    if not isinstance(reserved_pools, list) or any(pool not in POOLS for pool in reserved_pools):
        raise AccountError('reserved_pools', path, idx)
    paused_until = None
    if 'paused_until' in item:
        raw_date = item['paused_until']
        try:
            paused_until = date.fromisoformat(raw_date)
            if paused_until.isoformat() != raw_date:
                raise ValueError
        except (TypeError, ValueError):
            raise AccountError('invalid_paused_until', path, idx) from None
    return Account(account_id, agent, plan, source_key, expires, tracked, agyw_profile, tuple(reserved_pools),
                   paused_until=paused_until, renews_on=renews_on)


def load_accounts(path: Path | None = None) -> list[Account]:
    """Read accounts.toml (default config_dir()/accounts.toml); errors name the file and entry index only."""
    target = config_dir() / 'accounts.toml' if path is None else Path(path)
    if not target.is_file():
        raise AccountError('missing', target)
    try:
        with target.open('rb') as fp:
            data = tomllib.load(fp)
    except (OSError, tomllib.TOMLDecodeError):
        raise AccountError('toml', target) from None
    raw = data.get('account', [])
    if not isinstance(raw, list):
        raise AccountError('field', target)
    accounts: list[Account] = []
    seen: set[str] = set()
    seen_sources: set[tuple[str, str]] = set()
    seen_profiles: set[str] = set()
    single_tracked: set[str] = set()
    for idx, item in enumerate(raw):
        account = _parse_account(item, target, idx)
        if account.id in seen:
            raise AccountError('duplicate', target, idx)
        seen.add(account.id)
        if account.source_key is not None:
            source = (account.agent, account.source_key)
            if source in seen_sources:
                raise AccountError('duplicate_source', target, idx)
            seen_sources.add(source)
        if account.agyw_profile is not None:
            if account.agyw_profile in seen_profiles:
                raise AccountError('duplicate_agyw_profile', target, idx)
            seen_profiles.add(account.agyw_profile)
        if account.agent in SINGLE_ACCOUNT_AGENTS and account.tracked:
            if account.agent in single_tracked:
                raise AccountError('single_account', target, idx)
            single_tracked.add(account.agent)
        accounts.append(account)
    return accounts
