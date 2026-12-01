"""Run one scoped event in a persistent, service-owned DSH session."""

from contextlib import closing, contextmanager, suppress
from importlib.resources import files
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from uuid import uuid4

from ..daemon.delivery import atomic_private_text
from ..daemon.events import DISPOSITION_CODES, event_view, write_disposition
from ..platform_compat import file_lock, file_unlock, is_posix, open_nofollow, private_exact_mode_ok
from ..router.rules import RouteRulesError, load_route_rules
from ..runner import CommandError, run_command
from ..store import StoreError, open_db
from ..timeutil import format_utc
from .agy_switch_receipts import event_receipt
from .dsh import run_dsh, valid_session_id as _session_id
from .playbooks import load_playbooks, read_body
from .repairs import (
    MAX_CONFIG_WRITE_BYTES, apply_scoped_config_write, catalog_diagnostic_context, read_scoped_configs,
    repairs_for, run_repair, writable_targets_for,
)


_STARTING = 'starting\n'
_FAILURE = {
    'not_installed': 'a2aops_unavailable',
    'harness_unverified': 'a2aops_unavailable',
    'timeout': 'a2aops_timeout',
    'session_missing': 'a2aops_session_unknown',
}
_REASONING_EVENTS = frozenset({'stalled', 'start_unconfirmed', 'catalog_unmapped', 'catalog_slug_missing',
                               'tool_failed'})


def needs_reasoning(event):
    return event.severity == 'rootorc' and event.code in _REASONING_EVENTS


def authorize_intent(view, intent):
    if isinstance(intent, list) and len(intent) == 3 and intent[0] == 'repair':
        _, action, event_id = intent
        if event_id == view['id'] and isinstance(action, str) and action in repairs_for(view):
            return 'repair', action
        return None
    if isinstance(intent, list) and len(intent) == 4 and intent[0] == 'config_write':
        _, target, event_id, content = intent
        if (event_id == view['id'] and isinstance(target, str) and target in writable_targets_for(view)
                and isinstance(content, str) and '\x00' not in content
                and len(content.encode('utf-8')) <= MAX_CONFIG_WRITE_BYTES):
            return 'config_write', target, content
        return None
    if not isinstance(intent, list) or len(intent) != 5:
        return None
    name, action, event_id, flag, code = intent
    if (name != 'events' or event_id != view['id'] or flag != '--code'
            or not isinstance(action, str) or not isinstance(code, str)
            or code not in DISPOSITION_CODES.get(action, ())):
        return None
    return action, code


@contextmanager
def _turn_lock(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = open_nofollow(root / 'a2aops.lock', os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            file_lock(fd, blocking=False)
        except BlockingIOError:
            yield False
        else:
            try:
                yield True
            finally:
                file_unlock(fd)
    finally:
        os.close(fd)


def _event_claim(conn, view, request, now):
    conn.execute('BEGIN IMMEDIATE')
    with conn:
        # The process lock proves earlier running claims ended without a result.
        conn.execute("""
            UPDATE a2aops_runs SET state = 'finished', finished_at = ?, result_code = 'a2aops_interrupted'
            WHERE state = 'running'
        """, (now,))
        return bool(conn.execute("""
            INSERT INTO a2aops_runs(request_id, event_id, state, claimed_at)
            SELECT ?, id, 'running', ? FROM daemon_events AS event
            WHERE id = ? AND closed_at IS NULL AND resolved_at IS NULL AND escalated_at IS NULL
                AND NOT EXISTS (SELECT 1 FROM a2aops_runs WHERE event_id = event.id)
                AND NOT EXISTS (SELECT 1 FROM playbook_runs WHERE event_id = event.id AND state <> 'finished')
        """, (request, now, view['id'])).rowcount)


def run_event(conn, root, event_id, *, now, harness):
    """Serialize the persistent session and accept only a bound, claimed result."""
    if not is_posix():
        return 'a2aops_unavailable'
    root = Path(root)
    now = format_utc(now)
    with _turn_lock(root) as acquired:
        if not acquired:
            return 'a2aops_busy'
        view = event_view(conn, event_id, minimal=True)
        if view is None or view['severity'] != 'rootorc':
            return 'a2aops_event_unavailable'
        session_path = root / 'a2aops-session'
        try:
            contents = session_path.read_text(encoding='utf-8')
            if contents == _STARTING:
                # The turn lock proves no other caller is still starting this session.
                session_path.unlink(missing_ok=True)
                session = None
            elif not _session_id(session := contents.strip()):
                return 'a2aops_session_unknown'
        except FileNotFoundError:
            session = None
        except (OSError, UnicodeError):
            return 'a2aops_session_unknown'
        request = uuid4().hex
        if not _event_claim(conn, view, request, now):
            return 'a2aops_event_unavailable'
        result = 'a2aops_failed'
        try:
            if session is None:
                atomic_private_text(session_path, _STARTING)
            adopted, intent = harness(view, session, request)
            if not _session_id(adopted) or session is not None and session != adopted:
                result = 'a2aops_session_unknown'
            else:
                if session is None:
                    atomic_private_text(session_path, adopted + '\n')
                if intent is None:
                    result = 'a2aops_no_result'
                elif (decision := authorize_intent(view, intent)) is None:
                    result = 'a2aops_invalid_intent'
                else:
                    if decision[0] == 'repair':
                        # The service runs the repair; a2aops only chose it from the event's fixed list.
                        decision = (('resolve', 'recovered') if run_repair(decision[1])
                                    else ('escalate', 'operation_failed'))
                    elif decision[0] == 'config_write':
                        # The service validates, backs up, writes, and rolls back on any schema/catalog failure.
                        decision = apply_scoped_config_write(conn, root, view, decision[1], decision[2])
                    result = write_disposition(conn, event_id, *decision, now=format_utc(),
                                               claim=('a2aops_runs', request))
        except CommandError as error:
            result = _FAILURE.get(error.code, 'a2aops_failed')
        except (OSError, ValueError, TypeError):
            result = 'a2aops_failed'
        finally:
            try:
                if session is None:
                    # NativeDsh can persist a proved ID even if the turn fails.
                    with suppress(FileNotFoundError):
                        if session_path.read_bytes() == _STARTING.encode('ascii'):
                            session_path.unlink(missing_ok=True)
            finally:
                with conn:
                    conn.execute("""
                        UPDATE a2aops_runs SET state = 'finished', finished_at = ?, result_code = ?
                        WHERE request_id = ? AND state = 'running'
                    """, (format_utc(), result, request))
        return result


class NativeDsh:
    """Launch any DSH version; the packaged harness proves its tool restriction each turn."""

    def __init__(self, root, *, runner=run_command, stop=None):
        self.root = Path(root).resolve()
        self.runner = runner
        self.stop = stop

    def __call__(self, event, session, _request):
        return self._turn(event, session)

    def probe(self):
        event = {'id': 'evt_' + 'f' * 32, 'code': 'stalled', 'severity': 'rootorc', 'scope': 'local',
                 'evidence': 'structured_stall', 'playbook': None}
        self._turn(event, None, probe=True)
        return 'a2aops_harness_verified'

    def _turn(self, event, session, *, probe=False):
        home = self.root / 'a2aops-dsh'
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        if home.is_symlink() or not private_exact_mode_ok(home.stat(), 0o700):
            raise CommandError('harness_unverified')
        env = {'PATH': os.environ.get('PATH', os.defpath), 'HOME': str(home), 'DSH_HOME': str(home),
               'DSH_TELEMETRY_MODE': 'OFF'}
        if not probe:
            from ..strategy_review import ReviewError, dsh_api_key

            # The same lookup as the strategy reviewer: environment, private secrets file, then DSH's own store.
            with suppress(ReviewError):
                env['DEEPSEEK_API_KEY'] = dsh_api_key()
        route = load_route_rules().a2aops_model
        if route is None:
            raise RouteRulesError('rule_reference')
        resources = files('opena2a').joinpath('data', 'a2aops')
        with tempfile.TemporaryDirectory(prefix='turn-', dir=home) as name:
            turn = Path(name)
            env['OPENA2A_A2AOPS_TURN'] = str(turn)
            if probe:
                env['OPENA2A_A2AOPS_PROBE'] = '1'
            book_id = event['playbook']
            book = load_playbooks().get(book_id)
            writable = () if probe else writable_targets_for(event)
            record = {'event': event, 'body': read_body(book) if book else None,
                      'codes': {action: sorted(codes) for action, codes in DISPOSITION_CODES.items()},
                      'repairs': list(repairs_for(event)),
                      'writable_targets': list(writable),
                      'config_files': read_scoped_configs(writable) if writable else {}}
            if not probe and event.get('code') in ('catalog_unmapped', 'catalog_slug_missing'):
                db_path = self.root / 'opena2a.sqlite'
                if db_path.is_file():
                    with suppress(OSError, ValueError, StoreError, sqlite3.Error):
                        with closing(open_db(db_path)) as conn:
                            record['catalog'] = catalog_diagnostic_context(conn)
            receipt = event_receipt(self.root, event)
            if receipt is not None:
                record['agy_switch'] = receipt
            atomic_private_text(turn / 'input.json', json.dumps(record))
            # Keep the adjacent plugin and patch together even in a non-filesystem install.
            patch = resources.joinpath('patch.yml').read_text(encoding='utf-8')
            atomic_private_text(turn / 'patch.yml', patch.replace('__A2AOPS_MODEL__', route.model))
            atomic_private_text(turn / 'harness.mjs', resources.joinpath('harness.mjs').read_text(encoding='utf-8'))
            argv = ['dsh', '--profile', 'headless', '--patch', str(turn / 'patch.yml')]
            if session is not None:
                argv.extend(['--session-id', session])
            argv.extend(['--json', event['id']])
            error = None
            try:
                stdout = run_dsh(self.runner, argv, env, timeout=120, max_bytes=1024 * 1024, stop=self.stop)
            except CommandError as failure:
                error = failure
                stdout = ''
            try:
                proof = json.loads((turn / 'session.json').read_text(encoding='utf-8'))
            except (OSError, ValueError):
                if session is not None:
                    raise CommandError('session_missing') from None
                if error is not None and error.code in ('not_installed', 'timeout', 'stopped'):
                    raise error
                raise CommandError('harness_unverified') from None
            if (not isinstance(proof, dict) or proof.get('ready') is not True
                    or not _session_id(proof.get('session_id'))):
                raise CommandError('harness_unverified')
            adopted = proof['session_id']
            if probe:
                return adopted, None
            if error is not None:
                # Keep the first structured session ID after a crash, without applying a partial intent.
                if session is None:
                    atomic_private_text(self.root / 'a2aops-session', adopted + '\n')
                raise error
            session_rows = [row.get('sessionId') for line in stdout.splitlines()
                            if isinstance(row := json.loads(line), dict) and row.get('type') == 'session']
            if session_rows != [adopted]:
                raise CommandError('session_missing')
            try:
                intent = json.loads((turn / 'intent.json').read_text(encoding='utf-8'))
            except FileNotFoundError:
                intent = None
            return adopted, intent
