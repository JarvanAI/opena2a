"""Run local quota collection, runtime observation, and receipt delivery."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
from threading import Event as StopEvent
import time
import tomllib

from ..catalog.build import build_catalog, load_mapping
from ..catalog.labels import load_labels
from ..catalog.tiers import load_tier_rules
from ..directory import load_config as load_directory_config
from ..ops.a2aops import NativeDsh, needs_reasoning, run_event
from ..paths import config_dir
from ..quota.collect import SOURCES, collect_quota, latest_active, latest_credits, latest_quota, needs_refresh
from ..quota.retention import prune_quota_history
from ..router.recommend import unused_quota_windows
from ..router.rules import load_route_rules
from ..runner import ORCA_MAIL_REJECTIONS, CommandError, run_command
from ..store import open_db
from ..timeutil import format_utc, utc_now
from .delivery import HumanChannel, OrcaTransport, advance_delivery, atomic_private_text
from .events import DetectionRules, _close, _open, detect_events, prune_closed_events
from .orca import ObservationCursor, RegistryConfig, _identifier, _key, observe_runtime, recipients_for

_DATA = Path(__file__).resolve().parents[1] / 'data'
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
    'daily_maintenance_failed', 'quota_collection_failed', 'orca_budget', 'orca_cli_missing',
    'orca_dispatch_changed', 'orca_dispatch_history_unverifiable', 'orca_endpoint_changed', 'orca_endpoint_unknown',
    'orca_mail_incomplete',
    'orca_run_incomplete', 'orca_run_unknown', 'orca_runtime_changed', 'orca_schema', 'orca_screen_incomplete',
    'orca_terminal_incomplete', 'orca_timeout', 'orca_unavailable', 'orca_worker_incomplete', 'orca_worker_scope',
    'orca_sender_missing', 'orca_sender_stale', 'orca_sender_rejected',
    'orca_not_installed', 'orca_os_error', 'registry_owner_conflict', 'registry_unavailable', 'registry_unconfigured',
    'delivery_degraded', 'cycle_failed', 'cycle_failed:unexpected',
    'a2aops_unavailable', 'a2aops_timeout', 'a2aops_session_unknown', 'a2aops_failed',
    'a2aops_invalid_intent', 'a2aops_no_result',
    *(f'cycle_failed:{code}' for _, code in _CYCLE_ERRORS),
})
_DELIVERY_RESULT = frozenset({
    'simulated_mail', 'simulated_human', 'target_unknown', 'owner_unknown', 'recorded', 'desktop_unavailable', 'write_failed',
    'mail_accepted', 'mail_unknown', 'mail_unreachable', 'nudge_accepted', 'nudge_unknown', 'nudge_unsafe',
    'nudge_unreachable', 'nudge_unsupported', 'acknowledged', 'event_closed',
    'orca_sender_missing', 'orca_sender_stale', 'orca_sender_rejected',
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
    human_channel: str = 'auto'
    a2aops: bool = False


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
            if os.name == 'posix' and stat.S_IMODE(os.fstat(handle.fileno()).st_mode) & 0o077:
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
    if set(values) - {'registry_config', 'orca_environment', 'runtime_id', 'recipients', 'human_channel', 'a2aops'}:
        raise DaemonError('config_invalid')
    environment = values.get('orca_environment', 'local')
    runtime_id = values.get('runtime_id')
    human = values.get('human_channel', 'auto')
    a2aops = values.get('a2aops', False)
    if (not isinstance(environment, str) or not environment.strip() or '\x00' in environment or len(environment) > 256
            or runtime_id is not None and not _identifier(runtime_id) or human not in ('auto', 'file')
            or type(a2aops) is not bool):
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
    return DaemonConfig(directory, environment, runtime_id, tuple(recipients), human, a2aops)


@contextmanager
def private_lock(path, *, blocking=True):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        if os.name == 'posix':
            import fcntl
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                raise LockBusy('lock_busy') from None
        else:
            import msvcrt
            try:
                msvcrt.locking(fd, msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
            except OSError:
                raise LockBusy('lock_busy') from None
        yield
    finally:
        os.close(fd)


def collect_scheduled(conn, *, root, collector=collect_quota, now=None, schedule_minutes=10,
                      blocking=True, force=False, **options):
    """Recheck cadence after acquiring the same lock used by all collection entry points."""
    try:
        with private_lock(Path(root) / 'quota-collection.lock', blocking=blocking):
            if force or needs_refresh(conn, now, schedule_minutes):
                return collector(conn, now=now, **options)
    except LockBusy:
        pass
    return None


def _service_secret(root):
    target = Path(root) / 'daemon-key'
    if not target.exists():
        atomic_private_text(target, os.urandom(32).hex() + '\n')
    if os.name == 'posix' and stat.S_IMODE(target.stat().st_mode) & 0o077:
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


def catalog_check(conn, secret, now, previous):
    catalog = build_catalog(
        conn, labels=load_labels([_DATA / 'labels.toml', config_dir() / 'labels.toml']),
        mapping=load_mapping(_DATA / 'aa-map.toml'), rules=load_tier_rules(_DATA / 'rules' / 'tiers.toml'),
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
    if previous is not None:
        with conn:
            for key, status in subjects.items():
                if status == 'unmapped' and previous.get(key) != 'unmapped':
                    _open(conn, 'catalog_unmapped', 'local', key, 'cached_catalog_delta', now)
                elif status == 'missing' and previous.get(key) == 'mapped':
                    _open(conn, 'catalog_slug_missing', 'local', key, 'cached_catalog_delta', now)
                elif status == 'mapped':
                    _close(conn, 'local', key, 'catalog_slug_missing', now, 'catalog_recovered')
            for key, status in previous.items():
                if status == 'unmapped' and subjects.get(key) != 'unmapped':
                    _close(conn, 'local', key, 'catalog_unmapped', now, 'catalog_recovered')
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
    return codes


def run_cycle(
    conn, *, root, registry, accounts, rules, quota_rules, now, runner=run_command, transport=None,
    dry_run=False, cursor=None, schedule=None, human_channel='auto', stop=None, schedule_ops=None,
) -> CycleResult:
    now = format_utc(now)
    snapshot = observe_runtime(registry, runner=runner, now=now, cursor=cursor)
    codes = set(snapshot.codes)
    if registry.directory is None:
        codes.add('registry_unconfigured')
    if stop is not None and stop.is_set():
        return CycleResult(snapshot, False, codes=tuple(sorted(codes)))
    threshold = quota_rules.inactive_poll_minutes if snapshot.activity == 'inactive' else quota_rules.max_age_minutes
    due = bool(accounts) and needs_refresh(conn, now, threshold)
    collected = None
    if due:
        try:
            if schedule is not None:
                collected = schedule(threshold, now)
            else:
                collected = collect_scheduled(conn, root=root, collector=collect_quota, blocking=False,
                                              schedule_minutes=threshold, accounts=accounts, now=now,
                                              runner=runner, max_age_minutes=quota_rules.max_age_minutes, stop=stop)
        except (sqlite3.Error, CommandError, OSError, ValueError):
            codes.add('quota_collection_failed')
    rows = latest_quota(conn, accounts, now, quota_rules.max_age_minutes)
    active = latest_active(conn, accounts, now, quota_rules.max_age_minutes)
    credits = latest_credits(conn, quota_rules.max_age_minutes)
    try:
        windows = tuple(unused_quota_windows(conn, accounts, rows, credits, active, load_route_rules(), quota_rules, now))
    except (OSError, ValueError):
        windows = ()
        codes.add('catalog_check_failed')
    events = detect_events(conn, snapshot, rows, now=now,
                           rules=DetectionRules(rules.startup_minutes, rules.idle_minutes, quota_rules.max_age_minutes),
                           active_accounts=active, credits=credits, unused_windows=windows)
    if transport is None:
        transport = OrcaTransport(snapshot, HumanChannel(root, mode=human_channel, runner=runner),
                                  runner=runner, wait_minutes=rules.delivery_wait_minutes)
    delivery = []
    for event in events:
        if stop is not None and stop.is_set():
            break
        targets = recipients_for(event, snapshot, active_accounts=active)
        result = advance_delivery(conn, event, targets, now=now, transport=transport, dry_run=dry_run)
        delivery.extend(result.codes)
    if not dry_run and (stop is None or not stop.is_set()):
        candidate = next((event for event in events if needs_reasoning(event) and conn.execute(
            'SELECT 1 FROM a2aops_runs WHERE event_id = ?', (event.id,),
        ).fetchone() is None), None)
        if candidate is not None:
            if schedule_ops is None:
                codes.add('a2aops_unavailable')
            else:
                schedule_ops(candidate.id, now)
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
        if sending_mail:
            env = dict(os.environ)
            for name in ('ORCA_TERMINAL_HANDLE', 'ORCA_PANE_KEY', 'ORCA_STRUCTURED_SESSION'):
                env.pop(name, None)
        return run_command(argv, timeout=timeout, stop=stop,
                           max_bytes=65536 if argv[1:3] == ['terminal', 'read'] else 8 * 1024 * 1024,
                           discard_stdout=argv[:2] == ['codex-auth', 'refresh-usage'], env=env,
                           known_json_errors=ORCA_MAIL_REJECTIONS if sending_mail else ())
    return run


def _latest_sources(conn):
    result = {}
    for source in SOURCES:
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
            for source, row in sources.items() if source in SOURCES and isinstance(row, dict)
        },
        'source_costs': {
            source: {'status': _status(row.get('status')), 'elapsed_ms': max(0, int(row['elapsed_ms'])),
                     'network_calls': max(0, int(row['network_calls'])),
                     'provider_requests': 0 if row['provider_requests'] == 0 else 'unknown'}
            for source, row in costs.items() if source in SOURCES and isinstance(row, dict)
        },
        'event_count': max(0, int(payload.get('event_count', 0))),
        'delivery': [code for code in payload.get('delivery', ()) if code in _DELIVERY_RESULT],
        'degraded': sorted({code for code in payload.get('degraded', ()) if code in _DEGRADED}),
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
    last_costs = {}

    def batch(threshold, now):
        with closing(open_db(path)) as other:
            return collect_scheduled(other, root=root, collector=collect_quota, now=now,
                                     schedule_minutes=threshold, blocking=False, accounts=accounts, runner=managed,
                                     max_age_minutes=quota_rules.max_age_minutes, stop=stop)

    def reason(event_id, now):
        with closing(open_db(path)) as other:
            return run_event(other, root, event_id, now=now, harness=ops_harness)

    with private_lock(root / 'daemon.lock', blocking=False), closing(open_db(path)) as conn:
        if config.a2aops and ops_harness is None and not dry_run:
            ops_harness = NativeDsh(root, stop=stop)
        registry = RegistryConfig(config.directory, config.environment, config.runtime_id, _service_secret(root),
                                  config.recipients)
        state = {'mode': mode, 'degraded': list(initial_codes)}

        def write_heartbeat():
            payload = _health_payload(state)
            atomic_private_text(root / 'daemon-health.json', json.dumps(payload))
            return payload

        with (ThreadPoolExecutor(max_workers=1, thread_name_prefix='opena2a-quota') as executor,
              ThreadPoolExecutor(max_workers=1, thread_name_prefix='opena2a-ops') as ops_executor):
            def schedule(threshold, now):
                nonlocal future
                if future is None and not stop.is_set():
                    future = executor.submit(batch, threshold, now)
                return None

            def schedule_ops(event_id, now):
                nonlocal ops_future
                if ops_future is None and not stop.is_set():
                    ops_future = ops_executor.submit(reason, event_id, now)

            try:
                while not stop.is_set():
                    iteration = time.monotonic()
                    codes = set(initial_codes)
                    try:
                        now = format_utc(clock())
                        state['last_iteration_at'] = now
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
                        state['sources'] = _latest_sources(conn)
                        write_heartbeat()
                        codes.update(maintain(conn, root, registry.secret, accounts, now, rules, quota_rules))
                        cycle = run_cycle(conn, root=root, registry=registry, accounts=accounts, rules=rules,
                                          quota_rules=quota_rules, now=now, runner=managed, transport=transport,
                                          dry_run=dry_run, cursor=cursor, schedule=None if once else schedule,
                                          human_channel=config.human_channel, stop=stop,
                                          schedule_ops=schedule_ops if ops_harness is not None and not once else None)
                        codes.update(cycle.codes)
                        if cycle.snapshot.runtime_id and registry.runtime_id is None:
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
