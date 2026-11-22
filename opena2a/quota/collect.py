"""Collect read-only quota facts and query the latest stored observations."""

from __future__ import annotations

from dataclasses import astuple, dataclass, field
import json
import os
from pathlib import Path
import time

from ..runner import CommandError, resolve_orca, run_command
from ..timeutil import format_utc, utc_now
from .accounts import Account, is_account_id
from .codex_log import latest_codex_log_limits
from .deepseek import fetch_balance, read_dsh_key
from .model import Observation, ParseResult, QuotaSourceError, ResetCredits
from .orca import parse_orca
from .switch_tools import parse_agy_auth, parse_codex_auth, parse_grok_switch, read_codex_auth

SOURCES = ('agy-auth', 'grok-switch', 'codex-auth', 'orca', 'codex-log')
COLLECTABLE_SOURCES = (*SOURCES, 'deepseek')
NETWORK_SOURCES = frozenset({'agy-auth', 'codex-auth', 'deepseek'})
SOURCE_PRIORITY = {'orca': 0, 'codex-log': 1, 'codex-auth': 2, 'agy-auth': 2, 'grok-switch': 2}
_LATEST_ORDER = (
    'observed_at DESC, CASE source '
    + ' '.join(f"WHEN '{source}' THEN {priority}" for source, priority in SOURCE_PRIORITY.items())
    + ' ELSE 99 END, run_id DESC'
)
OBSERVATION_ORDER = f'{_LATEST_ORDER}, quota_observations.rowid DESC'
_COMMAND_TIMEOUT = 120
_ACTIVE_AGENTS = {'codex-auth': 'codex', 'grok-switch': 'grok', 'agy-auth': 'antigravity'}

ReadingKey = tuple[str, str, str, str, str, str | None, float]


@dataclass
class CollectResult:
    statuses: dict[str, str]
    counts: dict[str, int]
    warnings: list[str]
    reading_keys: set[ReadingKey] = field(default_factory=set)
    costs: dict[str, SourceCost] = field(default_factory=dict)


@dataclass(frozen=True)
class SourceCost:
    status: str
    elapsed_ms: int
    network_calls: int
    provider_requests: str | int


@dataclass(frozen=True)
class QuotaRow:
    account: str
    agent: str
    pool: str | None
    period: str | None
    used_percent: float | None
    resets_at: str | None
    observed_at: str | None
    source: str | None
    age_minutes: float | None
    flags: tuple[str, ...]
    status: str


@dataclass(frozen=True)
class ActiveAccount:
    account: str | None
    observed_at: str | None
    status: str


def orca_command() -> list[str] | None:
    executable = resolve_orca()
    if executable is None:
        return None
    return [executable, 'account', 'list', '--json']


def _age_minutes(observed_at: str, now: str) -> float:
    return (utc_now(now) - utc_now(observed_at)).total_seconds() / 60


def source_age(limit, source):
    return limit if isinstance(limit, (int, float)) else limit.age_minutes(source)


def _latest_configured_cache(usages: dict[str, dict], accounts: list[Account]) -> str | None:
    dates = []
    for account in accounts:
        if account.tracked and account.agent == 'codex' and account.source_key in usages:
            value = usages[account.source_key].get('fetchedAt')
            try:
                if isinstance(value, str):
                    dates.append(format_utc(value))
            except (ValueError, OverflowError):
                continue
    return max(dates, default=None)


def _collect_codex_auth(home, accounts, runner, now, max_age_minutes, force=False):
    usages, current, warnings = read_codex_auth(home)
    latest = _latest_configured_cache(usages, accounts)
    if any(account.tracked and account.agent == 'codex' and account.source_key for account in accounts):
        if force or latest is None or _age_minutes(latest, now) >= max_age_minutes:
            try:
                runner(['codex-auth', 'refresh-usage', '--all'], timeout=_COMMAND_TIMEOUT)
            except CommandError as err:
                warnings.append(f'codex_auth_refresh_{err.code}')
            else:
                usages, current, warnings = read_codex_auth(home)
    result = parse_codex_auth(usages, current, accounts)
    result.warnings[:0] = warnings
    return result


def _collect_codex_log(home, accounts, now, active):
    result = ParseResult()
    account = next(
        (a for a in accounts if a.tracked and a.agent == 'codex' and a.id == active.get('codex')),
        None,
    )
    if account is None:
        result.warnings.append('codex_log_unattributed')
        return result

    limits = latest_codex_log_limits(home / 'sessions', now)
    if limits is None:
        return result
    if account.plan and account.plan != limits.plan_type:
        result.warnings.append('codex_log_plan_mismatch')
        return result
    result.warnings.extend(limits.warnings)
    result.observations = [
        Observation(account.id, 'codex', 'default', period, used, resets_at, limits.observed_at)
        for period, used, resets_at in limits.windows
    ]
    return result


def _collect_source(source, accounts, runner, now, home, active, max_age_minutes, force):
    if source == 'codex-auth':
        return _collect_codex_auth(home, accounts, runner, now, max_age_minutes, force)
    if source == 'codex-log':
        return _collect_codex_log(home, accounts, now, active)
    if source == 'agy-auth':
        payload = json.loads(runner(['agy-auth', 'usage', '--all', '--json'], timeout=_COMMAND_TIMEOUT))
        return parse_agy_auth(payload, accounts)
    if source == 'grok-switch':
        payload = json.loads(runner(['grok-switch', 'list', '--json', '--offline'], timeout=_COMMAND_TIMEOUT))
        if not isinstance(payload, dict):
            raise QuotaSourceError('schema')
        result = parse_grok_switch({'activeAccountId': payload.get('activeAccountId'), 'quotas': {}}, accounts, now)
        active_grok = result.active.get('grok')
        result.warnings.extend(
            f'grok_inactive_untracked:{account.id}' for account in accounts
            if account.tracked and account.agent == 'grok' and account.id != active_grok
        )
        return result

    command = orca_command()
    if command is None:
        raise QuotaSourceError('orca_cli_missing')
    return parse_orca(json.loads(runner(command, timeout=_COMMAND_TIMEOUT)), accounts, active)


def _save_run(conn, source: str, now: str, parsed: ParseResult, error: str | None) -> set[ReadingKey]:
    conn.execute('BEGIN IMMEDIATE')
    with conn:
        run = conn.execute(
            'INSERT INTO quota_runs(source, started_at, ok, error, observation_count, warnings) VALUES (?, ?, ?, ?, ?, ?)',
            (source, now, error is None, error, len(parsed.observations) + len(parsed.balances), json.dumps(parsed.warnings)),
        ).lastrowid
        conn.executemany("""
            INSERT INTO quota_observations
            SELECT ?, ?, ?, ?, ?, ?, ?, ?
            WHERE NOT EXISTS (
                SELECT 1 FROM quota_observations JOIN quota_runs ON quota_runs.id = run_id
                WHERE source = ? AND account = ? AND pool = ? AND period = ?
                  AND observed_at = ? AND resets_at IS ? AND used_percent = ?
            )
        """, ((run, *astuple(obs), source, obs.account, obs.pool, obs.period,
                obs.observed_at, obs.resets_at, obs.used_percent) for obs in parsed.observations))
        conn.executemany(
            'INSERT INTO reset_credits VALUES (?, ?, ?, ?, ?)',
            ((run, item.account, item.observed_at, item.available, json.dumps(item.expiries))
             for item in parsed.credits),
        )
        conn.executemany(
            'INSERT INTO quota_balances VALUES (?, ?, ?, ?, ?, ?)',
            ((run, item.account, item.currency, item.total_balance, item.is_available, item.observed_at)
             for item in parsed.balances),
        )
        agent = _ACTIVE_AGENTS.get(source)
        account = parsed.active.get(agent)
        if is_account_id(account):
            conn.execute('INSERT INTO quota_active_accounts VALUES (?, ?, ?)', (run, agent, account))
    if error is not None:
        return set()
    return {
        (source, obs.account, obs.pool, obs.period, obs.observed_at, obs.resets_at, obs.used_percent)
        for obs in parsed.observations
    }


def collect_quota(
    conn, *, accounts: list[Account], runner=run_command, now: str | None = None,
    sources: list[str] | None = None, codex_home: Path | None = None, max_age_minutes=10, stop=None,
    force_sources=(),
) -> CollectResult:
    now = format_utc(now)
    home = codex_home if codex_home is not None else Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    result = CollectResult({}, {}, [])
    dsh_accounts = [account for account in accounts if account.agent == 'dsh']
    selected = sources if sources is not None else (COLLECTABLE_SOURCES if dsh_accounts else SOURCES)
    previous = latest_active(conn, accounts, now, max_age_minutes)
    active = {agent: fact.account for agent, fact in previous.items() if fact.status == 'known'}
    if 'codex-auth' not in selected and ({'codex-log', 'orca'} & set(selected)):
        _, current, _ = read_codex_auth(home)
        # Codex's local activation pointer keeps log attribution current between network polls.
        active.pop('codex', None)
        active.update(parse_codex_auth({}, current, accounts).active)
        if active.get('codex') and previous['codex'].account not in (None, active['codex']):
            from .refresh import request_refresh

            request_refresh(conn, 'switch', active['codex'], 'codex', now)
    for source in COLLECTABLE_SOURCES:
        if stop is not None and stop.is_set():
            break
        if source not in selected:
            continue
        parsed = ParseResult()
        error = None
        started = time.monotonic()
        network_calls = 0

        def measured(argv, *, timeout):
            nonlocal network_calls
            may_network = source in ('agy-auth', 'codex-auth')
            discard = source == 'codex-auth'
            if may_network:
                network_calls += 1
            try:
                if discard and runner is run_command:
                    return runner(argv, timeout=timeout, discard_stdout=True)
                return runner(argv, timeout=timeout)
            except CommandError as error:
                if may_network and error.code in ('not_installed', 'os_error', 'stopped'):
                    network_calls -= 1
                raise

        try:
            if source == 'deepseek':
                if len(dsh_accounts) != 1:
                    raise QuotaSourceError('dsh_account_unresolved')
                key = read_dsh_key()
                network_calls = 1
                parsed.balances = fetch_balance(dsh_accounts[0].id, key, now)
            else:
                parsed = _collect_source(source, accounts, measured, now, home, active,
                                         source_age(max_age_minutes, source), source in force_sources)
        except (CommandError, QuotaSourceError) as err:
            error = err.code
        except json.JSONDecodeError:
            error = 'bad_json'
        if error is None and source != 'grok-switch' and not (parsed.observations or parsed.credits or parsed.balances):
            error = 'no_data'
        agent = _ACTIVE_AGENTS.get(source)
        if agent is not None and agent in parsed.active:
            active[agent] = parsed.active[agent]
            if previous[agent].account not in (None, active[agent]):
                from .refresh import request_refresh

                request_refresh(conn, 'switch', active[agent], agent, now)
        elif agent is not None:
            active.pop(agent, None)
        result.reading_keys.update(_save_run(conn, source, now, parsed, error))
        result.statuses[source] = error or 'ok'
        result.counts[source] = len(parsed.observations) + len(parsed.balances)
        result.warnings.extend(parsed.warnings)
        requests = 'unknown' if network_calls or (source == 'orca' and error != 'orca_cli_missing') else 0
        result.costs[source] = SourceCost(error or 'ok', round(1000 * (time.monotonic() - started)),
                                          network_calls, requests)
    return result


def latest_active(conn, accounts: list[Account], now: str, max_age_minutes=10) -> dict[str, ActiveAccount]:
    tracked = {(account.agent, account.id) for account in accounts if account.tracked}
    result = {agent: ActiveAccount(None, None, 'unknown') for agent in _ACTIVE_AGENTS.values()}
    rows = conn.execute("""
        WITH ranked AS (
            SELECT id, source, started_at,
                   row_number() OVER (PARTITION BY source ORDER BY started_at DESC, id DESC) AS rank
            FROM quota_runs WHERE source IN (?, ?, ?)
        )
        SELECT source, started_at, agent, account
        FROM ranked JOIN quota_active_accounts ON run_id = id WHERE rank = 1
    """, tuple(_ACTIVE_AGENTS))
    for row in rows:
        agent = _ACTIVE_AGENTS[row['source']]
        account, observed = row['account'], row['started_at']
        if agent == row['agent'] and (agent, account) in tracked:
            status = 'stale' if _age_minutes(observed, now) > source_age(max_age_minutes, row['source']) else 'known'
            result[agent] = ActiveAccount(account, observed, status)
    return result


def latest_quota(
    conn, accounts: list[Account], now: str | None = None, max_age_minutes=10,
) -> list[QuotaRow]:
    now = format_utc(now)
    rows = conn.execute(f"""
        WITH ranked AS (
            SELECT account, pool, period, used_percent, resets_at, observed_at, source,
                   row_number() OVER (PARTITION BY account, pool, period ORDER BY {OBSERVATION_ORDER}) AS rank
            FROM quota_observations JOIN quota_runs ON quota_runs.id = run_id
            WHERE quota_runs.ok = 1
        )
        SELECT * FROM ranked WHERE rank = 1 ORDER BY pool, period
    """)
    by_account = {}
    for row in rows:
        by_account.setdefault(row['account'], []).append(row)

    result = []
    for account in accounts:
        observations = by_account.get(account.id) if account.tracked else None
        if not observations:
            status = 'no_data' if account.tracked else 'untracked'
            result.append(QuotaRow(account.id, account.agent, None, None, None, None, None, None, None, (), status))
            continue
        for row in observations:
            age = _age_minutes(row['observed_at'], now)
            flags = []
            if age > source_age(max_age_minutes, row['source']):
                flags.append('stale')
            if row['resets_at'] is not None and row['resets_at'] < now:
                flags.append('reset_passed')
            result.append(QuotaRow(
                account.id, account.agent, row['pool'], row['period'], row['used_percent'],
                row['resets_at'], row['observed_at'], row['source'], age, tuple(flags), 'ok',
            ))
    return result


def latest_credits(conn, max_age_minutes=10, *, now=None) -> list[ResetCredits]:
    order = f'{_LATEST_ORDER}, reset_credits.rowid DESC'
    rows = conn.execute(f"""
        WITH ranked AS (
            SELECT account, observed_at, available, source,
                   first_value(source) OVER expiry_order AS expiry_source,
                   first_value(observed_at) OVER expiry_order AS expiry_observed_at,
                   first_value(expiries) OVER expiry_order AS expiries,
                   row_number() OVER (PARTITION BY account ORDER BY {order}) AS rank
            FROM reset_credits JOIN quota_runs ON quota_runs.id = run_id
            WHERE quota_runs.ok = 1
            WINDOW expiry_order AS (PARTITION BY account ORDER BY (expiries = '[]'), {order})
        )
        SELECT * FROM ranked WHERE rank = 1 ORDER BY account
    """)
    credits = []
    for row in rows:
        expiries = ()
        if now is not None and _age_minutes(row['observed_at'], now) > source_age(max_age_minutes, row['source']):
            continue
        expiry_age = source_age(max_age_minutes, row['expiry_source'])
        if (_age_minutes(row['expiry_observed_at'], row['observed_at']) <= expiry_age
                and (now is None or _age_minutes(row['expiry_observed_at'], now) <= expiry_age)):
            expiries = tuple(json.loads(row['expiries']))
        credits.append(ResetCredits(row['account'], row['observed_at'], row['available'], expiries))
    return credits


def latest_balances(conn, accounts, now, max_age_minutes):
    ids = {account.id for account in accounts if account.agent == 'dsh'}
    if not ids:
        return []
    rows = conn.execute("""
        WITH ranked AS (
            SELECT account, currency, total_balance, is_available, observed_at,
                   row_number() OVER (
                       PARTITION BY account, currency ORDER BY observed_at DESC, run_id DESC
                   ) AS rank
            FROM quota_balances JOIN quota_runs ON quota_runs.id = run_id
            WHERE quota_runs.ok AND quota_runs.source = 'deepseek'
        )
        SELECT account, currency, total_balance, is_available, observed_at FROM ranked
        WHERE rank = 1 ORDER BY account, currency
    """)
    return [
        dict(row, is_available=bool(row['is_available']),
             stale=_age_minutes(row['observed_at'], now) > source_age(max_age_minutes, 'deepseek'))
        for row in rows if row['account'] in ids
    ]


def needs_refresh(conn, now: str | None = None, max_age_minutes: int = 10) -> bool:
    now = format_utc(now)
    newest = dict(conn.execute("""
        SELECT source, max(started_at) FROM quota_runs GROUP BY source
    """))
    return any(
        source not in newest or _age_minutes(newest[source], now) > max_age_minutes
        for source in SOURCES
    )


def due_sources(conn, accounts, now, rules, *, inactive=False):
    newest = dict(conn.execute('SELECT source, max(started_at) FROM quota_runs GROUP BY source'))
    selected = COLLECTABLE_SOURCES if any(account.agent == 'dsh' for account in accounts) else SOURCES
    return {source for source in selected if source not in newest or _age_minutes(newest[source], now) >= (
        rules.inactive_poll_minutes if inactive and source in NETWORK_SOURCES else rules.age_minutes(source)
    )}
