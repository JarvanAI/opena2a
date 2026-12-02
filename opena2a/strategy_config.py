"""Validated private strategy expectations and review settings."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import os
from pathlib import Path
import re
import tomllib

from .catalog.build import MappingError, default_mapping_paths, load_mapping
from .paths import config_dir
from .platform_compat import private_exact_mode_ok
from .router.rules import (
    DIFFICULTIES, DOMAINS, LEGACY_TASK_ALIASES, ModelSelector, ROLES, RULES_PATH,
    RouteRules, RouteRulesError, _selectors,
)

EXPECTATIONS_FILE = 'strategy-expectations.toml'
RSI_FILE = 'rsi.toml'
INPUTS = ('aa', 'inventory', 'accounts', 'rules', 'expectations')
_IDENTIFIER = re.compile(r'[a-z][a-z0-9-]{0,63}')
_ORIGIN = re.compile(r'Human \d{4}-\d{2}-\d{2}')
_RULE_ID = re.compile(r'R-[a-z][a-z0-9-]{0,47}')
_TRIGGER = re.compile(r'[^\W\d_][^\W\d_\s]*(?: [^\W\d_]+)*', re.UNICODE)


@dataclass(frozen=True)
class Expectation:
    id: str
    kind: str
    role: str | None
    task: str | None
    specialty: str | None
    models: tuple[ModelSelector, ...]
    plan: str | None
    origin: str
    chain_plans: tuple[str | None, ...] | None = None
    require_default: bool = False
    summary: str = ''
    difficulty: str | None = None
    domain: str | None = None


@dataclass(frozen=True)
class LlmReviewSettings:
    enabled: bool = False
    provider: str = 'dsh'
    model: str = 'deepseek-flash'
    max_daily_calls: int = 3
    max_input_chars: int = 6000
    timeout_seconds: int = 45
    cooldown_minutes: int = 30
    notify_on: tuple[str, ...] = ('suspect_regression',)


@dataclass(frozen=True)
class ReviewSettings:
    inputs: tuple[str, ...] = INPUTS
    channel: str = 'feishu'
    throttle_days: int = 1
    baseline: str = 'confirmed'
    confirm_rules: tuple[str, ...] = ()
    review_triggers: tuple[str, ...] = ('核对策略', '核对AR', '策略核对')
    edit_triggers: tuple[str, ...] = ('改RSI',)
    llm_review: LlmReviewSettings = LlmReviewSettings()


def _private_toml(path: Path, *, optional: bool) -> tuple[dict | None, str | None]:
    try:
        with path.open('rb') as handle:
            if not private_exact_mode_ok(os.fstat(handle.fileno()), 0o600):
                raise RouteRulesError('strategy_config_permissions')
            content = handle.read()
    except FileNotFoundError:
        if optional:
            return None, None
        raise RouteRulesError('strategy_config_missing') from None
    try:
        return tomllib.loads(content.decode('utf-8')), sha256(content).hexdigest()
    except ValueError:
        raise RouteRulesError('strategy_config_toml') from None


def _matches(value, pattern: re.Pattern) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _schema(data: dict, fields: set[str], code: str) -> None:
    if type(data.get('version')) is not int or data['version'] != 1 or data.keys() - (fields | {'version'}):
        raise RouteRulesError(code)


def _sequence(value, allowed, code: str, *, empty: bool = True) -> tuple[str, ...]:
    if (not isinstance(value, list) or (not value and not empty)
            or any(not isinstance(item, str) or not allowed(item) for item in value)
            or len(value) != len(set(value))):
        raise RouteRulesError(code)
    return tuple(value)


def _llm_review(data, code: str) -> LlmReviewSettings:
    defaults = LlmReviewSettings()
    limits = {
        'max_daily_calls': (1, 20), 'max_input_chars': (1000, 12000),
        'timeout_seconds': (10, 120), 'cooldown_minutes': (0, 1440),
    }
    if not isinstance(data, dict) or data.keys() - {*limits, 'enabled', 'provider', 'model', 'notify_on'}:
        raise RouteRulesError(code)
    enabled = data.get('enabled', defaults.enabled)
    provider = data.get('provider', defaults.provider)
    model = data.get('model', defaults.model)
    if type(enabled) is not bool or provider != 'dsh' or model not in ('deepseek-flash', 'deepseek-v4-pro'):
        raise RouteRulesError(code)
    counts = {key: data.get(key, getattr(defaults, key)) for key in limits}
    for key, (low, high) in limits.items():
        if type(counts[key]) is not int or not low <= counts[key] <= high:
            raise RouteRulesError(code)
    notify_on = _sequence(data.get('notify_on', list(defaults.notify_on)),
                          ('suspect_regression',).__contains__, code)
    return LlmReviewSettings(enabled=enabled, provider=provider, model=model, notify_on=notify_on, **counts)


def load_settings() -> ReviewSettings:
    data, _ = _private_toml(config_dir() / RSI_FILE, optional=True)
    if data is None:
        return ReviewSettings()
    code = 'strategy_rsi_invalid'
    _schema(data, {
        'inputs', 'channel', 'throttle_days', 'baseline', 'confirm_rules', 'review_triggers', 'edit_triggers', 'llm_review',
    }, code)
    defaults = ReviewSettings()
    channel = data.get('channel', defaults.channel)
    throttle = data.get('throttle_days', defaults.throttle_days)
    baseline = data.get('baseline', defaults.baseline)
    if (channel not in ('feishu', 'file', 'off') or type(throttle) is not int or throttle < 1
            or baseline not in ('confirmed', 'previous')):
        raise RouteRulesError(code)
    trigger = lambda text: len(text) <= 48 and _matches(text, _TRIGGER)
    return ReviewSettings(
        inputs=_sequence(data.get('inputs', list(defaults.inputs)), INPUTS.__contains__, code),
        channel=channel, throttle_days=throttle, baseline=baseline,
        confirm_rules=_sequence(data.get('confirm_rules', []), lambda text: _matches(text, _RULE_ID), code),
        review_triggers=_sequence(data.get('review_triggers', list(defaults.review_triggers)), trigger, code, empty=False),
        edit_triggers=_sequence(data.get('edit_triggers', list(defaults.edit_triggers)), trigger, code, empty=False),
        llm_review=_llm_review(data.get('llm_review', {}), code),
    )


def load_expectations(rules: RouteRules, path: Path | None = None) -> tuple[tuple[Expectation, ...], str | None]:
    data, digest = _private_toml(path if path is not None else config_dir() / EXPECTATIONS_FILE,
                                optional=path is None)
    if data is None:
        return (), None
    code = 'strategy_expectations_invalid'
    _schema(data, {'expectation'}, code)
    entries = data.get('expectation', [])
    if not isinstance(entries, list) or not entries:
        raise RouteRulesError(code)
    try:
        mapping = load_mapping(default_mapping_paths(RULES_PATH.parents[1]))
    except MappingError:
        raise RouteRulesError(code) from None
    combos = {(row['agent'], row['model'], row.get('effort')) for row in mapping}

    expectations = []
    ids: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise RouteRulesError(code)
        identifier, kind, role = (entry.get(key) for key in ('id', 'kind', 'role'))
        task, specialty, plan = (entry.get(key) for key in ('task', 'specialty', 'plan'))
        difficulty, domain = entry.get('difficulty'), entry.get('domain')
        origin, summary = entry.get('origin'), entry.get('summary')
        if kind == 'dispatch_recorded':
            if (entry.keys() - {'id', 'kind', 'origin', 'summary'} or not _matches(identifier, _IDENTIFIER)
                    or identifier in ids or not _matches(origin, _ORIGIN)
                    or not isinstance(summary, str) or not summary.strip()):
                raise RouteRulesError(code)
            try:
                date.fromisoformat(origin.removeprefix('Human '))
            except ValueError:
                raise RouteRulesError(code) from None
            ids.add(identifier)
            expectations.append(Expectation(identifier, kind, None, None, None, (), None, origin,
                                            summary=summary.strip()))
            continue
        if not _matches(identifier, _IDENTIFIER) or identifier in ids or role not in ROLES:
            raise RouteRulesError(code)
        if kind not in ('exclude', 'allow_only', 'prefer_when_present', 'chain'):
            raise RouteRulesError(code)
        field = 'models' if kind in ('allow_only', 'chain') else 'model'
        allowed = {'id', 'kind', 'role', 'task', 'difficulty', 'domain', 'specialty', 'origin', 'summary', field}
        if kind == 'exclude':
            allowed.add('plan')
        if kind == 'chain':
            allowed.add('plans')
        if kind == 'prefer_when_present':
            allowed.add('require_default')
        if entry.keys() - allowed:
            raise RouteRulesError(code)
        if difficulty is not None and difficulty not in DIFFICULTIES:
            raise RouteRulesError(code)
        allowed_domains = set(rules.domains) if rules.domains else set(DOMAINS)
        if domain is not None and (not isinstance(domain, str) or domain not in allowed_domains or role != 'suborc'):
            raise RouteRulesError(code)
        if specialty is not None and (specialty != 'security' or role != 'suborc'):
            raise RouteRulesError(code)
        if domain is not None and specialty is not None and domain != specialty:
            raise RouteRulesError(code)

        resolved_task = task
        resolved_difficulty = difficulty
        resolved_domain = domain if domain is not None else specialty
        if resolved_task is not None:
            if not isinstance(resolved_task, str):
                raise RouteRulesError(code)
            valid_tasks = rules.tasks_for_role(role)
            if resolved_task not in valid_tasks:
                alias = LEGACY_TASK_ALIASES.get(resolved_task) if rules.orthogonal_routing else None
                if alias is None or alias[0] not in valid_tasks:
                    raise RouteRulesError(code)
                alias_action, alias_difficulty, alias_domain = alias
                resolved_task = alias_action
                if resolved_difficulty is None:
                    resolved_difficulty = alias_difficulty
                if alias_domain is not None:
                    if resolved_domain is not None and resolved_domain != alias_domain:
                        raise RouteRulesError(code)
                    resolved_domain = alias_domain
            elif specialty is not None and not rules.orthogonal_routing and resolved_task not in rules.super_tasks:
                raise RouteRulesError(code)

        if rules.orthogonal_routing and role == 'suborc':
            if resolved_difficulty is None:
                if resolved_domain is not None:
                    overlay = rules.domains.get(resolved_domain)
                    if (overlay is not None and overlay.difficulties == ('hard',)) or resolved_domain == 'security':
                        resolved_difficulty = 'hard'
                elif resolved_task is not None:
                    resolved_difficulty = 'standard'
        elif specialty is not None and resolved_task is not None and resolved_task not in rules.super_tasks:
            raise RouteRulesError(code)

        if kind == 'chain' and (role != 'rootorc' or resolved_task is not None or resolved_difficulty is not None or resolved_domain is not None):
            raise RouteRulesError(code)
        if plan is not None and not _matches(plan, _IDENTIFIER):
            raise RouteRulesError(code)
        if not _matches(origin, _ORIGIN) or not isinstance(summary, str) or not summary.strip():
            raise RouteRulesError(code)
        try:
            date.fromisoformat(origin.removeprefix('Human '))
        except ValueError:
            raise RouteRulesError(code) from None

        value = [entry.get(field)] if field == 'model' else entry.get(field)
        try:
            models = _selectors(value, combos)
        except RouteRulesError:
            raise RouteRulesError('strategy_expectation_selector') from None
        if not models or any(a.matches(b) or b.matches(a) for i, a in enumerate(models) for b in models[i + 1:]):
            raise RouteRulesError('strategy_expectation_selector')
        chain_plans = None
        if 'plans' in entry:
            values = entry['plans']
            if (not isinstance(values, list) or len(values) != len(models)
                    or any(plan != '*' and not _matches(plan, _IDENTIFIER) for plan in values)):
                raise RouteRulesError(code)
            chain_plans = tuple(None if plan == '*' else plan for plan in values)
        require_default = entry.get('require_default', False)
        if type(require_default) is not bool:
            raise RouteRulesError(code)
        ids.add(identifier)
        expectations.append(Expectation(
            identifier, kind, role, resolved_task, resolved_domain, models, plan, origin, chain_plans, require_default,
            summary=summary.strip(), difficulty=resolved_difficulty, domain=resolved_domain,
        ))
    return tuple(expectations), digest
