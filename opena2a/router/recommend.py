"""Filter and rank local dispatch candidates using cached facts."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import date, timedelta
from itertools import count
import math
import re
from uuid import uuid4

from ..catalog.build import Catalog
from ..catalog.inventory import EFFORTS, EFFORT_ORDER
from ..quota.accounts import Account, is_account_id
from ..quota.collect import SOURCES, ActiveAccount, QuotaRow, latest_active, latest_credits, latest_quota
from ..quota.forecast import Forecast, QuotaRules, forecast, load_samples, valid_reset_credits
from ..quota.model import PERIODS, POOLS, ResetCredits
from ..timeutil import format_utc, utc_now
from .capacity import UNCERTAIN_FLAGS, PoolCapacity, WindowCapacity, current_window, estimate_capacity
from .launch import LaunchSpec, launch_for, valid_model_id
from .records import count_open_outcomes, load_task_deltas
from .reservations import active_reservations, limiting_window
from .rules import ROLES, TIERS, ModelSelector, RouteRules, RouteRulesError, account_rule
from .telemetry import load_telemetry, shadow_order


@dataclass(frozen=True)
class RouteRequest:
    role: str
    task_kind: str
    specialty: str | None = None
    difficulty: str | None = None
    domain: str | None = None
    pin_model: str | None = None
    exclude_vendors: tuple[str, ...] = ()


@dataclass(frozen=True)
class Reason:
    rule: str
    fact: str
    advice_ids: tuple[str, ...] = ()

    def to_payload(self) -> dict:
        payload = {'rule': self.rule, 'fact': self.fact}
        if self.advice_ids:
            payload['advice_ids'] = list(self.advice_ids)
        return payload


@dataclass(frozen=True)
class WindowEvidence:
    estimate: WindowCapacity
    row: QuotaRow | None
    status: str
    prediction: Forecast

    @property
    def unused_tasks_at_reset(self) -> float | None:
        points, typical = self.prediction.unused_at_reset, self.estimate.median_points
        if (self.status == 'ok' and self.row is not None and self.row.resets_at is not None
                and self.prediction.status == 'lasts_to_reset'
                and points is not None and 0 <= points <= 100 and typical is not None and typical > 0):
            return points / typical
        return None

    def to_payload(self) -> dict:
        row = self.row
        return {
            **asdict(self.estimate), 'status': self.status,
            'used_percent': row.used_percent if row else None,
            'source': row.source if row else None,
            'observed_at': row.observed_at if row else None,
            'resets_at': row.resets_at if row else None,
            'flags': [flag for flag in UNCERTAIN_FLAGS if flag == self.status or (row and flag in row.flags)],
            'forecast': asdict(self.prediction),
            'unused_tasks_at_reset': self.unused_tasks_at_reset,
        }


@dataclass(frozen=True)
class QuotaEvidence:
    pool: str
    capacity: PoolCapacity
    windows: tuple[WindowEvidence, ...]
    expected_periods: tuple[str, ...]
    valid_reset_credits: int
    push_evidence: tuple[str, ...]
    open_outcome_count: int
    active_reservations: int | None = None
    reserved_points: float | None = None

    def to_payload(self) -> dict:
        payload = {
            'pool': self.pool, 'tasks_remaining': self.capacity.tasks_remaining, 'quality': self.capacity.quality,
            'limiting_period': self.capacity.limiting_period, 'warnings': list(self.capacity.warnings),
            'expected_periods': list(self.expected_periods), 'windows': [window.to_payload() for window in self.windows],
            'valid_reset_credits': self.valid_reset_credits, 'push_evidence': list(self.push_evidence),
            'fast_hint': '/fast' if self.push_evidence else None,
            'open_outcome_count': self.open_outcome_count,
        }
        if self.active_reservations is not None:
            payload.update(active_reservations=self.active_reservations, reserved_points=self.reserved_points)
        return payload


@dataclass(frozen=True)
class Candidate:
    candidate_id: str
    agent: str
    account: str
    model: str
    cli_model_id: str
    effort: str | None
    covers: tuple[str, ...]
    posture: str
    worker: Candidate | None
    reasons: tuple[Reason, ...]
    quota: QuotaEvidence
    use_agyw: bool
    telemetry: dict | None = None

    @property
    def launch(self) -> LaunchSpec:
        return launch_for(self, use_agyw=self.use_agyw)

    def to_payload(self) -> dict:
        payload = {
            'candidate_id': self.candidate_id, 'agent': self.agent, 'account': self.account,
            'model': self.model, 'cli_model_id': self.cli_model_id, 'effort': self.effort,
            'covers': list(self.covers), 'posture': self.posture,
            'worker': self.worker.to_payload() if self.worker else None, 'launch': self.launch.to_payload(),
            'reasons': [reason.to_payload() for reason in self.reasons], 'quota': self.quota.to_payload(),
        }
        if self.telemetry is not None:
            payload['telemetry'] = self.telemetry
        return payload


@dataclass(frozen=True)
class Exclusion:
    agent: str
    account: str | None
    model: str | None
    effort: str | None
    rule: str
    fact: str
    paused_until: str | None = None

    def to_payload(self) -> dict:
        payload = asdict(self)
        if self.paused_until is None:
            del payload['paused_until']
        return payload


@dataclass(frozen=True)
class Recommendation:
    route_id: str
    role: str
    task_kind: str
    primary: Candidate | None
    fallbacks: tuple[Candidate, ...]
    excluded: tuple[Exclusion, ...]
    warnings: tuple[str, ...]
    facts_as_of: str | None
    task_description: str | None = None
    difficulty: str = 'standard'
    domain: str | None = None
    pin_model: str | None = None
    exclude_vendors: tuple[str, ...] = ()

    def to_payload(self) -> dict:
        payload = {
            'route_id': self.route_id, 'role': self.role, 'task_kind': self.task_kind,
            'difficulty': self.difficulty, 'domain': self.domain,
            'task_description': self.task_description,
            'posture': self.primary.posture if self.primary else None,
            'primary': self.primary.to_payload() if self.primary else None,
            'fallbacks': [candidate.to_payload() for candidate in self.fallbacks],
            'excluded': [exclusion.to_payload() for exclusion in self.excluded],
            'warnings': list(self.warnings), 'facts_as_of': self.facts_as_of,
        }
        if self.pin_model is not None:
            payload['pin_model'] = self.pin_model
        if self.exclude_vendors:
            payload['exclude_vendors'] = list(self.exclude_vendors)
        return payload


def _matches(selectors: tuple[ModelSelector, ...], combo: tuple) -> bool:
    return any(selector.matches(combo) for selector in selectors)


_FAMILY_MARKERS = (
    ('openai', ('gpt-', 'o1', 'o3', 'o4', 'codex')),
    ('anthropic', ('claude', 'opus', 'sonnet', 'haiku', 'fable')),
    ('google', ('gemini',)),
    ('xai', ('grok',)),
    ('deepseek', ('deepseek',)),
)
_PIN_AGENT = re.compile(r'[a-z][a-z0-9_-]{0,31}')
_VENDOR_TOKEN = re.compile(r'[a-z][a-z0-9_-]{0,31}')


def model_family(model: str) -> str | None:
    """Infer the model vendor from a model id prefix or hyphen-bounded marker."""
    folded = model.lower()
    for family, markers in _FAMILY_MARKERS:
        if any(folded.startswith(marker) or f'-{marker}' in folded for marker in markers):
            return family
    return None


def _parsed_pin(pin: str) -> tuple[str, str, str | None]:
    parts = pin.split('/')
    if len(parts) not in (2, 3) or not all(parts):
        raise RouteRulesError('pin_model_invalid')
    agent, model, *rest = parts
    effort = rest[0] if rest else None
    if _PIN_AGENT.fullmatch(agent) is None or not valid_model_id(model):
        raise RouteRulesError('pin_model_invalid')
    if effort is not None and effort not in EFFORTS:
        raise RouteRulesError('pin_model_invalid')
    return agent, model, effort


def _eval_fact(agent: str, model: str, effort: str | None, pin, vendors: frozenset[str]) -> str | None:
    if pin is not None:
        pinned_agent, pinned_model, pinned_effort = pin
        if agent != pinned_agent or model != pinned_model or (pinned_effort is not None and effort != pinned_effort):
            return 'pin_model_mismatch'
    family = model_family(model)
    if vendors and (agent.lower() in vendors or (family is not None and family in vendors)):
        return 'vendor_excluded'
    return None


def _eligible(row: dict, request: RouteRequest, rules: RouteRules) -> tuple[str, str, int, bool]:
    """Return the governing rule, eligibility fact, role priority, and specialty match."""
    agent, model, effort = combo = row['agent'], row['model'], row['effort']
    tier = row['tier']
    difficulty = request.difficulty or 'standard'
    super_task = rules.is_hard(request.task_kind, difficulty)
    daily_suborc = request.role == 'suborc' and not super_task
    daily_model = daily_suborc and _matches(rules.daily_models, combo)
    overlay = rules.domain_overlay(request.domain, difficulty) if request.role == 'suborc' else None
    effective_specialty = request.specialty or request.domain
    task_models = ()
    if request.role == 'suborc':
        if super_task:
            task_models = (overlay.models if overlay is not None and overlay.models
                           else rules.super_task_models.get(request.task_kind, ()))
        else:
            task_models = rules.daily_task_models.get(request.task_kind, ())
    required_effort = rules.task_efforts.get(request.task_kind) if request.role == 'suborc' and not super_task else None
    explicit_effort = daily_model and required_effort is not None and effort == required_effort
    explicit_task_model = effort is not None and combo in task_models
    preferred = rules.preferred_combos(request.role, request.task_kind, difficulty=difficulty, domain=request.domain)
    policy_override = explicit_task_model or explicit_effort or _matches(preferred, combo)
    if _matches(rules.blocked_models, combo) or (agent == 'antigravity' and 'orchestrator' in model.lower()):
        return 'R-agy-no-orchestrator', 'orchestrator_forbidden', 0, False
    if row['status'] == 'forbidden':
        return 'R-catalog-availability', 'label_forbidden', 0, False
    is_specialty_model = request.role == 'suborc' and super_task and _matches(rules.specialty_models, combo)
    specialty_overlay_active = (
        effective_specialty is not None
        and (not rules.orthogonal_routing or rules.domain_overlay(effective_specialty, difficulty) is not None)
    )
    specialty_matched = is_specialty_model and specialty_overlay_active and effective_specialty in row['specialty']
    if is_specialty_model and not specialty_matched:
        return 'R-specialty', 'specialty_required', 0, False
    if specialty_matched and request.domain != effective_specialty:
        sec_overlay = rules.domain_overlay(effective_specialty, difficulty) if rules.orthogonal_routing else None
        effective_whitelist = (sec_overlay.models if sec_overlay is not None and sec_overlay.models
                               else rules.super_task_models.get(request.task_kind, ()))
    else:
        effective_whitelist = task_models
    if effective_whitelist and not _matches(effective_whitelist, combo):
        if super_task:
            return 'R-super-pool', 'super_pool_ineligible', 0, False
        same_model = any(selector[:2] == combo[:2] for selector in task_models)
        fact = 'task_effort_required' if same_model else 'daily_model_not_allowed'
        return 'R-daily-medium', fact, 0, False
    if 'knee' in row['flags'] and not policy_override:
        return 'R-pareto-knee', 'knee', 0, False
    if row['status'] == 'discouraged' and not policy_override and not (
        request.role == 'suborc' and super_task and _matches(rules.super_discouraged, combo)
    ):
        return 'R-catalog-availability', 'label_discouraged', 0, False
    if row['pool'] not in POOLS:
        return 'R-catalog-availability', 'pool_unmapped', 0, False
    if request.role == 'rootorc':
        policy = rules.rootorc_policy
        allowed = not policy.models or _matches(policy.models, combo)
        fact = 'role_eligible' if allowed and not _matches(policy.excluded, combo) else 'rootorc_model_not_allowed'
        return rules.rootorc_rule, fact, 0, False
    if request.role == 'worker':
        policy = rules.worker_policy
        worker_models = rules.worker_models_for(difficulty)
        if worker_models:
            allowed = _matches(worker_models, combo)
        else:
            allowed = agent in ('grok', 'cursor') or _matches(rules.weak_models, combo)
        if not allowed or _matches(policy.excluded, combo):
            return 'R-worker-order', 'worker_model_not_allowed', 0, False
        if (agent == 'cursor' and model == 'composer-2.5' and tier == 'unknown'
                and row['pool'] == 'cursor-models' and _matches(rules.cursor_models, combo)):
            return 'R-cursor-composer', 'role_eligible', rules.worker_agents.index(agent), False
        fact = 'role_eligible' if tier in rules.worker_tiers else 'tier_not_allowed'
        return 'R-worker-order', fact, rules.worker_agents.index(agent), False
    if super_task:
        explicit_override = tier in ('medium', 'high') and (explicit_task_model or (effort is not None and combo in rules.super_models))
        if (tier not in rules.super_tiers and not explicit_override) or not _matches(rules.super_models, combo):
            return 'R-super-pool', 'super_pool_ineligible', 0, False
        if is_specialty_model:
            spec_priority = next((idx for idx, sel in enumerate(rules.specialty_models) if sel.matches(combo)), 0)
            return 'R-specialty', 'role_eligible', spec_priority, True
        return 'R-super-pool', 'role_eligible', max(len(rules.specialty_models), 1), False
    fact = 'role_eligible'
    if _matches(rules.daily_blocked, combo):
        fact = 'special_purpose_only'
    elif required_effort is not None and not daily_model:
        fact = 'daily_model_not_allowed'
    elif required_effort is not None and effort != required_effort:
        fact = 'task_effort_required'
    elif tier not in rules.daily_tiers and not (explicit_task_model or (explicit_effort and tier in rules.super_tiers)):
        fact = 'tier_not_allowed'
    return 'R-daily-medium', fact, 0 if daily_model else 1, False


def _pool(account: Account, model: str, catalog_pool: str) -> str:
    if account.agent == 'antigravity' and (account.plan or '').lower() == 'pro' and model == 'gemini-4-argon':
        return 'argon'
    return catalog_pool


def _identity(account: Account, active: dict[str, ActiveAccount]) -> tuple[bool, str | None, str | None]:
    if not account.tracked and account.agent not in ('dsh', 'opencode'):
        return False, 'account_untracked', None
    if not account.tracked:
        return False, None, None
    state = active.get(account.agent)
    if state is None:
        return False, None, None
    if state.account == account.id:
        warning = f'active_account_stale:{account.id}' if state.status == 'stale' else None
        isolate = state.status == 'stale' and account.agent == 'antigravity' and account.agyw_profile is not None
        return isolate, None, warning
    if account.agent == 'antigravity':
        if account.agyw_profile is not None:
            return True, None, None
        return False, 'isolation_profile_missing', None
    return False, 'active_account_unknown' if state.account is None else 'account_not_active', None


def _quota_evidence(
    conn, account: Account, pool: str, rows: list[QuotaRow], credits: ResetCredits | None,
    rules: RouteRules, quota_rules: QuotaRules, now: str,
) -> tuple[QuotaEvidence, list[str]]:
    required = rules.expected_periods(account, pool)
    open_count, stale_open = count_open_outcomes(conn, account.id, pool, now, rules)
    warnings = []
    if account.tracked and not required:
        warnings.append(f'capacity_windows_unconfigured:{account.id}')
    if stale_open:
        warnings.append(f'open_outcome_stale:{account.id}')
    delta_since = format_utc(utc_now(now) - timedelta(days=rules.capacity_sample_days))
    deltas = load_task_deltas(conn, account.id, pool, delta_since, now, quota_rules=quota_rules, route_rules=rules)
    capacity = estimate_capacity(rows, deltas, rules, now, expected_periods=required)
    lookback = format_utc(utc_now(now) - timedelta(hours=quota_rules.lookback_hours))
    windows = []
    by_period = {row.period: row for row in rows}
    for estimate in capacity.windows:
        row = by_period.get(estimate.period)
        if row is None:
            status, prediction = 'no_data', Forecast('insufficient')
        elif current_window(row, now):
            status = 'ok'
            samples = load_samples(conn, account.id, pool, row.period, lookback, row.source, row.resets_at)
            prediction = forecast(samples, row.resets_at, now, quota_rules, row.period)
        else:
            status = 'stale'
            if row.resets_at is not None and row.resets_at <= now and 'stale' not in row.flags:
                status = 'reset_passed'
            prediction = Forecast(status)
        windows.append(WindowEvidence(estimate, row, status, prediction))

    valid_credits = valid_reset_credits(credits, now, quota_rules)
    push_evidence = []
    if capacity.tasks_remaining is not None and capacity.tasks_remaining >= rules.push_at_least:
        limiting = by_period[capacity.limiting_period]
        if limiting.resets_at is not None:
            time_left = utc_now(limiting.resets_at) - utc_now(now)
            if timedelta() < time_left <= timedelta(minutes=rules.push_reset_minutes):
                push_evidence.append('limiting_reset_near')
        if valid_credits >= rules.push_min_credits:
            push_evidence.append('valid_reset_credits')
    evidence = QuotaEvidence(pool, capacity, tuple(windows), required, valid_credits, tuple(push_evidence), open_count)
    return evidence, warnings


def unused_quota_windows(conn, accounts, rows, credits, active, rules, quota_rules, now):
    """Yield the limiting-window forecasts that meet the existing reset-near rule."""
    groups = {}
    for row in rows:
        if row.pool in POOLS and row.period in PERIODS and row.source in SOURCES:
            groups.setdefault((row.account, row.pool), []).append(row)
    tracked = {item.id: item for item in accounts if item.tracked}
    credits = {item.account: item for item in credits}
    for (account_id, pool), readings in groups.items():
        account = tracked.get(account_id)
        identity = active.get(account.agent) if account else None
        if account is None or identity is None or identity.status != 'known' or identity.account != account_id:
            continue
        evidence, _ = _quota_evidence(conn, account, pool, readings, credits.get(account_id),
                                      rules, quota_rules, now)
        if 'limiting_reset_near' in evidence.push_evidence:
            for window in evidence.windows:
                if (window.estimate.period == evidence.capacity.limiting_period
                        and window.prediction.status == 'lasts_to_reset'
                        and window.prediction.unused_at_reset is not None
                        and window.prediction.unused_at_reset > 0):
                    yield window


def _capacity_rank(capacity: PoolCapacity, save_below: float) -> tuple[int, float]:
    remaining = capacity.tasks_remaining
    if remaining is None:
        if capacity.quality == 'nearly_exhausted':
            return 2, 0
        return 1, 0
    return (0 if remaining >= save_below else 2), -remaining


def _limiting_used_percent(quota: QuotaEvidence) -> float:
    # Without task estimates, use the tightest current window by percent.
    window = limiting_window(quota)
    return window.row.used_percent if window else math.inf


def _primary_reset_rank(quota: QuotaEvidence, now: str) -> tuple[int, str]:
    """Rank pools by their primary (longest) tracked window's next reset time."""
    if quota.expected_periods:
        primary_period = max(quota.expected_periods, key=PERIODS.index)
        windows = [window for window in quota.windows if window.estimate.period == primary_period]
    else:
        windows = [window for window in quota.windows if window.estimate.period in PERIODS]
    valid = [
        window for window in windows
        if window.status == 'ok' and window.row is not None
        and window.row.resets_at is not None and window.row.resets_at > now
    ]
    if not valid:
        return 1, ''
    primary = max(valid, key=lambda window: PERIODS.index(window.estimate.period))
    return 0, primary.row.resets_at


def _facts_as_of(primary: Candidate | None) -> str | None:
    if primary is None:
        return None
    observations = []
    for candidate in (item for item in (primary, primary.worker) if item is not None):
        expected = candidate.quota.expected_periods
        if not expected:
            return None
        by_period = {item.estimate.period: item.row for item in candidate.quota.windows}
        for period in expected:
            row = by_period[period]
            if row is None or row.observed_at is None:
                return None
            observations.append(row.observed_at)
    return min(observations, default=None)


def recommend(
    conn, request: RouteRequest, *, accounts: list[Account], rules: RouteRules, quota_rules: QuotaRules,
    catalog: Catalog, now: str, today: date, include_reservations: bool = False, include_telemetry: bool = True,
) -> Recommendation:
    role, action, difficulty, domain, effective_specialty = rules.normalize_request(
        request.role, request.task_kind,
        specialty=request.specialty, difficulty=request.difficulty, domain=request.domain,
    )
    request = RouteRequest(
        role, action, specialty=effective_specialty, difficulty=difficulty, domain=domain,
        pin_model=request.pin_model, exclude_vendors=request.exclude_vendors,
    )
    if any(not is_account_id(account.id) for account in accounts):
        raise RouteRulesError('account_id')
    pin = _parsed_pin(request.pin_model) if request.pin_model else None
    if any(_VENDOR_TOKEN.fullmatch(item.strip().lower()) is None for item in request.exclude_vendors):
        raise RouteRulesError('exclude_vendor_invalid')
    vendors = frozenset(item.strip().lower() for item in request.exclude_vendors)
    domain_overlay = rules.domain_overlay(domain, difficulty)
    domain_vendors = frozenset(domain_overlay.exclude_vendors) if domain_overlay is not None else frozenset()

    now = format_utc(now)
    rootorc_rows = {
        (row['agent'], row['model'], row['effort'], row['pool']): (rank, choice)
        for rank, (choice, row) in enumerate(rules.rootorc_rows(catalog.rows))
    } if request.role == 'rootorc' else {}
    active = latest_active(conn, accounts, now, quota_rules)
    credits = {item.account: item for item in latest_credits(conn, quota_rules, now=now)}
    quota_rows = {}
    for row in latest_quota(conn, accounts, now, quota_rules):
        if row.period in PERIODS and row.pool in POOLS and row.source in SOURCES:
            quota_rows.setdefault((row.account, row.pool), []).append(row)
    pools = {}
    warnings = dict.fromkeys(
        warning for warning in catalog.warnings if warning in ('aa_snapshot_missing',)
    )
    if any(warning.startswith('aa_snapshot_stale:') for warning in catalog.warnings):
        warnings['aa_snapshot_stale'] = None
    if any(warning.startswith('inventory_') for warning in catalog.warnings):
        warnings['inventory_review'] = None
    if any(warning.startswith(('label_', 'default_', 'specialty_', 'aa_slug_')) for warning in catalog.warnings):
        warnings['catalog_premise_review'] = None
    for rule_id, meta in rules.metadata.items():
        if meta.legacy_expiry is not None and meta.legacy_expiry < today:
            warnings[f'rule_premise_review:{rule_id}'] = None

    def reason(rule, fact):
        meta = rules.metadata[rule]
        return Reason(rule, fact, meta.advice_ids)

    def choices(role, excluded):
        role_request = replace(request, role=role)
        suborc_agents = tuple(dict.fromkeys(
            ('codex', 'antigravity', *(selector.agent for selector in (*rules.daily_models, *rules.super_models))),
        ))
        agents = {
            'rootorc': rules.rootorc_agents, 'suborc': suborc_agents, 'worker': rules.worker_agents,
        }[role]
        role_rule = {'rootorc': rules.rootorc_rule, 'suborc': 'R-daily-medium', 'worker': 'R-worker-order'}[role]
        fixed_rootorc_order = role == 'rootorc' and bool(rules.rootorc_chain)
        super_suborc = role == 'suborc' and rules.is_hard(request.task_kind, difficulty)
        daily_suborc = role == 'suborc' and not super_suborc
        defaults = rules.preferred_combos(role, request.task_kind, difficulty=difficulty, domain=domain)
        if super_suborc:
            role_rule = 'R-super-pool'
        plan_rule = 'R-plan-exclusions' if 'R-plan-exclusions' in rules.metadata else role_rule
        result = []
        for agent in agents:
            agent_accounts = [account for account in accounts if account.agent == agent]
            if excluded is not None:
                excluded.extend(
                    Exclusion(agent, account.id, None, None, 'R-account-paused', 'account_paused',
                              paused_until=account.paused_until.isoformat())
                    for account in agent_accounts if account.is_paused(today)
                )
            rows = [row for row in catalog.rows if row['agent'] == agent
                    and valid_model_id(row['model']) and valid_model_id(row['cli_model_id'], allow_space=True, allow_params=True)
                    and (row['effort'] is None or row['effort'] in EFFORTS)]
            if not agent_accounts or not rows:
                if excluded is not None:
                    fact = 'inventory_unavailable' if agent_accounts else 'account_unconfigured'
                    excluded.append(Exclusion(agent, None, None, None, role_rule, fact))
                continue

            for account in agent_accounts:
                if account.is_paused(today):
                    continue
                plan = (account.plan or '').lower()
                plan_models = rules.excluded_for_plan(agent, plan, None)
                plan_models += rules.excluded_for_plan(agent, plan, request.task_kind)
                isolate, identity_error, identity_warning = _identity(account, active)
                expiry_rule, expiry_warnings = account_rule(account, today, rules)
                if identity_error is None:
                    warnings.update(dict.fromkeys(expiry_warnings))
                for row in rows:
                    model, effort, tier = row['model'], row['effort'], row['tier']
                    combo = (agent, model, effort)
                    if _matches(plan_models, combo):
                        if excluded is not None:
                            excluded.append(Exclusion(agent, account.id, model, effort, plan_rule, 'plan_model_excluded'))
                        continue
                    chain_rank = 0
                    if fixed_rootorc_order:
                        rung = rootorc_rows.get((*combo, row['pool']))
                        if rung is None or not rung[1].accepts_plan(account):
                            if excluded is not None:
                                rule = plan_rule if rung is not None else role_rule
                                fact = 'plan_model_excluded' if rung is not None else 'rootorc_model_not_allowed'
                                excluded.append(Exclusion(agent, account.id, model, effort, rule, fact))
                            continue
                        chain_rank = rung[0]
                    preference = next((index for index, item in enumerate(defaults) if item.matches(combo)), len(defaults))
                    preferred = preference < len(defaults)
                    rule, fact, priority, specialized = _eligible(row, role_request, rules)
                    if fact == 'role_eligible' and specialized and plan != 'ultra':
                        fact = 'plan_model_unsupported'
                    if fact == 'role_eligible' and rule == 'R-cursor-composer' and plan != 'legacy':
                        fact = 'plan_model_unsupported'
                    if fact == 'role_eligible' and identity_error is not None:
                        rule, fact = 'R-active-account', identity_error
                    if fact == 'role_eligible' and expiry_rule:
                        rule, fact = expiry_rule, 'subscription_expired'
                    if fact == 'role_eligible' and domain_vendors and _eval_fact(
                        agent, model, effort, None, domain_vendors,
                    ) == 'vendor_excluded':
                        rule, fact = 'R-specialty', 'domain_vendor_excluded'

                    if fact != 'role_eligible':
                        if excluded is not None:
                            excluded.append(Exclusion(agent, account.id, model, effort, rule, fact))
                        continue

                    pool = _pool(account, model, row['pool'])
                    key = (account.id, pool)
                    if key not in pools:
                        pools[key], pool_warnings = _quota_evidence(
                            conn, account, pool, quota_rows.get(key, []), credits.get(account.id), rules, quota_rules, now,
                        )
                        warnings.update(dict.fromkeys(pool_warnings))
                        if include_reservations:
                            holds, points = active_reservations(conn, *key, now=now)
                            pools[key] = replace(pools[key], active_reservations=holds, reserved_points=points)
                    quota = pools[key]
                    if quota.capacity.quality in ('exhausted', 'stale_exhausted'):
                        if excluded is not None:
                            fact = 'quota_exhausted' if quota.capacity.quality == 'exhausted' else 'stale_exhausted'
                            excluded.append(Exclusion(agent, account.id, model, effort, 'R-pool-capacity', fact))
                        continue
                    # Pins apply to the requested role after account, quota, and launch checks.
                    if role == request.role and (pin is not None or vendors):
                        eval_fact = _eval_fact(agent, model, effort, pin, vendors)
                        if eval_fact is not None:
                            if excluded is not None:
                                eval_rule = 'pin_model' if eval_fact == 'pin_model_mismatch' else 'exclude_vendor'
                                excluded.append(Exclusion(agent, account.id, model, effort, eval_rule, eval_fact))
                            continue

                    capacity_group, remaining_rank = _capacity_rank(quota.capacity, rules.save_below)
                    capacity_limited = capacity_group == 2
                    use_default = role != 'worker' or not capacity_limited
                    posture = 'normal'
                    if capacity_limited:
                        posture = 'save'
                    elif quota.push_evidence:
                        posture = 'push'
                    reserved = pool in account.reserved_pools
                    reasons = [reason(rule, fact), reason('R-pool-capacity', quota.capacity.quality)]
                    if preferred and use_default:
                        reasons.append(reason(rule, 'configured_default'))
                    if daily_suborc and request.task_kind in rules.task_efforts:
                        reasons.append(reason(rule, 'task_effort_required'))
                    if reserved:
                        reasons.append(reason('R-pool-capacity', 'human_reserved_pool'))
                    if identity_warning:
                        warnings[identity_warning] = None
                        reasons.append(reason('R-active-account', 'active_account_stale'))
                    if isolate:
                        reasons.append(reason('R-active-account', 'isolated_profile_configured'))
                    if agent == 'cursor' and plan == 'legacy':
                        reasons.append(reason('R-worker-order', 'cursor_shared_pool'))
                    if agent == 'dsh':
                        reasons.append(reason('R-launch', 'launch_unverified'))
                        reasons.append(reason('R-worker-order', 'low_marginal_cost'))
                    if posture != 'normal':
                        reasons.append(reason('R-quota-posture', 'fast_review' if posture == 'push' else 'save_quota'))

                    statuses = {window.prediction.status for window in quota.windows}
                    if 'exhausts_before_reset' in statuses:
                        reasons.append(reason('R-quota-posture', 'prepare_fallback'))
                    if 'lasts_to_reset' in statuses:
                        reasons.append(reason('R-quota-posture', 'quota_may_expire_unused'))
                    for state in ('stale', 'reset_passed'):
                        if state in statuses:
                            reasons.append(reason('R-pool-capacity', f'quota_{state}'))

                    default = row['is_default'] or _matches(rules.default_combos, combo)
                    cost = row['cost_per_task']
                    if type(cost) not in (float, int) or not math.isfinite(cost) or cost < 0:
                        reasons.append(reason(rule, 'task_cost_unknown'))
                        cost = math.inf
                    if daily_suborc:
                        model_order = (not default, cost)
                    else:
                        tier_index = TIERS.index(tier) if tier in TIERS else -1
                        tier_rank = tier_index if posture == 'save' else -tier_index
                        model_order = (tier_rank, cost, not default)
                    cursor_rank = 0
                    if agent == 'cursor' and plan == 'legacy' and pool == 'cursor-models':
                        if not _matches(rules.cursor_models, combo):
                            cursor_rank = 2
                        elif model == 'composer-2.5':
                            cursor_rank = 1
                    # An eligible specialty keeps precedence over the task default.
                    specialty_rank = priority if super_suborc and defaults else 0
                    reset_rank = _primary_reset_rank(quota, now) if role == 'worker' else (0, '')
                    default_rank = preference if use_default else 0
                    worker_diff_pinned = role == 'worker' and bool(rules.worker_difficulty_defaults.get(difficulty))
                    cli_model_id = rules.resolve_cli_model_id(agent, model, effort, row['cli_model_id'])
                    rank_pair = (default_rank, reset_rank) if worker_diff_pinned else (reset_rank, default_rank)
                    order = (
                        chain_rank, capacity_limited, reserved, specialty_rank, *rank_pair,
                        capacity_group, priority, cursor_rank, remaining_rank, *model_order,
                        _limiting_used_percent(quota),
                        agent, model, EFFORT_ORDER.get(effort, -1), account.id, cli_model_id,
                    )
                    candidate = Candidate(
                        '', agent, account.id, model, cli_model_id, effort, (role,), posture, None,
                        tuple(reasons), quota, isolate,
                    )
                    result.append((order, candidate, row))
        result.sort(key=lambda entry: entry[0])
        if not include_telemetry or not result:
            return [candidate for _, candidate, _ in result]

        telemetry = load_telemetry(conn, (row for _, _, row in result), task_kind=request.task_kind, now=now)
        evidence = [telemetry[item.agent, item.model, item.effort, row['cli_model_id']] for _, item, row in result]

        def shadow_key(index):
            # Preserve the rootorc chain and all policy priorities through default_rank.
            order = result[index][0]
            return (*order[:6], *shadow_order(evidence[index]), *order[6:])

        shadow_ranks = {index: rank for rank, index in enumerate(sorted(range(len(result)), key=shadow_key), 1)}
        return [
            replace(item, telemetry=dict(evidence[index], shadow_rank=shadow_ranks[index]))
            for index, (_, item, _) in enumerate(result)
        ]

    excluded = []
    candidates = choices(request.role, excluded)
    workers = choices('worker', None) if request.role == 'suborc' and candidates else []
    worker_options = workers if request.role == 'suborc' else candidates if request.role == 'worker' else []
    if any(item.agent in ('codex', 'antigravity') and _matches(rules.weak_models, (item.agent, item.model, item.effort))
           and item.quota.capacity.tasks_remaining is not None
           and item.quota.capacity.tasks_remaining >= rules.save_below for item in worker_options):
        warnings['weak_worker_available'] = None
    if request.role == 'suborc' and candidates and not workers:
        warnings['paired_worker_unavailable'] = None
    if not candidates and request.role == 'suborc' and rules.is_hard(request.task_kind, difficulty):
        warnings['super_pool_downgrade_review'] = None
    if not candidates and request.role == 'rootorc':
        warnings['rootorc_chain_unavailable' if rules.rootorc_chain else 'rootorc_claude_unavailable'] = None

    sequence = count(1)
    ranked = []
    for candidate in candidates:
        candidate_id = f'c-{next(sequence)}'
        paired = replace(workers[0], candidate_id=f'c-{next(sequence)}') if workers else None
        reasons = candidate.reasons
        if paired and (paired.account, paired.quota.pool) == (candidate.account, candidate.quota.pool):
            reasons += (reason('R-pool-capacity', 'paired_worker_shares_pool'),)
        ranked.append(replace(candidate, candidate_id=candidate_id, worker=paired, reasons=reasons))
    primary = ranked[0] if ranked else None
    return Recommendation(
        f'r-{uuid4().hex}', request.role, request.task_kind, primary, tuple(ranked[1:]), tuple(excluded),
        tuple(warnings), _facts_as_of(primary), rules.task_descriptions.get(request.task_kind),
        difficulty=difficulty, domain=domain, pin_model=request.pin_model, exclude_vendors=request.exclude_vendors,
    )
