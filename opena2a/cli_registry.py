"""CLI for the private native agent registry."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys
import tomllib

from .paths import config_dir
from .registry import (
    SCHEMA_VERSION, AgentRegistry, AuthorityScope, RegistryError, default_database_path,
    migrate_from_v1, observation_from_mapping,
)
from .registry.prune import prune_registry, remove_agent
from .registry.rebind import rebind_registry
from .registry.recovery import audit_registry, recover_registry, refresh_registry
from .registry.schema import STATES, normalize_brand, required_text


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise RegistryError('invalid_arguments')


def _scoped_arguments():
    scoped = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    scoped.add_argument('--authority', help='registry authority ID')
    scoped.add_argument('--profile', help='registry profile ID')
    scoped.add_argument('--db', type=Path, help='native registry database')
    return scoped


def _parser():
    scoped = _scoped_arguments()
    parser = _Parser(prog='opena2a registry', parents=[scoped], description='Inspect and maintain the private agent registry')
    commands = parser.add_subparsers(dest='command', required=True)
    observe = commands.add_parser('observe', parents=[scoped], help='record a scoped observation')
    observe.add_argument('--input', required=True, help='read observation JSON from a file or - for stdin')
    listing = commands.add_parser('list', parents=[scoped], help='list scoped agents')
    listing.add_argument('--json', action='store_true')
    for flag in ('role', 'brand', 'project'):
        listing.add_argument(f'--{flag}')
    listing.add_argument('--state', choices=STATES)
    for name in ('show', 'binding'):
        detail = commands.add_parser(name, parents=[scoped], help=f'show an agent{" binding" if name == "binding" else ""}')
        detail.add_argument('name', nargs='?')
        detail.add_argument('--agent-name')
    resolve = commands.add_parser('resolve', parents=[scoped], help='look up an alias')
    resolve.add_argument('--alias', required=True)
    commands.add_parser('doctor', parents=[scoped], help='check database integrity and records')
    for name, help_text in (
        ('refresh', 'update metadata on matching live terminals'),
        ('audit', 'compare bindings with live Orca topology'),
        ('recover', 'preview or apply binding repairs'),
        ('rebind', 'refresh same-tab handles after an Orca restart'),
        ('remove', 'preview or delete a scoped agent'),
        ('prune', 'preview or delete scoped agents matching selectors'),
    ):
        topology = commands.add_parser(name, parents=[scoped], help=help_text)
        topology.add_argument('--environment', help='Orca runtime selector')
        if name == 'remove':
            topology.add_argument('name', help='canonical agent name')
            topology.add_argument('--force', action='store_true', help='allow removal of a protected rootorc')
        elif name == 'prune':
            topology.add_argument('--dead', action='store_true', help='select terminals absent from the Orca runtime')
            topology.add_argument('--include-old-runtimes', action='store_true',
                                  help='include historical local Orca runtimes when selecting dead terminals')
            topology.add_argument('--stale-only', action='store_true', help='select stale or unavailable bindings')
            topology.add_argument('--retired', action='store_true', help='select agents with the retired role')
            topology.add_argument('--prefix', action='append', default=[], help='match any supplied name prefix')
            topology.add_argument('--force', action='store_true', help='allow pruning selected live terminals')
        else:
            selected = topology.add_mutually_exclusive_group()
            selected.add_argument('--agent-name')
            if name == 'refresh':
                selected.add_argument('--all', action='store_true', help='select all scoped agents (default)')
        if name != 'audit':
            mode = topology.add_mutually_exclusive_group()
            mode.add_argument('--apply', action='store_true', help='write the changes')
            mode.add_argument('--dry-run', action='store_true', help='preview changes (default)')
    migrate = commands.add_parser('migrate', parents=[scoped], help='preview or import a v1 SQLite source')
    migrate.add_argument('--from', dest='source', type=Path, required=True)
    migrate.add_argument('--to', type=Path, help='native destination database')
    mode = migrate.add_mutually_exclusive_group()
    mode.add_argument('--apply', action='store_true', help='import the scoped records')
    mode.add_argument('--dry-run', action='store_true', help='preview the import (default)')
    return parser


def _configured_sources():
    root = config_dir()
    try:
        try:
            with (root / 'daemon.toml').open('rb') as handle:
                daemon = tomllib.load(handle)
        except FileNotFoundError:
            daemon = {}
        pointer = daemon.get('registry_config')
        directory = root / Path(pointer).expanduser() if pointer is not None else root / 'ao-directory.json'
        try:
            document = json.loads(directory.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}, []
        version = document.get('schema_version')
        sources = document['sources']
        if type(version) is not int or version not in (1, 2) or not isinstance(sources, list):
            raise ValueError
        native = version == 2 or document.get('ao_cli') in ('builtin', 'opena2a')
        scoped = []
        for source in sources:
            scope = AuthorityScope(source['authority_id'], source['profile_id'])
            db = source.get('db') if native else None
            if db is not None and not Path(db).is_absolute():
                raise ValueError
            scoped.append((scope, db))
        return daemon, scoped
    except (OSError, AttributeError, KeyError, ValueError, TypeError, RecursionError):
        raise RegistryError('registry_config_invalid') from None


def _settings(args):
    authority, profile = getattr(args, 'authority', None), getattr(args, 'profile', None)
    override = (args.to if args.command == 'migrate' else None) or getattr(args, 'db', None)
    topology = args.command in ('refresh', 'audit', 'recover', 'rebind', 'remove', 'prune', 'init', 'send')
    if authority is not None and profile is not None and override and not topology:
        return AuthorityScope(authority, profile), override, None, None
    daemon, sources = _configured_sources()
    if authority is None or profile is None:
        if len(sources) != 1:
            raise RegistryError('scope_required')
        inferred = sources[0][0]
        if authority not in (None, inferred.authority_id) or profile not in (None, inferred.profile_id):
            raise RegistryError('scope_required')
        authority, profile = inferred.key()
    scope = AuthorityScope(authority, profile)
    matching = [db for candidate, db in sources if candidate == scope]
    if len(matching) > 1:
        raise RegistryError('registry_config_invalid')
    database = override or (Path(matching[0]) if matching and matching[0] is not None else default_database_path(scope))
    configured_environment = daemon.get('orca_environment', 'local') if matching else 'local'
    environment = getattr(args, 'environment', None) or configured_environment
    runtime_id = daemon.get('runtime_id') if matching and environment == configured_environment else None
    if topology:
        required_text(environment, 'environment')
        if runtime_id is not None:
            required_text(runtime_id, 'runtime_id')
    return scope, database, environment, runtime_id


def _diagnostic(record, *, binding_only=False):
    result = record.to_dict(compat_diagnostics=True)
    view = 'current-diagnostic'
    if binding_only:
        keys = ('authority_id', 'profile_id', 'agent_name', 'brand', 'binding_ref', 'binding_generation',
                'binding_diagnostics', 'worktree_id', 'worktree_path', 'execution_host_id', 'orca_session_id',
                'last_observed_at')
        result = {key: result[key] for key in keys}
        view = 'current-binding-diagnostic'
    return dict(result, view=view, bindingAuthority='diagnostic-only', requiresFreshOrcaObservationBeforeSend=True)


def _table(records):
    fields = ('agent_name', 'brand', 'model', 'role', 'project', 'branch')
    rows = [['NAME', 'BRAND', 'MODEL', 'ROLE', 'PROJECT', 'BRANCH', 'STATE']]
    for record in records:
        cells = [getattr(record, key) for key in fields] + [record.binding_diagnostics.get('bindingState')]
        rows.append([' '.join(value.split()) if value else '-' for value in cells])
    widths = [max(map(len, col)) for col in zip(*rows)]
    return '\n'.join('  '.join(value.ljust(width) for value, width in zip(row, widths)).rstrip() for row in rows)


def _input(source):
    try:
        if source == '-':
            return json.load(sys.stdin)
        with Path(source).open(encoding='utf-8') as handle:
            return json.load(handle)
    except (OSError, ValueError, RecursionError):
        raise RegistryError('registry_input_invalid') from None


def _dispatch(args):
    scope, database, environment, runtime_id = _settings(args)
    command = args.command
    if command == 'migrate':
        if args.to and getattr(args, 'db', None) and args.to.resolve() != args.db.resolve():
            raise RegistryError('conflicting_destination')
        return migrate_from_v1(args.source, database, scope, apply=args.apply)
    if command == 'observe':
        observation = observation_from_mapping(scope, _input(args.input))
        writer = AgentRegistry(database)
        verified = writer.verify(writer.observe(observation))
        return {'result': 'REGISTERED', 'database': str(writer.database), 'readBackVerified': True,
                'record': _diagnostic(verified)}
    if command in ('recover', 'refresh'):
        operation = recover_registry if command == 'recover' else refresh_registry
        return operation(database, scope, environment, apply=args.apply, agent_name=args.agent_name, runtime_id=runtime_id)
    if command == 'remove':
        return remove_agent(database, scope, args.name, environment=environment, runtime_id=runtime_id,
                            apply=args.apply, force=args.force)
    if command == 'prune':
        return prune_registry(database, scope, dead=args.dead, stale_only=args.stale_only, retired=args.retired,
                              prefixes=args.prefix, environment=environment, runtime_id=runtime_id,
                              apply=args.apply, force=args.force, include_old_runtimes=args.include_old_runtimes)

    store = AgentRegistry(database, read_only=True)
    if command == 'audit':
        return audit_registry(store, scope, environment, agent_name=args.agent_name, runtime_id=runtime_id)
    if command == 'rebind':
        # Rebinding discovers the replacement runtime for the configured environment.
        return rebind_registry(store, scope, environment, apply=args.apply, agent_name=args.agent_name)
    if command == 'doctor':
        return store.doctor(scope)
    if command == 'resolve':
        return asdict(store.resolve_alias(scope, args.alias))
    if command == 'list':
        brand = normalize_brand(args.brand) if args.brand is not None else None
        rows = [row for row in store.list_agents(scope)
                if (args.role is None or row.role == args.role)
                and (brand is None or row.brand == brand)
                and (args.project is None or row.project == args.project)
                and (args.state is None or row.binding_diagnostics.get('bindingState') == args.state)]
        if args.json:
            return {'view': 'current-diagnostic', 'schemaVersion': SCHEMA_VERSION,
                    'agents': [_diagnostic(row) for row in rows]}
        return _table(rows)

    if args.name and args.agent_name and args.name != args.agent_name:
        raise RegistryError('conflicting_agent_name')
    name = args.agent_name or args.name
    if name is None:
        raise RegistryError('agent_name_required')
    record = store.get_agent(scope, name)
    if record is None:
        raise RegistryError('agent_not_found')
    return _diagnostic(record, binding_only=command == 'binding')


def main(argv=None):
    try:
        args = _parser().parse_args(argv)
        result = _dispatch(args)
    except RegistryError as error:
        print(json.dumps({'error': str(error)}, ensure_ascii=False))
        return 2
    except (OSError, ValueError, RecursionError):
        print(json.dumps({'error': 'registry_operation_failed'}, ensure_ascii=False))
        return 2
    print(result if isinstance(result, str) else json.dumps(result, ensure_ascii=False))
    return int(args.command == 'doctor' and not result['healthy'])
