"""Private SQLite storage with sequential migrations and safe database backup."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import stat
import sys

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
)


def _ensure_private_file(target: Path) -> None:
    parent = target.parent
    if not parent.exists():
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(parent, 0o700)
    else:
        mode = stat.S_IMODE(parent.stat().st_mode)
        if mode & 0o077:
            print(
                f'warning: data directory permissions {oct(mode)} are wider than 0o700: {parent}',
                file=sys.stderr,
            )
    if not target.exists():
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        os.chmod(target, 0o600)


def open_db(path: Path | None = None) -> sqlite3.Connection:
    """Open the private SQLite database, creating it with 0700/0600 permissions and running pending migrations."""
    target = db_path() if path is None else Path(path)
    _ensure_private_file(target)

    conn = sqlite3.connect(target)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys = ON')
        conn.execute('PRAGMA journal_mode = WAL')

        version_row = conn.execute('PRAGMA user_version').fetchone()
        version = int(version_row[0]) if version_row is not None else 0
        if version > len(MIGRATIONS):
            raise StoreError('schema_newer')
        for next_version in range(version + 1, len(MIGRATIONS) + 1):
            statements = MIGRATIONS[next_version - 1]
            conn.execute('BEGIN IMMEDIATE')
            try:
                for stmt in statements:
                    conn.execute(stmt)
                conn.execute(f'PRAGMA user_version = {next_version}')
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return conn
    except Exception:
        conn.close()
        raise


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
        os.chmod(partial, 0o600)
        _sqlite_backup(source, partial)
        os.chmod(partial, 0o600)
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
