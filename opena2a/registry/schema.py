"""Scoped records and the v2 binding contract."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
import json
import re

from ..catalog.inventory import EFFORTS, valid_model_id


class RegistryError(ValueError):
    pass


class ConflictError(RegistryError):
    def __init__(self, code, *, agent_name=None):
        super().__init__(code)
        self.agent_name = agent_name


SCHEMA_VERSION = 3
TABLE = 'agent_registry_records'
METADATA = ('project', 'workspace', 'worktree_id', 'worktree_path', 'branch', 'tab_title',
            'session_id', 'orca_session_id', 'execution_host_id', 'model', 'effort')
LIFTED = {'worktreeId': 'worktree_id', 'worktreePath': 'worktree_path', 'executionHostId': 'execution_host_id'}
TEXT_DIAGNOSTICS = ('runtimeId', 'terminalHandle', 'incarnationId', 'tabId', 'leafId', 'ptyId', 'staleReason')
BOOL_DIAGNOSTICS = ('connected', 'writable', 'orphaned')
STATES = ('live', 'stale', 'unavailable')
SURFACES = ('terminal', 'chat')
DIAGNOSTICS = frozenset((*TEXT_DIAGNOSTICS, *BOOL_DIAGNOSTICS, 'surface', 'bindingState'))
TERMINAL_ID = ('runtimeId', 'terminalHandle', 'incarnationId', 'tabId', 'leafId', 'worktreeId', 'worktreePath')
CHAT_ID = ('runtimeId', 'orcaSessionId')
UNSET = object()
_NAME = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')
_BRANDS = {'agy': 'antigravity', 'claude-code': 'claude', 'openai-codex': 'codex'}

COLUMNS = ('authority_id', 'profile_id', 'agent_name', 'brand', 'description', 'role',
           'aliases_json', 'binding_ref', 'binding_generation', 'binding_diagnostics_json',
           'first_observed_at', 'last_observed_at', *METADATA)
SCHEMA = f"""
CREATE TABLE {TABLE} (
    authority_id TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    agent_name TEXT NOT NULL COLLATE NOCASE,
    brand TEXT NOT NULL,
    description TEXT,
    role TEXT,
    aliases_json TEXT NOT NULL,
    binding_ref TEXT NOT NULL,
    binding_generation INTEGER NOT NULL CHECK (binding_generation >= 1),
    binding_diagnostics_json TEXT NOT NULL,
    first_observed_at TEXT NOT NULL,
    last_observed_at TEXT NOT NULL,
    {', '.join(column + ' TEXT' for column in METADATA)},
    PRIMARY KEY (authority_id, profile_id, agent_name)
)
"""


def required_text(value, field):
    if not isinstance(value, str) or not value or value != value.strip() or '\0' in value:
        raise RegistryError(f'invalid_{field}')
    return value


def agent_name(value):
    if not _NAME.fullmatch(required_text(value, 'agent_name')):
        raise RegistryError('invalid_agent_name')
    return value


def normalize_brand(value):
    brand = required_text(value, 'brand').lower()
    return _BRANDS.get(brand, brand)


@dataclass(frozen=True)
class AuthorityScope:
    authority_id: str
    profile_id: str

    def __post_init__(self):
        required_text(self.authority_id, 'authority_id')
        required_text(self.profile_id, 'profile_id')

    def key(self):
        return self.authority_id, self.profile_id


@dataclass(frozen=True)
class AliasObservation:
    alias: str
    source: str

    def __post_init__(self):
        if not isinstance(self.alias, str) or not self.alias or '\0' in self.alias:
            raise RegistryError('invalid_alias')
        if not _NAME.fullmatch(required_text(self.source, 'alias_source')):
            raise RegistryError('invalid_alias_source')


@dataclass(frozen=True)
class AgentObservation:
    authority_id: str
    profile_id: str
    agent_name: str
    brand: str
    observed_at: datetime
    binding_ref: str | None = None
    description: str | None = None
    role: str | None = None
    aliases: tuple[AliasObservation, ...] = ()
    binding_diagnostics: Mapping | None = None
    project: str | None = UNSET
    workspace: str | None = UNSET
    worktree_id: str | None = UNSET
    worktree_path: str | None = UNSET
    branch: str | None = UNSET
    tab_title: str | None = UNSET
    session_id: str | None = UNSET
    orca_session_id: str | None = UNSET
    execution_host_id: str | None = UNSET
    model: str | None = UNSET
    effort: str | None = UNSET
    clear_description: bool = False
    clear_role: bool = False


@dataclass(frozen=True)
class AgentRecord:
    authority_id: str
    profile_id: str
    agent_name: str
    brand: str
    description: str | None
    role: str | None
    aliases: tuple[AliasObservation, ...]
    binding_ref: str
    binding_generation: int
    binding_diagnostics: dict
    first_observed_at: str
    last_observed_at: str
    project: str | None
    workspace: str | None
    worktree_id: str | None
    worktree_path: str | None
    branch: str | None
    tab_title: str | None
    session_id: str | None
    orca_session_id: str | None
    execution_host_id: str | None
    model: str | None
    effort: str | None

    def to_dict(self, compat_diagnostics=False):
        result = asdict(self)
        result['aliases'] = list(result['aliases'])
        if compat_diagnostics:
            for key, column in LIFTED.items():
                if result[column] is not None:
                    result['binding_diagnostics'][key] = result[column]
        return result


def parse_time(value):
    try:
        stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
        if isinstance(stamp, datetime) and stamp.utcoffset() is not None:
            return stamp.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    raise RegistryError('invalid_observed_at')


def timestamp(value):
    return parse_time(value).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def read_aliases(value):
    if not isinstance(value, (tuple, list)):
        raise RegistryError('invalid_aliases')
    aliases = []
    for alias in value:
        if isinstance(alias, Mapping) and set(alias) == {'alias', 'source'}:
            alias = AliasObservation(**alias)
        if not isinstance(alias, AliasObservation):
            raise RegistryError('invalid_aliases')
        aliases.append(alias)
    return tuple(aliases)


def observation_from_mapping(scope, payload):
    allowed = {field.name for field in fields(AgentObservation)} - {'authority_id', 'profile_id'}
    if (not isinstance(payload, Mapping) or set(payload) - allowed
            or not {'agent_name', 'brand', 'observed_at'} <= payload.keys()):
        raise RegistryError('invalid_observation')
    values = dict(payload)
    values['observed_at'] = parse_time(values['observed_at'])
    values['aliases'] = read_aliases(values.get('aliases', []))
    observation = AgentObservation(*scope.key(), **values)
    observation_parts(observation)
    return observation


def valid_diagnostic(key, value):
    if key in TEXT_DIAGNOSTICS:
        return value is None or isinstance(value, str)
    if key in BOOL_DIAGNOSTICS:
        return value is None or type(value) is bool
    if key == 'surface':
        return value in SURFACES
    if key == 'bindingState':
        return value in STATES
    return False


def observation_parts(observation):
    """Validate the observation and lift compatibility evidence into columns."""
    raw = observation.binding_diagnostics
    if raw is not None and not isinstance(raw, Mapping):
        raise RegistryError('invalid_binding_diagnostics')
    diag = dict(raw or {})
    meta = {key: getattr(observation, key) for key in METADATA if getattr(observation, key) is not UNSET}
    for key, column in LIFTED.items():
        if key in diag:
            value = diag.pop(key)
            if column in meta and meta[column] != value:
                raise RegistryError('conflicting_binding_evidence')
            meta[column] = value
    if any(not valid_diagnostic(key, value) for key, value in diag.items()):
        raise RegistryError('invalid_binding_diagnostics')
    for key, value in meta.items():
        if value is not None and (not isinstance(value, str) or '\0' in value):
            raise RegistryError(f'invalid_{key}')
    if meta.get('model') is not None and not valid_model_id(meta['model']):
        raise RegistryError('invalid_model')
    if meta.get('effort') is not None and meta['effort'] not in EFFORTS:
        raise RegistryError('invalid_effort')
    for key in ('description', 'role', 'binding_ref'):
        value = getattr(observation, key)
        if value is not None:
            required_text(value, key)
    for key in ('description', 'role'):
        clear = getattr(observation, f'clear_{key}')
        if type(clear) is not bool or clear and getattr(observation, key) is not None:
            raise RegistryError(f'invalid_clear_{key}')
    return meta, diag


def binding_fields(diag, meta):
    """Flatten v2 columns for identity comparison with persisted v1 plans."""
    return dict(diag, surface=diag.get('surface', 'terminal'),
                orcaSessionId=meta.get('orca_session_id'),
                **{key: meta.get(column) for key, column in LIFTED.items()})


def endpoint(binding):
    surface = binding.get('surface', 'terminal')
    keys = CHAT_ID if surface == 'chat' else (*TERMINAL_ID, 'executionHostId')
    return surface, *(binding.get(key) for key in keys)


def complete_binding(binding):
    keys = CHAT_ID if binding.get('surface') == 'chat' else TERMINAL_ID
    return all(isinstance(binding.get(key), str) and binding[key].strip() for key in keys)


def canonical_ref(binding):
    if binding['surface'] == 'chat':
        keys, prefix = CHAT_ID, 'orca-chat'
    else:
        keys, prefix = TERMINAL_ID[:3], 'orca'
    if not all(isinstance(binding.get(key), str) and binding[key].strip() for key in keys):
        raise RegistryError('incomplete_binding')
    return ':'.join((prefix, *(binding[key] for key in keys)))


def encode_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True)


def decode_row(row):
    values = dict(row)
    values.setdefault('session_id', None)
    values['aliases'] = read_aliases(json.loads(values.pop('aliases_json')))
    values['binding_diagnostics'] = json.loads(values.pop('binding_diagnostics_json'))
    return AgentRecord(**values)
