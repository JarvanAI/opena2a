"""Validated local routing policy and subscription review warnings."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import math
from pathlib import Path
import re
import tomllib
from typing import NamedTuple

from ..catalog.build import MappingError, default_mapping_paths, load_mapping
from ..catalog.inventory import AGENTS, EFFORTS, EFFORT_ORDER, valid_model_id
from ..paths import config_dir
from ..quota.accounts import Account, is_account_id
from ..quota.model import PERIODS, POOLS

_DATA_PATH = Path(__file__).resolve().parents[1] / 'data'
RULES_PATH = _DATA_PATH / 'rules' / 'recommend.toml'
LOCAL_RULES_FILE = 'recommend.toml'
STRATEGIES_DIR = 'strategies'
ACTIVE_PROFILE_FILE = 'active-strategy.toml'
_PROFILE_NAME = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}')


def valid_strategy_profile(name: str) -> bool:
    return isinstance(name, str) and _PROFILE_NAME.fullmatch(name) is not None


def strategy_profile_path(name: str) -> Path:
    if not valid_strategy_profile(name):
        raise RouteRulesError('strategy_profile_invalid')
    return config_dir() / STRATEGIES_DIR / f'{name}.toml'


def list_strategy_profiles() -> tuple[str, ...]:
    folder = config_dir() / STRATEGIES_DIR
    if not folder.is_dir() or folder.is_symlink():
        return ()
    names = []
    for path in sorted(folder.glob('*.toml')):
        if path.is_symlink() or not path.is_file():
            continue
        if valid_strategy_profile(path.stem):
            names.append(path.stem)
    return tuple(names)


def active_strategy_profile() -> str | None:
    pointer = config_dir() / ACTIVE_PROFILE_FILE
    if pointer.is_symlink():
        raise RouteRulesError('strategy_profile_invalid')
    try:
        with pointer.open('rb') as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise RouteRulesError('strategy_profile_invalid') from None
    if not isinstance(data, dict) or set(data.keys()) - {'active'}:
        raise RouteRulesError('strategy_profile_invalid')
    active = data.get('active')
    if active is None:
        return None
    if not valid_strategy_profile(active):
        raise RouteRulesError('strategy_profile_invalid')
    return active


def set_active_strategy_profile(name: str | None) -> Path:
    from ..daemon.delivery import atomic_private_text

    pointer = config_dir() / ACTIVE_PROFILE_FILE
    if name is None:
        if pointer.exists() or pointer.is_symlink():
            pointer.unlink()
        return effective_rules_path()
    target = strategy_profile_path(name)
    if target.is_symlink() or not target.is_file():
        raise RouteRulesError('strategy_profile_missing')
    load_route_rules(target)
    atomic_private_text(pointer, f'active = "{name}"\n')
    return target


def effective_rules_path(profile: str | None = None) -> Path:
    """Resolve explicit profile, active local profile, ~/.config/opena2a/recommend.toml, or packaged default."""
    if profile is not None:
        target = strategy_profile_path(profile)
        if target.is_symlink() or not target.is_file():
            raise RouteRulesError('strategy_profile_missing')
        return target
    active = active_strategy_profile()
    if active is not None:
        target = strategy_profile_path(active)
        if target.is_symlink() or not target.is_file():
            raise RouteRulesError('strategy_profile_missing')
        return target
    local = config_dir() / LOCAL_RULES_FILE
    return local if local.is_file() else RULES_PATH
ROLES = ('rootorc', 'suborc', 'worker')
TIERS = ('low', 'medium', 'high', 'frontier')
DIFFICULTIES = ('standard', 'hard')
DOMAINS = ('security', '3d')
LEGACY_TASK_ALIASES: dict[str, tuple[str, str, str | None]] = {
    'frontier': ('design', 'hard', None),
    'research': ('design', 'hard', None),
    '3d': ('design', 'hard', '3d'),
}
A2AOPS_RULE = 'R-a2aops-route'
AUTONOMY_STAGES = ('A', 'B', 'C')
DEFAULT_RULE_REVIEW_DAYS = 14
_RULE_IDS = frozenset({
    'R-daily-medium', 'R-super-pool', 'R-specialty',
    'R-agy-no-orchestrator', 'R-worker-order', 'R-cursor-composer', 'R-subscription-expiry',
    'R-account-paused', 'R-pool-capacity', 'R-quota-posture',
    'R-active-account', 'R-catalog-availability', 'R-pareto-knee', 'R-launch',
})
_ADVICE_ID = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,47}')
_TASK_KIND = re.compile(r'[a-z0-9][a-z0-9-]{0,31}')
_VENDOR_TOKEN = re.compile(r'[a-z][a-z0-9_-]{0,31}')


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
    expires: str | None = None
    advice_ids: tuple[str, ...] = ()
    confirm_with_human: bool = False
    autonomy_stage: str = 'A'
    # Preserve the recommendation warning for existing native TOML dates.
    legacy_expiry: date | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ModelPolicy:
    models: tuple[ModelSelector, ...]
    defaults: tuple[ModelSelector, ...]
    excluded: tuple[ModelSelector, ...]


@dataclass(frozen=True)
class RootorcChoice:
    selector: ModelSelector
    pool: str
    plan: str | None

    def matches(self, combo: tuple[str, str, str | None], pool: str) -> bool:
        return self.pool == pool and self.selector.matches(combo)

    def accepts_plan(self, account: Account) -> bool:
        return self.plan is None or (account.plan or '').lower() == self.plan


@dataclass(frozen=True)
class DomainOverlay:
    name: str
    difficulties: tuple[str, ...]
    models: tuple[ModelSelector, ...] = ()
    defaults: tuple[ModelSelector, ...] = ()
    description: str = ''
    exclude_vendors: tuple[str, ...] = ()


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
    worker_tasks: frozenset[str]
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
    rootorc_policy: ModelPolicy
    worker_policy: ModelPolicy
    task_efforts: dict[str, str]
    task_defaults: dict[str, tuple[ModelSelector, ...]]
    task_descriptions: dict[str, str]
    plan_exclusions: dict[tuple[str, str, str | None], tuple[ModelSelector, ...]]
    rootorc_chain: tuple[RootorcChoice, ...]
    daily_task_models: dict[str, tuple[ModelSelector, ...]] = field(default_factory=dict)
    daily_task_defaults: dict[str, tuple[ModelSelector, ...]] = field(default_factory=dict)
    super_task_models: dict[str, tuple[ModelSelector, ...]] = field(default_factory=dict)
    domains: dict[str, DomainOverlay] = field(default_factory=dict)
    a2aops_model: ModelSelector | None = None
    rule_review_days: int = DEFAULT_RULE_REVIEW_DAYS
    cli_model_overrides: tuple[tuple[ModelSelector, str], ...] = ()
    worker_difficulty_models: dict[str, tuple[ModelSelector, ...]] = field(default_factory=dict)
    worker_difficulty_defaults: dict[str, tuple[ModelSelector, ...]] = field(default_factory=dict)

    @property
    def has_worker_difficulties(self) -> bool:
        return bool(self.worker_difficulty_models or self.worker_difficulty_defaults)

    def worker_models_for(self, difficulty: str = 'standard') -> tuple[ModelSelector, ...]:
        if difficulty in self.worker_difficulty_models:
            return self.worker_difficulty_models[difficulty]
        return self.worker_policy.models

    def resolve_cli_model_id(
        self, agent: str, model: str, effort: str | None, default_cli_model_id: str,
    ) -> str:
        combo = (agent, model, effort)
        for selector, override in self.cli_model_overrides:
            if selector.matches(combo):
                return override
        return default_cli_model_id

    @property
    def orthogonal_routing(self) -> bool:
        return self.version >= 14 or bool(self.domains)

    @property
    def task_kinds(self) -> frozenset[str]:
        return self.daily_tasks | self.super_tasks | self.worker_tasks

    def tasks_for_role(self, role: str) -> frozenset[str]:
        return self.task_kinds if role == 'worker' else self.daily_tasks | self.super_tasks

    def is_hard(self, task: str, difficulty: str = 'standard') -> bool:
        if self.orthogonal_routing:
            return difficulty == 'hard'
        return task in self.super_tasks or difficulty == 'hard'

    def domain_overlay(self, domain: str | None, difficulty: str) -> DomainOverlay | None:
        if domain is None:
            return None
        overlay = self.domains.get(domain)
        if overlay is not None and difficulty in overlay.difficulties:
            return overlay
        return None

    def normalize_request(
        self, role: str, task_kind: str, *,
        specialty: str | None = None, difficulty: str | None = None, domain: str | None = None,
    ) -> tuple[str, str, str, str | None, str | None]:
        """Normalize legacy and 3D inputs into (role, action, difficulty, domain, effective_specialty)."""
        if role not in ROLES:
            raise RouteRulesError('route_input')
        if difficulty is not None and difficulty not in DIFFICULTIES:
            raise RouteRulesError('route_input')
        allowed_domains = set(self.domains) if self.orthogonal_routing else set(DOMAINS)
        if domain is not None and domain not in allowed_domains:
            raise RouteRulesError('route_input')
        if specialty is not None and not valid_model_id(specialty):
            raise RouteRulesError('route_input')
        if domain is not None and specialty is not None and domain != specialty:
            raise RouteRulesError('route_input')

        valid_tasks = self.tasks_for_role(role)
        action = task_kind
        resolved_difficulty = difficulty
        resolved_domain = domain
        effective_specialty = domain if domain is not None else specialty

        if action not in valid_tasks:
            alias = LEGACY_TASK_ALIASES.get(action) if self.orthogonal_routing else None
            if alias is None or alias[0] not in valid_tasks:
                raise RouteRulesError('route_input')
            alias_action, alias_difficulty, alias_domain = alias
            if resolved_difficulty is not None and resolved_difficulty != alias_difficulty:
                raise RouteRulesError('route_input')
            action = alias_action
            resolved_difficulty = alias_difficulty
            if alias_domain is not None:
                if alias_domain not in allowed_domains:
                    raise RouteRulesError('route_input')
                if domain is not None and domain != alias_domain:
                    raise RouteRulesError('route_input')
                # Keep domain='3d' so 3D candidate restrictions (e.g. excluding Neon xhigh) stay intact;
                # legacy task='3d' + specialty='security' retains effective_specialty='security' when active.
                resolved_domain = alias_domain
                if effective_specialty is None:
                    effective_specialty = alias_domain

        if resolved_domain is None and specialty in allowed_domains:
            resolved_domain = specialty

        if resolved_difficulty is None:
            if not self.orthogonal_routing and role == 'suborc' and action in self.super_tasks:
                resolved_difficulty = 'hard'
            elif role == 'suborc' and resolved_domain is not None:
                overlay = self.domains.get(resolved_domain)
                if overlay is not None and overlay.difficulties == ('hard',):
                    resolved_difficulty = 'hard'
                elif not self.orthogonal_routing and resolved_domain == 'security':
                    resolved_difficulty = 'hard'
                else:
                    resolved_difficulty = 'standard'
            else:
                resolved_difficulty = 'standard'

        if self.orthogonal_routing and role == 'suborc':
            allowed_for_difficulty = self.super_tasks if resolved_difficulty == 'hard' else self.daily_tasks
            if action not in allowed_for_difficulty:
                raise RouteRulesError('route_input')

        return role, action, resolved_difficulty, resolved_domain, effective_specialty

    def expected_periods(self, account: Account, pool: str) -> tuple[str, ...]:
        plan = (account.plan or '').lower()
        return self.windows.get((account.agent, plan, pool), self.windows.get((account.agent, '*', pool), ()))

    def excluded_for_plan(self, agent: str, plan: str, task: str | None) -> tuple[ModelSelector, ...]:
        return self.plan_exclusions.get((agent, plan, task), self.plan_exclusions.get((agent, '*', task), ()))

    @property
    def rootorc_rule(self) -> str:
        return 'R-rootorc-chain' if self.rootorc_chain else 'R-rootorc-claude'

    def rootorc_rows(self, models):
        """Yield the highest inventoried effort for each ordered chain entry."""
        for choice in self.rootorc_chain:
            candidates = (
                row for row in models
                if choice.matches((row['agent'], row['model'], row['effort']), row['pool'])
            )
            model = max(candidates, key=lambda row: EFFORT_ORDER.get(row['effort'], -1), default=None)
            if model is not None:
                yield choice, model

    def preferred_combos(
        self, role: str, task: str, *, difficulty: str = 'standard', domain: str | None = None,
    ) -> tuple[ModelSelector, ...]:
        if role == 'rootorc':
            return self.rootorc_policy.defaults
        if role == 'worker':
            if difficulty in self.worker_difficulty_defaults:
                return self.worker_difficulty_defaults[difficulty]
            return self.worker_policy.defaults
        if self.is_hard(task, difficulty):
            overlay = self.domain_overlay(domain, difficulty)
            if overlay is not None and overlay.defaults:
                return overlay.defaults
            return self.task_defaults.get(task, ())
        return self.daily_task_defaults.get(task, ())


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


def _section(data: dict, name: str, fields: str, optional: str = '') -> dict:
    values = data.get(name)
    required = set(fields.split())
    if not isinstance(values, dict) or required - values.keys() or values.keys() - (required | set(optional.split())):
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


def _selectors(
    value: object, combos: set, *, precise: bool = False, nonempty: bool = False,
) -> tuple[ModelSelector, ...]:
    values = _strings(value, 'combination')
    if nonempty and not values:
        raise RouteRulesError('combination')
    selectors = []
    for item in values:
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


def _matching_combos(combos: set, selectors: tuple[ModelSelector, ...]) -> set:
    return {combo for combo in combos if any(selector.matches(combo) for selector in selectors)}


def _model_policy(section: dict, combos: set, legacy: set, blocked: set) -> ModelPolicy:
    models = _selectors(section.get('models', []), combos)
    excluded = _selectors(section.get('exclude_models', []), combos)
    banned = _matching_combos(combos, excluded) | blocked
    allowed = _matching_combos(combos, models) if 'models' in section else legacy
    if 'models' in section and (not allowed or allowed & banned):
        raise RouteRulesError('combination')
    defaults = _selectors(section.get('defaults', []), allowed - banned, precise=True)
    return ModelPolicy(models, defaults, excluded)


def _rootorc_chain(value: object, mapping: list[dict], blocked: set) -> tuple[RootorcChoice, ...]:
    if not isinstance(value, list) or not value:
        raise RouteRulesError('field')
    chain = []
    seen = set()
    for entry in value:
        fields = _section({'entry': entry}, 'entry', 'model pool', 'plan')
        pool, plan = fields['pool'], fields.get('plan')
        if pool not in POOLS or ('plan' in fields and (not isinstance(plan, str) or not _TASK_KIND.fullmatch(plan))):
            raise RouteRulesError('field')
        combos = {
            (row['agent'], row['model'], row.get('effort')) for row in mapping
            if row['pool'] == pool and row['agent'] in ('claude', 'antigravity', 'codex')
        }
        selector, = _selectors([fields['model']], combos - blocked)
        matched = _matching_combos(combos - blocked, (selector,))
        if matched & seen:
            raise RouteRulesError('combination')
        chain.append(RootorcChoice(selector, pool, plan))
        seen |= matched
    return tuple(chain)


def _task_fields(value: object, tasks: frozenset[str]) -> dict:
    if not isinstance(value, dict) or value.keys() - tasks:
        raise RouteRulesError('field')
    return value


def _task_models(fields: dict, combos: set, allowed: set) -> dict[str, tuple[ModelSelector, ...]]:
    models = {}
    for task, values in fields.items():
        selectors = _selectors(values, combos, nonempty=True)
        if not _matching_combos(combos, selectors) <= allowed:
            raise RouteRulesError('combination')
        models[task] = selectors
    return models


def _task_defaults(
    fields: dict, allowed: set, models: dict[str, tuple[ModelSelector, ...]],
) -> dict[str, tuple[ModelSelector, ...]]:
    defaults = {}
    for task, values in fields.items():
        task_allowed = _matching_combos(allowed, models[task]) if task in models else allowed
        defaults[task] = _selectors(values, task_allowed, precise=True, nonempty=True)
    return defaults


def _domains(
    value: object, combos: set, super_pool: set, super_allowed: set,
) -> dict[str, DomainOverlay]:
    if not isinstance(value, dict):
        raise RouteRulesError('field')
    result = {}
    for name, raw in value.items():
        if not isinstance(name, str) or not _TASK_KIND.fullmatch(name):
            raise RouteRulesError('field')
        fields = _section(value, name, 'difficulties', 'models defaults exclude_vendors description')
        difficulties = _enum(fields['difficulties'], DIFFICULTIES)
        exclude_vendors = ()
        if 'exclude_vendors' in fields:
            raw_vendors = fields['exclude_vendors']
            if (not isinstance(raw_vendors, list) or not raw_vendors
                    or any(not isinstance(item, str) or not _VENDOR_TOKEN.fullmatch(item) for item in raw_vendors)
                    or len(raw_vendors) != len(set(raw_vendors))):
                raise RouteRulesError('field')
            exclude_vendors = tuple(raw_vendors)
        if 'standard' in difficulties and (not exclude_vendors or 'models' in fields or 'defaults' in fields):
            raise RouteRulesError('field')
        models = ()
        if 'models' in fields:
            models = _selectors(fields['models'], combos, nonempty=True)
            if not _matching_combos(combos, models) <= super_pool:
                raise RouteRulesError('combination')
        defaults = ()
        if 'defaults' in fields:
            allowed = _matching_combos(super_allowed, models) if models else super_allowed
            defaults = _selectors(fields['defaults'], allowed, precise=True, nonempty=True)
        description = fields.get('description', '')
        if 'description' in fields and (
            not isinstance(description, str) or not description.strip() or not description.isprintable()
        ):
            raise RouteRulesError('field')
        result[name] = DomainOverlay(name, difficulties, models, defaults, description.strip(), exclude_vendors)
    return result


def _plan_exclusions(value: object, combos: set, all_tasks: frozenset[str]) -> dict:
    if not isinstance(value, dict) or value.keys() - set(AGENTS):
        raise RouteRulesError('field')
    result = {}
    for agent, plans in value.items():
        if not isinstance(plans, dict):
            raise RouteRulesError('field')
        agent_combos = {combo for combo in combos if combo[0] == agent}
        for plan in plans:
            if plan != '*' and not _TASK_KIND.fullmatch(plan):
                raise RouteRulesError('field')
            fields = _section(plans, plan, '', 'exclude_models task_exclude_models')
            if 'exclude_models' in fields:
                result[agent, plan, None] = _selectors(fields['exclude_models'], agent_combos)
            for task, selectors in _task_fields(fields.get('task_exclude_models', {}), all_tasks).items():
                result[agent, plan, task] = _selectors(selectors, agent_combos)
    return result


def _rule_expiry(value: object) -> str | None:
    if value is None:
        return None
    if type(value) is date:  # Retain support for existing unquoted TOML local dates.
        return value.isoformat()
    if isinstance(value, str):
        try:
            if date.fromisoformat(value).isoformat() == value:
                return value
        except ValueError:
            pass
    raise RouteRulesError('field')


def _metadata(value: object, version: int, *, has_a2aops: bool) -> dict[str, RuleMetadata]:
    required = {'R-rootorc-claude'} if version <= 5 else {'R-rootorc-chain', 'R-plan-exclusions'}
    if has_a2aops:
        required.add(A2AOPS_RULE)
    if not isinstance(value, dict) or set(value) != _RULE_IDS | required:
        raise RouteRulesError('rule_reference')
    result = {}
    references = set()
    for rule_id, entry in value.items():
        if not isinstance(entry, dict) or entry.keys() - {
            'basis', 'premise', 'expires', 'advice_ids', 'confirm_with_human', 'autonomy_stage',
        }:
            raise RouteRulesError('field')
        basis, premise, expires = entry.get('basis'), entry.get('premise'), entry.get('expires')
        confirm = entry.get('confirm_with_human', False)
        stage = entry.get('autonomy_stage', 'A')
        if type(confirm) is not bool or stage not in AUTONOMY_STAGES:
            raise RouteRulesError('field')
        if not all(isinstance(text, str) and text.strip() for text in (basis, premise)):
            raise RouteRulesError('field')
        advice_ids = _strings(entry.get('advice_ids', []), 'advice_reference')
        references.update(advice_ids)
        result[rule_id] = RuleMetadata(
            version, basis, premise, _rule_expiry(expires), advice_ids, confirm, stage,
            legacy_expiry=expires if type(expires) is date else None,
        )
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


def _cli_model_overrides(section: object, combos: set) -> tuple[tuple[ModelSelector, str], ...]:
    if not isinstance(section, dict) or section.keys() - {'cli_model_overrides'}:
        raise RouteRulesError('field')
    raw = section.get('cli_model_overrides', {})
    if not isinstance(raw, dict):
        raise RouteRulesError('field')
    overrides = []
    for key, target in raw.items():
        if not isinstance(key, str) or not valid_model_id(target, allow_space=True, allow_params=True):
            raise RouteRulesError('field')
        selector, = _selectors([key], combos)
        overrides.append((selector, target))
    return tuple(overrides)


def load_route_rules(path: Path | None = None) -> RouteRules:
    data = _read(effective_rules_path() if path is None else Path(path))
    required = {
        'version', 'rules', 'rootorc', 'daily', 'super', 'worker', 'blocked', 'expiry', 'capacity', 'posture', 'windows',
    }
    if required - data.keys() or data.keys() - (required | {'tasks', 'plans', 'a2aops', 'domains', 'launch'}):
        raise RouteRulesError('field')
    version = _positive(data['version'])
    metadata = _metadata(data['rules'], version, has_a2aops='a2aops' in data)
    legacy_rootorc = version <= 5
    if legacy_rootorc:
        rootorc = _section(data, 'rootorc', 'agents', 'models defaults exclude_models')
    else:
        rootorc = _section(data, 'rootorc', 'chain')
    daily = _section(data, 'daily', 'tasks tiers models defaults exclude_models', 'task_efforts task_models task_defaults')
    frontier = _section(data, 'super', 'tasks tiers models defaults allow_discouraged specialty_models',
                        'task_models task_defaults')
    worker = _section(
        data, 'worker', 'agents tiers cursor_models',
        'tasks weak_models models defaults exclude_models difficulty_models difficulty_defaults',
    )
    blocked = _section(data, 'blocked', 'models')
    expiry = _section(data, 'expiry', 'grok_review_days', 'rule_review_days')
    rule_review_days = expiry.get('rule_review_days', DEFAULT_RULE_REVIEW_DAYS)
    if type(rule_review_days) is not int or rule_review_days < 0:
        raise RouteRulesError('field')
    capacity = _section(data, 'capacity', 'sample_days min_samples min_unknown_remaining_points max_open_outcome_hours')
    posture = _section(data, 'posture', 'save_below push_at_least push_reset_minutes push_min_credits')
    daily_tasks, super_tasks = _tasks(daily['tasks']), _tasks(frontier['tasks'])
    worker_tasks = _tasks(worker['tasks']) if 'tasks' in worker else frozenset()
    orthogonal = version >= 14 or 'domains' in data
    if (not orthogonal and daily_tasks & super_tasks) or worker_tasks & (daily_tasks | super_tasks):
        raise RouteRulesError('task_kind')
    try:
        mapping = load_mapping(default_mapping_paths(_DATA_PATH))
    except MappingError:
        raise RouteRulesError('combination') from None
    combos = {(row['agent'], row['model'], row.get('effort')) for row in mapping}
    daily_models = _selectors(daily['models'], combos)
    super_models = _selectors(frontier['models'], combos)
    daily_combos = _matching_combos(combos, daily_models)
    super_combos = _matching_combos(combos, super_models)
    blocked_models = _selectors(blocked['models'], combos)
    globally_blocked = _matching_combos(combos, blocked_models)
    a2aops_model = None
    if 'a2aops' in data:
        ops_models = {combo for combo in combos - globally_blocked if combo[0] == 'dsh' and combo[2] is None}
        a2aops_model, = _selectors([_section(data, 'a2aops', 'model')['model']], ops_models)
    daily_blocked = _selectors(daily['exclude_models'], combos)
    daily_allowed = daily_combos - globally_blocked - _matching_combos(combos, daily_blocked)
    specialty_models = _selectors(frontier['specialty_models'], super_combos)
    super_pool = super_combos - globally_blocked
    super_allowed = super_pool - _matching_combos(super_pool, specialty_models)

    if legacy_rootorc:
        rootorc_chain = ()
        rootorc_agents = _enum(rootorc['agents'], ('claude',))
        rootorc_combos = {combo for combo in combos if combo[0] in rootorc_agents}
        rootorc_policy = _model_policy(rootorc, rootorc_combos, rootorc_combos, globally_blocked)
    else:
        rootorc_chain = _rootorc_chain(rootorc['chain'], mapping, globally_blocked)
        selectors = tuple(choice.selector for choice in rootorc_chain)
        rootorc_agents = tuple(dict.fromkeys(selector.agent for selector in selectors))
        rootorc_policy = ModelPolicy(selectors, selectors, ())
    worker_agents = _enum(worker['agents'], AGENTS)
    worker_combos = {combo for combo in combos if combo[0] in worker_agents}
    if not (worker.keys() & {'models', 'weak_models'}):
        raise RouteRulesError('field')
    weak_models = _selectors(worker.get('weak_models', []), combos)
    if 'models' in worker and weak_models:
        raise RouteRulesError('combination')
    implicit_worker = {combo for combo in worker_combos if combo[0] in ('grok', 'cursor')}
    implicit_worker |= _matching_combos(worker_combos, weak_models)

    task_efforts = _task_fields(daily.get('task_efforts', {}), daily_tasks)
    daily_task_fields = _task_fields(daily.get('task_models', {}), daily_tasks)
    if task_efforts.keys() & daily_task_fields.keys():
        raise RouteRulesError('field')
    for effort in task_efforts.values():
        if effort not in EFFORTS:
            raise RouteRulesError('field')
        if not any(combo[2] == effort for combo in daily_allowed):
            raise RouteRulesError('combination')
    daily_task_models = _task_models(daily_task_fields, combos, daily_allowed)
    daily_task_defaults = _task_defaults(
        _task_fields(daily.get('task_defaults', {}), daily_tasks), daily_allowed, daily_task_models,
    )
    super_task_models = _task_models(_task_fields(frontier.get('task_models', {}), super_tasks), combos, super_pool)
    task_defaults = _task_defaults(
        _task_fields(frontier.get('task_defaults', {}), super_tasks), super_allowed, super_task_models,
    )
    domains = _domains(data['domains'], combos, super_pool, super_allowed) if 'domains' in data else {}
    cli_model_overrides = _cli_model_overrides(data['launch'], combos) if 'launch' in data else ()
    all_tasks = daily_tasks | super_tasks | worker_tasks
    descriptions = _task_fields(data.get('tasks', {}), all_tasks)
    if 'tasks' in data and (descriptions.keys() != all_tasks or any(
        not isinstance(text, str) or not text.strip() or not text.isprintable() for text in descriptions.values()
    )):
        raise RouteRulesError('field')
    save_below = _positive(posture['save_below'], integer=False)
    push_at_least = _positive(posture['push_at_least'], integer=False)
    if push_at_least < save_below:
        raise RouteRulesError('field')
    min_unknown_remaining = _positive(capacity['min_unknown_remaining_points'], integer=False)
    if min_unknown_remaining > 100:
        raise RouteRulesError('field')
    worker_policy = _model_policy(worker, worker_combos, implicit_worker, globally_blocked)
    worker_allowed = (
        _matching_combos(worker_combos, worker_policy.models)
        if worker_policy.models else implicit_worker
    ) - globally_blocked - _matching_combos(worker_combos, worker_policy.excluded)
    worker_diff_models_raw = worker.get('difficulty_models', {})
    if not isinstance(worker_diff_models_raw, dict) or set(worker_diff_models_raw) - set(DIFFICULTIES):
        raise RouteRulesError('field')
    worker_difficulty_models = {
        diff: _selectors(values, worker_allowed)
        for diff, values in worker_diff_models_raw.items()
    }
    worker_diff_defaults_raw = worker.get('difficulty_defaults', {})
    if not isinstance(worker_diff_defaults_raw, dict) or set(worker_diff_defaults_raw) - set(DIFFICULTIES):
        raise RouteRulesError('field')
    worker_difficulty_defaults = {}
    for diff, values in worker_diff_defaults_raw.items():
        allowed_for_diff = (
            _matching_combos(worker_allowed, worker_difficulty_models[diff])
            if diff in worker_difficulty_models else worker_allowed
        )
        worker_difficulty_defaults[diff] = _selectors(values, allowed_for_diff)
    return RouteRules(
        version=version,
        metadata=metadata,
        rootorc_agents=rootorc_agents,
        daily_tasks=daily_tasks,
        daily_tiers=_enum(daily['tiers'], TIERS),
        daily_models=daily_models,
        daily_blocked=daily_blocked,
        super_tasks=super_tasks,
        super_tiers=_enum(frontier['tiers'], TIERS),
        super_models=super_models,
        default_combos=_selectors(daily['defaults'], daily_allowed, precise=True)
        + _selectors(frontier['defaults'], super_allowed, precise=True),
        super_discouraged=_selectors(frontier['allow_discouraged'], super_combos, precise=True),
        specialty_models=specialty_models,
        worker_agents=worker_agents,
        worker_tasks=worker_tasks,
        worker_tiers=_enum(worker['tiers'], TIERS),
        weak_models=weak_models,
        cursor_models=_selectors(worker['cursor_models'], {combo for combo in combos if combo[0] == 'cursor'}),
        blocked_models=blocked_models,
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
        rootorc_policy=rootorc_policy,
        worker_policy=worker_policy,
        task_efforts=task_efforts,
        task_defaults=task_defaults,
        task_descriptions=descriptions,
        plan_exclusions=_plan_exclusions(data.get('plans', {}), combos, all_tasks),
        rootorc_chain=rootorc_chain,
        daily_task_models=daily_task_models,
        daily_task_defaults=daily_task_defaults,
        super_task_models=super_task_models, domains=domains, a2aops_model=a2aops_model,
        rule_review_days=rule_review_days, cli_model_overrides=cli_model_overrides,
        worker_difficulty_models=worker_difficulty_models,
        worker_difficulty_defaults=worker_difficulty_defaults,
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
