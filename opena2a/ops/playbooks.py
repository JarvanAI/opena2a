"""Validate the packaged playbook index and read its Markdown resources."""

from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
import re
import tomllib


OPERATION_BY_ID = {
    'P-codex-switch': 'codex_switch',
    'P-grok-switch': 'grok_switch',
    'P-agy-auth-repair': 'agy_auth_repair',
    'P-agyw-launch': 'agyw_launch',
    'P-agy-global-switch': 'agy_global_switch',
    'P-session-relocate': 'session_relocate',
    'P-rootorc-handoff': 'rootorc_handoff',
    'P-strategy-rule-checklist': 'strategy_rule_checklist',
    'P-tool-failure': 'tool_repair',
    'P-safeguard-fallback': 'safeguard_fallback',
}
VERSION = re.compile(r'[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}')


class PlaybookError(ValueError):
    """A fixed diagnostic for the CLI and daemon."""


def _version(value):
    if isinstance(value, str) and VERSION.fullmatch(value):
        return tuple(map(int, value.split('.')))
    raise ValueError('unknown version')


@dataclass(frozen=True)
class Playbook:
    id: str
    title: str
    operation: str
    versions: dict[str, dict[str, str]]


def resource_root():
    return files('opena2a').joinpath('data', 'playbooks')


def _file(root, name):
    resource = root.joinpath(name)
    if isinstance(resource, Path) and resource.is_symlink():
        raise ValueError('symlink resource')
    if not resource.is_file():
        raise ValueError('missing resource')
    return resource


def load_playbooks(root=None):
    root = resource_root() if root is None else root
    try:
        index = tomllib.loads(_file(root, 'index.toml').read_text(encoding='utf-8'))
        rows = index['playbooks']
        if not isinstance(rows, list):
            raise ValueError('invalid playbook list')
        result = {}
        for row in rows:
            book_id, title, operation = row['id'], row['title'], row['operation']
            if book_id in result or operation != OPERATION_BY_ID[book_id]:
                raise ValueError('invalid operation or duplicate ID')
            if not isinstance(title, str) or not title.strip() or row['file'] != f'{book_id}.md':
                raise ValueError('invalid title or path')
            _file(root, row['file'])
            versions = row['versions']
            if not isinstance(versions, dict) or (not versions and operation not in ('strategy_rule_checklist',
                                                                                     'tool_repair',
                                                                                     'safeguard_fallback')):
                raise ValueError('missing versions')
            for bounds in versions.values():
                if _version(bounds['min']) > _version(bounds['max']):
                    raise ValueError('inverted version range')
            result[book_id] = Playbook(book_id, title, operation, versions)
    except (OSError, ValueError, KeyError, TypeError):
        raise PlaybookError('playbook_index_invalid') from None
    return result


def read_body(book):
    try:
        book_id = book.id
        if book.operation != OPERATION_BY_ID[book_id]:
            raise ValueError('invalid operation')
        return _file(resource_root(), f'{book_id}.md').read_text(encoding='utf-8')
    except (OSError, ValueError, KeyError):
        raise PlaybookError('playbook_body_unavailable') from None
