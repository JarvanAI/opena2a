"""Advisory rule expiry and explicitly recorded Human approval streaks."""

from datetime import date
import json
from pathlib import Path

from .daemon.delivery import atomic_private_text
from .router.rules import AUTONOMY_STAGES, DEFAULT_RULE_REVIEW_DAYS, RouteRules, RouteRulesError, RuleMetadata
from .strategy_config import _RULE_ID

_LEDGER = 'approval-streaks.json'
_APPROVAL_THRESHOLD = 10


def _expiry_finding(rule_id: str, expires: str, today: date, warn_days: int) -> dict:
    days = (date.fromisoformat(expires) - today).days
    status = 'expired' if days < 0 else 'expiring_soon' if days <= warn_days else 'ok'
    return {
        'rule_id': rule_id, 'expires': expires, 'days_remaining': days,
        'status': status, 'needs_review': status != 'ok',
    }


def evaluate_rule_expiry(
    rules_metadata: dict[str, RuleMetadata], *, today: date | None = None, warn_days: int = DEFAULT_RULE_REVIEW_DAYS,
) -> list[dict]:
    today = date.today() if today is None else today
    if type(warn_days) is not int or warn_days < 0:
        raise RouteRulesError('rule_review_days')
    return [
        _expiry_finding(rule_id, meta.expires, today, warn_days)
        for rule_id, meta in sorted(rules_metadata.items()) if meta.expires is not None
    ]


def refresh_rule_lifecycle(lifecycle: dict, strategy_dir: Path) -> dict:
    """Refresh calendar status for the saved rules and overlay current approval streaks."""
    today = date.today()
    return {
        **lifecycle,
        'expiring_rules': [
            _expiry_finding(row['rule_id'], row['expires'], today, lifecycle['warn_days'])
            for row in lifecycle['expiring_rules']
        ],
        'streaks': {**lifecycle['streaks'], **approval_streaks(strategy_dir)},
    }


def _read_ledger(path: Path) -> dict:
    try:
        ledger = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    except ValueError:
        raise RouteRulesError('approval_streaks_invalid') from None
    if not isinstance(ledger, dict) or any(
        not _RULE_ID.fullmatch(rule_id) or not isinstance(row, dict) or row.keys() != {'stage', 'streak'}
        or row['stage'] not in AUTONOMY_STAGES or type(row['streak']) is not int or row['streak'] < 0
        for rule_id, row in ledger.items()
    ):
        raise RouteRulesError('approval_streaks_invalid')
    return ledger


def approval_streaks(strategy_dir: Path) -> dict[str, dict]:
    return {
        rule_id: {**row, 'eligible_for_stage_b': row['streak'] >= _APPROVAL_THRESHOLD}
        for rule_id, row in _read_ledger(strategy_dir / _LEDGER).items()
    }


def record_approval_event(strategy_dir: Path, *, rule_id: str, outcome: str, stage: str = 'A') -> None:
    """Record one Human decision, using the declared stage for a rule's first event."""
    from .daemon.service import private_lock

    if not isinstance(rule_id, str) or not _RULE_ID.fullmatch(rule_id):
        raise RouteRulesError('approval_rule_id')
    if outcome not in ('approved_as_proposed', 'overridden') or stage not in AUTONOMY_STAGES:
        raise RouteRulesError('approval_event')
    path = strategy_dir / _LEDGER
    with private_lock(path.with_suffix('.lock')):
        ledger = _read_ledger(path)
        row = ledger.setdefault(rule_id, {'stage': stage, 'streak': 0})
        if outcome == 'approved_as_proposed':
            row['streak'] += 1
        else:
            stage_index = AUTONOMY_STAGES.index(row['stage'])
            row.update(stage=AUTONOMY_STAGES[max(0, stage_index - 1)], streak=0)
        atomic_private_text(path, json.dumps(ledger, indent=2, sort_keys=True) + '\n')


def rule_lifecycle(rules: RouteRules, strategy_dir: Path, *, today: date | None = None) -> dict:
    streaks = approval_streaks(strategy_dir)
    for rule_id, meta in rules.metadata.items():
        if meta.autonomy_stage != 'A':
            streaks.setdefault(rule_id, {'stage': meta.autonomy_stage, 'streak': 0, 'eligible_for_stage_b': False})
    return {
        'expiring_rules': evaluate_rule_expiry(rules.metadata, today=today, warn_days=rules.rule_review_days),
        'streaks': streaks, 'warn_days': rules.rule_review_days,
    }
