"""Version the ordered effective choices from the strategy snapshot evaluation."""

from datetime import datetime, time, timedelta
from hashlib import sha256
import json

from .daemon.strategy import _fingerprint
from .quota.accounts import load_accounts
from .quota.forecast import load_quota_rules
from .router.rules import RULES_PATH, RouteRulesError, effective_rules_path, load_route_rules
from .strategy import evaluate_all_routes
from .timeutil import format_utc, utc_now

_SHIPPED_RULES_PATH = RULES_PATH


def _default_rules_path():
    return RULES_PATH if RULES_PATH != _SHIPPED_RULES_PATH else effective_rules_path()


def _choice(candidate):
    if candidate is None:
        return None
    return (candidate.agent, candidate.account, candidate.model, candidate.cli_model_id, candidate.effort,
            candidate.launch.method, _choice(candidate.worker))


def _next_boundary(conn, now, rules, quota_rules):
    current = utc_now(now)
    local = current.astimezone()
    midnight = datetime.combine(local.date() + timedelta(days=1), time()).astimezone()
    tick = timedelta(seconds=1)
    times = [midnight]
    for source, observed, resets in conn.execute('''
        SELECT source, observed_at, resets_at FROM quota_observations JOIN quota_runs ON id = run_id
        WHERE observed_at >= ? OR resets_at > ?
    ''', (format_utc(current - timedelta(hours=max(24, quota_rules.lookback_hours))), now)):
        stamp = utc_now(observed)
        times.extend((stamp, stamp + timedelta(minutes=quota_rules.age_minutes(source)) + tick,
                      stamp + timedelta(hours=quota_rules.lookback_hours) + tick))
        if resets is not None:
            reset = utc_now(resets)
            times.extend((reset, reset - timedelta(minutes=rules.push_reset_minutes)))
    for row in conn.execute('''
        SELECT source, max(started_at) FROM quota_runs
        WHERE source IN ('agy-auth', 'codex-auth', 'grok-switch') GROUP BY source
    '''):
        times.append(utc_now(row[1]) + timedelta(minutes=quota_rules.age_minutes(row[0])) + tick)
    credits_minutes = quota_rules.age_minutes('codex-auth')
    for source, observed, expiries in conn.execute('''
        SELECT source, observed_at, expiries FROM reset_credits JOIN quota_runs ON id = run_id WHERE observed_at >= ?
    ''', (format_utc(current - timedelta(minutes=max(credits_minutes, quota_rules.age_minutes('orca')))),)):
        times.extend((utc_now(observed) + timedelta(minutes=quota_rules.age_minutes(source)) + tick,
                      *(utc_now(at) for at in json.loads(expiries))))
    for started, finished in conn.execute('SELECT started_at, finished_at FROM outcomes'):
        times.append(utc_now(started))
        if finished is None:
            times.append(utc_now(started) + timedelta(hours=rules.max_open_outcome_hours) + tick)
        else:
            times.extend((utc_now(finished), utc_now(finished) + timedelta(days=rules.capacity_sample_days) + tick))
    return format_utc(min(time for time in times if time > current))


def effective_version(conn, *, rules, quota_rules, accounts, now, today, catalog=None):
    """Read or update the singleton inside the caller's write transaction."""
    inputs = ('aa', 'inventory', 'accounts', 'rules')
    rules_path = _default_rules_path()
    fingerprint = _fingerprint(conn, rules_path, inputs, routing=True)
    state = conn.execute('SELECT * FROM strategy_version WHERE singleton = 1').fetchone()
    if state:
        if now < state['checked_at'] or (state['fingerprint'] == fingerprint and now < state['valid_until']):
            return state['version']
    if catalog is None:
        from .cli_recommend import build_routing_catalog

        catalog = build_routing_catalog(conn, today)
    routes = [(choice.role, choice.task_kind, choice.difficulty, choice.domain,
               request.specialty if request.specialty is not None else choice.domain,
               _choice(choice.primary), tuple(map(_choice, choice.fallbacks)))
              for request, choice in evaluate_all_routes(conn, rules, quota_rules, accounts, catalog, now, today)]
    digest = sha256(json.dumps(routes).encode()).hexdigest()
    if fingerprint != _fingerprint(conn, _default_rules_path(), inputs, routing=True):
        raise RouteRulesError('strategy_inputs_changed')
    version = 1 if state is None else state['version'] + (state['result_digest'] != digest)
    conn.execute('REPLACE INTO strategy_version VALUES (1, ?, ?, ?, ?, ?)',
                 (version, fingerprint, digest, now, _next_boundary(conn, now, rules, quota_rules)))
    return version


def refresh_version(conn, now, today):
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        return effective_version(conn, rules=load_route_rules(), quota_rules=load_quota_rules(),
                                 accounts=load_accounts(), now=now, today=today)
