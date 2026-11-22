"""Observe cached strategy inputs and publish throttled Human notices."""

from datetime import date
from hashlib import sha256
import json
from pathlib import Path

from ..catalog.inventory import latest_inventory
from ..paths import config_dir
from ..router.rules import RULES_PATH, RouteRulesError
from ..strategy import audit, compare, latest_audit, latest_snapshots, read_snapshot, save_snapshot, select_snapshots
from ..strategy_config import EXPECTATIONS_FILE, RSI_FILE, load_settings
from ..timeutil import utc_now
from .delivery import FEISHU_FAILED, atomic_private_text

_STATE = 'rsi-watch.json'
_NOTICE_CATEGORIES = ('expectations', 'human_review')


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
        data['routing'] = [
            _file_digest(config_dir() / 'labels.toml'),
            *(_file_digest(rules_path.parent.parent / name) for name in (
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


def watch_strategy(conn, *, root: Path, channel, now: str, rules_path: Path = RULES_PATH) -> tuple[str, ...]:
    """Run one read-only evaluation when configured source data changes."""
    if not (config_dir() / RSI_FILE).is_file():
        return ()
    settings = load_settings()
    if not settings.inputs:
        return ()
    state_path = root / 'strategy' / _STATE
    state = _read_state(state_path)
    fingerprint = _fingerprint(conn, rules_path, settings.inputs)
    if state.get('fingerprint') == fingerprint:
        return ()
    path, data = _new_snapshot(conn, root, rules_path, settings, now, fingerprint)
    counts = {'expectations': data['expectations']['violations'], 'human_review': 0}
    codes = []
    try:
        paths = select_snapshots(path.parent, None, path, effective_only=True)
        counts['human_review'] = compare(*paths)['human_review_count']
    except RouteRulesError as error:
        if error.code != 'strategy_snapshots_missing':
            codes.append('strategy_watch_failed')

    day = utc_now(now).astimezone().date()
    last = state.get('notified', {})
    due = {
        key: counts[key] for key in _NOTICE_CATEGORIES
        if counts[key] and settings.channel != 'off' and (
            key not in last or (day - date.fromisoformat(last[key])).days >= settings.throttle_days
        )
    }
    last.update({key: day.isoformat() for key in due})
    atomic_private_text(state_path, json.dumps({'fingerprint': fingerprint, 'notified': last}) + '\n')
    if due:
        result = channel.strategy_notice(
            due, settings.review_triggers[0], now, mode=settings.channel,
        )
        if result != 'recorded':
            codes.append(FEISHU_FAILED if result == FEISHU_FAILED else 'strategy_notice_failed')
    return tuple(codes)
