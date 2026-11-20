"""Guard Grok recovery advice with the required upstream evidence."""

from datetime import timedelta

from ..quota.accounts import is_account_id
from ..router.capacity import current_window
from ..timeutil import format_utc, utc_now
from .playbooks import load_playbooks


BOOK = 'P-grok-switch'
_READ_ONLY_CHECKS = dict.fromkeys(('expired', 'near_expiry', 'unauthorized'), (0, 0))


def advise_isolation(*, versions, global_account, target, rows, now, quota_checks=None,
                     shared_lock_verified=False, approved=False, max_age_minutes=10):
    if not load_playbooks()[BOOK].supports(versions):
        return 'unsupported_version'
    if quota_checks != _READ_ONLY_CHECKS or shared_lock_verified is not True:
        return 'advice_only'
    if not is_account_id(global_account) or not is_account_id(target) or global_account == target:
        return 'target_unverified'
    now = format_utc(now)
    windows = [row for row in rows if row.account == target and row.agent == 'grok' and row.pool == 'default']
    if (not any(row.period == 'weekly' for row in windows)
            or any(not current_window(row, now) or row.used_percent >= 100
                   or utc_now(now) - utc_now(row.observed_at) > timedelta(minutes=max_age_minutes)
                   for row in windows)):
        return 'quota_unavailable'
    return 'isolation_review_ready' if approved is True else 'approval_required'


def isolation_result(previous, target, *, active, isolated, error=None):
    if error in ('invalid_grant', 'reauthRequired'):
        return 'human_required'
    if (error is None and is_account_id(previous) and is_account_id(target) and previous != target
            and active == previous and isolated == target):
        return 'verified'
    return 'outcome_unknown'
