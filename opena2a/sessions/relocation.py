"""Read-only native session relocation evidence."""

from dataclasses import dataclass, field
from pathlib import Path
import json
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
    argv: tuple[str, ...]
    session_id: str = field(repr=False)


def project_dir(config, worktree):
    return config / 'projects' / re.sub(r'[^a-zA-Z0-9-]', '-', str(worktree))


def claude_relocation(config, source, target, session_id, argv):
    try:
        if str(UUID(session_id)) != session_id:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise RelocationError('session_unverified') from None
    original = project_dir(config, source)
    destination = project_dir(config, target)
    transcript = original / (session_id + '.jsonl')
    moved = destination / transcript.name
    if source == target or original == destination or moved.exists() or moved.is_symlink():
        raise RelocationError('destination_conflict')
    if any(path.is_symlink() for path in (config, config / 'projects', original, destination, transcript)):
        raise RelocationError('session_unverified')
    if not transcript.is_file() or destination.exists() and not destination.is_dir():
        raise RelocationError('session_unverified')
    with transcript.open(encoding='utf-8') as handle:
        for line in handle:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get('sessionId') is not None:
                if record['sessionId'] != session_id:
                    raise RelocationError('session_unverified')
                break
        else:
            raise RelocationError('session_unverified')
    return Relocation(transcript, moved, original / 'memory', destination / 'memory',
                      (config / 'file-history' / session_id, config / 'session-env' / session_id,
                       config / 'history.jsonl'), (*argv, '--resume', session_id), session_id)
