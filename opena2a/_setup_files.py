"""Private file writes and the native directory template used by setup and migration."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile

from .timeutil import utc_now


@contextmanager
def atomic_private_file(path: Path, *, replace: bool = True):
    """Publish a private file only after its contents have been written."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            staging = Path(handle.name)
            yield handle
            handle.flush()
            os.fsync(handle.fileno())
        if replace:
            staging.replace(path)
        elif os.name == 'nt':
            staging.rename(path)  # On Windows, rename fails if the target exists.
        else:
            os.link(staging, path)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def write_private(path: Path, data: bytes, *, replace: bool = True):
    with atomic_private_file(path, replace=replace) as handle:
        handle.write(data)


def backup_private(path: Path, data: bytes):
    stamp = utc_now().strftime('%Y%m%dT%H%M%S%fZ')
    backup = path.with_name(f'{path.name}.bak-{stamp}')
    write_private(backup, data, replace=False)
    return backup


def json_bytes(value):
    return (json.dumps(value, indent=2, allow_nan=False) + '\n').encode('utf-8')


def load_json(content):
    def unique_object(pairs):
        values = dict(pairs)
        if len(values) != len(pairs):
            raise ValueError('duplicate_json_key')
        return values

    def reject_constant(_):
        raise ValueError('invalid_json_constant')

    return json.loads(content, object_pairs_hook=unique_object, parse_constant=reject_constant)


def directory_template(data_root: Path):
    return json_bytes({
        'schema_version': 2,
        'current_host_id': 'local',
        'sources': [{
            'authority_id': 'local',
            'profile_id': 'default',
            'db': str(data_root.absolute() / 'registry' / 'scope-local' / 'scope-default.sqlite3'),
            'host_map': {'local': 'local'},
            'local_only': True,
        }],
        'bindings_file': None,
    })
