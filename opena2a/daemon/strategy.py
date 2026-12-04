"""Observe cached strategy inputs and publish throttled Human notices."""

from datetime import date
from functools import partial
from hashlib import sha256
import json
from pathlib import Path

from ..catalog.inventory import latest_inventory
from ..paths import config_dir
from ..router.rules import ACTIVE_PROFILE_FILE, RULES_PATH, RouteRulesError, effective_rules_path
from ..strategy import (
    audit, compare_snapshots, confirmed_snapshot, latest_audit, latest_snapshots, manually_reviewed,
    read_snapshot, save_snapshot, select_snapshots,
)
from ..strategy_config import EXPECTATIONS_FILE, RSI_FILE, load_settings
from ..strategy_review import DshStrategyReviewer, cached_review, run_review
from ..strategy_review_diff import build_diff
from ..timeutil import format_utc, utc_now
from .delivery import FEISHU_FAILED, atomic_private_text

_STATE = 'rsi-watch.json'
_NOTICE_CATEGORIES = ('expectations', 'human_review')
_REVIEW_CODES = {
    'review_credential_missing': 'strategy_review_unavailable',
    'review_provider_unavailable': 'strategy_review_unavailable',
    'review_timeout': 'strategy_review_timeout',
}


def _file_digest(path: Path) -> str | None:
    try:
        return sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def _fingerprint(conn, rules_path, inputs, *, routing=False) -> str:
    files = {
        'accounts': config_dir() / 'accounts.toml', 'rules': rules_path,
        'expectations': config_dir() / EXPECTATIONS_FILE,
    }
    data = {name: _file_digest(files[name]) for name in inputs if name in files}
    if 'rules' in inputs:
        data['active_strategy'] = _file_digest(config_dir() / ACTIVE_PROFILE_FILE)
    if 'aa' in inputs:
        row = conn.execute('SELECT id, fetched_at FROM aa_snapshots ORDER BY id DESC LIMIT 1').fetchone()
        data['aa'] = list(row) if row else None
    if 'inventory' in inputs:
        data['inventory'] = sorted(
            (model.agent, model.model, model.effort or '', model.cli_model_id)
            for source in latest_inventory(conn).values() for model in source['models']
        )
    if not routing and (audit_result := latest_audit(conn)) is not None:
        data['dispatch_audit'] = {key: audit_result[key] for key in ('run', 'since', 'complete', 'counts')}
    if routing:
        package_data = RULES_PATH.parents[1]
        data['routing'] = [
            _file_digest(config_dir() / 'labels.toml'),
            _file_digest(config_dir() / 'aa-map.toml'),
            _file_digest(config_dir() / 'quota.toml'),
            *(_file_digest(package_data / name) for name in (
                'labels.toml', 'aa-map.toml', 'rules/tiers.toml', 'rules/quota.toml',
            )),
            list(conn.execute('SELECT coalesce(max(id), 0), count(*), max(started_at) FROM quota_runs').fetchone()),
            [list(row) for row in conn.execute('SELECT route_id, target_role, started_at, finished_at, status, '
                                              'human_rating FROM outcomes ORDER BY route_id, target_role')],
        ]
    return sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _read_state(path):
    try:
        state = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict) or not isinstance(state.get('notified', {}), dict):
        raise RouteRulesError('strategy_watch_state_invalid')
    return state


def _new_snapshot(conn, root, rules_path, settings, now, fingerprint):
    folder = root / 'strategy'
    # A crash between snapshot publication and persisting the watch state can reuse the result.
    last = next((path for path in latest_snapshots(folder) if path.name.endswith('-auto.json')), None)
    if last is not None:
        existing = read_snapshot(last)
        if existing.get('watch_fingerprint') == fingerprint:
            return last, existing
    data = audit(rules_path=rules_path, database=root / 'opena2a.sqlite', at=now)
    if _fingerprint(conn, rules_path, settings.inputs) != fingerprint:
        raise RouteRulesError('strategy_inputs_changed')
    data['watch_fingerprint'] = fingerprint
    data['preview'] = False
    path = folder / save_snapshot(folder, 'auto', data)
    return path, data


def _save_state(path, state):
    atomic_private_text(path, json.dumps(state) + '\n')


def _due(last, category, day, days):
    return category not in last or (day - date.fromisoformat(last[category])).days >= days


def _collect_reviews(jobs, codes):
    completed = {}
    for key, (future, standalone) in list(jobs.items()):
        if not future.done():
            continue
        del jobs[key]
        try:
            record = future.result()
            if record['status'] == 'failed':
                codes.append(_REVIEW_CODES.get(record.get('error_code'), 'strategy_review_failed'))
            elif record['status'] in ('ok', 'cached'):
                result = record['result']
                completed[key] = (standalone, (result['verdict'], len(result['findings'])))
        except Exception:
            codes.append('strategy_review_failed')
    return completed


def _delivered(code, codes):
    if code != 'recorded':
        codes.append(FEISHU_FAILED if code == FEISHU_FAILED else 'strategy_notice_failed')
    return code == 'recorded'


def _flush_notice(state_path, state, channel, completed, codes):
    pending = state.get('pending_notice')
    if pending is None:
        return
    result = completed.pop(pending['cache_key'], None)
    created = utc_now(pending['created_at'])
    review = result[1] if result else None
    status = channel.strategy_notice(pending['counts'], pending['trigger'], pending['created_at'],
                                     mode=pending['mode'], review=review)
    if _delivered(status, codes):
        day = created.astimezone().date().isoformat()
        state['notified'].update({key: day for key in pending['counts']})
        del state['pending_notice']
    else:
        pending['cache_key'] = None
    _save_state(state_path, state)


def _standalone_notice(state_path, state, channel, settings, now, completed, codes):
    llm = settings.llm_review
    day = utc_now(now).astimezone().date()
    if (settings.channel == 'off' or not llm.enabled or 'suspect_regression' not in llm.notify_on
            or not _due(state['notified'], 'llm_review', day, 1)):
        return
    notice = next((review for standalone, review in completed.values()
                   if standalone and review[0] == 'suspect_regression'), None)
    if notice is not None:
        status = channel.strategy_notice({}, settings.review_triggers[0], now, mode=settings.channel, review=notice)
        if _delivered(status, codes):
            state['notified']['llm_review'] = day.isoformat()
            _save_state(state_path, state)


def _matches_confirmed(folder, path, data, start, max_input_chars):
    baseline = confirmed_snapshot(folder)
    if baseline == path:
        return True
    if baseline is None or baseline == start:
        return False
    return not build_diff(read_snapshot(baseline), data, 'confirmed',
                          max_input_chars=max_input_chars).has_substantive_changes


def watch_strategy(conn, *, root: Path, channel, now: str, rules_path: Path | None = None,
                   schedule_review=None, review_jobs=None, stop=None) -> tuple[str, ...]:
    """Evaluate changed inputs and hand optional review work to the service executor."""
    active_rules = effective_rules_path() if rules_path is None else rules_path
    folder = root / 'strategy'
    state_path = folder / _STATE
    state = _read_state(state_path)
    last = state.setdefault('notified', {})
    jobs = {} if review_jobs is None else review_jobs
    codes = []
    completed = _collect_reviews(jobs, codes)
    _flush_notice(state_path, state, channel, completed, codes)
    if not (config_dir() / RSI_FILE).is_file():
        return tuple(codes)
    settings = load_settings()
    _standalone_notice(state_path, state, channel, settings, now, completed, codes)
    if not settings.inputs:
        return tuple(codes)
    fingerprint = _fingerprint(conn, active_rules, settings.inputs)
    if state.get('fingerprint') == fingerprint:
        return tuple(codes)
    path, data = _new_snapshot(conn, root, active_rules, settings, now, fingerprint)
    counts = {'expectations': data['expectations']['violations'], 'human_review': 0}
    diff, cached, start = None, None, None
    llm = settings.llm_review
    try:
        start, _, source = select_snapshots(folder, None, path, effective_only=True, allow_first=True)
        before = None if start is None else data if start == path else read_snapshot(start)
        comparison = compare_snapshots(before, data, source) if before is not None else None
        if comparison is not None:
            counts['human_review'] = comparison['human_review_count']
        if (schedule_review is not None and llm.enabled and start != path
                and (source == 'confirmed' or not _matches_confirmed(folder, path, data, start, llm.max_input_chars))):
            diff = build_diff(before, data, source, max_input_chars=llm.max_input_chars, comparison=comparison)
            if diff.has_substantive_changes:
                cached = cached_review(folder, diff, llm)
                if cached is None and start is not None:
                    # The CLI labels a pair selected with --from as explicit.
                    explicit = build_diff(before, data, 'explicit', max_input_chars=llm.max_input_chars,
                                          comparison=comparison)
                    if manually_reviewed(folder, start, path, payload_digest=explicit.payload_digest):
                        diff = None
                    else:
                        record = cached_review(folder, explicit, llm)
                        if record is not None and record.get('from_snapshot') == start.name:
                            cached = record
    except RouteRulesError as error:
        codes.append('strategy_review_failed' if error.code == 'review_payload_rejected' else 'strategy_watch_failed')

    key = diff.cache_key(llm) if diff is not None and diff.has_substantive_changes else None
    day = utc_now(now).astimezone().date()
    due = {
        key: counts[key] for key in _NOTICE_CATEGORIES
        if counts[key] and settings.channel != 'off' and _due(last, key, day, settings.throttle_days)
    }
    pending = state.get('pending_notice')
    if due:
        if pending is None:
            state['pending_notice'] = {
                'created_at': format_utc(now), 'cache_key': key, 'counts': due,
                'mode': settings.channel, 'trigger': settings.review_triggers[0],
            }
        else:
            for category, count in due.items():
                previous = pending['counts'].get(category, 0)
                pending['counts'][category] = max(previous, count)
    state['fingerprint'] = fingerprint
    _save_state(state_path, state)

    independent = not any(counts.values())
    if cached is not None:
        result = cached['result']
        completed[key] = (independent, (result['verdict'], len(result['findings'])))
    elif key is not None:
        try:
            if key in jobs:
                future, standalone = jobs[key]
                jobs[key] = (future, standalone and independent)
            else:
                action = partial(run_review, folder, diff, llm, DshStrategyReviewer(root, llm.model),
                                 from_snapshot=start.name if start else None, to_snapshot=path.name,
                                 automatic=True, stop=stop)
                jobs[key] = (schedule_review(action), independent)
        except (OSError, ValueError, RuntimeError):
            codes.append('strategy_review_failed')
            key = None
    if due and pending is None and (key is None or cached is not None):
        _flush_notice(state_path, state, channel, completed, codes)
    if cached is not None and independent:
        _standalone_notice(state_path, state, channel, settings, now, {key: completed[key]}, codes)
    return tuple(codes)
