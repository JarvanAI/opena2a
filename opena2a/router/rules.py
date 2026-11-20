"""Validated local routing policy and subscription review warnings."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
import math
from pathlib import Path
import re
import tomllib
from typing import NamedTuple

from ..catalog.build import MappingError, load_mapping
from ..catalog.inventory import AGENTS
from ..paths import config_dir
from ..quota.accounts import Account, is_account_id
from ..quota.model import PERIODS, POOLS

_DATA_PATH = Path(__file__).resolve().parents[1] / 'data'
RULES_PATH = _DATA_PATH / 'rules' / 'recommend.toml'
ROLES = ('rootorc', 'suborc', 'worker')
TIERS = ('low', 'medium', 'high', 'frontier')
_RULE_IDS = frozenset({
    'R-rootorc-claude', 'R-daily-medium', 'R-super-pool', 'R-specialty',
    'R-agy-no-orchestrator', 'R-worker-order', 'R-cursor-composer', 'R-subscription-expiry',
    'R-account-paused', 'R-pool-capacity', 'R-quota-posture',
    'R-active-account', 'R-catalog-availability', 'R-pareto-knee', 'R-launch',
})
_ADVICE_ID = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,47}')
_TASK_KIND = re.compile(r'[a-z0-9][a-z0-9-]{0,31}')


class RouteRulesError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class ModelSelector(NamedTuple):
    agent: str
    model: str
    effort: str | None

    def matches(self, combo: tuple[str, str, str | None]) -> bool:
        return self[:2] == combo[:2] and (self.effort is None or self.effort == combo[2])


@dataclass(frozen=True)
class RuleMetadata:
    version: int
    basis: str = field(repr=False)
    premise: str = field(repr=False)
    expires: date | None
    advice_ids: tuple[str, ...]


@dataclass(frozen=True)
class RouteRules:
    version: int
    metadata: dict[str, RuleMetadata]
    rootorc_agents: tuple[str, ...]
    daily_tasks: frozenset[str]
    daily_tiers: tuple[str, ...]
    daily_models: tuple[ModelSelector, ...]
    daily_blocked: tuple[ModelSelector, ...]
    super_tasks: frozenset[str]
    super_tiers: tuple[str, ...]
    super_models: tuple[ModelSelector, ...]
    default_combos: tuple[ModelSelector, ...]
    super_discouraged: tuple[ModelSelector, ...]
    specialty_models: tuple[ModelSelector, ...]
    worker_agents: tuple[str, ...]
    worker_tiers: tuple[str, ...]
    weak_models: tuple[ModelSelector, ...]
    cursor_models: tuple[ModelSelector, ...]
    blocked_models: tuple[ModelSelector, ...]
    grok_review_days: int
    capacity_sample_days: int
    capacity_min_samples: int
    min_unknown_remaining_points: float
    max_open_outcome_hours: int
    windows: dict[tuple[str, str, str], tuple[str, ...]]
    save_below: float
    push_at_least: float
    push_reset_minutes: int
    push_min_credits: int

    @property
    def task_kinds(self) -> frozenset[str]:
        return self.daily_tasks | self.super_tasks

    def expected_periods(self, account: Account, pool: str) -> tuple[str, ...]:
        plan = (account.plan or '').lower()
        return self.windows.get((account.agent, plan, pool), self.windows.get((account.agent, '*', pool), ()))


def _read(path: Path, *, optional: bool = False) -> dict:
    try:
        with path.open('rb') as handle:
            return tomllib.load(handle)
    except FileNotFoundError:
        if optional:
            return {}
        raise RouteRulesError('missing') from None
    except (OSError, ValueError):
        raise RouteRulesError('toml') from None


def load_advice_ids(path: Path | None = None) -> frozenset[str]:
    data = _read(config_dir() / 'advice.toml' if path is None else Path(path), optional=True)
    entries = data.get('advice', [])
    if not isinstance(entries, list):
        raise RouteRulesError('advice_id')
    ids = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise RouteRulesError('advice_id')
        if 'id' not in entry:
            continue
        advice_id = entry['id']
        if not isinstance(advice_id, str) or not _ADVICE_ID.fullmatch(advice_id) or advice_id in ids:
            raise RouteRulesError('advice_id')
        ids.add(advice_id)
    return frozenset(ids)


def _section(data: dict, name: str, fields: str) -> dict:
    values = data.get(name)
    if not isinstance(values, dict) or set(values) != set(fields.split()):
        raise RouteRulesError('field')
    return values


def _strings(value: object, code: str = 'field') -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise RouteRulesError(code)
    if len(set(value)) != len(value):
        raise RouteRulesError(code)
    return tuple(value)


def _enum(value: object, allowed: tuple[str, ...]) -> tuple[str, ...]:
    values = _strings(value)
    if not values or set(values).difference(allowed):
        raise RouteRulesError('field')
    return values


def _positive(value: object, *, integer: bool = True):
    valid_type = type(value) in ((int,) if integer else (int, float))
    if not valid_type or value <= 0 or (type(value) is float and not math.isfinite(value)):
        raise RouteRulesError('field')
    return value


def _tasks(value: object) -> frozenset[str]:
    values = _strings(value)
    if not values or any(not _TASK_KIND.fullmatch(item) for item in values):
        raise RouteRulesError('task_kind')
    return frozenset(values)


def _selectors(value: object, combos: set, *, precise: bool = False) -> tuple[ModelSelector, ...]:
    selectors = []
    for item in _strings(value, 'combination'):
        parts = item.split('/')
        if len(parts) == 2 and not precise:
            parts.append(None)
        if len(parts) != 3:
            raise RouteRulesError('combination')
        selector = ModelSelector(*parts)
        if not any(selector.matches(combo) for combo in combos):
            raise RouteRulesError('combination')
        selectors.append(selector)
    return tuple(selectors)


def _metadata(value: object, version: int) -> dict[str, RuleMetadata]:
    if not isinstance(value, dict) or set(value) != _RULE_IDS:
        raise RouteRulesError('rule_reference')
    result = {}
    references = set()
    for rule_id, entry in value.items():
        if not isinstance(entry, dict) or entry.keys() - {'basis', 'premise', 'expires', 'advice_ids'}:
            raise RouteRulesError('field')
        basis, premise, expires = entry.get('basis'), entry.get('premise'), entry.get('expires')
        if not all(isinstance(text, str) and text.strip() for text in (basis, premise)):
            raise RouteRulesError('field')
        if expires is not None and (not isinstance(expires, date) or isinstance(expires, datetime)):
            raise RouteRulesError('field')
        advice_ids = _strings(entry.get('advice_ids', []), 'advice_reference')
        references.update(advice_ids)
        result[rule_id] = RuleMetadata(version, basis, premise, expires, advice_ids)
    if references and references - load_advice_ids():
        raise RouteRulesError('advice_reference')
    return result


def _windows(value: object) -> dict[tuple[str, str, str], tuple[str, ...]]:
    if not isinstance(value, dict) or set(value).difference(AGENTS):
        raise RouteRulesError('field')
    result = {}
    for agent, plans in value.items():
        if not isinstance(plans, dict):
            raise RouteRulesError('field')
        for plan, pools in plans.items():
            if (plan != '*' and not _TASK_KIND.fullmatch(plan)) or not isinstance(pools, dict):
                raise RouteRulesError('field')
            if set(pools).difference(POOLS):
                raise RouteRulesError('field')
            for pool, periods in pools.items():
                result[agent, plan, pool] = _enum(periods, PERIODS)
    return result


def load_route_rules(path: Path | None = None) -> RouteRules:
    data = _read(RULES_PATH if path is None else Path(path))
    if set(data) != {
        'version', 'rules', 'rootorc', 'daily', 'super', 'worker', 'blocked', 'expiry', 'capacity', 'posture', 'windows',
    }:
        raise RouteRulesError('field')
    version = _positive(data['version'])
    metadata = _metadata(data['rules'], version)
    rootorc = _section(data, 'rootorc', 'agents')
    daily = _section(data, 'daily', 'tasks tiers models defaults exclude_models')
    frontier = _section(data, 'super', 'tasks tiers models defaults allow_discouraged specialty_models')
    worker = _section(data, 'worker', 'agents tiers weak_models cursor_models')
    blocked = _section(data, 'blocked', 'models')
    expiry = _section(data, 'expiry', 'grok_review_days')
    capacity = _section(data, 'capacity', 'sample_days min_samples min_unknown_remaining_points max_open_outcome_hours')
    posture = _section(data, 'posture', 'save_below push_at_least push_reset_minutes push_min_credits')
    daily_tasks, super_tasks = _tasks(daily['tasks']), _tasks(frontier['tasks'])
    if daily_tasks & super_tasks:
        raise RouteRulesError('task_kind')
    try:
        combos = {(row['agent'], row['model'], row.get('effort')) for row in load_mapping(_DATA_PATH / 'aa-map.toml')}
    except MappingError:
        raise RouteRulesError('combination') from None
    daily_models = _selectors(daily['models'], combos)
    super_models = _selectors(frontier['models'], combos)
    daily_combos = {combo for combo in combos if any(item.matches(combo) for item in daily_models)}
    super_combos = {combo for combo in combos if any(item.matches(combo) for item in super_models)}
    save_below = _positive(posture['save_below'], integer=False)
    push_at_least = _positive(posture['push_at_least'], integer=False)
    if push_at_least < save_below:
        raise RouteRulesError('field')
    min_unknown_remaining = _positive(capacity['min_unknown_remaining_points'], integer=False)
    if min_unknown_remaining > 100:
        raise RouteRulesError('field')
    return RouteRules(
        version=version,
        metadata=metadata,
        rootorc_agents=_enum(rootorc['agents'], ('claude',)),
        daily_tasks=daily_tasks,
        daily_tiers=_enum(daily['tiers'], TIERS),
        daily_models=daily_models,
        daily_blocked=_selectors(daily['exclude_models'], combos),
        super_tasks=super_tasks,
        super_tiers=_enum(frontier['tiers'], TIERS),
        super_models=super_models,
        default_combos=_selectors(daily['defaults'], daily_combos, precise=True)
        + _selectors(frontier['defaults'], super_combos, precise=True),
        super_discouraged=_selectors(frontier['allow_discouraged'], super_combos, precise=True),
        specialty_models=_selectors(frontier['specialty_models'], super_combos),
        worker_agents=_enum(worker['agents'], AGENTS),
        worker_tiers=_enum(worker['tiers'], TIERS),
        weak_models=_selectors(worker['weak_models'], combos),
        cursor_models=_selectors(worker['cursor_models'], {combo for combo in combos if combo[0] == 'cursor'}),
        blocked_models=_selectors(blocked['models'], combos),
        grok_review_days=_positive(expiry['grok_review_days']),
        capacity_sample_days=_positive(capacity['sample_days']),
        capacity_min_samples=_positive(capacity['min_samples']),
        min_unknown_remaining_points=min_unknown_remaining,
        max_open_outcome_hours=_positive(capacity['max_open_outcome_hours']),
        windows=_windows(data['windows']),
        save_below=save_below,
        push_at_least=push_at_least,
        push_reset_minutes=_positive(posture['push_reset_minutes']),
        push_min_credits=_positive(posture['push_min_credits']),
    )


def account_rule(account: Account, today: date, rules: RouteRules) -> tuple[str | None, tuple[str, ...]]:
    if not is_account_id(account.id):
        raise RouteRulesError('account_id')
    if account.expires is not None and account.expires < today:
        return 'R-subscription-expiry', ()
    if account.agent != 'grok':
        return None, ()
    if account.expires is None:
        return None, (f'grok_expiry_unknown:{account.id}',)
    if (account.expires - today).days <= rules.grok_review_days:
        return None, (f'grok_expiry_review:{account.id}',)
    return None, ()
