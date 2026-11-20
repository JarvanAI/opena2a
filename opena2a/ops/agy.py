"""Read-only agy repair advice and bounded mail continuation claims."""

from dataclasses import dataclass
import re
from uuid import NAMESPACE_OID, uuid5

from ..daemon.events import valid_event_id
from ..timeutil import format_utc
from .playbooks import load_playbooks


AUTH_BOOK = 'P-agy-auth-repair'
_KEY = re.compile(r'[a-f0-9]{64}')
_ROUTE = ('token_exchange_failed', 'not_logged_in', 'token_expired')
_PROBE = ('valid_token', 'region_restricted')
_EXIT_RESULTS = {
    0: 'route_available',
    1: 'route_unavailable',
    2: 'region_unavailable',
    3: 'cooldown',
    4: 'authentication_unavailable',
    5: 'quota_exhausted',
}


def repair_advice(*, versions, revision_verified, dependencies_verified, trigger, identity_matches):
    if (not load_playbooks()[AUTH_BOOK].supports(versions) or revision_verified is not True
            or dependencies_verified is not True):
        return 'repair_review_required'
    if trigger in _ROUTE:
        return 'recommend_route'
    if trigger in _PROBE and identity_matches is True:
        return 'recommend_probe'
    return 'repair_review_required'


def repair_result(exit_code):
    if exit_code is None:
        return 'repair_timeout'
    return _EXIT_RESULTS.get(exit_code, 'repair_unknown') if type(exit_code) is int else 'repair_unknown'


def global_switch_advice(versions_verified, *, accepted_experiments=(), restored_sessions=0, observed_minutes=0):
    """Record why global recovery still requires review; use isolated launch for new work."""
    if versions_verified is not True:
        return 'global_version_unverified'
    if (not set(accepted_experiments) >= {1, 2, 3, 4}
            or restored_sessions < 2 or observed_minutes < 60):
        return 'global_evidence_pending'
    return 'global_manual_review'


@dataclass(frozen=True)
class AgyContinuation:
    code: str
    request_id: str | None = None


def claim_401_mail(conn, event_id, session, *, now):
    if not session.dispatched:
        return AgyContinuation('notify_only')
    tab = session.tab_key
    if (not valid_event_id(event_id) or not isinstance(tab, str) or _KEY.fullmatch(tab) is None
            or session.agent != 'antigravity' or session.live is not True or session.waiting is not False
            or session.state not in ('idle', 'stalled')
            or session.done or session.stop_reason is not None
            or not session.screen_known or 'agy_unauthorized' not in session.markers
            or 'agy_eligibility_failed' in session.markers):
        return AgyContinuation('manual_review')
    nonce = str(uuid5(NAMESPACE_OID, f'opena2a:agy-401:{event_id}:{tab}'))
    conn.execute('BEGIN IMMEDIATE')
    with conn:
        existing = conn.execute('SELECT 1 FROM agy_401_attempts WHERE event_id = ?', (event_id,)).fetchone()
        if existing:
            return AgyContinuation('already_claimed')
        current = conn.execute("""
            SELECT 1 FROM daemon_events WHERE id = ? AND scope_key = ? AND runtime_key = ?
                AND code = 'agy_unauthorized' AND scope = 'session' AND closed_at IS NULL AND resolved_at IS NULL
        """, (event_id, session.key, session.scope)).fetchone()
        if current is None:
            return AgyContinuation('manual_review')
        used = conn.execute('SELECT count(*) FROM agy_401_attempts WHERE tab_key = ?', (tab,)).fetchone()[0]
        if used >= 3:
            return AgyContinuation('repair_review_required')
        conn.execute("""
            INSERT INTO agy_401_attempts(tab_key, event_id, request_id, claimed_at) VALUES (?, ?, ?, ?)
        """, (tab, event_id, nonce, format_utc(now)))
    return AgyContinuation('mail_continue', nonce)
