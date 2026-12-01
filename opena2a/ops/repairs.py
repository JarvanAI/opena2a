"""Report failed tool runs to the service and run the repairs a2aops may request."""

from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import stat

from ..catalog.aa import latest_snapshot
from ..catalog.build import VALID_POOLS, MappingError, build_catalog, default_mapping_paths, load_mapping
from ..catalog.inventory import AGENTS, EFFORTS
from ..catalog.labels import LabelError, load_labels
from ..catalog.tiers import load_tier_rules
from ..daemon.delivery import atomic_private_text
from ..daemon.events import open_tool_failure, tool_failure
from ..paths import config_dir
from ..platform_compat import open_nofollow
from ..quota.accounts import AccountError, is_agyw_profile, load_accounts
from ..router.rules import RouteRulesError, load_route_rules
from ..store import StoreError, open_db
from ..timeutil import format_utc

_DATA = Path(__file__).resolve().parents[1] / 'data'
MAX_CONFIG_WRITE_BYTES = 256 * 1024
_CATALOG_EVENT_CODES = frozenset({'catalog_unmapped', 'catalog_slug_missing'})


def sync_agy_profiles(home, accounts):
    """Keep the default HOME's status line in every tracked agyw profile HOME."""
    from ..router.launch import sync_agy_display_settings

    profiles = sorted({account.agyw_profile for account in accounts
                       if account.agent == 'antigravity' and account.tracked and is_agyw_profile(account.agyw_profile)})
    return [profile for profile in profiles if not sync_agy_display_settings(home, profile, bootstrapped_only=True)]


def _agy_display_settings():
    from .agy_switch_host import default_home

    return not sync_agy_profiles(default_home(), load_accounts())


# Each repair is idempotent, changes only OpenA2A-managed local state and checks its own result.
REPAIRS = {'agy_display_settings': _agy_display_settings}
_FIXES = {('agy_launch', 'launch_statusline_skipped'): ('agy_display_settings',)}


def repairs_for(view):
    """The repairs that can fix this event's reported failure."""
    failure = tool_failure(view.get('evidence')) if view.get('code') == 'tool_failed' else None
    return _FIXES.get(failure, ())


def run_repair(action):
    try:
        return REPAIRS[action]() is True
    except (AccountError, OSError, ValueError):
        return False


def writable_targets_for(view) -> tuple[str, ...]:
    """Return whitelisted non-secret config targets a2aops may inspect and patch for this event."""
    code = view.get('code') if isinstance(view, dict) else None
    if code in _CATALOG_EVENT_CODES:
        return ('aa_map',)
    return ()


def resolve_scoped_target(target_id: str) -> Path | None:
    """Resolve a symbolic whitelist target to a concrete non-secret config file path."""
    if not isinstance(target_id, str):
        return None
    if target_id == 'aa_map':
        return config_dir() / 'aa-map.toml'
    if target_id == 'labels':
        return config_dir() / 'labels.toml'
    return None


def _safe_target_path(path: Path) -> bool:
    return not path.is_symlink() and not path.parent.is_symlink()


def _read_regular_text(path: Path, limit: int = MAX_CONFIG_WRITE_BYTES) -> tuple[bool, str | None]:
    """Read a regular non-symlink UTF-8 file without following symlinks or blocking on FIFOs.

    Returns (existed, text). Raises OSError / ValueError on symlink, non-regular file, or oversize.
    """
    if path.parent.is_symlink():
        raise OSError('symlink_parent')
    flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = open_nofollow(path, flags, 0o600)
    except FileNotFoundError:
        return False, None
    try:
        meta = os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode):
            raise OSError('not_regular_file')
        if meta.st_size > limit:
            raise ValueError('file_too_large')
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, limit + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ValueError('file_too_large')
            chunks.append(chunk)
        return True, b''.join(chunks).decode('utf-8')
    finally:
        os.close(fd)


def read_scoped_configs(targets) -> dict[str, str]:
    """Read current text of whitelisted non-secret config files (empty string if absent)."""
    result = {}
    for target_id in targets:
        path = resolve_scoped_target(target_id)
        if path is None or not _safe_target_path(path):
            continue
        try:
            existed, text = _read_regular_text(path)
            result[target_id] = text if existed and text is not None else ''
        except (OSError, ValueError, UnicodeDecodeError):
            continue
    return result


def catalog_diagnostic_context(conn: sqlite3.Connection, *, today=None) -> dict:
    """Build read-only catalog diagnostics (unmapped combos, missing slugs, available AA slugs)."""
    day = today if today is not None else datetime.now(timezone.utc).date()
    catalog = build_catalog(
        conn,
        labels=load_labels([_DATA / 'labels.toml', config_dir() / 'labels.toml']),
        mapping=load_mapping(default_mapping_paths(_DATA)),
        rules=load_tier_rules(_DATA / 'rules' / 'tiers.toml'),
        today=day,
        include_unmapped=True,
        record_label_history=False,
    )
    unmapped = [
        {
            'agent': row['agent'],
            'model': row['model'],
            'effort': row['effort'],
            'cli_model_id': row['cli_model_id'],
        }
        for row in catalog.rows
        if row['tier'] == 'unmapped'
    ]
    missing_slugs = sorted({
        warning.split(':', 1)[1]
        for warning in catalog.warnings
        if warning.startswith('aa_slug_missing:')
    })
    snap = latest_snapshot(conn)
    aa_slugs = sorted(snap[1].keys()) if snap is not None else []
    return {
        'unmapped_total': len(unmapped),
        'unmapped': unmapped[:200],
        'missing_slugs': missing_slugs,
        'aa_slugs': aa_slugs,
        'valid_agents': list(AGENTS),
        'valid_pools': sorted(VALID_POOLS),
        'valid_efforts': list(EFFORTS),
    }


def _catalog_counts(conn: sqlite3.Connection, *, aa_map_override: Path | None = None,
                    labels_override: Path | None = None) -> tuple[int, int]:
    today = datetime.now(timezone.utc).date()
    mapping_paths = [_DATA / 'aa-map.toml', aa_map_override or (config_dir() / 'aa-map.toml')]
    label_paths = [_DATA / 'labels.toml', labels_override or (config_dir() / 'labels.toml')]
    catalog = build_catalog(
        conn,
        labels=load_labels(label_paths),
        mapping=load_mapping(mapping_paths),
        rules=load_tier_rules(_DATA / 'rules' / 'tiers.toml'),
        today=today,
        include_unmapped=True,
        record_label_history=False,
    )
    unmapped = sum(1 for row in catalog.rows if row['tier'] == 'unmapped')
    missing = sum(1 for warning in catalog.warnings if warning.startswith('aa_slug_missing:'))
    return unmapped, missing


def apply_scoped_config_write(conn, root: Path, view: dict, target_id: str, content: str) -> tuple[str, str]:
    """Validate, backup, atomically write, verify, and rollback on failure for a whitelisted config."""
    if (target_id not in writable_targets_for(view)
            or not isinstance(content, str) or '\x00' in content
            or len(content.encode('utf-8')) > MAX_CONFIG_WRITE_BYTES):
        return 'escalate', 'operation_failed'
    path = resolve_scoped_target(target_id)
    if path is None or not _safe_target_path(path):
        return 'escalate', 'operation_failed'

    event_code = view.get('code')
    before_unmapped = before_missing = None
    if conn is not None and target_id == 'aa_map' and event_code in _CATALOG_EVENT_CODES:
        try:
            before_unmapped, before_missing = _catalog_counts(conn, aa_map_override=path)
        except (MappingError, LabelError, OSError, ValueError, sqlite3.Error):
            before_unmapped = before_missing = None

    try:
        existed, original = _read_regular_text(path)
    except (OSError, ValueError, UnicodeDecodeError):
        return 'escalate', 'operation_failed'

    if existed and original is not None:
        safe_name = target_id.replace(':', '_')
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        try:
            atomic_private_text(Path(root) / 'backups' / 'a2aops' / f'{safe_name}.{stamp}.bak', original)
        except OSError:
            return 'escalate', 'operation_failed'

    def rollback():
        try:
            if existed and original is not None:
                atomic_private_text(path, original)
            elif not existed:
                path.unlink(missing_ok=True)
        except OSError:
            pass

    try:
        atomic_private_text(path, content)
        if target_id == 'aa_map':
            load_mapping(path)
            load_mapping([_DATA / 'aa-map.toml', path])
            load_route_rules()
            if conn is not None:
                after_unmapped, after_missing = _catalog_counts(conn, aa_map_override=path)
                if event_code == 'catalog_unmapped':
                    if before_missing is not None and after_missing > before_missing:
                        rollback()
                        return 'escalate', 'operation_failed'
                    if after_unmapped == 0 and after_missing == 0:
                        return 'resolve', 'recovered'
                    if after_unmapped == 0 and (before_missing is not None and after_missing <= before_missing):
                        return 'resolve', 'recovered'
                    if before_unmapped is not None and 0 < after_unmapped < before_unmapped:
                        return 'escalate', 'manual_review'
                    rollback()
                    return 'escalate', 'operation_failed'
                if event_code == 'catalog_slug_missing':
                    if before_unmapped is not None and after_unmapped > before_unmapped:
                        rollback()
                        return 'escalate', 'operation_failed'
                    if after_missing == 0 and (before_unmapped is None or after_unmapped <= before_unmapped):
                        return 'resolve', 'recovered'
                    if before_missing is not None and 0 < after_missing < before_missing:
                        return 'escalate', 'manual_review'
                    rollback()
                    return 'escalate', 'operation_failed'
            return 'resolve', 'recovered'
        if target_id == 'labels':
            load_labels([path])
            load_labels([_DATA / 'labels.toml', path])
            load_route_rules()
            if conn is not None:
                _catalog_counts(conn, labels_override=path)
            return 'resolve', 'recovered'
        raise ValueError('unsupported_target')
    except (MappingError, LabelError, RouteRulesError, OSError, ValueError, sqlite3.Error):
        rollback()
        return 'escalate', 'operation_failed'


def report_failure(tool, code):
    """Open a `tool_failed` event so a2aops can repair or escalate it; never fails the caller."""
    try:
        with closing(open_db()) as conn:
            open_tool_failure(conn, tool, code, format_utc(), agent='antigravity')
    except (OSError, ValueError, StoreError, sqlite3.Error):
        pass
