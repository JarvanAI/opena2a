"""Run local quota collection, runtime observation, and receipt delivery."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from contextvars import copy_context
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
from threading import Event as StopEvent
import time
import tomllib
from uuid import NAMESPACE_OID, uuid5

from ..catalog.build import build_catalog, load_mapping
from ..catalog.labels import load_labels
from ..catalog.tiers import load_tier_rules
from ..directory import load_config as load_directory_config
from ..ops.a2aops import NativeDsh, needs_reasoning, run_event
from ..ops.agy import claim_401_mail, global_switch_advice, repair_advice
from ..ops.codex import advise_switch
from ..ops.grok import advise_isolation
from ..ops.playbooks import PlaybookError, load_playbooks
from ..paths import config_dir
from ..platform_compat import file_lock, file_unlock, open_nofollow, private_mode_ok
from ..quota.accounts import AccountError
from ..quota.collect import (
    COLLECTABLE_SOURCES, collect_quota, due_sources, latest_active, latest_credits, latest_quota, needs_refresh,
)
from ..quota.refresh import pending_sources, request_refresh
from ..quota.retention import prune_quota_history
from ..router.recommend import unused_quota_windows
from ..router.rules import load_route_rules
from ..runner import ORCA_MAIL_REJECTIONS, CommandError, run_command
from ..store import open_db
from ..timeutil import format_utc, utc_now
from .delivery import (
    DEFAULT_FEISHU_MUTED_CODES, FEISHU_FAILED, HumanChannel, OrcaTransport, advance_delivery, atomic_private_text,
)
from .events import (
    ACCOUNT_OPERATIONS, CONTINUATION_STATES, DAEMON_CODE_STALE, DetectionRules, _close, _open, detect_events,
    event_view, playbook_for, prune_closed_events, valid_event_id,
)
from .orca import ObservationCursor, RegistryConfig, _identifier, _key, observe_runtime, recipients_for

_PACKAGE = Path(__file__).resolve().parents[1]
_DATA = _PACKAGE / 'data'
_NAME = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}')
_RESULT = re.compile(r'(?:(?:exit_-?[0-9]{1,3})|ok|timeout|not_installed|os_error|stopped|no_data|bad_json|'
                     r'output_limit|schema|orca_cli_missing|unknown)')
_CYCLE_ERRORS = (
    (sqlite3.Error, 'store_error'),
    (OSError, 'io_error'),
    (CommandError, 'command_error'),
    ((KeyError, TypeError, ValueError), 'invalid_data'),
)
_DEGRADED = frozenset({
    'account_home_unknown', 'accounts_missing', 'accounts_invalid', 'catalog_check_failed',
    'daily_maintenance_failed', 'quota_collection_failed', 'agy_statusline_unsynced', 'orca_budget', 'orca_cli_missing',
    'orca_dispatch_changed', 'orca_dispatch_history_unverifiable', 'orca_endpoint_changed', 'orca_endpoint_unknown',
    'orca_mail_incomplete',
    'orca_run_incomplete', 'orca_run_unknown', 'orca_runtime_changed', 'orca_schema', 'orca_screen_incomplete',
    'orca_terminal_incomplete', 'orca_timeout', 'orca_unavailable', 'orca_worker_incomplete', 'orca_worker_scope',
    'orca_sender_missing', 'orca_sender_stale', 'orca_sender_rejected',
    'orca_not_installed', 'orca_os_error', 'registry_owner_conflict', 'registry_unavailable', 'registry_unconfigured',
    'delivery_degraded', 'cycle_failed', 'cycle_failed:unexpected',
    'a2aops_unavailable', 'a2aops_timeout', 'a2aops_session_unknown', 'a2aops_failed',
    'a2aops_invalid_intent', 'a2aops_no_result',
    'playbook_unavailable', 'playbook_review_required', 'summary_delivery_failed', 'agy_continue_unverified', FEISHU_FAILED,
    'strategy_watch_failed', 'strategy_notice_failed', 'strategy_review_unavailable',
    'strategy_review_timeout', 'strategy_review_failed', DAEMON_CODE_STALE,
    *(f'cycle_failed:{code}' for _, code in _CYCLE_ERRORS),
})
_DELIVERY_RESULT = frozenset({
    'simulated_mail', 'simulated_human', 'target_unknown', 'owner_unknown', 'recorded', 'desktop_unavailable', 'write_failed',
    'mail_accepted', 'mail_unknown', 'mail_unreachable', 'nudge_accepted', 'nudge_unknown', 'nudge_unsafe',
    'nudge_unreachable', 'nudge_unsupported', 'acknowledged', 'event_closed',
    'orca_sender_missing', 'orca_sender_stale', 'orca_sender_rejected', FEISHU_FAILED,
})
_PERSISTENT_MAIL_DEGRADED = frozenset({
    'orca_sender_missing', 'orca_sender_stale', 'orca_sender_rejected', 'delivery_degraded',
})
_MAIL_FAILURE_RESULTS = frozenset({
    'orca_sender_missing', 'orca_sender_stale', 'orca_sender_rejected', 'target_unknown', 'mail_unknown',
})
_HUMAN_FAILURE_RESULTS = frozenset({
    'write_failed', 'desktop_unavailable', FEISHU_FAILED,
})


class DaemonError(ValueError):
    pass


class LockBusy(DaemonError):
    pass


@dataclass(frozen=True)
class DaemonConfig:
    directory: dict | None = field(default=None, repr=False)
    environment: str = field(default='local', repr=False)
    runtime_id: str | None = field(default=None, repr=False)
    recipients: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    human_channel: str | None = None
    a2aops: bool = False
    account_authorizations: tuple[tuple[str, str, str], ...] = ()
    transport: str = 'webhook'
    feishu_muted_codes: frozenset[str] = DEFAULT_FEISHU_MUTED_CODES


@dataclass(frozen=True)
class DaemonRules:
    poll_seconds: int = 60
    health_minutes: int = 3
    startup_minutes: int = 10
    idle_minutes: int = 15
    delivery_wait_minutes: int = 15
    retention_days: int = 45


@dataclass(frozen=True)
class CycleResult:
    snapshot: object
    collection_due: bool
    costs: dict = field(default_factory=dict)
    delivery: tuple[str, ...] = ()
    event_count: int = 0
    codes: tuple[str, ...] = ()


def load_daemon_rules() -> DaemonRules:
    with (_DATA / 'rules' / 'daemon.toml').open('rb') as handle:
        values = tomllib.load(handle)
    if any(type(value) is not int or value < 1 for value in values.values()):
        raise DaemonError('rules_invalid')
    return DaemonRules(**values)


def load_daemon_config(path=None) -> DaemonConfig:
    target = Path(path) if path is not None else config_dir() / 'daemon.toml'
    try:
        with target.open('rb') as handle:
            if not private_mode_ok(os.fstat(handle.fileno())):
                raise DaemonError('config_permissions')
            values = tomllib.load(handle)
    except FileNotFoundError:
        if path is not None:
            raise DaemonError('config_missing') from None
        return DaemonConfig()
    except DaemonError:
        raise
    except (OSError, ValueError, RecursionError):
        raise DaemonError('config_invalid') from None
    if set(values) - {'registry_config', 'orca_environment', 'runtime_id', 'recipients', 'human_channel', 'a2aops',
                      'account_authorizations', 'transport', 'feishu_muted_codes'}:
        raise DaemonError('config_invalid')
    environment = values.get('orca_environment', 'local')
    runtime_id = values.get('runtime_id')
    human = values.get('human_channel')
    transport = values.get('transport', 'webhook')
    a2aops = values.get('a2aops', False)
    raw_muted = values.get('feishu_muted_codes')
    if raw_muted is None:
        feishu_muted_codes = DEFAULT_FEISHU_MUTED_CODES
    elif (isinstance(raw_muted, list)
          and all(isinstance(code, str) and re.fullmatch(r'[a-z][a-z0-9_]{0,63}', code) for code in raw_muted)):
        feishu_muted_codes = frozenset(raw_muted)
    else:
        raise DaemonError('config_invalid')
    if (not isinstance(environment, str) or not environment.strip() or '\x00' in environment or len(environment) > 256
            or runtime_id is not None and not _identifier(runtime_id) or human not in (None, 'auto', 'file', 'feishu')
            or transport not in ('webhook', 'lark-cli') or type(a2aops) is not bool):
        raise DaemonError('config_invalid')
    recipients = []
    names, mailboxes = set(), set()
    raw = values.get('recipients', [])
    if not isinstance(raw, list):
        raise DaemonError('config_invalid')
    for item in raw:
        if not isinstance(item, dict) or set(item) != {'name', 'mailbox'}:
            raise DaemonError('config_invalid')
        name, mailbox = item['name'], item['mailbox']
        if (not isinstance(name, str) or _NAME.fullmatch(name) is None or name in names
                or not isinstance(mailbox, str) or not mailbox.startswith('run:')
                or not _identifier(mailbox[4:]) or mailbox in mailboxes):
            raise DaemonError('config_invalid')
        names.add(name)
        mailboxes.add(mailbox)
        recipients.append((name, mailbox))
    directory = None
    if 'registry_config' in values:
        raw_path = values['registry_config']
        if not isinstance(raw_path, str):
            raise DaemonError('registry_config_invalid')
        target_dir = target.parent / Path(raw_path).expanduser()
        try:
            directory = load_directory_config(target_dir)
        except (OSError, ValueError):
            raise DaemonError('registry_config_invalid') from None
    entries = values.get('account_authorizations', [])
    if not isinstance(entries, list):
        raise DaemonError('config_invalid')
    authorizations = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {'event_id', 'operation', 'decision'}:
            raise DaemonError('config_invalid')
        event_id, operation, decision = (entry[key] for key in ('event_id', 'operation', 'decision'))
        if (not valid_event_id(event_id) or not isinstance(operation, str) or operation not in ACCOUNT_OPERATIONS
                or decision not in ('approved', 'revoked') or (event_id, operation) in authorizations):
            raise DaemonError('config_invalid')
        authorizations[event_id, operation] = decision
    return DaemonConfig(directory, environment, runtime_id, tuple(recipients), human, a2aops,
                        tuple((*pair, decision) for pair, decision in authorizations.items()),
                        transport=transport, feishu_muted_codes=feishu_muted_codes)


@contextmanager
def private_lock(path, *, blocking=True):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = open_nofollow(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            file_lock(fd, blocking=blocking)
        except BlockingIOError:
            raise LockBusy('lock_busy') from None
        try:
            yield
        finally:
            file_unlock(fd)
    finally:
        os.close(fd)


def collect_scheduled(conn, *, root, collector=collect_quota, now=None, schedule_minutes=10,
                      blocking=True, force=False, quota_rules=None, inactive=False, pending_only=False, **options):
    """Recheck cadence after acquiring the same lock used by all collection entry points."""
    try:
        with private_lock(Path(root) / 'quota-collection.lock', blocking=blocking):
            if quota_rules is not None and not force:
                now = format_utc(now)
                due = set() if pending_only else due_sources(conn, options['accounts'], now, quota_rules, inactive=inactive)
                requested = pending_sources(conn, now, claim=True)
                selected = [source for source in COLLECTABLE_SOURCES if source in due or source in requested]
                if selected:
                    if requested:
                        options['force_sources'] = requested
                    return collector(conn, now=now, sources=selected, max_age_minutes=quota_rules, **options)
                return None
            if force or needs_refresh(conn, now, schedule_minutes):
                return collector(conn, now=now, **options)
    except LockBusy:
        pass
    return None


def refresh_after_switch(conn, *, root, accounts, quota_rules, agent, account, now=None,
                         collector=collect_quota, runner=run_command):
    now = format_utc(now)
    requested = request_refresh(conn, 'switch', account, agent, now)
    if health(root, now=now)[0] != 0:
        collect_scheduled(conn, root=root, collector=collector, runner=runner, accounts=accounts,
                          now=now, quota_rules=quota_rules, pending_only=True, blocking=False)
    return requested


def _service_secret(root, *, create=True):
    target = Path(root) / 'daemon-key'
    if create and not target.exists():
        atomic_private_text(target, os.urandom(32).hex() + '\n')
    if not private_mode_ok(target.stat()):
        raise DaemonError('key_invalid')
    key = bytes.fromhex(target.read_text(encoding='ascii').strip())
    if len(key) != 32:
        raise DaemonError('key_invalid')
    return key


def _read_json(path):
    try:
        with Path(path).open('r', encoding='utf-8') as handle:
            value = json.loads(handle.read(256 * 1024 + 1))
    except FileNotFoundError:
        return None
    if not isinstance(value, dict):
        raise ValueError('invalid_state')
    return value


def _package_fingerprint():
    digest = sha256()
    for folder, directories, names in os.walk(_PACKAGE):
        directories.sort()
        relative = Path(folder).relative_to(_PACKAGE)
        in_data = relative.parts[:1] == ('data',)
        for name in sorted(names):
            if not in_data and not name.endswith('.py'):
                continue
            try:
                meta = (Path(folder) / name).stat()
            except FileNotFoundError:  # A deployment can remove a file during the walk.
                continue
            if stat.S_ISREG(meta.st_mode):
                digest.update(json.dumps((str(relative / name), meta.st_size, meta.st_mtime_ns)).encode())
    return digest.hexdigest()


def catalog_check(conn, secret, now, previous):
    catalog = build_catalog(
        conn, labels=load_labels([_DATA / 'labels.toml', config_dir() / 'labels.toml']),
        mapping=load_mapping([_DATA / 'aa-map.toml', config_dir() / 'aa-map.toml']),
        rules=load_tier_rules(_DATA / 'rules' / 'tiers.toml'),
        today=utc_now(now).date(), include_unmapped=True, record_label_history=False,
    )
    subjects = {}
    for row in catalog.rows:
        if row['tier'] == 'unmapped':
            subjects[_key(secret, 'catalog-combo', row['agent'], row['model'], row['effort'])] = 'unmapped'
        elif row.get('aa_slug') and row.get('facts_as_of'):
            subjects[_key(secret, 'catalog-slug', row['aa_slug'])] = 'mapped'
    if catalog.aa_meta is not None:
        for warning in catalog.warnings:
            if warning.startswith('aa_slug_missing:'):
                subjects[_key(secret, 'catalog-slug', warning.split(':', 1)[1])] = 'missing'
    unmapped_key = _key(secret, 'catalog-unmapped-summary')
    missing_key = _key(secret, 'catalog-slug-missing-summary')
    if previous is not None:
        new_unmapped = any(status == 'unmapped' and previous.get(key) != 'unmapped'
                           for key, status in subjects.items())
        has_unmapped = any(status == 'unmapped' for status in subjects.values())
        new_missing = any(status == 'missing' and previous.get(key) == 'mapped'
                          for key, status in subjects.items())
        has_missing = any(status == 'missing' for status in subjects.values())
        with conn:
            if new_unmapped:
                conn.execute("""
                    UPDATE daemon_events SET closed_at = ?, close_reason = 'superseded'
                    WHERE scope = 'local' AND scope_key = ? AND code = 'catalog_unmapped'
                      AND closed_at IS NULL AND resolved_at IS NOT NULL
                """, (now, unmapped_key))
                _open(conn, 'catalog_unmapped', 'local', unmapped_key, 'cached_catalog_delta', now)
            elif not has_unmapped:
                conn.execute("""
                    UPDATE daemon_events SET closed_at = ?, close_reason = 'catalog_recovered'
                    WHERE scope = 'local' AND code = 'catalog_unmapped' AND closed_at IS NULL
                """, (now,))
            if new_missing:
                conn.execute("""
                    UPDATE daemon_events SET closed_at = ?, close_reason = 'superseded'
                    WHERE scope = 'local' AND scope_key = ? AND code = 'catalog_slug_missing'
                      AND closed_at IS NULL AND resolved_at IS NOT NULL
                """, (now, missing_key))
                _open(conn, 'catalog_slug_missing', 'local', missing_key, 'cached_catalog_delta', now)
            elif catalog.aa_meta is not None and not has_missing:
                conn.execute("""
                    UPDATE daemon_events SET closed_at = ?, close_reason = 'catalog_recovered'
                    WHERE scope = 'local' AND code = 'catalog_slug_missing' AND closed_at IS NULL
                """, (now,))
    return subjects


def maintain(conn, root, secret, accounts, now, rules, quota_rules):
    path = Path(root) / 'daemon-maintenance.json'
    try:
        state = _read_json(path) or {}
    except (OSError, ValueError, RecursionError):
        state = {}
    codes = []
    if state.get('last_prune_at', '')[:10] != now[:10]:
        try:
            prune_quota_history(conn, accounts=accounts, now=now, retention_days=rules.retention_days,
                                forecast_lookback_hours=quota_rules.lookback_hours)
            prune_closed_events(conn, now=now, retention_days=rules.retention_days)
            state['last_prune_at'] = now
            atomic_private_text(path, json.dumps(state))
        except (OSError, ValueError, sqlite3.Error):
            codes.append('daily_maintenance_failed')
    if state.get('last_catalog_at', '')[:10] != now[:10]:
        try:
            state['catalog'] = catalog_check(conn, secret, now, state.get('catalog'))
            state['last_catalog_at'] = now
            atomic_private_text(path, json.dumps(state))
        except (OSError, ValueError, sqlite3.Error):
            codes.append('catalog_check_failed')
    from ..ops.agy_switch_host import default_home
    from ..ops.repairs import sync_agy_profiles

    # agyw keeps settings.json per profile, so HOMEs started outside `opena2a agy-launch` lack the status line.
    if sync_agy_profiles(default_home(), accounts):
        codes.append('agy_statusline_unsynced')
    return codes


def account_write_status(conn, event_id, operation):
    if operation == 'codex_switch':
        return 'advice_only'
    if operation == 'login':
        return 'human_required'
    if operation not in ACCOUNT_OPERATIONS or not valid_event_id(event_id):
        return 'approval_required'
    row = conn.execute("""
        SELECT decision FROM daemon_authorizations
        WHERE event_id = ? AND operation = ? ORDER BY id DESC LIMIT 1
    """, (event_id, operation)).fetchone()
    return row['decision'] if row is not None else 'approval_required'


def record_account_authorization(conn, event_id, operation, decision, now):
    if not valid_event_id(event_id) or operation not in ACCOUNT_OPERATIONS or decision not in ('approved', 'revoked'):
        return 'approval_invalid'
    conn.execute('BEGIN IMMEDIATE')
    with conn:
        event = conn.execute('SELECT * FROM daemon_events WHERE id = ?', (event_id,)).fetchone()
        if (event is None or event['agent'] != ACCOUNT_OPERATIONS[operation] or event['scope'] != 'account'
                or event['severity'] == 'human' or decision == 'approved' and (event['resolved_at'] or event['closed_at'])):
            return 'approval_invalid'
        if account_write_status(conn, event_id, operation) != decision:
            conn.execute("""
                INSERT INTO daemon_authorizations(event_id, operation, decision, recorded_at) VALUES (?, ?, ?, ?)
            """, (event_id, operation, decision, format_utc(now)))
    return decision


def record_playbook_advice(conn, event_id, *, now, codex_context=None, agy_context=None):
    view = event_view(conn, event_id, minimal=True)
    if view is None or view['severity'] == 'human' or view['playbook'] is None:
        return 'event_unavailable'
    try:
        book = load_playbooks()[view['playbook']]
    except (PlaybookError, KeyError):
        return 'playbook_unavailable'
    account = None
    if book.operation == 'agy_global_switch':
        result = global_switch_advice()
    elif book.operation == 'codex_switch':
        result = 'model_unverified'
        if codex_context is not None:
            advice = advise_switch(conn, now=now, **codex_context)
            result, account = advice.code, advice.account
    elif book.operation == 'grok_switch':
        result = advise_isolation(global_account=view.get('account'),
                                  target=None, rows=(), now=now,
                                  approved=account_write_status(conn, event_id, 'grok_isolated_run') == 'approved')
    elif book.operation == 'agy_auth_repair':
        result = repair_advice(**agy_context) if agy_context else 'repair_review_required'
    elif book.operation == 'rootorc_handoff':
        result = 'manual_review_required'
    elif book.operation == 'tool_repair':
        result = 'advice_only'
    else:
        return 'playbook_unavailable'
    now = format_utc(now)
    request = str(uuid5(NAMESPACE_OID, f'opena2a:advice:{event_id}'))
    with conn:
        saved = conn.execute("""
            INSERT OR IGNORE INTO playbook_runs(
                request_id, event_id, operation, step, state, claimed_at, finished_at, result_code, target_account
            )
            SELECT ?, id, ?, 'advice', 'finished', ?, ?, ?, ? FROM daemon_events
            WHERE id = ? AND closed_at IS NULL AND resolved_at IS NULL
        """, (request, book.operation, now, now, result, account, event_id)).rowcount
    return result if saved else 'already_claimed'


def _daily_summary(conn, channel, now, *, registry=None, runner=run_command, degraded=None, runs=None):
    at = utc_now(now).astimezone()
    day = at.date().isoformat()
    if conn.execute('SELECT 1 FROM daemon_summary_days WHERE day = ?', (day,)).fetchone():
        return 'recorded'
    previous_day = at.date() - timedelta(days=1)
    completed = sum(
        utc_now(row['finished_at']).astimezone().date() == previous_day
        for row in conn.execute("""
            SELECT finished_at FROM playbook_runs WHERE state = 'finished' AND step <> 'advice'
                AND result_code IN ('verified', 'recovered') AND finished_at IS NOT NULL
                AND finished_at >= ?
        """, (format_utc(at - timedelta(days=2)),))
    )
    open_events = conn.execute("""
        SELECT
            count(CASE WHEN severity = 'rootorc' AND coalesce(escalation_code, '') <> 'human_required'
                       AND code IN ('authentication_failed', 'agy_unauthorized', 'agy_eligibility_failed',
                                    'quota_limit', 'stalled', 'tab_missing', 'start_unconfirmed') THEN 1 END),
            count(CASE WHEN severity = 'human' OR escalation_code = 'human_required' THEN 1 END)
        FROM daemon_events WHERE closed_at IS NULL AND resolved_at IS NULL
    """).fetchone()
    compliance = None
    if registry is not None:
        from ..router.dispatch_audit import _AUDIT_BUDGET_SECONDS, _AUDIT_MAX_WORKERS, reconcile, save_audit
        from .orca import RuntimeReader

        midnight = at.replace(hour=0, minute=0, second=0, microsecond=0)
        # Resolve each local midnight independently on days when the UTC offset changes.
        since = format_utc((midnight.replace(tzinfo=None) - timedelta(days=1)).astimezone())
        until = format_utc(midnight.replace(tzinfo=None).astimezone())
        try:
            reader = RuntimeReader(registry, runner, registry.secret, budget=_AUDIT_BUDGET_SECONDS)
            workers = _AUDIT_MAX_WORKERS if (runner is run_command or getattr(runner, '_thread_safe', False)) else 1
            audit = reconcile(conn, reader, since=since, until=until, runs=runs, max_workers=workers)
            save_audit(conn, audit, now)
            total = sum(audit['counts'].values())
            compliance = {'recorded': total - audit['counts']['unrecorded'], 'total': total}
        except (CommandError, sqlite3.Error, OSError, ValueError, KeyError, TypeError) as error:
            code = getattr(error, 'code', None) or type(error).__name__
            logging.getLogger(__name__).warning('dispatch_audit_failed: %s', code)
            if degraded is not None:
                degraded.add('dispatch_audit_failed')
    result = channel.summary(dict(type='daily_summary', day=day, at=now, automatic_completed=completed,
                                  ongoing_failures=open_events[0], human_required=open_events[1],
                                  dispatch_compliance=compliance))
    if result in ('recorded', 'desktop_unavailable', FEISHU_FAILED):
        with conn:
            conn.execute('INSERT OR IGNORE INTO daemon_summary_days VALUES (?, ?)', (day, now))
    return result


def _result_targets(conn, event, snapshot, current_targets):
    if not (snapshot.complete if snapshot.routing_ready is None else snapshot.routing_ready):
        return current_targets
    known = {r.key for r in current_targets}
    known.update(row['recipient_key'] for row in conn.execute("""
        SELECT DISTINCT recipient_key FROM daemon_deliveries WHERE event_id = ?
    """, (event.id,)))
    return tuple(r for r in snapshot.recipients if r.key in known)


def advance_401_mail(conn, event, session, transport, *, now):
    attempt = claim_401_mail(conn, event.id, session, now=now)
    if attempt.request_id is None:
        return attempt.code
    status = transport.send_401_continue(session, event, attempt.request_id)
    status = status if status in CONTINUATION_STATES else 'unknown'
    with conn:
        conn.execute('UPDATE agy_401_attempts SET mail_status = ? WHERE request_id = ?', (status, attempt.request_id))
    return 'agy_mail_accepted' if status == 'accepted' else 'agy_continue_unverified'


def run_cycle(
    conn, *, root, registry, accounts, rules, quota_rules, now, runner=run_command, transport=None,
    dry_run=False, cursor=None, schedule=None, human_channel=None, stop=None, schedule_ops=None,
    schedule_advice=None, schedule_continuation=None, summary_channel=None,
) -> CycleResult:
    now = format_utc(now)
    snapshot = observe_runtime(registry, runner=runner, now=now, cursor=cursor)
    codes = set(snapshot.codes)
    if registry.directory is None:
        codes.add('registry_unconfigured')
    if stop is not None and stop.is_set():
        return CycleResult(snapshot, False, codes=tuple(sorted(codes)))
    inactive = snapshot.activity == 'inactive'
    due = bool(accounts) and bool(due_sources(conn, accounts, now, quota_rules, inactive=inactive)
                                  or pending_sources(conn, now))
    collected = None
    if due:
        try:
            if schedule is not None:
                collected = schedule(inactive, now)
            else:
                collected = collect_scheduled(conn, root=root, collector=collect_quota, blocking=False,
                                              quota_rules=quota_rules, inactive=inactive, accounts=accounts, now=now,
                                              runner=runner, stop=stop)
        except (sqlite3.Error, CommandError, OSError, ValueError):
            codes.add('quota_collection_failed')
    rows = latest_quota(conn, accounts, now, quota_rules)
    active = latest_active(conn, accounts, now, quota_rules)
    credits = latest_credits(conn, quota_rules, now=now)
    try:
        windows = tuple(unused_quota_windows(conn, accounts, rows, credits, active, load_route_rules(), quota_rules, now))
    except (OSError, ValueError):
        windows = ()
        codes.add('catalog_check_failed')
    if not dry_run and (stop is None or not stop.is_set()):
        from ..ops.rootorc_handoff import poll_backups, quota_threshold

        for account in accounts:
            if account.tracked and account.agent == 'claude' and quota_threshold(
                rows, account.id, now, quota_rules.age_minutes('orca'), margin=5,
            ) in ('threshold', 'exhausted'):
                request_refresh(conn, 'claude_backup', account.id, account.agent, now)
        poll_backups(conn, root=root, snapshot=snapshot, rows=rows,
                     quota_rules=quota_rules, now=now, runner=runner)
    events = detect_events(conn, snapshot, rows, now=now,
                           rules=DetectionRules(rules.startup_minutes, rules.idle_minutes, quota_rules),
                           active_accounts=active, credits=credits, unused_windows=windows)
    if not dry_run and (stop is None or not stop.is_set()):
        for event in events:
            if event.first_at != now or event.code not in ('quota_limit', 'agy_unauthorized', 'authentication_failed'):
                continue
            if event.account is not None:
                account = event.account
            else:
                session = next((item for item in snapshot.sessions if item.key == event.scope_key), None)
                if session is None or session.home != 'default':
                    continue
                identity = active.get(event.agent)
                known = [item.id for item in accounts if item.agent == event.agent and item.tracked]
                account = identity.account if identity and identity.status == 'known' else (
                    known[0] if identity is None and len(known) == 1 else None)
            request_refresh(conn, 'limit' if event.code == 'quota_limit' else 'auth', account, event.agent, now)
        if accounts and pending_sources(conn, now):
            due = True
            if schedule is not None:
                schedule(inactive, now)
            else:
                try:
                    updated = collect_scheduled(conn, root=root, collector=collect_quota, blocking=False,
                                                quota_rules=quota_rules, pending_only=True,
                                                accounts=accounts, now=now, runner=runner, stop=stop)
                    if updated is not None:
                        collected = updated
                except (sqlite3.Error, CommandError, OSError, ValueError):
                    codes.add('quota_collection_failed')
    if transport is None:
        transport = OrcaTransport(snapshot, summary_channel or HumanChannel(root, mode=human_channel or 'file', runner=runner),
                                  runner=runner, wait_minutes=rules.delivery_wait_minutes)
    delivery = []
    for event in events:
        if stop is not None and stop.is_set():
            break
        targets = () if event.code == DAEMON_CODE_STALE else recipients_for(event, snapshot, active_accounts=active)
        result = advance_delivery(conn, event, targets, now=now, transport=transport, dry_run=dry_run,
                                  notify_only=True, disposition_recipients=_result_targets(conn, event, snapshot, targets))
        delivery.extend(result.codes)
    if not dry_run and (stop is None or not stop.is_set()):
        if schedule_advice is not None:
            for event in events:
                book_id = playbook_for(event.code, event.agent)
                if book_id and conn.execute("""
                    SELECT 1 FROM daemon_events WHERE id = ? AND closed_at IS NULL AND resolved_at IS NULL
                        AND NOT EXISTS (SELECT 1 FROM playbook_runs WHERE event_id = ? AND step = 'advice')
                """, (event.id, event.id)).fetchone():
                    schedule_advice(event.id, now)
                    break
        if schedule_continuation is not None and snapshot.complete:
            for event in events:
                if event.code != 'agy_unauthorized' or not conn.execute("""
                    SELECT 1 FROM daemon_events AS e
                    WHERE e.id = ? AND e.closed_at IS NULL AND e.resolved_at IS NULL
                      AND EXISTS (SELECT 1 FROM playbook_runs WHERE event_id = e.id AND step = 'advice')
                      AND NOT EXISTS (SELECT 1 FROM agy_401_attempts WHERE event_id = e.id)
                """, (event.id,)).fetchone():
                    continue
                session = next((s for s in snapshot.sessions if s.key == event.scope_key and s.binding is not None
                                and s.state in ('idle', 'stalled') and s.waiting is False and s.tab_key
                                and 'agy_unauthorized' in s.markers), None)
                if session is not None and conn.execute("""
                    SELECT count(*) FROM agy_401_attempts WHERE tab_key = ?
                """, (session.tab_key,)).fetchone()[0] < 3:
                    schedule_continuation(event, session, snapshot, now)
                    break
        candidate = next((event for event in events if needs_reasoning(event) and conn.execute(
            'SELECT 1 FROM a2aops_runs WHERE event_id = ?', (event.id,),
        ).fetchone() is None), None)
        if candidate is not None:
            if schedule_ops is None:
                codes.add('a2aops_unavailable')
            else:
                schedule_ops(candidate.id, now)
        if summary_channel is not None:
            from ..router.launch import valid_handle

            audit_registry = replace(registry, runtime_id=snapshot.runtime_id) if snapshot.runtime_id else None
            registered_runs = tuple(sorted({
                item.mailbox.removeprefix('run:')
                for item in snapshot.recipients
                if item.mailbox.startswith('run:') and valid_handle(item.mailbox.removeprefix('run:'), 'run_')
            })) or None
            summary = _daily_summary(conn, summary_channel, now, registry=audit_registry, runner=runner,
                                     degraded=codes, runs=registered_runs)
            if summary != 'recorded':
                codes.add(FEISHU_FAILED if summary == FEISHU_FAILED else 'summary_delivery_failed')
    codes.update(code for code in delivery if code in _DEGRADED)
    if any(code in ('write_failed', 'desktop_unavailable', 'target_unknown', 'mail_unknown', 'nudge_unknown')
           for code in delivery):
        codes.add('delivery_degraded')
    return CycleResult(snapshot, due, collected.costs if collected else {}, tuple(delivery),
                       len(events), tuple(sorted(codes)))


def _managed_runner(config, stop):
    def run(argv, *, timeout):
        env = None
        if argv[1:] == ['account', 'list', '--json']:
            env = dict(os.environ, ORCA_ENVIRONMENT=config.environment)
            env.pop('ORCA_PAIRING_CODE', None)
        # Service commands have explicit scopes and need no invoking pane identity.
        sending_mail = argv[1:3] == ['orchestration', 'send']
        unscoped_workers = argv[1:3] == ['orchestration', 'worker-list'] and '--run' not in argv
        if sending_mail or unscoped_workers:
            env = dict(os.environ)
            for name in ('ORCA_TERMINAL_HANDLE', 'ORCA_PANE_KEY', 'ORCA_STRUCTURED_SESSION'):
                env.pop(name, None)
        terminal_input = argv[1:3] == ['terminal', 'send']
        return run_command(argv, timeout=timeout, stop=stop,
                           max_bytes=65536 if argv[1:3] == ['terminal', 'read'] else 8 * 1024 * 1024,
                           discard_stdout=argv[:2] == ['codex-auth', 'refresh-usage'], env=env,
                           known_json_errors=(ORCA_MAIL_REJECTIONS if sending_mail else
                                              ('agent_prompt_blocked',) if terminal_input else ()))
    run._thread_safe = True
    return run


def _latest_sources(conn):
    result = {}
    for source in COLLECTABLE_SOURCES:
        row = conn.execute("""
            SELECT started_at, ok, error FROM quota_runs WHERE source = ? ORDER BY started_at DESC, id DESC LIMIT 1
        """, (source,)).fetchone()
        if row:
            code = 'ok' if row['ok'] else row['error']
            result[source] = {'at': row['started_at'], 'status': _status(code)}
    return result


def _status(code):
    return code if isinstance(code, str) and _RESULT.fullmatch(code) else 'unknown'


def _health_payload(payload):
    if payload.get('mode') not in ('once', 'continuous'):
        raise ValueError('invalid_mode')
    sources = payload.get('sources', {})
    costs = payload.get('source_costs', {})
    return {
        'mode': payload['mode'],
        'last_iteration_at': format_utc(payload['last_iteration_at']),
        'orca_activity': payload.get('orca_activity') if payload.get('orca_activity') in ('unknown', 'inactive', 'active') else 'unknown',
        'collection_due': payload.get('collection_due') is True,
        'sources': {
            source: {'at': format_utc(row['at']), 'status': _status(row.get('status'))}
            for source, row in sources.items() if source in COLLECTABLE_SOURCES and isinstance(row, dict)
        },
        'source_costs': {
            source: {'status': _status(row.get('status')), 'elapsed_ms': max(0, int(row['elapsed_ms'])),
                     'network_calls': max(0, int(row['network_calls'])),
                     'provider_requests': 0 if row['provider_requests'] == 0 else 'unknown'}
            for source, row in costs.items() if source in COLLECTABLE_SOURCES and isinstance(row, dict)
        },
        'event_count': max(0, int(payload.get('event_count', 0))),
        'delivery': [code for code in payload.get('delivery', ()) if code in _DELIVERY_RESULT],
        'degraded': sorted({code for code in payload.get('degraded', ()) if code in _DEGRADED}),
        **{key: format_utc(payload[key]) for key in ('code_loaded_at', 'code_changed_at') if key in payload},
    }


def health(root, *, now=None, max_age_minutes=3):
    try:
        state = _read_json(Path(root) / 'daemon-health.json')
        if state is None:
            return 1, {'status': 'not_started'}
        payload = _health_payload(state)
        age = utc_now(now) - utc_now(payload['last_iteration_at'])
        if age < timedelta():
            return 2, {'status': 'state_invalid'}
        if payload['mode'] == 'once':
            return 1, dict(payload, status='once')
        if age > timedelta(minutes=max_age_minutes):
            return 1, dict(payload, status='heartbeat_stale')
        return 0, dict(payload, status='running')
    except (OSError, ValueError, AttributeError, KeyError, TypeError, OverflowError, RecursionError):
        return 2, {'status': 'state_invalid'}


def serve(*, root, config, rules, quota_rules, accounts, stop=None, runner=None, transport=None,
          clock=format_utc, once=False, dry_run=False, initial_codes=(), ops_harness=None):
    root = Path(root)
    stop = StopEvent() if stop is None else stop
    managed = _managed_runner(config, stop) if runner is None else runner
    path = root / 'opena2a.sqlite'
    mode = 'once' if once else 'continuous'
    cursor = ObservationCursor()
    future = None
    ops_future = None
    ops_status = None
    recovery_future = None
    recovery_status = None
    review_jobs = {}
    last_costs = {}

    def batch(inactive, now):
        with closing(open_db(path)) as other:
            return collect_scheduled(other, root=root, collector=collect_quota, now=now,
                                     quota_rules=quota_rules, inactive=inactive, blocking=False,
                                     accounts=accounts, runner=managed, stop=stop)

    def reason(event_id, now):
        with closing(open_db(path)) as other:
            return run_event(other, root, event_id, now=now, harness=ops_harness)

    def advise(event_id, now):
        with closing(open_db(path)) as other:
            return record_playbook_advice(other, event_id, now=now)

    def continue_401(event, session, snapshot, now):
        adapter = transport if transport is not None else OrcaTransport(snapshot, summary_channel, runner=managed)
        if not hasattr(adapter, 'send_401_continue'):
            return 'agy_continue_unverified'
        with closing(open_db(path)) as other:
            return advance_401_mail(other, event, session, adapter, now=now)

    with private_lock(root / 'daemon.lock', blocking=False), closing(open_db(path)) as conn:
        if config.a2aops and ops_harness is None and not dry_run:
            ops_harness = NativeDsh(root, stop=stop)
        registry = RegistryConfig(config.directory, config.environment, config.runtime_id, _service_secret(root),
                                  config.recipients)
        loaded_fingerprint = _package_fingerprint()
        state = {'mode': mode, 'degraded': list(initial_codes), 'code_loaded_at': format_utc(clock())}
        mail_issue = set()
        human_issue = set()
        if not dry_run:
            maint_path = root / 'daemon-maintenance.json'
            try:
                saved = _read_json(maint_path) or {}
                if saved.get('delivery_degraded_fp') == loaded_fingerprint:
                    raw_mail = saved.get('delivery_degraded_mail', ())
                    if isinstance(raw_mail, list):
                        mail_issue.update(c for c in raw_mail if c in _PERSISTENT_MAIL_DEGRADED)
                    raw_human = saved.get('delivery_degraded_human', ())
                    if isinstance(raw_human, list):
                        human_issue.update(c for c in raw_human if c in ('delivery_degraded', FEISHU_FAILED))
            except (OSError, ValueError, RecursionError):
                pass
        if mail_issue or human_issue:
            state['degraded'] = sorted({*state['degraded'], *mail_issue, *human_issue})
        code_key = _key(registry.secret, 'daemon-code')
        code_alert_opened = False
        summary_channel = HumanChannel(root, mode=config.human_channel or 'file', transport=config.transport,
                                       runner=managed, muted_codes=config.feishu_muted_codes)
        if not dry_run:
            with conn:
                _close(conn, 'local', code_key, DAEMON_CODE_STALE, state['code_loaded_at'], 'daemon_reloaded')
            for event_id, operation, decision in config.account_authorizations:
                if record_account_authorization(conn, event_id, operation, decision, clock()) == 'approval_invalid':
                    initial_codes = (*initial_codes, 'playbook_review_required')

        def write_heartbeat():
            payload = _health_payload(state)
            atomic_private_text(root / 'daemon-health.json', json.dumps(payload))
            return payload

        with (ThreadPoolExecutor(max_workers=1, thread_name_prefix='opena2a-quota') as executor,
              ThreadPoolExecutor(max_workers=1, thread_name_prefix='opena2a-dsh') as ops_executor,
              ThreadPoolExecutor(max_workers=1, thread_name_prefix='opena2a-playbooks') as recovery_executor,
              (nullcontext() if dry_run or once else ThreadPoolExecutor(
                  max_workers=1, thread_name_prefix='opena2a-strategy-review',
              )) as review_executor):
            def schedule_review(action):
                return review_executor.submit(copy_context().run, action)

            def schedule(inactive, now):
                nonlocal future
                if future is None and not stop.is_set():
                    future = executor.submit(batch, inactive, now)
                return None

            def schedule_ops(event_id, now):
                nonlocal ops_future
                if ops_future is None and not stop.is_set():
                    ops_future = ops_executor.submit(reason, event_id, now)

            def schedule_advice(event_id, now):
                nonlocal recovery_future
                if once:
                    advise(event_id, now)
                elif recovery_future is None and not stop.is_set():
                    recovery_future = recovery_executor.submit(advise, event_id, now)

            def schedule_continuation(event, session, snapshot, now):
                nonlocal recovery_future
                if recovery_future is None and not stop.is_set():
                    recovery_future = recovery_executor.submit(continue_401, event, session, snapshot, now)

            try:
                while not stop.is_set():
                    iteration = time.monotonic()
                    codes = set(initial_codes)
                    try:
                        now = format_utc(clock())
                        state['last_iteration_at'] = now
                        if _package_fingerprint() != loaded_fingerprint:
                            state.setdefault('code_changed_at', now)
                        if 'code_changed_at' in state:
                            codes.add(DAEMON_CODE_STALE)
                            state['degraded'] = sorted({*state['degraded'], DAEMON_CODE_STALE})
                            if not dry_run and not code_alert_opened:
                                with conn:
                                    _open(conn, DAEMON_CODE_STALE, 'local', code_key, 'package_code_changed',
                                          now, severity='human')
                                code_alert_opened = True
                        if future is not None and future.done():
                            try:
                                batch_result = future.result()
                                if batch_result is not None:
                                    last_costs = batch_result.costs
                            except Exception:
                                codes.add('quota_collection_failed')
                            finally:
                                future = None
                        if ops_future is not None and ops_future.done():
                            try:
                                ops_status = ops_future.result()
                            except Exception:
                                ops_status = 'a2aops_failed'
                            finally:
                                ops_future = None
                        if ops_status in _DEGRADED:
                            codes.add(ops_status)
                        if recovery_future is not None and recovery_future.done():
                            try:
                                recovery_status = recovery_future.result()
                            except Exception:
                                recovery_status = 'playbook_review_required'
                            finally:
                                recovery_future = None
                        if recovery_status in _DEGRADED:
                            codes.add(recovery_status)
                        state['sources'] = _latest_sources(conn)
                        write_heartbeat()
                        codes.update(maintain(conn, root, registry.secret, accounts, now, rules, quota_rules))
                        cycle = run_cycle(conn, root=root, registry=registry, accounts=accounts, rules=rules,
                                          quota_rules=quota_rules, now=now, runner=managed, transport=transport,
                                          dry_run=dry_run, cursor=cursor, schedule=None if once else schedule,
                                          human_channel=config.human_channel, stop=stop,
                                          schedule_ops=schedule_ops if ops_harness is not None and not once else None,
                                          schedule_advice=schedule_advice, summary_channel=summary_channel,
                                          schedule_continuation=None if once else schedule_continuation)
                        codes.update(cycle.codes)
                        previous_issues = (frozenset(mail_issue), frozenset(human_issue))
                        cycle_mail_errors = {c for c in cycle.delivery if c in _MAIL_FAILURE_RESULTS}
                        if cycle_mail_errors:
                            for code in cycle_mail_errors:
                                mail_issue.add(code if code in _PERSISTENT_MAIL_DEGRADED else 'delivery_degraded')
                        elif ('mail_accepted' in cycle.delivery
                              or (mail_issue == {'delivery_degraded'} and cycle.snapshot.activity != 'unknown'
                                  and cycle.event_count == 0)):
                            mail_issue.clear()
                        cycle_human_errors = {c for c in cycle.delivery if c in _HUMAN_FAILURE_RESULTS}
                        if cycle_human_errors:
                            for code in cycle_human_errors:
                                human_issue.add(FEISHU_FAILED if code == FEISHU_FAILED else 'delivery_degraded')
                        elif 'recorded' in cycle.delivery:
                            human_issue.clear()
                        codes.update(mail_issue)
                        codes.update(human_issue)
                        if not dry_run and (frozenset(mail_issue), frozenset(human_issue)) != previous_issues:
                            maint_path = root / 'daemon-maintenance.json'
                            try:
                                saved = _read_json(maint_path) or {}
                            except (OSError, ValueError, RecursionError):
                                saved = {}
                            if mail_issue or human_issue:
                                saved['delivery_degraded_mail'] = sorted(mail_issue)
                                saved['delivery_degraded_human'] = sorted(human_issue)
                                saved['delivery_degraded_fp'] = loaded_fingerprint
                            else:
                                saved.pop('delivery_degraded_mail', None)
                                saved.pop('delivery_degraded_human', None)
                                saved.pop('delivery_degraded_fp', None)
                            try:
                                atomic_private_text(maint_path, json.dumps(saved))
                            except OSError:
                                pass
                        if not dry_run and not stop.is_set():
                            from ..strategy_version import refresh_version
                            from .strategy import watch_strategy

                            try:
                                if accounts:
                                    refresh_version(conn, now, utc_now(now).astimezone().date())
                                codes.update(watch_strategy(
                                    conn, root=root, channel=summary_channel, now=now,
                                    schedule_review=schedule_review if review_executor is not None else None,
                                    review_jobs=review_jobs, stop=stop,
                                ))
                            except (AccountError, OSError, ValueError, sqlite3.Error, AttributeError, KeyError,
                                    TypeError, OverflowError):
                                codes.add('strategy_watch_failed')
                        if (config.runtime_id is None and 'orca_runtime_changed' in cycle.codes
                                and registry.runtime_id is not None):
                            registry = replace(registry, runtime_id=None)
                            cursor = ObservationCursor()
                        elif cycle.snapshot.runtime_id and registry.runtime_id is None:
                            registry = replace(registry, runtime_id=cycle.snapshot.runtime_id)
                        if cycle.costs:
                            last_costs = cycle.costs
                        state.update(orca_activity=cycle.snapshot.activity, collection_due=cycle.collection_due,
                                     event_count=cycle.event_count, delivery=cycle.delivery)
                        state.update(last_iteration_at=format_utc(clock()), sources=_latest_sources(conn),
                                     source_costs={source: asdict(value) for source, value in last_costs.items()},
                                     degraded=sorted(codes))
                        payload = write_heartbeat()
                        if once:
                            return payload
                    except Exception as error:
                        if once:
                            raise DaemonError('cycle_failed') from None
                        reason = next((code for kind, code in _CYCLE_ERRORS if isinstance(error, kind)), 'unexpected')
                        code = f'cycle_failed:{reason}'
                        print(code, file=sys.stderr, flush=True)
                        state['degraded'] = sorted(codes | {code})
                        try:
                            write_heartbeat()
                        except Exception:
                            # The next cycle retries any failed heartbeat write.
                            pass
                    stop.wait(max(0, rules.poll_seconds - (time.monotonic() - iteration)))
            finally:
                stop.set()
    return None
