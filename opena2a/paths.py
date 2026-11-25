"""Private data/config paths and secret loading for OpenA2A."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import os
from pathlib import Path

from .platform_compat import is_macos, is_windows


_path_home: ContextVar[Path | None] = ContextVar('path_home', default=None)


@contextmanager
def use_path_home(home: Path | None):
    """Scope the home used by default data and config paths."""
    token = _path_home.set(home)
    try:
        yield
    finally:
        _path_home.reset(token)


def _xdg_dir(variable: str, *fallback: str) -> Path:
    directory = Path(os.environ.get(variable, ''))
    return directory if directory.is_absolute() else Path.home().joinpath(*fallback)


def data_dir() -> Path:
    """Return the private data directory (overridable via OPENA2A_DATA_DIR)."""
    override = os.environ.get('OPENA2A_DATA_DIR')
    if override:
        return Path(override)
    if (home := _path_home.get()) is not None:
        return home / '.local' / 'share' / 'opena2a'
    if is_windows():
        return Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local') / 'opena2a'
    if is_macos():
        return Path.home() / 'Library' / 'Application Support' / 'opena2a' / 'data'
    return _xdg_dir('XDG_DATA_HOME', '.local', 'share') / 'opena2a'


def config_dir() -> Path:
    """Return the private config directory (overridable via OPENA2A_CONFIG_DIR)."""
    override = os.environ.get('OPENA2A_CONFIG_DIR')
    if override:
        return Path(override)
    if (home := _path_home.get()) is not None:
        return home / '.config' / 'opena2a'
    if is_windows():
        return Path(os.environ.get('APPDATA') or Path.home() / 'AppData' / 'Roaming') / 'opena2a'
    if is_macos():
        return Path.home() / 'Library' / 'Application Support' / 'opena2a' / 'config'
    return _xdg_dir('XDG_CONFIG_HOME', '.config') / 'opena2a'


def db_path() -> Path:
    """Return the path to the private OpenA2A SQLite database."""
    return data_dir() / 'opena2a.sqlite'


def _parse_secret_value(value: str) -> str:
    val = value.strip()
    if not val:
        return ''
    if val[0] in ('"', "'"):
        quote = val[0]
        end = val.find(quote, 1)
        if end != -1:
            trailing = val[end + 1:].strip()
            if not trailing or trailing.startswith('#'):
                return val[1:end]
        return val
    if '#' in val:
        val = val.split('#', 1)[0].strip()
    return val


def _secret_from_lines(name, lines):
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export') and len(line) > 6 and line[6].isspace():
            line = line[6:].lstrip()
        if '=' not in line:
            continue
        key, val = line.split('=', 1)
        if key.strip() == name:
            cleaned = _parse_secret_value(val)
            return cleaned if cleaned else None
    return None


def read_secret(name: str, *, file_only: bool = False) -> str | None:
    """Read config_dir()/secrets.env, with an optional environment override."""
    if not file_only:
        env_val = os.environ.get(name)
        if env_val:
            return env_val
    secrets_file = config_dir() / 'secrets.env'
    if not secrets_file.is_file():
        return None
    return _secret_from_lines(name, secrets_file.read_text(encoding='utf-8').splitlines())
