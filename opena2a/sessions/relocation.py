"""Read-only native session relocation evidence."""

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from uuid import UUID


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


def _resume_command(argv, session_id):
    if (not isinstance(argv, (tuple, list)) or not argv
            or any(not isinstance(arg, str) or not arg.isprintable() for arg in argv)
            or Path(argv[0]).name != 'claude'):
        raise RelocationError('startup_unverified')
    base = [argv[0]]
    remaining = iter(argv[1:])
    for item in remaining:
        flag, separator, value = item.partition('=')
        if flag in ('--resume', '-r', '--session-id'):
            if (value if separator else next(remaining, None)) != session_id:
                raise RelocationError('session_unverified')
        elif flag in ('--', '--continue', '--print') or re.match(r'^-[cpr]', flag):
            raise RelocationError('startup_unverified')
        else:
            base.append(item)
    return tuple(base)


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
        config, source, target = map(_directory, (config, source, target))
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
    base = _resume_command(argv, session_id)
    return Relocation(transcript, moved, source_memory, destination_memory, retained,
                      base, (*base, '--resume', session_id), session_id)
