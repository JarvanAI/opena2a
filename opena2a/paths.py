"""Private data/config paths and secret loading for OpenA2A."""

from __future__ import annotations

import os
from pathlib import Path


def data_dir() -> Path:
    """Return the private data directory (overridable via OPENA2A_DATA_DIR)."""
    override = os.environ.get('OPENA2A_DATA_DIR')
    if override:
        return Path(override)
    return Path.home() / '.local' / 'share' / 'opena2a'


def config_dir() -> Path:
    """Return the private config directory (overridable via OPENA2A_CONFIG_DIR)."""
    override = os.environ.get('OPENA2A_CONFIG_DIR')
    if override:
        return Path(override)
    return Path.home() / '.config' / 'opena2a'


def db_path() -> Path:
    """Return the path to the private OpenA2A SQLite database."""
    return data_dir() / 'opena2a.sqlite'


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def read_secret(name: str) -> str | None:
    """Read a secret from the environment first, then config_dir()/secrets.env."""
    env_val = os.environ.get(name)
    if env_val:
        return env_val
    secrets_file = config_dir() / 'secrets.env'
    if not secrets_file.is_file():
        return None
    for raw in secrets_file.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if '=' not in line:
            continue
        key, val = line.split('=', 1)
        if key.strip() == name:
            cleaned = _strip_quotes(val.strip())
            return cleaned if cleaned else None
    return None
