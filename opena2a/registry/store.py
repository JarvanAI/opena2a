"""SQLite persistence, guarded binding updates and read-only v1 import."""

from collections import Counter
from collections.abc import Mapping
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import sqlite3
from tempfile import mkstemp
from urllib.parse import quote

from ..paths import data_dir
from ..platform_compat import private_mode_ok
from ..store import BackupError, copy_database
from .schema import (
    CHAT_ID, COLUMNS, DIAGNOSTICS, LIFTED, METADATA, SCHEMA, SCHEMA_VERSION, TABLE, TERMINAL_ID,
    UNSET, AgentRecord, AliasObservation, AuthorityScope, ConflictError, RegistryError,
    agent_name, binding_fields, canonical_ref, complete_binding, decode_row, encode_json,
    endpoint, normalize_brand, observation_parts, parse_time, read_aliases, required_text,
    timestamp, valid_diagnostic,
)


_KEY = 'authority_id = ? AND profile_id = ? AND agent_name = ?'
_SCOPE = 'authority_id = ? AND profile_id = ?'
_INSERT = f'INSERT INTO {TABLE} ({", ".join(COLUMNS)}) VALUES ({", ".join("?" for _ in COLUMNS)})'
_MERGE = _INSERT + ' ON CONFLICT (authority_id, profile_id, agent_name) DO NOTHING'
_REMOVED = ('task_ref', 'task_title', 'context_refs_json', 'knowledge_refs_json')
_V1_COLUMNS = (set(COLUMNS) - set(METADATA)) | set(_REMOVED)
_V2_COLUMNS = tuple(column for column in COLUMNS if column != 'session_id')


@dataclass(frozen=True)
class AliasCandidate:
    agent_name: str
    brand: str
    sources: tuple[str, ...]


@dataclass(frozen=True)
class AliasResolution:
    alias: str
    ambiguous: bool
    candidates: tuple[AliasCandidate, ...]


def default_database_path(scope):
    authority, profile = (quote(value, safe='') for value in scope.key())
    return data_dir() / 'registry' / f'scope-{authority}' / f'scope-{profile}.sqlite3'


def _private_parent(path):
    missing = []
    parent = path
    while not parent.exists():
        missing.append(parent)
        parent = parent.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)
    if not private_mode_ok(path.stat()):
        raise RegistryError('registry_directory_permissions')


@contextmanager
def _connect(path, *, read_only):
    uri = path.as_uri() + ('?mode=ro' if read_only else '?mode=rw')
    try:
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA busy_timeout = 5000')
            conn.execute('PRAGMA foreign_keys = ON')
            yield conn
    except sqlite3.Error as error:
        code = getattr(error, 'sqlite_errorcode', 0) & 0xff
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise RegistryError('registry_busy') from None
        if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            raise RegistryError('registry_database_invalid') from None
        raise RegistryError('registry_database_error') from None


def _verify_schema(conn, version, columns, *, allow_v2=False):
    actual = {row['name'] for row in conn.execute(f'PRAGMA table_info({TABLE})')}
    found = conn.execute('PRAGMA user_version').fetchone()[0]
    if found == version and actual == set(columns):
        return found
    if allow_v2 and found == 2 and actual == set(_V2_COLUMNS):
        return 2
    raise RegistryError('registry_schema_invalid')


def _record(row):
    try:
        return None if row is None else decode_row(row)
    except (TypeError, ValueError, RecursionError) as error:
        raise RegistryError('registry_record_invalid') from error


def _values(data):
    return tuple(data[key] for key in COLUMNS)


def _binding(record):
    return binding_fields(record.binding_diagnostics, vars(record))


def _claim(binding):
    keys = CHAT_ID if binding['surface'] == 'chat' else TERMINAL_ID[:3]
    return binding['surface'], *(binding.get(key) for key in keys)


def _matches(current, expected):
    if isinstance(expected, AgentRecord):
        return current == expected
    if not isinstance(expected, Mapping):
        raise RegistryError('invalid_expected_binding')
    # Old plans carry the terminal tuple in camelCase and can omit a host.
    supplied = dict(expected)
    supplied.setdefault('surface', 'terminal')
    for camel, snake in (*LIFTED.items(), ('orcaSessionId', 'orca_session_id')):
        if snake in supplied:
            value = supplied.pop(snake)
            if camel in supplied and supplied[camel] != value:
                raise RegistryError('conflicting_binding_evidence')
            supplied[camel] = value
    required = CHAT_ID if supplied['surface'] == 'chat' else TERMINAL_ID
    if not set(required) <= supplied.keys():
        raise RegistryError('invalid_expected_binding')
    return all(_binding(current).get(key) == value for key, value in supplied.items())


def _aliases(name, previous, supplied):
    canonical = AliasObservation(name, 'canonical-agent-name')
    new = read_aliases(supplied)
    if any(item.source == canonical.source and item != canonical for item in new):
        raise RegistryError('invalid_canonical_alias')
    sources = {item.source for item in new}
    return tuple(dict.fromkeys((canonical, *(item for item in previous if item.source not in sources), *new)))


class AgentRegistry:
    def __init__(self, database, *, read_only=False):
        self.database = Path(database).expanduser().resolve()
        self.read_only = read_only
        if read_only:
            with self._connection() as conn:
                _verify_schema(conn, SCHEMA_VERSION, COLUMNS, allow_v2=True)
            return

        _private_parent(self.database.parent)
        try:
            fd = os.open(self.database, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if not private_mode_ok(self.database.stat()):
                raise RegistryError('registry_file_permissions') from None
        else:
            os.close(fd)
        with self._connection() as conn:
            if conn.execute('PRAGMA journal_mode').fetchone()[0] != 'delete':
                raise RegistryError('registry_journal_mode_invalid')
            user_version = conn.execute('PRAGMA user_version').fetchone()[0]
            if user_version == 0:
                with conn:
                    conn.execute('BEGIN IMMEDIATE')
                    if conn.execute('PRAGMA user_version').fetchone()[0] == 0:
                        conn.execute(SCHEMA)
                        conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
            elif user_version == 2:
                with conn:
                    conn.execute('BEGIN IMMEDIATE')
                    if conn.execute('PRAGMA user_version').fetchone()[0] == 2:
                        _verify_schema(conn, 2, _V2_COLUMNS)
                        conn.execute(f'ALTER TABLE {TABLE} ADD COLUMN session_id TEXT')
                        conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
            _verify_schema(conn, SCHEMA_VERSION, COLUMNS)

    def _connection(self):
        return _connect(self.database, read_only=self.read_only)

    @contextmanager
    def _write(self):
        if self.read_only:
            raise RegistryError('registry_read_only')
        with self._connection() as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            yield conn

    @staticmethod
    def _get(conn, scope, name):
        return _record(conn.execute(f'SELECT * FROM {TABLE} WHERE {_KEY}', (*scope.key(), name)).fetchone())

    def get_agent(self, scope, name):
        with self._connection() as conn:
            return self._get(conn, scope, name.lower() if isinstance(name, str) else agent_name(name))

    def list_agents(self, scope):
        with self._connection() as conn:
            return list(self._scoped_agents(conn, scope))

    def remove_agents(self, scope, names, *, expected_records=None, backup_path=None):
        """Delete canonical rows and their inline aliases, optionally fencing a deletion plan."""
        names = sorted({agent_name(name) for name in names})
        with self._write() as conn:
            present = []
            for name in names:
                record = self._get(conn, scope, name)
                if record is None:
                    continue
                if expected_records is not None and record != expected_records[name]:
                    raise ConflictError('registry_binding_conflict', agent_name=name)
                present.append(name)

            if present and backup_path is not None:
                # The write lock keeps the backup and deletion on the same registry state.
                try:
                    copy_database(self.database, backup_path)
                except BackupError as error:
                    code = 'registry_backup_exists' if error.code == 'target_exists' else 'registry_backup_failed'
                    raise RegistryError(code) from None
            return [name for name in present
                    if conn.execute(f'DELETE FROM {TABLE} WHERE {_KEY}', (*scope.key(), name)).rowcount]

    @staticmethod
    def _scoped_agents(conn, scope):
        return (_record(row) for row in conn.execute(
            f'SELECT * FROM {TABLE} WHERE {_SCOPE} ORDER BY agent_name', scope.key()))

    def _find_by_terminal(self, conn, scope, terminal_handle):
        return [row for row in self._scoped_agents(conn, scope)
                if row.binding_diagnostics.get('terminalHandle') == terminal_handle]

    def find_by_terminal(self, scope, terminal_handle):
        required_text(terminal_handle, 'terminal_handle')
        with self._connection() as conn:
            return self._find_by_terminal(conn, scope, terminal_handle)

    def resolve_alias(self, scope, alias):
        if not isinstance(alias, str) or not alias:
            raise RegistryError('invalid_alias')
        matches = []
        for record in self.list_agents(scope):
            sources = tuple(item.source for item in record.aliases if item.alias == alias)
            if sources:
                matches.append(AliasCandidate(record.agent_name, record.brand, sources))
        return AliasResolution(alias, len(matches) > 1, tuple(matches))

    def _observe(self, obs, *, expected=UNSET, expected_role=UNSET, expected_brand=UNSET,
                 expected_generation=None, rootorc_takeover=False, metadata_only=False, rebind=None):
        scope = AuthorityScope(obs.authority_id, obs.profile_id)
        name = agent_name(obs.agent_name)
        brand = normalize_brand(obs.brand)
        observed_at = timestamp(obs.observed_at)
        supplied_meta, diag = observation_parts(obs)
        with self._write() as conn:
            current = self._get(conn, scope, name)
            previous = vars(current) if current else {}
            previous_binding = _binding(current) if current else None
            if obs.binding_diagnostics is None and current:
                diag = dict(current.binding_diagnostics)
            diag.setdefault('surface', 'terminal')
            diag.setdefault('bindingState', 'unavailable')
            if metadata_only:
                diag = dict(current.binding_diagnostics) if current else {}
            # Omitted endpoint fields retain their values for the same pane.
            # A changed primary identity cannot inherit old pane evidence.
            keys = ('orca_session_id',) if diag.get('surface') == 'chat' else tuple(LIFTED.values())
            base = {key: supplied_meta.get(key, previous.get(key)) for key in METADATA}
            binding = binding_fields(diag, base)
            changed = current is not None and endpoint(previous_binding) != endpoint(binding)
            if changed:
                base = {key: supplied_meta.get(key) for key in METADATA}
                if obs.binding_diagnostics is None or diag['surface'] == 'chat':
                    for key in keys:
                        base[key] = supplied_meta.get(key, previous.get(key))
                binding = binding_fields(diag, base)
            if current and brand != current.brand:
                base.update(model=supplied_meta.get('model'), effort=supplied_meta.get('effort'))
            if diag.get('bindingState') == 'live' and not complete_binding(binding):
                raise RegistryError('incomplete_live_binding')

            if expected is not UNSET:
                if not current or expected_role is not UNSET and current.role != expected_role:
                    raise ConflictError('registry_binding_conflict')
                brand_matches = expected_brand is UNSET or current.brand == normalize_brand(expected_brand)
                generation_matches = expected_generation is None or current.binding_generation == expected_generation
                if not (_matches(current, expected) and brand_matches and generation_matches):
                    # Persisted plans may be replayed after their successful write.
                    if (not metadata_only and not changed and complete_binding(binding)
                            and current.brand == brand and expected_generation is not None
                            and current.binding_generation == expected_generation + 1
                            and parse_time(observed_at) == parse_time(current.last_observed_at)
                            and (obs.role is None or obs.role == current.role) and not obs.clear_role):
                        return current
                    raise ConflictError('registry_binding_conflict')
            if metadata_only and changed:
                raise ConflictError('registry_binding_conflict')

            role = None if obs.clear_role else obs.role if obs.role is not None else previous.get('role')
            if current and current.role == 'rootorc' and (role != 'rootorc' or changed and not rootorc_takeover):
                raise ConflictError('rootorc_takeover_required', agent_name=name)
            if changed and rebind is False:
                raise ConflictError('name_binding_differs')
            if current and parse_time(observed_at) <= parse_time(current.last_observed_at):
                if changed:
                    raise ConflictError('stale_binding_observation')
                return current

            if diag['bindingState'] == 'live' and (rebind is not None or changed or not current
                    or current.binding_diagnostics['bindingState'] != 'live'):
                claim = _claim(binding)
                owners = (self._scoped_agents(conn, scope) if rebind is None else
                          self._find_by_terminal(conn, scope, binding['terminalHandle']))
                for owner in owners:
                    if owner.agent_name == name:
                        continue
                    reserved = owner.role == 'rootorc' or owner.binding_diagnostics.get('bindingState') == 'live'
                    if reserved and _claim(_binding(owner)) == claim:
                        if rebind is None:
                            raise ConflictError('registry_endpoint_claimed')
                        if owner.role == 'rootorc':
                            raise ConflictError('rootorc_takeover_required', agent_name=owner.agent_name)
                        if not rebind:
                            raise ConflictError('terminal_already_registered')
                        # Release the previous claim in the same transaction as the new one.
                        stale = dict(owner.binding_diagnostics, bindingState='stale', staleReason='terminal_rebound')
                        conn.execute(f'UPDATE {TABLE} SET binding_diagnostics_json = ? WHERE {_KEY}',
                                     (encode_json(stale), *scope.key(), owner.agent_name))
            aliases = _aliases(name, previous.get('aliases', ()), obs.aliases)
            ref = current.binding_ref if current and not changed else canonical_ref(binding)
            generation = current.binding_generation + int(changed) if current else 1
            description = None if obs.clear_description else (
                obs.description if obs.description is not None else previous.get('description'))
            data = dict(
                base, authority_id=scope.authority_id, profile_id=scope.profile_id, agent_name=name,
                brand=brand, description=description, role=role,
                aliases_json=encode_json([asdict(alias) for alias in aliases]), binding_ref=ref,
                binding_generation=generation, binding_diagnostics_json=encode_json(diag),
                first_observed_at=previous.get('first_observed_at', observed_at), last_observed_at=observed_at,
            )
            if current:
                updated = COLUMNS[3:]
                conn.execute(f'UPDATE {TABLE} SET ' + ', '.join(f'{column} = ?' for column in updated) + f' WHERE {_KEY}',
                             (*(data[column] for column in updated), *scope.key(), name))
            else:
                conn.execute(_INSERT, _values(data))
            return self._get(conn, scope, name)

    def observe(self, observation, *, rebind=None):
        """Observe normally, or enforce agent-init binding rules when rebind is a bool."""
        return self._observe(observation, rebind=rebind)

    def verify(self, record):
        fresh = AgentRegistry(self.database, read_only=True).get_agent(
            AuthorityScope(record.authority_id, record.profile_id), record.agent_name)
        if fresh != record:
            raise ConflictError('registry_readback_mismatch')
        return fresh

    def compare_and_bind(self, observation, *, expected_binding, expected_role=UNSET, expected_brand=UNSET,
                         expected_generation=None, rootorc_takeover=False, metadata_only=False):
        return self.verify(self._observe(
            observation, expected=expected_binding, expected_role=expected_role, expected_brand=expected_brand,
            expected_generation=expected_generation, rootorc_takeover=rootorc_takeover, metadata_only=metadata_only))

    def doctor(self, scope):
        aliases = {}
        invalid = 0
        with self._connection() as conn:
            version = _verify_schema(conn, SCHEMA_VERSION, COLUMNS, allow_v2=self.read_only)
            integrity = [row[0] for row in conn.execute('PRAGMA integrity_check')]
            rows = conn.execute(f'SELECT * FROM {TABLE} WHERE {_SCOPE}', scope.key()).fetchall()
        for row in rows:
            try:
                record = _record(row)
                _validate_record(record)
            except RegistryError:
                invalid += 1
                continue
            for alias in record.aliases:
                aliases.setdefault(alias.alias, set()).add(record.agent_name)
        return {
            'healthy': integrity == ['ok'] and invalid == 0, 'schemaVersion': version,
            'integrity': integrity, 'invalidRecordCount': invalid, 'agentCount': len(rows),
            'ambiguousAliasCount': sum(len(names) > 1 for names in aliases.values()),
        }


def _validate_record(record):
    agent_name(record.agent_name)
    if normalize_brand(record.brand) != record.brand:
        raise RegistryError('invalid_brand')
    required_text(record.binding_ref, 'binding_ref')
    if parse_time(record.first_observed_at) > parse_time(record.last_observed_at):
        raise RegistryError('invalid_observed_at')
    canonical = [item.alias for item in record.aliases if item.source == 'canonical-agent-name']
    if canonical != [record.agent_name] or len(record.aliases) != len(set(record.aliases)):
        raise RegistryError('invalid_canonical_alias')
    diag = record.binding_diagnostics
    if (not isinstance(diag, dict) or not {'surface', 'bindingState'} <= diag.keys()
            or any(not valid_diagnostic(key, value) for key, value in diag.items())):
        raise RegistryError('invalid_binding_diagnostics')
    if diag['bindingState'] == 'live' and not complete_binding(_binding(record)):
        raise RegistryError('incomplete_live_binding')


def _legacy_row(row, stats, lifted, removed):
    data = {key: row[key] for key in COLUMNS if key not in METADATA}
    data.update(dict.fromkeys(METADATA))
    data['brand'] = normalize_brand(row['brand'])
    stats['brandNormalizations'] += data['brand'] != row['brand']
    try:
        raw = json.loads(row['binding_diagnostics_json'])
    except (TypeError, ValueError, RecursionError):
        raise RegistryError('registry_record_invalid') from None
    if not isinstance(raw, dict):
        raise RegistryError('registry_record_invalid')

    projections = dict(LIFTED, branch='branch', tabTitle='tab_title', title='tab_title', liveTitle='tab_title')
    for key, column in projections.items():
        if data[column] is None and isinstance(raw.get(key), str) and raw[key].strip():
            data[column] = raw[key]
    for column in set(projections.values()):
        lifted[column] += data[column] is not None
    stats['droppedDiagnosticKeys'] += sum(key not in DIAGNOSTICS and key not in projections for key in raw)
    for column in _REMOVED:
        removed[column] += row[column] not in (None, '', '[]')

    diag = {key: value for key, value in raw.items() if valid_diagnostic(key, value)}
    diag.setdefault('surface', 'terminal')
    state = raw.get('bindingState')
    complete = complete_binding(binding_fields(diag, data))
    if state in ('stale-export', 'unresolved-fresh-observation'):
        state = 'stale'
    elif state not in ('live', 'stale', 'unavailable'):
        state = 'live' if state in (None, 'ready') and raw.get('liveBindingVerified') is True else 'unavailable'
    if raw.get('environment') is not None and raw['environment'] != row['authority_id']:
        state, diag['staleReason'] = 'stale', 'legacy_environment_mismatch'
    elif state == 'live' and not complete:
        state, diag['staleReason'] = 'unavailable', 'legacy_incomplete_binding'
    diag['bindingState'] = state
    data['binding_diagnostics_json'] = encode_json(diag)
    _validate_record(_record(data))
    return data


def migrate_from_v1(source, database, scope, *, apply=False):
    """Preview or import one legacy scope. Publish a verified new DB without clobbering."""
    source, database = (Path(path).expanduser().resolve() for path in (source, database))
    if source == database or database.exists() and source.exists() and source.samefile(database):
        raise RegistryError('migration_source_equals_target')
    stats = Counter(rows=0, imported=0, skipped=0, brandNormalizations=0, droppedDiagnosticKeys=0)
    lifted, removed = Counter(), Counter()
    with _connect(source, read_only=True) as conn, conn:
        conn.execute('BEGIN')
        _verify_schema(conn, 1, _V1_COLUMNS)
        data = [_legacy_row(row, stats, lifted, removed)
                for row in conn.execute(f'SELECT * FROM {TABLE} WHERE {_SCOPE}', scope.key())]
    stats['rows'] = len(data)

    if apply and not database.exists() and _publish_import(database, scope, data):
        stats['imported'] = len(data)
    elif apply:
        target = AgentRegistry(database)
        with target._write() as conn:
            stats['imported'] = conn.executemany(_MERGE, map(_values, data)).rowcount
        stats['skipped'] = len(data) - stats['imported']
    elif database.exists():
        target = AgentRegistry(database, read_only=True)
        existing = {row.agent_name.casefold() for row in target.list_agents(scope)}
        stats['skipped'] = sum(row['agent_name'].casefold() in existing for row in data)
    return dict(stats, mode='apply' if apply else 'dry-run', liftedColumns=dict(lifted), droppedColumns=dict(removed))


def _publish_import(database, scope, data):
    _private_parent(database.parent)
    fd, stage = mkstemp(dir=database.parent, prefix='.migrate-', suffix='.sqlite3')
    os.close(fd)
    try:
        staged = AgentRegistry(stage)
        with staged._write() as conn:
            conn.executemany(_INSERT, map(_values, data))
        if not AgentRegistry(stage, read_only=True).doctor(scope)['healthy']:
            raise RegistryError('migration_doctor_failed')
        try:
            os.link(stage, database)
        except FileExistsError:
            return False
        return True
    finally:
        Path(stage).unlink()
