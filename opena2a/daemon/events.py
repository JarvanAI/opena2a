"""Classify and maintain runtime alert lifecycles using sanitized evidence."""

from dataclasses import dataclass, field
from datetime import timedelta
import hashlib
import json
import re
from uuid import uuid4

from ..quota.accounts import is_account_id
from ..quota.model import PERIODS, POOLS, valid_percent
from ..timeutil import format_utc, utc_now
from ..quota.collect import source_age
from .orca import Session, session_reference

_KEY = re.compile(r'[a-f0-9]{64}')
_AGENTS = ('antigravity', 'claude', 'codex', 'cursor', 'grok')
_WAIT = ('trust_wait', 'external_read_wait', 'command_wait')
_AUTH = ('agy_unauthorized', 'agy_eligibility_failed', 'authentication_failed')
_WORKER_CODES = ('start_unconfirmed', 'idle', 'stalled')
_TRANSIENT_SESSION_CODES = ('confirmation_wait', *_WORKER_CODES)
_TAB_MISSING_TTL = timedelta(hours=24)
_SESSION_CODES = (*_AUTH, 'confirmation_wait', 'ended_without_report', 'quota_limit',
                  *_WORKER_CODES, 'tab_missing')
_EVENT_ID = re.compile(r'evt_[a-f0-9]{32}')
DAEMON_CODE_STALE = 'daemon_code_stale'
BACKUP_REVIEW_CODE = re.compile(r'[a-z0-9_]{1,64}')
_EVENT_CODES = frozenset((*_SESSION_CODES, 'reset_card_available', 'unused_quota_at_reset',
                          'catalog_unmapped', 'catalog_slug_missing', 'claude_quota_stale',
                          'rootorc_backup_threshold', 'rootorc_backup_ready', 'rootorc_backup_review',
                          'rootorc_handoff_missing', 'rootorc_takeover_due', 'rootorc_takeover_review',
                          'rootorc_takeover_complete', 'tool_failed', DAEMON_CODE_STALE))
_EVIDENCE_CODES = frozenset((*_WAIT, 'owner_unknown', 'runtime_census', 'agent_wait', 'launch_state',
    'activity_state', 'structured_stall', 'terminal_marker', 'stop_without_worker_done',
    'explicit_account_source_code', 'fresh_quota', 'verified_reset_credit', 'limiting_reset_near',
    'cached_catalog_delta', 'claude_quota_unusable', 'claude_quota_unattributed', 'claude_threshold',
    'backup_handoff_ready', 'backup_needs_review', 'handoff_missing',
    'takeover_due', 'takeover_unconfirmed', 'takeover_verified', 'package_code_changed'))
# Tools that report a failed run as a `tool_failed` event for a2aops.
FAILING_TOOLS = ('agy_launch', 'agy_switch')
RESULT_CODES = frozenset({'verified', 'recovered', 'no_action_required'})
ESCALATION_CODES = frozenset({'manual_review', 'insufficient_evidence', 'unsupported_version',
                             'operation_failed', 'human_required', 'outcome_unknown'})
DISPOSITION_CODES = {'resolve': RESULT_CODES, 'escalate': ESCALATION_CODES}
ADVICE_CODES = frozenset({'advice_only', 'manual_switch_review', 'credits_unknown', 'credits_available',
                          'quota_stop_unverified', 'compatible_quota_unavailable', 'model_unverified',
                          'repair_review_required', 'recommend_route', 'recommend_probe',
                          'unsupported_version', 'playbook_unavailable', 'global_version_unverified',
                          'global_evidence_pending', 'global_manual_review', 'manual_review_required'})
CONTINUATION_STATES = frozenset({'accepted', 'unreachable', 'unsafe', 'unknown'})
ACCOUNT_OPERATIONS = {
    'grok_isolated_run': 'grok', 'grok_switch': 'grok', 'grok_refresh': 'grok', 'grok_rotate': 'grok',
    'agy_global_switch': 'antigravity', 'agy_refresh': 'antigravity', 'agy_rotate': 'antigravity',
}
_CLAIM_TABLES = ('playbook_runs', 'a2aops_runs')


@dataclass(frozen=True)
class DetectionRules:
    startup_minutes: int = 10
    idle_minutes: int = 15
    max_age_minutes: int = 10


@dataclass(frozen=True)
class Event:
    id: str
    code: str
    severity: str
    scope: str
    scope_key: str
    evidence: str
    first_at: str
    last_at: str
    account: str | None = None
    agent: str | None = None
    pool: str | None = None
    period: str | None = None
    resets_at: str | None = None
    owner: str | None = None
    unused_points: float | None = None
    unused_tasks: float | None = None
    delivery_stage: str = 'alert'
    disposition_code: str | None = None
    session_ref: dict[str, str] = field(default_factory=dict, repr=False)


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(',', ':')).encode()).hexdigest()


def _private_key(value):
    return isinstance(value, str) and _KEY.fullmatch(value) is not None


def valid_event_id(value):
    return isinstance(value, str) and _EVENT_ID.fullmatch(value) is not None


def playbook_for(code, agent):
    if code == 'rootorc_takeover_complete':
        return None
    if code.startswith(('rootorc_backup_', 'rootorc_takeover_')) or code in ('claude_quota_stale', 'rootorc_handoff_missing'):
        return 'P-rootorc-handoff'
    if code == 'quota_limit':
        return {'codex': 'P-codex-switch', 'grok': 'P-grok-switch',
                'antigravity': 'P-agy-global-switch'}.get(agent)
    if code in _AUTH and agent == 'antigravity':
        return 'P-agy-auth-repair'
    if code == 'tool_failed':
        return 'P-tool-failure'
    return None


def tool_failure(evidence):
    """Split `tool:code` evidence into its fixed tool and failure code."""
    tool, _, code = evidence.partition(':') if isinstance(evidence, str) else ('', '', '')
    return (tool, code) if tool in FAILING_TOOLS and BACKUP_REVIEW_CODE.fullmatch(code) else None


def open_tool_failure(conn, tool, code, now, *, agent=None):
    """Open one event per tool and failure code; a repeat after resolution opens a new one."""
    evidence = f'{tool}:{code}'
    if tool_failure(evidence) is None:
        raise ValueError('invalid_failure')
    key = _digest('tool_failed', tool, code)
    conn.execute('BEGIN IMMEDIATE')
    with conn:
        conn.execute("""
            UPDATE daemon_events SET closed_at = ?, close_reason = 'failure_repeated'
            WHERE fingerprint = ? AND closed_at IS NULL AND resolved_at IS NOT NULL
        """, (now, _digest('tool_failed', 'local', key)))
        _open(conn, 'tool_failed', 'local', key, evidence, now, agent=agent)


def event_view(conn, event_id, *, minimal=False):
    if not valid_event_id(event_id):
        return None
    schema = conn.execute('PRAGMA user_version').fetchone()[0]
    if schema < 6:
        return None
    row = conn.execute('SELECT * FROM daemon_events WHERE id = ?', (event_id,)).fetchone()
    if row is None:
        return None
    code = row['code'] if row['code'] in _EVENT_CODES else 'unknown'
    evidence = row['evidence']
    prefix = 'backup_needs_review:'
    valid_evidence = evidence in _EVIDENCE_CODES or (
        code == 'rootorc_backup_review' and isinstance(evidence, str) and evidence.startswith(prefix)
        and BACKUP_REVIEW_CODE.fullmatch(evidence[len(prefix):])) or (
        code == 'tool_failed' and tool_failure(evidence) is not None)
    view = dict(id=row['id'], code=code, severity=row['severity'], scope=row['scope'],
                evidence=evidence if valid_evidence else 'unknown',
                playbook=playbook_for(code, row['agent']))
    if row['scope'] == 'account' and is_account_id(row['account']):
        view['account'] = row['account']
    if minimal:
        return view
    if row['scope'] == 'session':
        view.update(_stored_session_ref(row))
    stages = ('alert', 'escalation', 'resolution') if schema >= 7 else ('alert',)
    deliveries = {stage: {'pending': 0, 'acknowledged': 0, 'human_notified': 0}
                  for stage in stages}
    stage_column = 'stage' if schema >= 7 else "'alert' AS stage"
    for delivery in conn.execute(f"""
        SELECT {stage_column}, ack_at, human_at FROM daemon_deliveries WHERE event_id = ?
    """, (event_id,)):
        status = ('acknowledged' if delivery['ack_at'] else
                  'human_notified' if delivery['human_at'] else 'pending')
        deliveries[delivery['stage']][status] += 1
    view.update(deliveries=deliveries, resolution=None, escalation=None,
                status='closed' if row['closed_at'] else 'open')
    if schema >= 7:
        for stage, at, allowed in (('escalation', 'escalated_at', ESCALATION_CODES),
                                   ('resolution', 'resolved_at', RESULT_CODES)):
            value = row[f'{stage}_code']
            if value in allowed:
                view[stage] = {'code': value, 'at': row[at],
                               'delivery': 'complete' if row[f'{stage}_delivered_at'] else 'pending'}
        if view['resolution']:
            view['status'] = 'resolved'
    if schema >= 9:
        run = conn.execute("""
            SELECT result_code, target_account FROM playbook_runs
            WHERE event_id = ? AND step = 'advice' AND state = 'finished'
        """, (event_id,)).fetchone()
        view['advice'] = None
        if run and run['result_code'] in ADVICE_CODES:
            view['advice'] = {'code': run['result_code'], 'evidence': view['evidence'],
                              'next_step': 'review_playbook' if view['playbook'] else 'manual_review'}
            if is_account_id(run['target_account']):
                view['advice']['target'] = run['target_account']
            if view['playbook'] == 'P-agy-global-switch':
                view['advice'].update(next_step='use_isolated_launch', next_playbook='P-agyw-launch')
        if view['code'] == 'agy_unauthorized':
            attempt = conn.execute('SELECT mail_status FROM agy_401_attempts WHERE event_id = ?', (event_id,)).fetchone()
            if attempt is not None:
                status = attempt['mail_status']
                view['continuation'] = status if status in CONTINUATION_STATES else 'unknown'
        view['authorizations'] = {
            row['operation']: row['decision']
            for row in conn.execute("""
                SELECT operation, decision FROM daemon_authorizations WHERE event_id = ? ORDER BY id
            """, (event_id,))
            if row['operation'] in ACCOUNT_OPERATIONS and row['decision'] in ('approved', 'revoked')
        }
    return view


def write_disposition(conn, event_id, action, code, *, now, claim=None, resolver_key=None):
    """Apply a fixed disposition under the current operation claim or as an unclaimed operator."""
    if not valid_event_id(event_id):
        return 'unknown_event'
    if code not in DISPOSITION_CODES.get(action, ()):
        return 'invalid_arguments'
    column, timestamp, status = {
        'resolve': ('resolution_code', 'resolved_at', 'resolved'),
        'escalate': ('escalation_code', 'escalated_at', 'escalated'),
    }[action]
    conn.execute('BEGIN IMMEDIATE')
    with conn:
        row = conn.execute("""
            SELECT e.*, h.owner_key FROM daemon_events AS e
            LEFT JOIN daemon_session_health AS h ON e.scope = 'session' AND e.scope_key = h.scope_key
            WHERE e.id = ?
        """, (event_id,)).fetchone()
        if row is None:
            return 'unknown_event'
        if claim is None and row[column] == code:
            return status
        active = [(table, run['request_id'], run['state'])
                  for table in _CLAIM_TABLES
                  for run in conn.execute(f"""
                      SELECT request_id, state FROM {table} WHERE event_id = ? AND state <> 'finished'
                  """, (event_id,))]
        if claim is not None and active != [(*claim, 'running')]:
            return 'stale_claim'
        if claim is None and active:
            return 'event_claimed'
        if row[column] == code:
            return status
        if row[column] is not None or row['resolution_code'] is not None or row['closed_at'] is not None:
            return 'event_conflict'
        conn.execute(f"""
            UPDATE daemon_events SET {column} = ?, {timestamp} = ?,
                disposition_owner = coalesce(disposition_owner, ?) WHERE id = ?
        """, (code, format_utc(now), row['owner_key'], event_id))
        stage = 'resolution' if action == 'resolve' else 'escalation'
        excluded = None
        if action == 'resolve' and resolver_key is not None and conn.execute("""
            SELECT 1 FROM daemon_deliveries WHERE event_id = ? AND stage = 'alert' AND recipient_key = ?
        """, (event_id, resolver_key)).fetchone():
            excluded = resolver_key
            conn.execute('UPDATE daemon_events SET resolution_excluded_recipient = ? WHERE id = ?',
                         (excluded, event_id))
        conn.execute("""
            INSERT INTO daemon_deliveries(event_id, stage, recipient_key, receipt_id)
            SELECT event_id, ?, recipient_key, 'receipt_' || lower(hex(randomblob(16)))
            FROM daemon_deliveries WHERE event_id = ? AND stage = 'alert' AND recipient_key IS NOT ?
        """, (stage, event_id, excluded))
    return status


def _stored_session_ref(row):
    if row is None or 'session_ref' not in row.keys() or row['session_ref'] is None:
        return {}
    try:
        return session_reference(json.loads(row['session_ref']))
    except (ValueError, TypeError, RecursionError):
        return {}


def _event(row):
    return Event(row['id'], row['code'], row['severity'], row['scope'], row['scope_key'],
                 row['evidence'], row['first_at'], row['last_at'], row['account'], row['agent'],
                 row['pool'], row['period'], row['resets_at'], row['owner_key'],
                 row['unused_points'], row['unused_tasks'], session_ref=_stored_session_ref(row))


def _open(conn, code, scope, key, evidence, now, *, severity='rootorc', runtime=None,
          account=None, agent=None, pool=None, period=None, resets_at=None, unused_points=None, unused_tasks=None,
          session_ref=None):
    signature = _digest(code, scope, key)
    conn.execute("""
        INSERT INTO daemon_events (
            id, fingerprint, code, severity, scope, scope_key, runtime_key,
            account, agent, pool, period, resets_at, evidence, first_at, last_at, unused_points, unused_tasks, session_ref
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(fingerprint) WHERE closed_at IS NULL DO UPDATE SET
            last_at = max(last_at, excluded.last_at), evidence = excluded.evidence,
            unused_points = excluded.unused_points, unused_tasks = excluded.unused_tasks,
            runtime_key = coalesce(excluded.runtime_key, runtime_key),
            session_ref = coalesce(excluded.session_ref, session_ref)
    """, ('evt_' + uuid4().hex, signature, code, severity, scope, key, runtime,
          account, agent, pool, period, resets_at, evidence, now, now, unused_points, unused_tasks, session_ref))


def _close(conn, scope, key, code, now, reason):
    conn.execute("""
        UPDATE daemon_events SET closed_at = ?, close_reason = ?
        WHERE scope = ? AND scope_key = ? AND code = ? AND closed_at IS NULL AND last_at <= ?
    """, (now, reason, scope, key, code, now))


def _session_signals(conn, item, now, rules, runtime, *, complete, merged=None):
    state = conn.execute('SELECT * FROM daemon_session_health WHERE scope_key = ?', (item.key,)).fetchone()
    if state and now < state['last_at']:
        return
    if item.done:
        for code in _SESSION_CODES:
            _close(conn, 'session', item.key, code, now, 'done')
        conn.execute('DELETE FROM daemon_session_health WHERE scope_key = ?', (item.key,))
        return

    owner = item.owner if _private_key(item.owner) else state['owner_key'] if state else None
    expected = item.expected or bool(state and state['expected'])
    new_tick = state is None or now > state['last_at']
    absent = (state['absent_count'] if state else 0) + int(new_tick) if item.absent and complete else 0
    waiting = item.waiting is True or any(code in item.markers for code in _WAIT)
    idle = item.dispatched and item.state == 'idle' and item.live is True and item.waiting is False and not waiting
    idle_since = (state['idle_since'] or now) if state and idle else now if idle else None
    progressing = item.last_progress_at and item.started_at and item.last_progress_at > item.started_at
    start_unknown = (
        item.dispatched and item.live is True and item.state in ('start_unknown', 'turn_start_unobserved')
        and not waiting and not progressing and item.started_at is not None
        and utc_now(now) - utc_now(item.started_at) >= timedelta(minutes=rules.startup_minutes)
    )
    start_count = (state['start_count'] if state else 0) + int(new_tick) if start_unknown else 0
    reference = _stored_session_ref(state) if item.absent else session_reference(item.session_ref)
    saved_ref = json.dumps(reference, ensure_ascii=False) if reference else None
    conn.execute("""
        INSERT INTO daemon_session_health (
            scope_key, runtime_key, last_at, owner_key, expected, absent_count, start_count, idle_since, session_ref
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(scope_key) DO UPDATE SET last_at = excluded.last_at, owner_key = excluded.owner_key,
            expected = excluded.expected, absent_count = excluded.absent_count,
            start_count = excluded.start_count, idle_since = excluded.idle_since,
            session_ref = coalesce(excluded.session_ref, session_ref)
    """, (item.key, runtime, now, owner, expected, absent, start_count, idle_since, saved_ref))

    def signal(code, active, proof, recovered=False):
        if active:
            _open(conn, code, 'session', item.key, proof if owner else 'owner_unknown', now,
                  runtime=runtime, agent=item.agent if item.agent in _AGENTS else None, session_ref=saved_ref)
        elif recovered:
            _close(conn, 'session', item.key, code, now, 'recovered')

    if item.absent:
        if absent >= 2:
            for code in _TRANSIENT_SESSION_CODES:
                _close(conn, 'session', item.key, code, now, 'session_absent')
            existing_missing = conn.execute("""
                SELECT first_at FROM daemon_events
                WHERE scope = 'session' AND scope_key = ? AND code = 'tab_missing' AND closed_at IS NULL
            """, (item.key,)).fetchone()
            if existing_missing is not None and utc_now(now) - utc_now(existing_missing['first_at']) >= _TAB_MISSING_TTL:
                _close(conn, 'session', item.key, 'tab_missing', now, 'session_expired')
                conn.execute('DELETE FROM daemon_session_health WHERE scope_key = ?', (item.key,))
                return
        signal('tab_missing', expected and absent >= 2, 'runtime_census', False)
        return
    signal('tab_missing', False, 'runtime_census', item.live is True)
    signal('confirmation_wait', waiting, next((code for code in _WAIT if code in item.markers), 'agent_wait'),
           item.waiting is False and not waiting)
    if item.dispatched:
        signal('start_unconfirmed', start_count >= 2, 'launch_state',
               bool(progressing or waiting or item.state == 'running'))
        signal('idle', idle_since is not None and utc_now(now) - utc_now(idle_since) > timedelta(minutes=rules.idle_minutes),
               'activity_state', waiting or item.state == 'running')
        signal('stalled', item.live is True and item.state == 'stalled' and not waiting,
               'structured_stall', waiting or (item.state == 'running' and bool(progressing)))
    else:
        for code in _WORKER_CODES:
            _close(conn, 'session', item.key, code, now, 'not_dispatched')
    for code in _AUTH:
        matches = code in item.markers and item.screen_known
        signal(code, matches, 'terminal_marker', item.screen_known and not matches and item.state == 'running')

    stopped = item.stop_reason in ('finished', 'exited', 'lost')
    limited = stopped and item.agent == 'antigravity' and 'agy_quota_limit' in item.markers and item.screen_known
    signal('quota_limit', limited and not merged, 'terminal_marker',
           bool(merged or item.live is True and item.state == 'running' and item.screen_known))
    signal('ended_without_report', stopped and not limited, 'stop_without_worker_done',
           limited or item.live is True and item.state == 'running')


def _window(row, now, active, rules):
    identity = active.get(row.agent)
    if (row.agent not in _AGENTS or not is_account_id(row.account)
            or row.pool not in POOLS or row.period not in PERIODS
            or identity is None or identity.status != 'known' or identity.account != row.account
            or row.flags or row.status not in ('ok', 'authentication_failed')
            or row.observed_at is None or row.resets_at is None):
        return None
    try:
        current, observed, resets = utc_now(now), utc_now(row.observed_at), utc_now(row.resets_at)
        age = source_age(rules.max_age_minutes, row.source)
        if not timedelta() <= current - observed <= timedelta(minutes=age) or resets <= current:
            return None
    except (ValueError, TypeError, OverflowError):
        return None
    reset = format_utc(resets)
    return _digest(row.account, row.pool, row.period, reset), reset


def _account_signals(conn, rows, credits, active, now, rules):
    conn.execute("""
        UPDATE daemon_events SET closed_at = ?, close_reason = 'window_reset'
        WHERE scope = 'account' AND resets_at <= ? AND closed_at IS NULL
    """, (now, now))
    limited = []
    for row in rows:
        window = _window(row, now, active, rules)
        if window is None:
            continue
        key, reset = window
        if row.status == 'authentication_failed':
            _open(conn, 'authentication_failed', 'account', key, 'explicit_account_source_code', now,
                  account=row.account, agent=row.agent, pool=row.pool, period=row.period, resets_at=reset)
            continue
        if not valid_percent(row.used_percent):
            continue
        _close(conn, 'account', key, 'authentication_failed', now, 'account_recovered')
        if row.used_percent < 100:
            _close(conn, 'account', key, 'quota_limit', now, 'account_recovered')
            _close(conn, 'account', key, 'reset_card_available', now, 'account_recovered')
            continue
        _open(conn, 'quota_limit', 'account', key, 'fresh_quota', now, account=row.account,
              agent=row.agent, pool=row.pool, period=row.period, resets_at=reset)
        limited.append(row)
        if any(credit.account == row.account and credit.available > 0
               and utc_now(credit.observed_at) >= utc_now(now) - timedelta(
                   minutes=source_age(rules.max_age_minutes, 'codex-auth'))
               and any(expiry > now for expiry in credit.expiries) for credit in credits):
            _open(conn, 'reset_card_available', 'account', key, 'verified_reset_credit', now,
                  severity='human', account=row.account, agent=row.agent, pool=row.pool,
                  period=row.period, resets_at=reset)
    return limited


def detect_events(conn, snapshot, quota_rows, *, now, rules, active_accounts=None, credits=(),
                  unused_windows=()) -> list[Event]:
    now = format_utc(now)
    runtime = snapshot.scope if _private_key(snapshot.scope) else None
    active = active_accounts or {}
    conn.execute('BEGIN IMMEDIATE')
    with conn:
        limited = _account_signals(conn, quota_rows, credits, active, now, rules)
        for evidence in unused_windows:
            row = evidence.row
            points = evidence.prediction.unused_at_reset
            if (row is None or evidence.status != 'ok' or evidence.prediction.status != 'lasts_to_reset'
                    or not valid_percent(points) or points <= 0):
                continue
            window = _window(row, now, active, rules)
            if window is None:
                continue
            key, reset = window
            _open(conn, 'unused_quota_at_reset', 'account', key, 'limiting_reset_near', now,
                  account=row.account, agent=row.agent, pool=row.pool, period=row.period, resets_at=reset,
                  unused_points=points, unused_tasks=evidence.unused_tasks_at_reset)
        if runtime is not None:
            if snapshot.complete:
                conn.execute("""
                    UPDATE daemon_events SET closed_at = ?, close_reason = 'runtime_restarted'
                    WHERE scope = 'session' AND runtime_key IS NOT NULL AND runtime_key <> ?
                      AND closed_at IS NULL AND last_at <= ?
                """, (now, runtime, now))
                conn.execute("""
                    DELETE FROM daemon_session_health
                    WHERE runtime_key IS NOT NULL AND runtime_key <> ?
                """, (runtime,))
            seen = set()
            for session in snapshot.sessions:
                if session.scope != runtime or not _private_key(session.key):
                    continue
                seen.add(session.key)
                affected = (session.home == 'default' and len([
                    row for row in limited if row.agent == session.agent and row.pool in session.pools
                ]) == 1)
                _session_signals(conn, session, now, rules, runtime, complete=snapshot.complete, merged=affected)
            for missing in conn.execute("""
                SELECT scope_key, expected FROM daemon_session_health WHERE runtime_key = ?
            """, (runtime,)).fetchall():
                if missing['scope_key'] not in seen:
                    _session_signals(conn, Session(missing['scope_key'], None, absent=True),
                                     now, rules, runtime, complete=snapshot.complete)
        result = conn.execute("""
            SELECT e.*, coalesce(health.owner_key, e.disposition_owner) AS owner_key FROM daemon_events AS e
            LEFT JOIN daemon_session_health AS health ON scope = 'session' AND health.scope_key = e.scope_key
            WHERE (e.runtime_key = ? OR (scope <> 'session' AND e.runtime_key IS NULL)) AND (
                (closed_at IS NULL AND resolved_at IS NULL)
                OR (resolution_code IS NOT NULL AND resolution_delivered_at IS NULL)
                OR (escalation_code IS NOT NULL AND escalation_delivered_at IS NULL)
            )
            ORDER BY first_at, code, id
        """, (runtime,)).fetchall()
    return [_event(row) for row in result]


def prune_closed_events(conn, *, now, retention_days=45) -> int:
    cutoff = format_utc(utc_now(now) - timedelta(days=retention_days))
    with conn:
        count = conn.execute("""
            DELETE FROM daemon_events WHERE coalesce(closed_at, resolved_at) < ?
                AND (resolution_code IS NULL OR resolution_delivered_at IS NOT NULL)
                AND (escalation_code IS NULL OR escalation_delivered_at IS NOT NULL)
                AND NOT EXISTS (SELECT 1 FROM playbook_runs WHERE event_id = daemon_events.id AND state <> 'finished')
                AND NOT EXISTS (SELECT 1 FROM a2aops_runs WHERE event_id = daemon_events.id AND state <> 'finished')
        """, (cutoff,)).rowcount
        conn.execute("""
            DELETE FROM daemon_session_health WHERE last_at < ? AND NOT EXISTS (
                SELECT 1 FROM daemon_events WHERE scope = 'session' AND daemon_events.scope_key = daemon_session_health.scope_key
            )
        """, (cutoff,))
    return count
