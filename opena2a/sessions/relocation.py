"""Read-only native session relocation evidence."""

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import stat
from uuid import UUID

from ..platform_compat import private_mode_ok, private_owner_ok


CLAUDE_EXECUTABLES = frozenset({'claude', 'claude.exe'})
_VALUE_FLAGS = frozenset({'--model', '--effort', '--permission-mode', '--fallback-model'})
_SWITCH_FLAGS = frozenset({'--dangerously-skip-permissions', '--allow-dangerously-skip-permissions'})
_ID_FLAGS = frozenset({'--resume', '-r', '--session-id'})


class RelocationError(ValueError):
    """The exact session or its destination could not be verified."""


@dataclass(frozen=True, repr=False)
class Relocation:
    source: Path
    destination: Path
    source_memory: Path
    destination_memory: Path
    retained: tuple[Path, ...]
    base_argv: tuple[str, ...]
    argv: tuple[str, ...]
    session_id: str = field(repr=False)


def project_dir(config, worktree):
    return config / 'projects' / re.sub(r'[^a-zA-Z0-9-]', '-', str(worktree))


def _directory(value):
    path = Path(value)
    if not path.is_absolute():
        raise RelocationError('session_unverified')
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current /= component
        if current.is_symlink():
            raise RelocationError('session_unverified')
    resolved = path.resolve(strict=True)
    if not resolved.is_dir():
        raise RelocationError('session_unverified')
    return resolved


def claude_config_root(value):
    path = Path(value)
    try:
        if path.is_absolute() and path.parent.resolve(strict=True) == path.parent:
            entry = path.lstat()
            if stat.S_ISLNK(entry.st_mode) and not private_owner_ok(entry):
                raise RelocationError('claude_config_unverified')
            resolved = path.resolve(strict=True)
            info = os.stat(resolved)
            if stat.S_ISDIR(info.st_mode) and private_owner_ok(info) and private_mode_ok(info, 0o022):
                return resolved
    except (OSError, RuntimeError):
        pass
    raise RelocationError('claude_config_unverified')


def claude_startup(argv, session_id, *, plugin=None):
    """Keep verified options and discard Claude's optional initial prompt."""
    if (not isinstance(argv, (tuple, list)) or not argv
            or any(not isinstance(arg, str) for arg in argv)
            or not argv[0].isprintable() or Path(argv[0]).name not in CLAUDE_EXECUTABLES):
        raise RelocationError('startup_unverified')
    base = [argv[0]]
    plugin_seen = False
    prompt_seen = False
    remaining = iter(argv[1:])
    for item in remaining:
        if item == '--':
            prompt = next(remaining, None)
            if prompt_seen or prompt is None or next(remaining, None) is not None:
                raise RelocationError('startup_unverified')
            break
        if not item.startswith('-'):
            if prompt_seen:
                raise RelocationError('startup_unverified')
            prompt_seen = True
            continue
        if item in _SWITCH_FLAGS:
            if item in base:
                raise RelocationError('startup_unverified')
            base.append(item)
            continue
        flag, separator, value = item.partition('=')
        if flag not in _VALUE_FLAGS | _ID_FLAGS and flag != '--plugin-dir':
            raise RelocationError('startup_unverified')
        value = value if separator else next(remaining, '')
        if not value or value.startswith('-') or not value.isprintable():
            raise RelocationError('startup_unverified')
        if flag == '--plugin-dir':
            if value != plugin or plugin_seen:
                raise RelocationError('startup_unverified')
            plugin_seen = True
        elif flag in _ID_FLAGS:
            if value != session_id:
                raise RelocationError('session_changed')
        elif flag in base:
            raise RelocationError('startup_unverified')
        else:
            base.extend((flag, value))
    return tuple(base), plugin if plugin_seen else None


def _verify_transcript(transcript, session_id):
    found = False
    with transcript.open(encoding='utf-8') as handle:
        for line in handle:
            if not line.strip():
                continue
            record = json.loads(line)
            if not isinstance(record, dict):
                raise RelocationError('session_unverified')
            identity = record.get('sessionId')
            if identity in (None, ''):
                continue
            if identity != session_id:
                raise RelocationError('session_unverified')
            found = True
    if not found:
        raise RelocationError('session_unverified')


def claude_relocation(config, source, target, session_id, argv):
    try:
        if str(UUID(session_id)) != session_id:
            raise RelocationError('session_unverified')
        config = claude_config_root(config)
        source, target = map(_directory, (source, target))
        original = project_dir(config, source)
        destination = project_dir(config, target)
        transcript = original / (session_id + '.jsonl')
        moved = destination / transcript.name
        source_memory = original / 'memory'
        destination_memory = destination / 'memory'
        retained = (config / 'file-history' / session_id, config / 'session-env' / session_id,
                    config / 'history.jsonl')
        if source == target or original == destination or moved.exists() or moved.is_symlink():
            raise RelocationError('destination_conflict')
        directories = (config / 'projects', original, destination, source_memory, destination_memory,
                       config / 'file-history', config / 'session-env', *retained[:2])
        if any(path.is_symlink() or path.exists() and not path.is_dir() for path in directories):
            raise RelocationError('session_unverified')
        if (transcript.is_symlink() or not transcript.is_file() or retained[-1].is_symlink()
                or retained[-1].exists() and not retained[-1].is_file()):
            raise RelocationError('session_unverified')
        # Include dangling links and non-file entries in ambiguity detection.
        candidates = [path for path in (config / 'projects').glob('*/' + transcript.name)
                      if path.exists() or path.is_symlink()]
        if candidates != [transcript]:
            raise RelocationError('session_unverified')
        _verify_transcript(transcript, session_id)
    except RelocationError:
        raise
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
        raise RelocationError('session_unverified') from None
    try:
        base, _ = claude_startup(argv, session_id)
    except RelocationError as error:
        if str(error) == 'session_changed':
            raise RelocationError('session_unverified') from None
        raise
    return Relocation(transcript, moved, source_memory, destination_memory, retained,
                      base, (*base, '--resume', session_id), session_id)
