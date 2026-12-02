"""Project local Orca observations into bounded, privacy-safe evidence."""

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from itertools import count
import hashlib
import hmac
import json
import os
import re
import time

from ..directory import read_directory
from ..paths import config_dir
from ..quota.accounts import is_account_id
from ..quota.model import POOLS
from ..runner import ORCA_MAIL_REJECTIONS, ORCA_MAIL_TARGET_REJECTIONS, CommandError, resolve_orca, run_command
from ..timeutil import format_utc

_AGENT = re.compile(r'[a-z][a-z0-9-]{0,31}')
_HANDLE = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,255}')
_PRIVATE_TITLE = re.compile(r'[@/\\<>=]|\b(?:aa_|sk-|gh[pousr]_|github_pat_|xox[baprs]-)', re.IGNORECASE)
_CONFIRMATION = {
    'trust_wait': re.compile(r'Do you trust the files in this folder\?'),
    'external_read_wait': re.compile(r'Allow reading files outside the workspace\?'),
    'command_wait': re.compile(r'Do you want to run this command\?'),
}
_AUTH = re.compile(r'Authentication failed\. Please (?:log|sign) in again\.')
_MARKERS = {
    'antigravity': {
        'agy_unauthorized': re.compile(r'(?:Error: )?401 Unauthorized(?: from https://cloudcode-pa\.googleapis\.com(?:/[^\s]+)?)?'),
        'agy_eligibility_failed': re.compile(r'(?:Error: )?Eligibility check failed\b[^\r\n]*loadCodeAssist[^\r\n]*:\s*EOF\.?'),
        'agy_quota_limit': re.compile(r'Individual quota reached[.!]?\s+Resets in\s+[0-9]+[hmds](?:\s+[0-9]+[hmds])*[.!]?'),
    },
}
_AGY_CHROME = re.compile(r'(?:Introducing(?:\s+.*)?|(?:Press\s+)?esc to dismiss[.!]?|›)?', re.IGNORECASE)
_BUDGET = 22
_SCREEN_BYTES = 65536
_SCREEN_LINES = 80
_MAIL_LIMIT = 100
_PAGE_LIMIT = 100


@dataclass(frozen=True)
class RegistryConfig:
    directory: dict | None = field(repr=False)
    environment: str = field(repr=False)
    runtime_id: str | None = field(repr=False)
    secret: bytes = field(repr=False)
    static_recipients: tuple[tuple[str, str], ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class Endpoint:
    handle: str = field(repr=False)
    incarnation: str = field(repr=False)
    workspace: str = field(repr=False)
    path: str | None = field(repr=False)
    agent: str | None
    connected: bool
    writable: bool
    waiting: bool | None
    home: str | None
    pools: tuple[str, ...]
    last_output_at: str | None
    output_revision: str | int | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Recipient:
    key: str
    canonical: tuple[str, ...] = field(repr=False)
    mailbox: str = field(repr=False)
    endpoint: Endpoint | None = field(default=None, repr=False)


@dataclass(frozen=True, repr=False)
class WorkerBinding:
    dispatch: str
    task: str
    run: str
    process: str
    endpoint: Endpoint


@dataclass(frozen=True)
class Session:
    key: str
    agent: str | None
    owner: str | None = None
    home: str | None = None
    pools: tuple[str, ...] = ()
    scope: str | None = None
    live: bool | None = None
    stop_reason: str | None = None
    done: bool = False
    markers: tuple[str, ...] = ()
    screen_known: bool = False
    waiting: bool | None = None
    started_at: str | None = None
    last_progress_at: str | None = None
    state: str | None = None
    absent: bool = False
    expected: bool = False
    dispatched: bool = False
    tab_key: str | None = field(default=None, repr=False)
    binding: WorkerBinding | None = field(default=None, repr=False)
    session_ref: dict[str, str] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class RuntimeSnapshot:
    activity: str = 'unknown'
    complete: bool = False
    scope: str | None = None
    sessions: tuple[Session, ...] = ()
    codes: tuple[str, ...] = ()
    recipients: tuple[Recipient, ...] = field(default=(), repr=False)
    registry_config: RegistryConfig | None = field(default=None, repr=False)
    runtime_id: str | None = field(default=None, repr=False)
    routing_ready: bool | None = None


@dataclass
class ObservationCursor:
    worker_page: str | None = field(default=None, repr=False)


def _key(secret, *parts):
    raw = json.dumps(parts, separators=(',', ':'), ensure_ascii=False).encode()
    return hmac.new(secret, raw, hashlib.sha256).hexdigest()


def _identifier(value):
    return isinstance(value, str) and _HANDLE.fullmatch(value) is not None


def session_reference(fields, *, private_markers=()):
    if not isinstance(fields, dict):
        return {}
    result = {key: fields[key] for key in ('dispatch_id', 'task_id', 'terminal_handle')
              if _identifier(fields.get(key))}
    title = fields.get('task_title')
    if (isinstance(title, str) and 0 < len(title) <= 160 and title.strip() and title.isprintable()
            and not _PRIVATE_TITLE.search(title) and not any(marker in title.casefold() for marker in private_markers)):
        result['task_title'] = title.strip()
    return result


def _process_incarnation(value):
    return isinstance(value, str) and 0 < len(value) <= 8192 and '\x00' not in value


def _object(value):
    if not isinstance(value, dict):
        raise CommandError('orca_schema')
    return value


def _rows(value):
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise CommandError('orca_schema')
    return value


def _stamp(value):
    try:
        if type(value) is int:
            return format_utc(datetime.fromtimestamp(value / 1000, timezone.utc))
        if isinstance(value, str):
            return format_utc(value)
    except (ValueError, OSError, OverflowError):
        pass
    return None


class RuntimeReader:
    def __init__(self, config, runner, secret, *, budget=_BUDGET):
        self.config = config
        self.runner = runner
        self.secret = secret
        self.executable = resolve_orca()
        self.runtime_id = config.runtime_id
        self.deadline = time.monotonic() + budget
        self.capabilities = frozenset()
        self.version = None

    def run(self, argv, *, timeout=5):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise CommandError('orca_budget')
        timeout = min(timeout, remaining)
        if self.runner is run_command:
            limit = _SCREEN_BYTES if argv[1:3] == ['terminal', 'read'] else 8 * 1024 * 1024
            errors = {
                ('orchestration', 'send'): ORCA_MAIL_REJECTIONS,
                ('agent', 'show'): ('agent_unknown',),
                ('terminal', 'show'): ORCA_MAIL_TARGET_REJECTIONS,
                ('terminal', 'send'): ('agent_prompt_blocked',),
            }.get(tuple(argv[1:3]), ())
            options = {}
            if argv[1:] == ['account', 'list', '--json']:
                env = dict(os.environ, ORCA_ENVIRONMENT='local')
                env.pop('ORCA_PAIRING_CODE', None)
                options['env'] = env
            elif argv[1:3] == ['orchestration', 'worker-list'] and '--run' not in argv:
                env = dict(os.environ)
                for name in ('ORCA_TERMINAL_HANDLE', 'ORCA_PANE_KEY', 'ORCA_STRUCTURED_SESSION'):
                    env.pop(name, None)
                options['env'] = env
            return self.runner(argv, timeout=timeout, max_bytes=limit, known_json_errors=errors, **options)
        return self.runner(argv, timeout=timeout)

    def query(self, *args, timeout=5):
        if not self.executable:
            raise CommandError('orca_cli_missing')
        output = self.run([self.executable, *args, '--environment', self.config.environment, '--json'], timeout=timeout)
        if args[:2] == ('terminal', 'read') and len(output.encode('utf-8')) > _SCREEN_BYTES:
            raise CommandError('orca_screen_incomplete')
        return self._result(output)

    def local_accounts(self):
        # Orca account list is host-local and rejects the --environment flag.
        # Validate the response against the already pinned local Runtime.
        if self.config.environment != 'local':
            raise CommandError('local_runtime_required')
        if not self.executable or not self.runtime_id:
            raise CommandError('orca_unavailable')
        return self._result(self.run([self.executable, 'account', 'list', '--json']))

    def _result(self, output):
        try:
            response = _object(json.loads(output))
        except (ValueError, RecursionError):
            raise CommandError('orca_schema') from None
        if response.get('ok') is not True:
            raise CommandError('orca_unavailable')
        received = _object(response.get('_meta')).get('runtimeId')
        if not _identifier(received):
            raise CommandError('orca_schema')
        if self.runtime_id is not None and received != self.runtime_id:
            raise CommandError('orca_runtime_changed')
        return _object(response.get('result'))

    def fence(self):
        runtime = _object(self.query('status').get('runtime'))
        identity = runtime.get('runtimeId')
        if (runtime.get('state') != 'ready' or runtime.get('reachable') is not True
                or not _identifier(identity)):
            raise CommandError('orca_unavailable')
        if self.runtime_id is not None and self.runtime_id != identity:
            raise CommandError('orca_runtime_changed')
        self.runtime_id = identity
        self.version = runtime.get('appVersion')
        self.capabilities = frozenset(x for x in runtime.get('capabilities', []) if isinstance(x, str))

    def key(self, *parts):
        return _key(self.secret, self.runtime_id, *parts)


def _wait(row):
    wait = row.get('agentWait')
    explicit = row.get('waitingOnHuman')
    if type(explicit) is bool:
        return explicit
    if isinstance(wait, dict) and wait.get('source') in ('hook', 'prompt-text', 'title'):
        return True
    if 'agentWait' in row and wait is None:
        return False
    return None


def _activity(value):
    return {'working': 'running', 'running': 'running', 'done': 'idle', 'idle': 'idle',
            'start_unknown': 'start_unknown', 'turn_start_unobserved': 'turn_start_unobserved',
            'stalled': 'stalled'}.get(value)


def _endpoint(row):
    if not _identifier(row.get('handle')) or not _identifier(row.get('incarnationId')):
        raise CommandError('orca_endpoint_unknown')
    if not isinstance(row.get('worktreeId'), str) or not row['worktreeId']:
        raise CommandError('orca_endpoint_unknown')
    agent = row.get('agentIdentity')
    home = row.get('accountHomeMode')
    revision = row.get('lastOutputAt')
    stamp = _stamp(revision)
    return Endpoint(
        row['handle'], row['incarnationId'], row['worktreeId'], row.get('worktreePath'),
        agent if isinstance(agent, str) and _AGENT.fullmatch(agent) else None,
        row.get('connected') is True and row.get('orphaned') is False, row.get('writable') is True,
        _wait(row), home if home in ('default', 'isolated') else None,
        tuple(pool for pool in POOLS if isinstance(row.get('activePools'), list) and pool in row['activePools']),
        stamp, revision if stamp is not None else None,
    )


def _same_endpoint(left, right):
    return (left.handle, left.incarnation, left.workspace, left.path) == (
        right.handle, right.incarnation, right.workspace, right.path
    )


def _paged_workers(reader, cursor, codes, *, runs=None, run=None, fleet=False):
    rows, seen = [], set()
    position = cursor.worker_page if cursor else None
    started_at_head = position is None
    base_args = ['orchestration', 'worker-list', '--limit', str(_PAGE_LIMIT), '--full']
    if fleet:
        base_args.append('--include-remote')
    expected_source = 'all' if run is None else 'flag'
    if run is not None:
        base_args.extend(('--run', run))
    for _ in count() if fleet else range(8):
        args = base_args.copy()
        if position:
            args.extend(('--cursor', position))
        page = reader.query(*args)
        if fleet and page.get('partialHostErrors'):
            raise CommandError('orca_worker_incomplete')
        scope = _object(page.get('scope', {}))
        source = scope.get('source')
        if run is None and position is None and source in ('bound', 'flag'):
            return _workers_by_run(reader, _runs(reader) if runs is None else runs, codes, fleet=fleet)
        if source != expected_source or (run is not None and scope.get('run') != run):
            raise CommandError('orca_worker_scope')
        rows.extend(_rows(page.get('workers')))
        paging = _object(page.get('page'))
        following = paging.get('nextCursor')
        if paging.get('hasMore') is False and following is None:
            if cursor:
                cursor.worker_page = None
            if not started_at_head:
                codes.add('orca_worker_incomplete')
            return rows
        if paging.get('hasMore') is not True or not isinstance(following, str) or not following or following in seen:
            raise CommandError('orca_worker_incomplete')
        seen.add(following)
        position = following
        if cursor:
            cursor.worker_page = position
    if run is not None:
        raise CommandError('orca_worker_incomplete')
    codes.add('orca_worker_incomplete')
    return rows


def _workers_by_run(reader, runs, codes, *, fleet=False):
    workers = {}
    for run in runs:
        for worker in _paged_workers(reader, None, codes, run=run, fleet=fleet):
            dispatch = worker.get('dispatchId')
            if (worker.get('runId') != run or not _identifier(dispatch)
                    or (dispatch in workers and workers[dispatch] != worker)):
                raise CommandError('orca_worker_incomplete')
            workers[dispatch] = worker
    return list(workers.values())


def iter_worker_streams(reader, *, run=None, fleet=False):
    """Yield newest-first worker page iterators lazily so bounded audits can stop early."""
    base_args = ['orchestration', 'worker-list', '--limit', str(_PAGE_LIMIT), '--full']
    if fleet:
        base_args.append('--include-remote')
    expected_source = 'all' if run is None else 'flag'
    if run is not None:
        base_args.extend(('--run', run))

    def _single_stream(first_page, args_prefix, expect_src, expect_run):
        page, seen = first_page, set()
        while True:
            yield _rows(page.get('workers'))
            paging = _object(page.get('page'))
            following = paging.get('nextCursor')
            if paging.get('hasMore') is False and following is None:
                return
            if paging.get('hasMore') is not True or not isinstance(following, str) or not following or following in seen:
                raise CommandError('orca_worker_incomplete')
            seen.add(following)
            page = reader.query(*args_prefix, '--cursor', following)
            if fleet and page.get('partialHostErrors'):
                raise CommandError('orca_worker_incomplete')
            scope = _object(page.get('scope', {}))
            if scope.get('source') != expect_src or (expect_run is not None and scope.get('run') != expect_run):
                raise CommandError('orca_worker_scope')

    first = reader.query(*base_args)
    if fleet and first.get('partialHostErrors'):
        raise CommandError('orca_worker_incomplete')
    scope = _object(first.get('scope', {}))
    source = scope.get('source')
    if run is None and source in ('bound', 'flag'):
        for listed_run in _runs(reader):
            yield from iter_worker_streams(reader, run=listed_run, fleet=fleet)
        return
    if source != expected_source or (run is not None and scope.get('run') != run):
        raise CommandError('orca_worker_scope')
    yield _single_stream(first, base_args, expected_source, run)


def _runs(reader):
    cursor, seen, runs = None, set(), {}
    for _ in range(8):
        args = ['orchestration', 'run-list', '--limit', str(_PAGE_LIMIT), '--full']
        if cursor:
            args.extend(('--cursor', cursor))
        result = reader.query(*args)
        for row in _rows(result.get('runs')):
            run = row.get('id')
            if not _identifier(run) or run in runs:
                raise CommandError('orca_run_incomplete')
            runs[run] = row
        cursor = result.get('nextCursor')
        if 'nextCursor' in result and cursor is None:
            return runs
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            break
        seen.add(cursor)
    raise CommandError('orca_run_incomplete')


def _task_titles(reader, observed_tasks):
    try:
        lines = (config_dir() / 'private-markers.txt').read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        lines = []
    except (OSError, ValueError):
        return {}
    markers = tuple(line.casefold() for line in map(str.strip, lines) if line and not line.startswith('#'))
    titles = {}
    for run, wanted in observed_tasks.items():
        try:
            result = reader.query('orchestration', 'task-list', '--run', run, '--brief', '--full', timeout=1)
            if result.get('runId') != run:
                continue
            tasks = _rows(result.get('tasks'))
        except CommandError as error:
            if error.code == 'orca_runtime_changed':
                raise
            if error.code == 'orca_budget':
                break
            continue
        for task in tasks:
            task_id = task.get('id')
            if _identifier(task_id) and task_id in wanted and task.get('run_id') == run:
                title = session_reference({'task_title': task.get('task_title')}, private_markers=markers)
                if title:
                    titles[task_id] = title['task_title']
    return titles


def _mail(reader, run):
    result = reader.query('orchestration', 'inbox', '--terminal', 'run:' + run, '--limit', str(_MAIL_LIMIT), '--full')
    rows = _rows(result.get('messages'))
    if result.get('count') != len(rows) or result.get('truncated') is True:
        raise CommandError('orca_mail_incomplete')
    matches = {}
    for row in rows:
        if row.get('run_id') != run or row.get('type') not in ('worker_done', 'escalation'):
            continue
        try:
            payload = json.loads(row['payload'])
        except (KeyError, TypeError, ValueError, RecursionError):
            continue
        if not isinstance(payload, dict):
            continue
        dispatch, task = payload.get('dispatchId'), payload.get('taskId')
        if _identifier(dispatch) and _identifier(task):
            matches.setdefault((dispatch, task), []).append((row, payload))
    return matches, len(rows) < _MAIL_LIMIT


def match_screen(agent, lines, *, waiting=None, stopped=False):
    """Match whole lines for the applicable Agent and current turn."""
    patterns = dict(_MARKERS.get(agent, {}))
    if not stopped:
        patterns.pop('agy_quota_limit', None)
    if agent in ('antigravity', 'claude', 'codex', 'cursor', 'grok'):
        patterns['authentication_failed'] = _AUTH
    if waiting is not False and not stopped and agent in ('antigravity', 'claude', 'codex', 'cursor'):
        patterns.update(_CONFIRMATION)
    return tuple(code for code, pattern in patterns.items()
                 if any(pattern.fullmatch(line.strip()) for line in lines))


def _read_markers(reader, endpoint, started_at, *, stopped):
    args = ('terminal', 'read', '--terminal', endpoint.handle)
    limits = ('--limit', str(_SCREEN_LINES))
    screen = _object(reader.query(*args, '--screen', *limits).get('terminal'))
    if screen.get('source') == 'screen-unavailable':
        # Only use a stream cursor explicitly tied to the current Dispatch boundary.
        cursor = screen.get('dispatchStartCursor')
        if type(cursor) is not int or _stamp(screen.get('dispatchStartedAt')) != started_at:
            return (), False, False
        screen = _object(reader.query(*args, '--cursor', str(cursor), *limits).get('terminal'))
        if screen.get('source') != 'stream' or screen.get('limited') is True:
            return (), False, False
    elif screen.get('source') != 'screen' or screen.get('limited') is True:
        return (), False, False
    lines = screen.get('tail')
    if (screen.get('handle') != endpoint.handle or screen.get('truncated') is not False
            or not isinstance(lines, list) or len(lines) > _SCREEN_LINES
            or any(not isinstance(line, str) for line in lines)):
        return (), False, False
    if screen.get('incarnationId', endpoint.incarnation) != endpoint.incarnation:
        raise CommandError('orca_endpoint_changed')
    actual = _endpoint(_object(reader.query('terminal', 'show', '--terminal', endpoint.handle).get('terminal')))
    if not _same_endpoint(endpoint, actual):
        raise CommandError('orca_endpoint_changed')
    agy_chrome_only = (
        endpoint.agent == 'antigravity' and actual.last_output_at == endpoint.last_output_at
        and all(_AGY_CHROME.fullmatch(line.strip().strip(' │┃╭╮╰╯┌┐└┘─━')) for line in lines)
    )
    return match_screen(endpoint.agent, lines, waiting=endpoint.waiting, stopped=stopped), True, agy_chrome_only


def _registry_owners(reader, config, directory, runs, endpoints, codes, *, coordinator_handle=None):
    if config.directory is None:
        codes.add('registry_unconfigured')
        owners = {}
        for name, mailbox in config.static_recipients:
            run = mailbox.removeprefix('run:')
            if run not in runs:
                codes.add('orca_run_unknown')
                continue
            owners[run] = Recipient(_key(config.secret, 'recipient', name), (name,), mailbox)
        return owners
    if (not directory or directory.get('classification', {}).get('status') != 'ok'
            or any(row.get('status') != 'ok' for row in directory.get('sources', []))
            or directory.get('unresolved_assignments')):
        codes.add('registry_unavailable')
        return {}
    claimed = {}
    for agent in directory.get('agents', []):
        if agent.get('role') != 'rootorc' or agent.get('host_status') != 'local':
            continue
        binding = agent.get('orca_binding', {})
        if binding.get('runtimeId') != reader.runtime_id:
            continue
        for membership in agent.get('memberships', []):
            key = (membership.get('run') or {}).get('key')
            if not isinstance(key, list) or len(key) != 3 or key[:2] != ['orca', reader.runtime_id]:
                continue
            run = key[2]
            coordinator = runs.get(run, {}).get('coordinator_handle')
            if not _identifier(coordinator) or coordinator != binding.get('terminalHandle'):
                codes.add('registry_owner_conflict')
                continue
            if coordinator_handle is not None and coordinator != coordinator_handle:
                continue
            endpoint = endpoints.get(coordinator)
            if endpoint is not None and (
                binding.get('incarnationId') != endpoint.incarnation
                or binding.get('worktreeId') != endpoint.workspace
                or agent.get('worktree_path') != endpoint.path
            ):
                codes.add('orca_endpoint_changed')
                continue
            canonical = tuple(agent['key'])
            recipient = Recipient(_key(config.secret, 'recipient', *canonical), canonical,
                                  'run:' + run, endpoint)
            claimed.setdefault(run, []).append(recipient)
    owners = {}
    for run, claims in claimed.items():
        if len(claims) == 1:
            owners[run] = claims[0]
        else:
            codes.add('registry_owner_conflict')
    return owners


def resolution_recipient(config, handle, alert_keys):
    """Match a current Orca binding to exactly one of the original recipients."""
    reader = RuntimeReader(config, run_command, config.secret, budget=5)
    reader.fence()
    endpoint = _endpoint(_object(reader.query('terminal', 'show', '--terminal', handle).get('terminal')))
    if endpoint.handle != handle or not endpoint.connected:
        return None

    matches = set()
    run = reader.query('orchestration', 'run-current', '--from', handle, '--full').get('run')
    if run is not None:
        run = _object(run)
        run_id = run.get('id')
        if not _identifier(run_id) or run.get('coordinator_handle') != handle:
            return None
        directory = (read_directory(config.directory, runner=reader.run, private_binding=True)
                     if config.directory is not None else None)
        owners = _registry_owners(reader, config, directory, {run_id: run}, {handle: endpoint}, set(),
                                  coordinator_handle=handle)
        if run_id in owners and owners[run_id].key in alert_keys:
            matches.add(owners[run_id].key)
    for key in alert_keys:
        if not key.startswith('dispatch:') or not _identifier(key[9:]):
            continue
        detail = reader.query('orchestration', 'worker-show', '--dispatch', key[9:], '--full')
        dispatch = _object(detail.get('dispatch'))
        if (dispatch.get('id'), dispatch.get('assigneeHandle'), dispatch.get('processIncarnation')) != (
            key[9:], handle, endpoint.incarnation,
        ):
            continue
        if (_object(detail.get('observation')).get('exactWorker') is True
                and _same_endpoint(endpoint, _endpoint(_object(detail.get('terminal'))))):
            matches.add(key)
    return matches.pop() if len(matches) == 1 else None


def _worker_session(reader, worker, endpoints, mail, owner, codes, *, coordinators):
    dispatch, task, run = (worker.get(name) for name in ('dispatchId', 'taskId', 'runId'))
    if not all(_identifier(item) for item in (dispatch, task, run)):
        raise CommandError('orca_worker_incomplete')
    liveness = worker.get('projection', {}).get('liveness', {}).get('verdict')
    live = True if liveness == 'live' else False if liveness == 'exited' else None
    if worker.get('terminalState') == 'released':
        live = False
    associated, mail_complete = mail
    evidence = associated.get((dispatch, task), ())
    stopped = [(row, payload) for row, payload in evidence if row['type'] == 'escalation'
               and row.get('to_handle') == 'run:' + run and row.get('from_handle') == payload.get('handle')
               and payload.get('stopReason') in ('finished', 'exited', 'lost')]
    done = worker.get('dispatchStatus') == 'completed'
    if not (live or stopped or done or worker.get('terminalState') == 'active'):
        return None

    resource = worker.get('resource') or {}
    detail = reader.query('orchestration', 'worker-show', '--dispatch', dispatch, '--full')
    exact = _object(detail.get('dispatch'))
    if (exact.get('id'), exact.get('runId'), exact.get('taskId')) != (dispatch, run, task):
        raise CommandError('orca_dispatch_changed')
    handle, incarnation = exact.get('assigneeHandle'), exact.get('processIncarnation')
    if not _identifier(handle) or not _process_incarnation(incarnation):
        if live or worker.get('terminalState') == 'active':
            raise CommandError('orca_dispatch_changed')
        codes.add('orca_dispatch_history_unverifiable')
        return None
    done |= any(row['type'] == 'worker_done' and row.get('from_handle') == handle for row, _ in evidence)
    endpoint = endpoints.get(handle)
    observed = _object(detail.get('observation'))
    if endpoint is not None:
        owned = resource.get('ownerDispatchId', dispatch) == dispatch
        if not owned and not live:
            endpoint = None
        elif (observed.get('exactWorker') is not True
              or resource.get('terminalHandle', handle) != handle
              or resource.get('endpointIncarnation', incarnation) != incarnation
              or not _same_endpoint(endpoint, _endpoint(_object(detail.get('terminal'))))):
            raise CommandError('orca_endpoint_changed')
    stopped = [(row, payload) for row, payload in stopped if payload.get('handle') == handle]
    started_at = _stamp(exact.get('dispatchedAt'))
    state = _activity(worker.get('projection', {}).get('stage', {}).get('activity'))
    worker_stage = (detail.get('worker') or {}).get('stage')
    if state is None and worker_stage in ('start_unknown', 'turn_start_unobserved'):
        state = worker_stage
    markers, screen_known = (), False
    last_progress_at = endpoint.last_output_at if endpoint else None
    stopped_at = _stamp(stopped[0][0].get('created_at')) if stopped else None
    current_stop_screen = bool(stopped_at and endpoint and endpoint.last_output_at
                               and started_at and started_at <= endpoint.last_output_at <= stopped_at)
    current_output = bool(endpoint and endpoint.last_output_at and started_at
                          and endpoint.last_output_at >= started_at)
    if not done and endpoint is not None and (
        current_stop_screen or (not stopped and (_wait(observed) is True or (
            current_output and (state in ('running', 'start_unknown', 'turn_start_unobserved')
                                or endpoint.agent == 'antigravity' and state in ('idle', 'stalled'))
        )))
    ):
        markers, screen_known, agy_chrome_only = _read_markers(reader, endpoint, started_at, stopped=bool(stopped))
        if agy_chrome_only:
            last_progress_at = None
        if not screen_known:
            codes.add('orca_screen_incomplete')
    stop = stopped[0][1]['stopReason'] if stopped and mail_complete and not done else None
    if endpoint is not None and endpoint.home is None:
        codes.add('account_home_unknown')
    registered = owner is not None and endpoint is not None
    return Session(
        reader.key('dispatch', run, dispatch, incarnation), endpoint.agent if endpoint else None,
        owner=owner.key if owner else None, home=endpoint.home if endpoint else None,
        pools=endpoint.pools if endpoint else (), scope=reader.key('runtime'), live=live,
        stop_reason=stop, done=done, markers=markers, screen_known=screen_known, waiting=_wait(observed),
        started_at=started_at, last_progress_at=last_progress_at, state=state,
        expected=registered and live is True, dispatched=handle not in coordinators,
        binding=WorkerBinding(dispatch, task, run, incarnation, endpoint)
        if registered and handle not in coordinators and live is True else None,
        session_ref={'dispatch_id': dispatch, 'task_id': task, 'terminal_handle': handle},
    ), endpoint


def observe_runtime(registry_config, *, runner=run_command, now=None, cursor=None) -> RuntimeSnapshot:
    """Read one configured runtime and retain allowlisted Orca references for alerts."""
    reader = RuntimeReader(registry_config, runner, registry_config.secret)
    codes, sessions = set(), []
    owners, endpoints, tab_keys = {}, {}, {}
    positive = False
    census_complete = False
    try:
        reader.fence()
        agents = reader.query('agent', 'list')
        terminals = reader.query('terminal', 'list', '--limit', '1000')
        agent_rows = _rows(agents.get('agents'))
        terminal_rows = _rows(terminals.get('terminals'))
        positive = any(row.get('kind') == 'terminal' and row.get('state') in ('working', 'waiting', 'blocked')
                       for row in agent_rows)
        if (agents.get('truncated') is not False or terminals.get('truncated') is not False
                or terminals.get('totalCount', len(terminal_rows)) != len(terminal_rows)
                or any(item.get('hostScope', {}).get('omittedHostIds') for item in (agents, terminals))):
            codes.add('orca_terminal_incomplete')
        runs = _runs(reader)
        workers = _paged_workers(reader, cursor, codes, runs=runs)
        positive |= any(row.get('projection', {}).get('liveness', {}).get('verdict') == 'live' for row in workers)
        worker_handles = {(row.get('resource') or {}).get('terminalHandle') for row in workers
                          if row.get('terminalState') != 'released'}
        coordinator_handles = {row.get('coordinator_handle') for row in runs.values()}
        detail_handles = worker_handles | coordinator_handles
        for listed in terminal_rows:
            if listed.get('connected') is not True or listed.get('orphaned') is True:
                continue
            endpoint = _endpoint(listed)
            # The list supplies census evidence. Check current identity and detail fields for routing endpoints.
            if endpoint.handle in detail_handles:
                actual = _endpoint(_object(reader.query('terminal', 'show', '--terminal', endpoint.handle).get('terminal')))
                if not _same_endpoint(endpoint, actual):
                    raise CommandError('orca_endpoint_changed')
                endpoint = actual
            endpoints[endpoint.handle] = endpoint
            if _identifier(listed.get('tabId')):
                tab_keys[endpoint.handle] = reader.key('tab', reader.runtime_id, endpoint.workspace, listed['tabId'])
            positive |= endpoint.connected and endpoint.agent is not None
        census_complete = not codes and not any(
            row.get('projection', {}).get('liveness', {}).get('verdict') not in ('live', 'exited')
            and row.get('terminalState') == 'active' for row in workers
        )
        directory = (read_directory(registry_config.directory, runner=reader.run, private_binding=True)
                     if registry_config.directory is not None else None)
        owners = _registry_owners(reader, registry_config, directory, runs, endpoints, codes)
        endpoint_owners = {runs[run].get('coordinator_handle'): item.key for run, item in owners.items()}
        agent_places = {(row.get('worktreeId'), row.get('paneKey'), row.get('agent')): row.get('state')
                        for row in agent_rows if row.get('kind') == 'terminal'}
        states = {}
        for row in terminal_rows:
            if _identifier(row.get('tabId')) and _identifier(row.get('leafId')):
                endpoint = endpoints.get(row.get('handle'))
                if endpoint is not None:
                    pane = row['tabId'] + ':' + row['leafId']
                    states[endpoint.handle] = _activity(agent_places.get((endpoint.workspace, pane, endpoint.agent)))
        dispatch_endpoints = set()
        mail = {}
        observed_tasks = {}
        for worker in workers:
            run = worker.get('runId')
            if run not in runs:
                if worker.get('terminalState') == 'active':
                    codes.add('orca_run_unknown')
                continue
            if worker.get('dispatchStatus') == 'completed':
                # A completed Dispatch closes its prior event without inspecting retained text.
                incarnation = (worker.get('resource') or {}).get('endpointIncarnation')
                dispatch = worker.get('dispatchId')
                if _process_incarnation(incarnation) and _identifier(dispatch):
                    sessions.append(Session(reader.key('dispatch', run, dispatch, incarnation),
                                            None, scope=reader.key('runtime'), done=True))
                continue
            if worker.get('terminalState') == 'released' and worker.get('dispatchStatus') not in ('failed', 'dispatched'):
                continue
            if run not in mail:
                mail[run] = _mail(reader, run)
            observed = _worker_session(reader, worker, endpoints, mail[run], owners.get(run), codes,
                                       coordinators=coordinator_handles)
            if observed is not None:
                session, endpoint = observed
                observed_tasks.setdefault(run, set()).add(session.session_ref['task_id'])
                if endpoint:
                    dispatch_endpoints.add(endpoint.handle)
                    session = replace(session, tab_key=tab_keys.get(endpoint.handle))
                sessions.append(session)
        for endpoint in endpoints.values():
            owner = endpoint_owners.get(endpoint.handle)
            if endpoint.handle in dispatch_endpoints and owner is None:
                continue
            registered = owner is not None and registry_config.directory is not None
            identified = endpoint.agent is not None
            if not identified and not registered:
                continue
            if identified and endpoint.home is None:
                codes.add('account_home_unknown')
            sessions.append(Session(
                reader.key('terminal', endpoint.handle, endpoint.incarnation), endpoint.agent,
                owner=owner, home=endpoint.home, pools=endpoint.pools,
                scope=reader.key('runtime'), live=endpoint.connected, waiting=endpoint.waiting,
                last_progress_at=endpoint.last_output_at,
                # An agent-less pane can drop out of this view during a Registry outage.
                expected=registered and identified,
                state=states.get(endpoint.handle),
                tab_key=tab_keys.get(endpoint.handle),
                session_ref={'terminal_handle': endpoint.handle},
            ))
        reader.fence()
        if observed_tasks:
            titles = _task_titles(reader, observed_tasks)
            for index, session in enumerate(sessions):
                title = titles.get(session.session_ref.get('task_id'))
                if title:
                    sessions[index] = replace(session, session_ref=dict(session.session_ref, task_title=title))
    except CommandError as error:
        codes.add(error.code if error.code.startswith('orca_') else 'orca_' + error.code
                  if error.code in ('timeout', 'not_installed', 'os_error') else 'orca_unavailable')
    except (AttributeError, KeyError, TypeError, ValueError):
        codes.add('orca_schema')

    normal = {'account_home_unknown', 'registry_unconfigured', 'registry_unavailable',
              'orca_dispatch_history_unverifiable'}
    incomplete = codes - normal
    route_blockers = incomplete - {'orca_screen_incomplete'}
    complete = not incomplete and census_complete
    routing_ready = not route_blockers and census_complete
    if 'orca_runtime_changed' in codes:
        positive, sessions = False, []
    activity = 'active' if positive else 'inactive' if census_complete and not route_blockers else 'unknown'
    return RuntimeSnapshot(activity, complete, reader.key('runtime') if reader.runtime_id else None,
                           tuple(sessions), tuple(sorted(codes)), tuple(owners.values()) if routing_ready else (),
                           registry_config, reader.runtime_id, routing_ready)


def resume_action(*, original, current, switch_verified, interactive, git_checked, composer_ready, mail):
    """Return the next recovery step from structured Orca and mail evidence."""
    if current is None or original.key != current.key or original.scope != current.scope:
        return 'manual_review'
    if not original.dispatched or not current.dispatched:
        return 'notify_only'
    if interactive is False and current.live is False:
        return 'redispatch_review'
    if (interactive is not True or switch_verified is not True or git_checked is not True
            or current.done or current.live is not True or current.waiting is not False):
        return 'manual_review'
    if mail == 'failed':
        return 'terminal_once' if composer_ready is True else 'manual_review'
    return {'unattempted': 'mail_continue', 'accepted': 'check_progress', 'progressing': 'resumed'}.get(
        mail, 'manual_review',
    )


_PLATFORM_LOCAL_CODES = frozenset({'catalog_unmapped', 'catalog_slug_missing', 'tool_failed'})
_PLATFORM_OWNER = 'a2a-rootorc'


def recipients_for(event, snapshot, *, active_accounts) -> tuple[Recipient, ...]:
    if not (snapshot.complete if snapshot.routing_ready is None else snapshot.routing_ready):
        return ()
    code = getattr(event, 'code', None)
    if code in ('rootorc_handoff_missing', 'rootorc_takeover_due', 'rootorc_takeover_review'):
        return ()
    if event.scope == 'session':
        keys = {session.owner for session in snapshot.sessions if session.key == event.scope_key}
        keys.add(getattr(event, 'owner', None))
    elif event.scope == 'account':
        active = active_accounts.get(event.agent)
        if (active is None or active.status != 'known' or active.account != event.account
                or not is_account_id(active.account)):
            return ()
        if snapshot.registry_config and snapshot.registry_config.directory is None:
            keys = {recipient.key for recipient in snapshot.recipients}
        else:
            keys = {s.owner for s in snapshot.sessions if s.live and s.agent == event.agent and s.home == 'default'
                    and (not s.pools or event.pool in s.pools)}
    elif event.scope == 'local':
        if code in _PLATFORM_LOCAL_CODES:
            keys = {recipient.key for recipient in snapshot.recipients
                    if recipient.canonical and recipient.canonical[-1] == _PLATFORM_OWNER}
        else:
            keys = {recipient.key for recipient in snapshot.recipients}
    else:
        return ()
    unique = {}
    for recipient in snapshot.recipients:
        if recipient.key in keys:
            unique.setdefault(recipient.key, recipient)
    return tuple(sorted(unique.values(), key=lambda recipient: recipient.key))
