"""Read-only guidance and verification for quota-stopped Codex sessions."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import NAMESPACE_OID, uuid5

from ..daemon.events import valid_event_id
from ..quota.accounts import is_account_id
from ..router.capacity import current_window
from ..router.recommend import _capacity_rank, _eligible, _limiting_used_percent, _pool, _quota_evidence
from ..router.rules import account_rule
from ..timeutil import format_utc, utc_now
from .playbooks import load_playbooks


BOOK = 'P-codex-switch'


@dataclass(frozen=True)
class CodexAdvice:
    code: str
    account: str | None = None


def _fresh(at, now, minutes):
    return at is not None and timedelta() <= utc_now(now) - utc_now(at) <= timedelta(minutes=minutes)


def advise_switch(conn, *, accounts, rows, active, has_credits, model, compatible_accounts,
                  now, rules, quota_rules, versions, request):
    """Suggest a target only for the existing model and verified account facts."""
    if not load_playbooks()[BOOK].supports(versions):
        return CodexAdvice('unsupported_version')
    now = format_utc(now)
    age_limit = quota_rules.age_minutes('codex-auth')
    if (active is None or active.status != 'known' or not is_account_id(active.account)
            or not _fresh(active.observed_at, now, age_limit)):
        return CodexAdvice('quota_stop_unverified')
    if model is None or model.get('agent') != 'codex' or _eligible(model, request, rules)[1] != 'role_eligible':
        return CodexAdvice('model_unverified')
    pool = model['pool']
    if not any(row.agent == 'codex' and row.account == active.account and row.pool == pool
               and row.used_percent == 100 and current_window(row, now)
               and _fresh(row.observed_at, now, quota_rules.age_minutes(row.source)) for row in rows):
        return CodexAdvice('quota_stop_unverified')
    if has_credits is not False:
        return CodexAdvice('credits_available' if has_credits is True else 'credits_unknown')

    ranked = []
    for account in accounts:
        if (account.agent != 'codex' or not account.tracked or not is_account_id(account.id)
                or account.id == active.account or account.id not in compatible_accounts
                or account_rule(account, utc_now(now).date(), rules)[0]):
            continue
        target_pool = _pool(account, model['model'], pool)
        readings = [row for row in rows if row.agent == 'codex' and row.account == account.id
                    and row.pool == target_pool and row.period is not None]
        expected = rules.expected_periods(account, target_pool)
        if (not expected or not set(expected) <= {row.period for row in readings}
                or any(not current_window(row, now) or not _fresh(row.observed_at, now, quota_rules.age_minutes(row.source))
                       or row.used_percent >= 100 for row in readings)):
            continue
        quota, _ = _quota_evidence(conn, account, target_pool, readings, None, rules, quota_rules, now)
        group, remaining = _capacity_rank(quota.capacity, rules.save_below)
        ranked.append((group == 2, target_pool in account.reserved_pools, group, remaining,
                       _limiting_used_percent(quota), account.id))
    if not ranked:
        return CodexAdvice('compatible_quota_unavailable')
    return CodexAdvice('manual_switch_review', min(ranked)[-1])


def idle_census(previous, current):
    """Require a complete runtime census and reject new or changed sessions."""
    if not previous.complete or not current.complete or previous.scope is None or previous.scope != current.scope:
        return 'idle_unverified'
    original = {s.key for s in previous.sessions if s.agent == 'codex' and s.live is not False}
    sessions = [s for s in current.sessions if s.agent == 'codex' and s.live is not False]
    if original != {s.key for s in sessions}:
        return 'session_set_changed'
    if any(s.home is None or s.live is not True or s.waiting is not False or s.state != 'idle' for s in sessions):
        return 'idle_unverified'
    return 'all_idle'


def verify_activation(previous, target, *, cache, orca, expected_plan, observed_plan,
                      daemon_ready, switched_at, now, max_age_minutes):
    if (not is_account_id(previous) or not is_account_id(target) or previous == target or daemon_ready is not True
            or not expected_plan or expected_plan != observed_plan):
        return 'switch_unverified'
    if any(fact is None or fact.status != 'known' or fact.account != target
           or not _fresh(fact.observed_at, now, max_age_minutes)
           or utc_now(fact.observed_at) <= utc_now(switched_at) for fact in (cache, orca)):
        return 'switch_unverified'
    return 'switch_verified'


def continue_nonce(event_id, session_key):
    return str(uuid5(NAMESPACE_OID, f'opena2a:codex-continue:{event_id}:{session_key}'))


def claim_terminal_continue(conn, event_id, *, now):
    """Reserve the single fallback attempt before a test adapter submits it."""
    if not valid_event_id(event_id):
        return False
    request = continue_nonce(event_id, 'terminal')
    with conn:
        return bool(conn.execute("""
            INSERT OR IGNORE INTO playbook_runs(request_id, event_id, operation, step, state, claimed_at)
            SELECT ?, id, 'codex_switch', 'terminal_continue', 'claimed', ? FROM daemon_events
            WHERE id = ? AND code = 'quota_limit'
        """, (request, format_utc(now), event_id)).rowcount)
