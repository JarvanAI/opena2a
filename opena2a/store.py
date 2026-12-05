"""Private SQLite storage with sequential migrations and safe database backup."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import stat
import sys

from . import platform_compat
from .paths import db_path


class StoreError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class BackupError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """
        CREATE TABLE IF NOT EXISTS aa_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fetched_at TEXT NOT NULL,
            ii_version INTEGER NOT NULL,
            model_count INTEGER NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS aa_models (
            snapshot_id INTEGER NOT NULL REFERENCES aa_snapshots(id) ON DELETE CASCADE,
            slug TEXT NOT NULL,
            name TEXT NOT NULL,
            ii REAL,
            cost_per_task REAL,
            price_in REAL,
            price_out REAL,
            price_cache_hit REAL,
            price_cache_write REAL,
            tok_per_sec REAL,
            ttft_s REAL,
            PRIMARY KEY (snapshot_id, slug)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS aa_requests (
            at TEXT NOT NULL,
            status INTEGER
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS inventory_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            ok INTEGER NOT NULL,
            error TEXT,
            source TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS inventory_models (
            run_id INTEGER NOT NULL REFERENCES inventory_runs(id) ON DELETE CASCADE,
            model TEXT NOT NULL,
            effort TEXT,
            cli_model_id TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS label_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            label_key TEXT NOT NULL,
            change TEXT NOT NULL CHECK (change IN ('set', 'removed')),
            payload TEXT NOT NULL,
            changed_at TEXT NOT NULL
        )
        """,
    ),
    (
        """
        CREATE TABLE quota_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            started_at TEXT NOT NULL,
            ok INTEGER NOT NULL,
            error TEXT,
            observation_count INTEGER NOT NULL DEFAULT 0
        )
        """,
        """
        CREATE TABLE quota_observations (
            run_id INTEGER NOT NULL REFERENCES quota_runs(id) ON DELETE CASCADE,
            account TEXT NOT NULL,
            agent TEXT NOT NULL,
            pool TEXT NOT NULL,
            period TEXT NOT NULL CHECK (period IN ('5h', 'weekly', 'monthly')),
            used_percent REAL NOT NULL,
            resets_at TEXT,
            observed_at TEXT NOT NULL
        )
        """,
        'CREATE INDEX quota_obs_key ON quota_observations(account, pool, period, observed_at)',
        """
        CREATE TABLE reset_credits (
            run_id INTEGER NOT NULL REFERENCES quota_runs(id) ON DELETE CASCADE,
            account TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            available INTEGER NOT NULL,
            expiries TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE cache_stats (
            date TEXT NOT NULL,
            model TEXT NOT NULL,
            input_tokens INTEGER NOT NULL,
            cache_read_tokens INTEGER NOT NULL,
            cache_write_tokens INTEGER NOT NULL,
            collected_at TEXT NOT NULL,
            PRIMARY KEY (date, model)
        )
        """,
    ),
    (
        "ALTER TABLE quota_runs ADD COLUMN warnings TEXT NOT NULL DEFAULT '[]'",
    ),
    (
        """
        CREATE TABLE quota_active_accounts (
            run_id INTEGER NOT NULL REFERENCES quota_runs(id) ON DELETE CASCADE,
            agent TEXT NOT NULL,
            account TEXT NOT NULL,
            PRIMARY KEY (run_id, agent)
        )
        """,
        """
        CREATE TABLE decisions (
            route_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            role TEXT NOT NULL,
            task_kind TEXT NOT NULL,
            rules_version INTEGER NOT NULL,
            payload TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE outcomes (
            route_id TEXT NOT NULL REFERENCES decisions(route_id) ON DELETE CASCADE,
            target_role TEXT NOT NULL,
            candidate_id TEXT NOT NULL,
            account TEXT,
            pool TEXT,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            status TEXT NOT NULL,
            human_rating TEXT,
            start_windows TEXT NOT NULL,
            end_windows TEXT NOT NULL,
            PRIMARY KEY (route_id, target_role)
        )
        """,
        'CREATE INDEX outcomes_pool_time ON outcomes(account, pool, started_at)',
    ),
    (
        """
        DELETE FROM quota_observations WHERE rowid IN (
            SELECT observation_id FROM (
                SELECT quota_observations.rowid AS observation_id,
                       row_number() OVER (
                           PARTITION BY source, account, pool, period, observed_at, resets_at, used_percent
                           ORDER BY run_id DESC, quota_observations.rowid DESC
                       ) AS rank
                FROM quota_observations JOIN quota_runs ON quota_runs.id = run_id
            ) WHERE rank > 1
        )
        """,
        'CREATE INDEX quota_obs_replay ON quota_observations(account, pool, period, observed_at, resets_at, used_percent)',
        'CREATE INDEX quota_attempts_latest ON quota_runs(source, started_at DESC, id DESC)',
        'CREATE INDEX quota_obs_run ON quota_observations(run_id)',
        'CREATE INDEX reset_credits_run ON reset_credits(run_id)',
    ),
    (
        """
        CREATE TABLE daemon_events (
            id TEXT PRIMARY KEY,
            fingerprint TEXT NOT NULL,
            code TEXT NOT NULL,
            severity TEXT NOT NULL CHECK (severity IN ('automatic', 'rootorc', 'human')),
            scope TEXT NOT NULL CHECK (scope IN ('session', 'account', 'local')),
            scope_key TEXT NOT NULL,
            runtime_key TEXT,
            account TEXT,
            agent TEXT,
            pool TEXT,
            period TEXT,
            resets_at TEXT,
            evidence TEXT NOT NULL,
            first_at TEXT NOT NULL,
            last_at TEXT NOT NULL,
            closed_at TEXT,
            close_reason TEXT,
            human_at TEXT,
            unused_points REAL,
            unused_tasks REAL
        )
        """,
        'CREATE UNIQUE INDEX daemon_open_events ON daemon_events(fingerprint) WHERE closed_at IS NULL',
        'CREATE INDEX daemon_events_closed ON daemon_events(closed_at)',
        """
        CREATE TABLE daemon_deliveries (
            event_id TEXT NOT NULL REFERENCES daemon_events(id) ON DELETE CASCADE,
            recipient_key TEXT NOT NULL,
            receipt_id TEXT NOT NULL UNIQUE,
            mail_at TEXT,
            mail_status TEXT,
            nudge_at TEXT,
            nudge_status TEXT,
            human_at TEXT,
            ack_at TEXT,
            PRIMARY KEY (event_id, recipient_key)
        )
        """,
        """
        CREATE TABLE daemon_session_health (
            scope_key TEXT PRIMARY KEY,
            runtime_key TEXT NOT NULL,
            last_at TEXT NOT NULL,
            owner_key TEXT,
            expected INTEGER NOT NULL,
            absent_count INTEGER NOT NULL,
            start_count INTEGER NOT NULL,
            idle_since TEXT
        )
        """,
    ),
    (
        'ALTER TABLE daemon_events ADD COLUMN resolution_code TEXT',
        'ALTER TABLE daemon_events ADD COLUMN resolved_at TEXT',
        'ALTER TABLE daemon_events ADD COLUMN resolution_human_at TEXT',
        'ALTER TABLE daemon_events ADD COLUMN resolution_delivered_at TEXT',
        'ALTER TABLE daemon_events ADD COLUMN escalation_code TEXT',
        'ALTER TABLE daemon_events ADD COLUMN escalated_at TEXT',
        'ALTER TABLE daemon_events ADD COLUMN escalation_human_at TEXT',
        'ALTER TABLE daemon_events ADD COLUMN escalation_delivered_at TEXT',
        'ALTER TABLE daemon_events ADD COLUMN disposition_owner TEXT',
        'ALTER TABLE daemon_deliveries RENAME TO p4_daemon_deliveries',
        """
        CREATE TABLE daemon_deliveries (
            event_id TEXT NOT NULL REFERENCES daemon_events(id) ON DELETE CASCADE,
            recipient_key TEXT NOT NULL,
            receipt_id TEXT NOT NULL UNIQUE,
            mail_at TEXT,
            mail_status TEXT,
            nudge_at TEXT,
            nudge_status TEXT,
            human_at TEXT,
            ack_at TEXT,
            stage TEXT NOT NULL DEFAULT 'alert' CHECK (stage IN ('alert', 'escalation', 'resolution')),
            PRIMARY KEY (event_id, stage, recipient_key)
        )
        """,
        "INSERT INTO daemon_deliveries SELECT *, 'alert' FROM p4_daemon_deliveries",
        'DROP TABLE p4_daemon_deliveries',
        """
        CREATE TABLE playbook_runs (
            request_id TEXT PRIMARY KEY,
            event_id TEXT NOT NULL REFERENCES daemon_events(id) ON DELETE CASCADE,
            operation TEXT NOT NULL,
            step TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('claimed', 'running', 'unknown', 'finished')),
            claimed_at TEXT NOT NULL,
            finished_at TEXT,
            result_code TEXT
        )
        """,
        'CREATE INDEX playbook_runs_event ON playbook_runs(event_id, state)',
        """
        CREATE TABLE a2aops_runs (
            request_id TEXT PRIMARY KEY,
            event_id TEXT NOT NULL REFERENCES daemon_events(id) ON DELETE CASCADE,
            state TEXT NOT NULL CHECK (state IN ('claimed', 'running', 'unknown', 'finished')),
            claimed_at TEXT NOT NULL,
            finished_at TEXT,
            result_code TEXT
        )
        """,
        'CREATE INDEX a2aops_runs_event ON a2aops_runs(event_id, state)',
    ),
    (
        """
        CREATE TABLE agy_401_attempts (
            tab_key TEXT NOT NULL,
            event_id TEXT NOT NULL UNIQUE,
            request_id TEXT NOT NULL UNIQUE,
            claimed_at TEXT NOT NULL,
            PRIMARY KEY (tab_key, event_id)
        )
        """,
    ),
    (
        'ALTER TABLE playbook_runs ADD COLUMN target_account TEXT',
        'ALTER TABLE agy_401_attempts ADD COLUMN mail_status TEXT',
        """
        CREATE TABLE daemon_summary_days (
            day TEXT PRIMARY KEY,
            recorded_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE daemon_authorizations (
            id INTEGER PRIMARY KEY,
            event_id TEXT NOT NULL REFERENCES daemon_events(id) ON DELETE CASCADE,
            operation TEXT NOT NULL,
            decision TEXT NOT NULL CHECK (decision IN ('approved', 'revoked')),
            recorded_at TEXT NOT NULL
        )
        """,
        'CREATE INDEX daemon_authorizations_event ON daemon_authorizations(event_id, operation, id DESC)',
    ),
    (
        'ALTER TABLE daemon_events ADD COLUMN session_ref TEXT',
        'ALTER TABLE daemon_session_health ADD COLUMN session_ref TEXT',
    ),
    (
        'ALTER TABLE daemon_events ADD COLUMN resolution_excluded_recipient TEXT',
    ),
    (
        """
        CREATE TABLE quota_balances (
            run_id INTEGER NOT NULL REFERENCES quota_runs(id) ON DELETE CASCADE,
            account TEXT NOT NULL,
            currency TEXT NOT NULL,
            total_balance TEXT NOT NULL,
            is_available INTEGER NOT NULL,
            observed_at TEXT NOT NULL,
            PRIMARY KEY (run_id, account, currency)
        )
        """,
    ),
    (
        """CREATE TABLE strategy_version (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            version INTEGER NOT NULL,
            fingerprint TEXT NOT NULL,
            result_digest TEXT NOT NULL,
            checked_at TEXT NOT NULL,
            valid_until TEXT NOT NULL
        )""",
    ),
    (
        """CREATE TABLE dispatch_links (
            dispatch_id TEXT PRIMARY KEY,
            run_id TEXT,
            route_id TEXT NOT NULL,
            target_role TEXT NOT NULL,
            candidate_id TEXT NOT NULL,
            agent TEXT NOT NULL,
            model TEXT NOT NULL,
            effort TEXT,
            reason TEXT,
            UNIQUE (route_id, target_role),
            FOREIGN KEY (route_id, target_role) REFERENCES outcomes(route_id, target_role) ON DELETE CASCADE
        )""",
        """CREATE TABLE dispatch_audits (
            scope TEXT PRIMARY KEY,
            captured_at TEXT NOT NULL,
            payload TEXT NOT NULL
        )""",
    ),
    (
        """CREATE TABLE quota_refresh_requests (
            kind TEXT NOT NULL,
            account TEXT NOT NULL,
            sources TEXT NOT NULL,
            requested_at TEXT NOT NULL,
            attempted_at TEXT,
            PRIMARY KEY (kind, account)
        )""",
    ),
    (
        """CREATE TABLE usage_sessions (
            session_id TEXT NOT NULL,
            agent TEXT NOT NULL,
            model TEXT NOT NULL,
            started_at TEXT NOT NULL,
            ended_at TEXT,
            input_tokens INTEGER NOT NULL,
            output_tokens INTEGER NOT NULL,
            cache_read_tokens INTEGER NOT NULL,
            cache_write_tokens INTEGER NOT NULL,
            duration_seconds REAL,
            tokens_per_second REAL,
            source TEXT NOT NULL,
            synced_at TEXT NOT NULL,
            revision_digest TEXT NOT NULL,
            PRIMARY KEY (session_id, model)
        )""",
        'CREATE INDEX usage_sessions_activity ON usage_sessions(COALESCE(ended_at, started_at))',
        """CREATE TABLE usage_cursor (
            source TEXT PRIMARY KEY,
            active_since TEXT NOT NULL,
            synced_at TEXT NOT NULL
        )""",
    ),
    (
        """CREATE TABLE quota_reservations (
            reservation_id TEXT PRIMARY KEY,
            account TEXT NOT NULL,
            pool TEXT NOT NULL,
            route_id TEXT,
            dispatch_id TEXT,
            holder TEXT,
            estimated_points REAL NOT NULL CHECK (estimated_points > 0),
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            released_at TEXT
        )""",
        """CREATE INDEX quota_res_active ON quota_reservations(account, pool, expires_at)
           WHERE released_at IS NULL""",
    ),
    (
        """
        CREATE TABLE IF NOT EXISTS dispatch_usage (
            dispatch_id          TEXT PRIMARY KEY,
            route_id             TEXT NOT NULL,
            session_key          TEXT,
            cli_version          TEXT,
            requested_model      TEXT NOT NULL,
            echoed_model         TEXT,
            effort               TEXT,
            started_at           TEXT NOT NULL,
            finished_at          TEXT,
            wall_seconds         REAL,
            input_tokens         INTEGER,
            cache_read_tokens    INTEGER,
            cache_write_tokens   INTEGER,
            output_tokens        INTEGER,
            reasoning_tokens     INTEGER,
            reasoning_visibility TEXT NOT NULL DEFAULT 'unknown',
            eval_tag             TEXT
        )
        """,
    ),
)


def _ensure_private_file(target: Path) -> None:
    parent = target.parent
    if not parent.exists():
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        platform_compat.chmod_private(parent, 0o700)
    elif platform_compat.is_posix():
        mode = stat.S_IMODE(parent.stat().st_mode)
        if mode & 0o077:
            print(
                f'warning: data directory permissions {oct(mode)} are wider than 0o700',
                file=sys.stderr,
            )
    try:
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
        platform_compat.chmod_private(target, 0o600)


def open_db(path: Path | None = None) -> sqlite3.Connection:
    """Open the private SQLite database, creating it with 0700/0600 permissions and running pending migrations."""
    target = db_path() if path is None else Path(path)
    _ensure_private_file(target)

    conn = sqlite3.connect(target)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout = 5000')
        conn.execute('PRAGMA foreign_keys = ON')
        conn.execute('PRAGMA journal_mode = WAL')

        version = conn.execute('PRAGMA user_version').fetchone()[0]
        if version > len(MIGRATIONS):
            raise StoreError('schema_newer')
        if version < len(MIGRATIONS):
            conn.execute('BEGIN IMMEDIATE')
            with conn:
                version = conn.execute('PRAGMA user_version').fetchone()[0]
                if version > len(MIGRATIONS):
                    raise StoreError('schema_newer')
                for next_version in range(version + 1, len(MIGRATIONS) + 1):
                    for stmt in MIGRATIONS[next_version - 1]:
                        conn.execute(stmt)
                    conn.execute(f'PRAGMA user_version = {next_version}')
        return conn
    except Exception:
        conn.close()
        raise


def open_db_readonly(path: Path | None = None) -> sqlite3.Connection:
    """Read the live database without creating it or applying migrations."""
    target = db_path() if path is None else Path(path)
    conn = sqlite3.connect(f'{target.resolve().as_uri()}?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _same_path(source: Path, destination: Path) -> bool:
    return source.resolve() == destination.resolve()


def _sqlite_backup(source: Path, destination: Path) -> None:
    """Copy a consistent database, including committed WAL frames, into a new file."""
    origin = sqlite3.connect(f'{source.resolve().as_uri()}?mode=ro', uri=True)
    copied = sqlite3.connect(destination)
    try:
        origin.backup(copied)
    finally:
        copied.close()
        origin.close()


def copy_database(source: str | Path, destination: str | Path) -> None:
    """Back up or restore one SQLite file without overwriting either path.

    Copied from agent-costbook `src/agent_costbook/backup.py` with identical
    error codes (`not_found`, `same_file`, `target_exists`, `failed`).
    Creates both the temporary partial file and the final destination with
    mode 0600.
    """
    source = Path(source)
    destination = Path(destination)
    if not source.is_file():
        raise BackupError('not_found')
    if _same_path(source, destination):
        raise BackupError('same_file')
    if destination.exists() or destination.is_symlink():
        raise BackupError('target_exists')
    if not destination.parent.is_dir():
        raise BackupError('not_found')
    partial = destination.with_name(f'.{destination.name}.{os.getpid()}.partial')
    if partial.exists() or partial.is_symlink():
        raise BackupError('target_exists')
    placeholder = False
    try:
        descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        placeholder = True
        partial_fd = os.open(partial, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(partial_fd)
        platform_compat.chmod_private(partial, 0o600)
        _sqlite_backup(source, partial)
        platform_compat.chmod_private(partial, 0o600)
        os.replace(partial, destination)
        placeholder = False
    except BackupError:
        raise
    except FileExistsError as exc:
        raise BackupError('target_exists') from exc
    except Exception as exc:
        raise BackupError('failed') from exc
    finally:
        if partial.exists():
            partial.unlink()
        if placeholder and destination.exists():
            destination.unlink()
