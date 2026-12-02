"""Build the data-minimized, content-addressed strategy review input."""

from dataclasses import dataclass
from hashlib import sha256
import json
import re

from .paths import config_dir
from .router.rules import RouteRulesError
from .strategy import compare_snapshots
from .strategy_config import LlmReviewSettings

SCHEMA_VERSION = 1
PROMPT_VERSION = 1
_TOKEN = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.+-]{0,95}')
_RULE = re.compile(r'R-[a-z][a-z0-9-]{0,47}')
_PRIVATE = re.compile(
    r'[\w.%+-]+@(?:[a-z0-9-]+\.)+[a-z]{2,}|(?<![a-z0-9_-])(?:sk-|aa_|ghp_)[a-z0-9_-]{8,}'
    r'|/(?:home|users|root|tmp|var|mnt|etc|opt|srv|private)/|[a-z]:\\+|<[a-z0-9_-]+>',
    re.IGNORECASE,
)


def guard_private_text(text: str) -> None:
    try:
        raw = (config_dir() / 'private-markers.txt').read_text(encoding='utf-8')
    except FileNotFoundError:
        raw = ''
    except (OSError, UnicodeError):
        raise RouteRulesError('review_payload_rejected') from None
    markers = (line.strip().casefold() for line in raw.splitlines())
    folded = text.casefold()
    if _PRIVATE.search(text) or any(marker in folded for marker in markers if marker and not marker.startswith('#')):
        raise RouteRulesError('review_payload_rejected')


def compact_json(payload: dict) -> str:
    return json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


@dataclass(frozen=True)
class ReviewDiff:
    payload: dict
    text: str
    has_substantive_changes: bool

    @property
    def payload_digest(self) -> str:
        return sha256(self.text.encode()).hexdigest()

    def cache_key(self, settings: LlmReviewSettings) -> str:
        identity = f'{SCHEMA_VERSION}:{PROMPT_VERSION}:{settings.provider}:{settings.model}:{self.payload_digest}'
        return sha256(identity.encode()).hexdigest()


def _token(value, pattern=_TOKEN):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise RouteRulesError('review_payload_rejected')
    return value


def _alias(aliases, account):
    return aliases.setdefault(account, f'a{len(aliases) + 1}')


def _choice(item, aliases, *, paired=True):
    parts = '/'.join(_token(item[field]) for field in ('agent', 'model', 'effort') if item.get(field))
    if account := item.get('account'):
        parts += '@' + _alias(aliases, account)
    if paired and item.get('worker'):
        parts += '+w:' + _choice(item['worker'], aliases, paired=False)
    return parts


def _shortlist(row, aliases):
    if not row:
        return None
    choices = [_choice(item, aliases) for item in (row['primary'], *row['fallbacks']) if item]
    return choices or None


def _facts(delta, aliases):
    projected = {}
    remaining = 6
    omitted = 0
    for direction in ('added', 'removed'):
        facts = []
        for item in delta[direction]:
            fact = f"{_token(item['rule'], _RULE)}:{_token(item['fact'])}"
            if item.get('agent'):
                fact += ':' + _token(item['agent'])
                if item.get('model'):
                    fact += '/' + _token(item['model'])
                if item.get('account'):
                    fact += '@' + _alias(aliases, item['account'])
            facts.append(fact)
        if facts[:remaining]:
            projected[direction] = facts[:remaining]
        omitted += max(0, len(facts) - remaining)
        remaining = max(0, remaining - len(facts))
    return projected, omitted


def _groups(rows):
    aliases = {}
    groups = {}
    for row in rows:
        if row['status'] == 'unchanged':
            continue
        left = _shortlist(row['before'], aliases)
        right = _shortlist(row['after'], aliases)
        reasons, lost_reasons = _facts(row['primary_reasons'], aliases)
        exclusions, lost_exclusions = _facts(row['exclusions'], aliases)
        domain = row.get('domain') if row.get('domain') is not None else row.get('specialty')
        group = {
            'role': _token(row['role']), 'specialty': _token(domain) if domain else None,
            'status': row['status'], 'confirm_rules': [_token(rule, _RULE) for rule in row['confirm_rules']],
            'before': left, 'after': right, 'reasons': reasons, 'exclusions': exclusions,
        }
        if row.get('difficulty') and row['difficulty'] != 'standard':
            group['difficulty'] = _token(row['difficulty'])
        # The underlying deltas also participate in grouping when their visible parts were capped.
        signature = compact_json({'group': group, 'reasons': row['primary_reasons'], 'exclusions': row['exclusions']})
        if signature in groups:
            groups[signature][0]['tasks'].append(_token(row['task_kind']))
            continue
        group['tasks'] = [_token(row['task_kind'])]
        priority = (0 if group['confirm_rules'] else 1 if (left or [None])[0] != (right or [None])[0]
                    or row['status'] in ('added', 'removed') else 2 if any(row['exclusions'].values()) else 3)
        count = sum(len(items) for key in ('primary_reasons', 'exclusions') for items in row[key].values())
        groups[signature] = (group, priority, count, lost_reasons + lost_exclusions)
    return sorted(groups.values(), key=lambda entry: entry[1])


def _failed(report):
    failures = {}
    for item in report.get('results', ()):
        if item['status'] != 'fail':
            continue
        identifier = _token(item['id'])
        routes = []
        for route in item['routes']:
            parts = [route['role'], route['task_kind']]
            if route.get('difficulty') and route['difficulty'] != 'standard':
                parts.append(route['difficulty'])
            domain = route.get('domain') if route.get('domain') is not None else route.get('specialty')
            if domain:
                parts.append(domain)
            routes.append('/'.join(_token(part) for part in parts if part))
        origin = item.get('origin')
        failures[identifier] = {'id': identifier, 'routes': sorted(routes)}
        if isinstance(origin, str) and re.fullmatch(r'Human [0-9]{4}-[0-9]{2}-[0-9]{2}', origin):
            failures[identifier]['origin'] = origin
    return failures


def _protected(snapshot):
    return {key for key, data in snapshot.get('rule_metadata', {}).items() if data.get('confirm_with_human') is True}


def _coverage(old, new):
    def states(snapshot):
        return {
            '/'.join(_token(row[key]) if row.get(key) else '*' for key in ('agent', 'model', 'effort', 'pool', 'plan')):
            (row.get('available') is True, row.get('backup_configured') is True)
            for row in snapshot.get('backup_coverage', ())
        }

    def label(state):
        if state is None:
            return None
        available, configured = state
        return ('avail' if available else 'unavail') + ('+backup' if configured else '')

    before, after = states(old), states(new)
    return [{'slot': slot, 'before': label(before.get(slot)), 'after': label(after.get(slot))}
            for slot in sorted(before.keys() | after.keys()) if before.get(slot) != after.get(slot)]


def _bounded(payload, groups, limit):
    total_items = sum(group[2] for group in groups)
    truncated = payload['truncated']
    truncated.update(omitted_groups=len(groups), omitted_items=total_items)
    text = compact_json(payload)
    if len(text.encode()) > limit:
        raise RouteRulesError('review_payload_rejected')
    for group, _, count, omitted in groups:
        payload['changes'].append(group)
        truncated['omitted_groups'] -= 1
        truncated['omitted_items'] -= count - omitted
        candidate = compact_json(payload)
        if len(candidate.encode()) > limit:
            payload['changes'].pop()
            truncated['omitted_groups'] += 1
            truncated['omitted_items'] += count - omitted
            break
        text = candidate
    return text


def build_diff(before: dict | None, after: dict, baseline: str, *, max_input_chars: int = 6000,
               comparison: dict | None = None) -> ReviewDiff:
    """Project a comparison, or just the expectation violations on first observation."""
    try:
        old = after if before is None else before
        comparison = compare_snapshots(old, after, baseline) if comparison is None else comparison
        old_report = (old.get('expectations') or {}) if before is not None else {}
        new_report = after.get('expectations') or {}
        old_failed, new_failed = _failed(old_report), _failed(new_report)
        counts = comparison['summary']
        groups = _groups(comparison['comparisons'])
        coverage = _coverage(old, after)
        removed = _protected(old) - _protected(after)
        versions = {side: snap.get('rules_version') for side, snap in (('before', before or {}), ('after', after))}
        if any(version is not None and type(version) is not int for version in versions.values()):
            raise RouteRulesError('review_payload_rejected')
        payload = {
            'schema': f'opena2a.strategy_diff.v{SCHEMA_VERSION}', 'baseline': _token(baseline),
            'rules_version': versions,
            'summary': {
                'total': counts['total'], 'changed': counts['changed_combinations'],
                'added': counts['added'], 'removed': counts['removed'], 'human_review': comparison['human_review_count'],
                'expectation_violations': {'before': len(old_failed), 'after': len(new_failed)},
            },
            'changes': [],
            'expectations': {
                'configured': new_report.get('configured') is True, 'failed': [new_failed[k] for k in sorted(new_failed)],
                'newly_failed': sorted(new_failed.keys() - old_failed.keys()),
                'resolved': sorted(old_failed.keys() - new_failed.keys()),
            },
            'protected_rules': {
                'hit': sorted({rule for row in groups for rule in row[0]['confirm_rules']}),
                'protection_removed': sorted(_token(rule, _RULE) for rule in removed),
            },
            'backup_coverage_delta': coverage, 'truncated': {},
        }
        text = _bounded(payload, groups, max_input_chars)
        guard_private_text(text)
    except RouteRulesError:
        raise
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise RouteRulesError('review_payload_rejected') from error
    substantive = before is not after and bool(counts['changed_combinations'] or new_failed or coverage or removed)
    return ReviewDiff(payload, text, substantive)
