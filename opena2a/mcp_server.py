"""OpenA2A tools over newline-delimited MCP stdio."""

from contextlib import closing
from dataclasses import asdict
import json
import re


_PROTOCOLS = ('2025-06-18', '2025-03-26', '2024-11-05')
_ERRORS = {
    -32700: 'Parse error',
    -32600: 'Invalid Request',
    -32601: 'Method not found',
    -32602: 'Invalid params',
    -32603: 'Internal error',
}


class _InvalidParams(ValueError):
    pass


def _recommend(role, task, specialty=None, difficulty=None, domain=None, include_reservations=False, strategy=None):
    from .cli_recommend import _clock, build_routing_catalog
    from .quota.accounts import load_accounts
    from .quota.forecast import load_quota_rules
    from .router.recommend import RouteRequest, recommend
    from .router.rules import RouteRulesError, effective_rules_path, load_route_rules
    from .store import open_db_readonly

    try:
        rules = load_route_rules(effective_rules_path(strategy) if strategy is not None else None)
        rules.normalize_request(role, task, specialty=specialty, difficulty=difficulty, domain=domain)
    except RouteRulesError:
        raise _InvalidParams from None
    now, today = _clock()
    accounts, quota_rules = load_accounts(), load_quota_rules()
    with closing(open_db_readonly()) as conn, conn:
        conn.execute('BEGIN')
        catalog = build_routing_catalog(conn, today)
        return recommend(
            conn, RouteRequest(role, task, specialty, difficulty=difficulty, domain=domain),
            rules=rules, accounts=accounts, quota_rules=quota_rules, catalog=catalog,
            now=now, today=today, include_reservations=include_reservations,
        ).to_payload()


def _registry():
    from types import SimpleNamespace

    from .cli_registry import _settings
    from .registry import AgentRegistry

    scope, database, _, _ = _settings(SimpleNamespace(command='list'))
    return AgentRegistry(database, read_only=True), scope


def _registry_record(record):
    from .redact import redact_emails

    fields = ('agent_name', 'brand', 'role', 'project', 'branch', 'model', 'effort', 'last_observed_at')
    result = {key: getattr(record, key) for key in fields}
    result = {key: redact_emails(value) if value is not None else None for key, value in result.items()}
    result['state'] = record.binding_diagnostics.get('bindingState')
    return result


def _registry_list(role=None, brand=None, project=None, state=None):
    from .registry.schema import normalize_brand

    registry, scope = _registry()
    if brand is not None:
        brand = normalize_brand(brand)
    return {'agents': [_registry_record(row) for row in registry.list_agents(scope)
                       if (role is None or row.role == role)
                       and (brand is None or row.brand == brand)
                       and (project is None or row.project == project)
                       and (state is None or row.binding_diagnostics.get('bindingState') == state)]}


def _registry_show(agent_name):
    registry, scope = _registry()
    record = registry.get_agent(scope, agent_name)
    if record is None:
        raise LookupError
    return _registry_record(record)


def _quota_capacity(months, account=None, model=None):
    from .quota.monthly_capacity import monthly_pool_capacity
    from .store import open_db_readonly

    with closing(open_db_readonly()) as conn, conn:
        conn.execute('BEGIN')
        rows = monthly_pool_capacity(conn, months=months)
    return {'rows': [row for row in rows if (account is None or row['account'] == account)
                     and (model is None or row['model'] == model)]}


def _quota_usage(days=30, agent=None, model=None):
    from .quota.usage import usage_summary
    from .store import open_db_readonly

    with closing(open_db_readonly()) as conn, conn:
        conn.execute('BEGIN')
        rows = usage_summary(conn, days=days, agent=agent, model=model)
    return {'days': days, 'rows': rows}


def _models_cost(months=3, account=None, model=None):
    from .catalog.costbook import effective_cost_report
    from .cli_models import ATTRIBUTION
    from .store import open_db_readonly

    with closing(open_db_readonly()) as conn, conn:
        conn.execute('BEGIN')
        report = effective_cost_report(conn, months=months)
    rows = [row for row in report['rows'] if (account is None or row['account'] == account)
            and (model is None or row['model'] == model)]
    return {'months': months, 'rows': rows, 'task_usage': report['task_usage'], 'attribution': ATTRIBUTION}


def _strategy_check():
    from .strategy import audit

    data = audit()
    return {**data['expectations'], 'rule_lifecycle': data['rule_lifecycle']}


def _daemon_health():
    from .daemon.service import health
    from .paths import data_dir

    return health(data_dir())[1]


_PROVIDER_ALIASES = {'claude-code': 'claude', 'openai-codex': 'codex',
                     'agy': 'antigravity', 'antigravity-cli': 'antigravity'}


def _provider_name(value):
    value = value.lower()
    return _PROVIDER_ALIASES.get(value, value)


def _session_search(query, limit=10, provider=None):
    from .handoff.search.router import search_sessions

    envelope = search_sessions(query, limit=limit if provider is None else _SEARCH_LIMIT)
    hits = envelope.results
    if provider is not None:
        canonical = _provider_name(provider)
        hits = [hit for hit in hits if _provider_name(hit.harness) == canonical]
    results = [{key: value for key, value in hit.to_dict().items() if key != 'snippet'} for hit in hits[:limit]]
    return {'protocol': envelope.protocol, 'engine': envelope.engine, 'total_hits': len(results), 'results': results}


def _playbook_read(name=None):
    from .ops.playbooks import load_playbooks, read_body

    books = load_playbooks()
    if name is None:
        return {'playbooks': [{'id': book.id, 'title': book.title} for book in books.values()]}
    book = books[name]
    return {**asdict(book), 'body': read_body(book)}


_CAP_SECRET_KEYS = frozenset({
    'secret', 'token', 'password', 'access_secret', 'api_key',
    'extra_credentials', 'extra_secrets', 'vault_file', 'source_doc',
})


def _resolve_capvault():
    import os
    from pathlib import Path
    import shutil

    override = os.environ.get('CAPVAULT_BIN')
    if override:
        path = Path(override)
        return str(path) if path.is_file() and os.access(path, os.X_OK) else None
    local = Path.home() / '.local' / 'bin' / 'capvault'
    if local.is_file() and os.access(local, os.X_OK):
        return str(local)
    return shutil.which('capvault')


def _sanitize_cap_value(value, redact):
    if isinstance(value, str):
        return None if value.startswith('ENC[') else redact(value)
    if isinstance(value, list):
        out = []
        for item in value:
            cleaned = _sanitize_cap_value(item, redact)
            if cleaned is not None:
                out.append(cleaned)
        return out
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if str(key) in _CAP_SECRET_KEYS:
                continue
            cleaned = _sanitize_cap_value(item, redact)
            if cleaned is not None:
                out[str(key)] = cleaned
        return out
    return value


def _capabilities_list(category=None, scope=None):
    import subprocess

    from .redact import redact_emails

    capvault_bin = _resolve_capvault()
    if not capvault_bin:
        return {'available': False, 'capabilities': []}
    cmd = [capvault_bin, 'catalog']
    if category is not None:
        cmd.extend(['--category', category])
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
    if proc.returncode != 0:
        raise RuntimeError('capvault_catalog_failed')
    raw = json.loads(proc.stdout)
    items = []
    for cid, entry in (raw.get('capabilities') or {}).items():
        if not isinstance(entry, dict):
            continue
        if scope is not None and entry.get('scope') != scope:
            continue
        clean = _sanitize_cap_value(entry, redact_emails)
        if not isinstance(clean, dict):
            continue
        clean['id'] = str(cid)
        if clean.get('sync_magpie') is True:
            clean['magpie_id'] = re.sub(r'[^a-z0-9-]+', '-', str(cid).lower()).strip('-')
        items.append(clean)
    return {'available': True, 'updated_at': raw.get('updated_at'), 'capabilities': items}


_TEXT = {'type': 'string', 'minLength': 1}
_SEARCH_LIMIT = 100
_TOOLS = {
    'opena2a_recommend': (_recommend, 'Rank routes using cached quota.',
                          {'role': {**_TEXT, 'enum': ['rootorc', 'suborc', 'worker']},
                           'task': _TEXT,
                           'difficulty': {**_TEXT, 'enum': ['standard', 'hard']},
                           'domain': {**_TEXT, 'enum': ['security', '3d']},
                           'specialty': _TEXT,
                           'strategy': _TEXT,
                           'include_reservations': {'type': 'boolean', 'default': False}}, ('role', 'task')),
    'opena2a_registry_list': (_registry_list, 'List agents in the configured registry scope.',
                              {'role': _TEXT, 'brand': _TEXT, 'project': _TEXT,
                               'state': {**_TEXT, 'enum': ['live', 'stale', 'unavailable']}}, ()),
    'opena2a_registry_show': (_registry_show, 'Show one scoped agent.',
                              {'agent_name': {**_TEXT, 'pattern': '^[A-Za-z0-9]+(-[A-Za-z0-9]+)*$'}}, ('agent_name',)),
    'opena2a_quota_capacity': (_quota_capacity, 'Summarize monthly capacity by pool and model.',
                               {'months': {'type': 'integer', 'minimum': 1},
                                'account': _TEXT, 'model': _TEXT}, ('months',)),
    'opena2a_quota_usage': (_quota_usage, 'Summarize cached session token, cache hit, and speed usage without syncing.',
                            {'days': {'type': 'integer', 'minimum': 1, 'maximum': 365, 'default': 30},
                             'agent': _TEXT, 'model': _TEXT}, ()),
    'opena2a_models_cost': (_models_cost, 'Summarize effective model costs (M0-M7) from cached local data.',
                            {'months': {'type': 'integer', 'minimum': 1, 'maximum': 24, 'default': 3},
                             'account': _TEXT, 'model': _TEXT}, ()),
    'opena2a_strategy_check': (_strategy_check, 'Check private strategy expectations and rule lifecycle expirations.',
                               {}, ()),
    'opena2a_daemon_health': (_daemon_health, 'Read the local daemon heartbeat.', {}, ()),
    'opena2a_session_search': (_session_search, 'Find local sessions by query. Filter up to 100 matches by provider.',
                               {'query': {**_TEXT, 'minLength': 3, 'pattern': '^[^-]'},
                                'limit': {'type': 'integer', 'minimum': 1, 'maximum': _SEARCH_LIMIT, 'default': 10},
                                'provider': _TEXT}, ('query',)),
    'opena2a_playbook_read': (_playbook_read, 'List playbooks or read one by ID.', {'name': _TEXT}, ()),
    'opena2a_capabilities_list': (_capabilities_list,
                                  'List secret-free local AI API and tool capabilities from capvault without decrypting secrets.',
                                  {'category': {**_TEXT, 'enum': ['llm_api', 'tool', 'subscription']},
                                   'scope': _TEXT}, ()),
}


def list_tools():
    return [{
        'name': name,
        'description': description,
        'inputSchema': {
            'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False,
        },
        'annotations': {
            'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': True, 'openWorldHint': False,
        },
    } for name, (_, description, properties, required) in _TOOLS.items()]


def _valid_argument(value, schema):
    if schema['type'] == 'integer':
        return type(value) is int and value >= schema['minimum'] and value <= schema.get('maximum', value)
    if schema['type'] == 'boolean':
        return type(value) is bool
    return (isinstance(value, str) and value == value.strip() and '\0' not in value
            and len(value) >= schema['minLength'] and value in schema.get('enum', (value,))
            and ('pattern' not in schema or re.search(schema['pattern'], value) is not None))


def _tool_call(params):
    name, arguments = params.get('name'), params.get('arguments', {})
    if not isinstance(name, str) or name not in _TOOLS or not isinstance(arguments, dict):
        raise _InvalidParams
    handler, _, properties, required = _TOOLS[name]
    if (not arguments.keys() >= set(required) or arguments.keys() - properties.keys()
            or any(not _valid_argument(value, properties[key]) for key, value in arguments.items())):
        raise _InvalidParams
    try:
        text = json.dumps(handler(**arguments), ensure_ascii=False, allow_nan=False)
        is_error = False
    except _InvalidParams:
        raise
    except Exception:
        # Backend exceptions can carry private paths, configuration, and transcript text.
        text = json.dumps({'error': 'tool_failed'}, ensure_ascii=False)
        is_error = True
    return {'content': [{'type': 'text', 'text': text}], 'isError': is_error}


def _version():
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version('opena2a')
    except PackageNotFoundError:
        from pathlib import Path
        import tomllib

        with (Path(__file__).resolve().parents[1] / 'pyproject.toml').open('rb') as project:
            return tomllib.load(project)['project']['version']


def _error(code, request_id=None):
    return {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': code, 'message': _ERRORS[code]}}


def _reply(message):
    if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
        return _error(-32600)
    method, request_id = message.get('method'), message.get('id')
    if not isinstance(method, str) or ('id' in message and type(request_id) not in (str, int)):
        return _error(-32600)
    if 'id' not in message:
        return None
    if method not in ('initialize', 'ping', 'tools/list', 'tools/call'):
        return _error(-32601, request_id)
    params = message.get('params', {})
    if not isinstance(params, dict):
        return _error(-32602, request_id)
    try:
        if method == 'initialize':
            requested = params.get('protocolVersion')
            if not isinstance(requested, str) or not requested:
                raise _InvalidParams
            result = {'protocolVersion': requested if requested in _PROTOCOLS else _PROTOCOLS[0],
                      'capabilities': {'tools': {}}, 'serverInfo': {'name': 'opena2a', 'version': _version()}}
        elif method == 'ping':
            result = {}
        elif method == 'tools/list':
            if 'cursor' in params:
                raise _InvalidParams
            result = {'tools': list_tools()}
        else:
            result = _tool_call(params)
    except _InvalidParams:
        return _error(-32602, request_id)
    except Exception:
        return _error(-32603, request_id)
    return {'jsonrpc': '2.0', 'id': request_id, 'result': result}


def _reject_constant(_):
    raise ValueError


def serve(stdin, stdout):
    """Read and flush one UTF-8 JSON-RPC message per line on binary streams."""
    for line in stdin:
        try:
            message = json.loads(line.decode('utf-8'), parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            response = _error(-32700)
        else:
            if isinstance(message, list) and message:
                response = [reply for item in message if (reply := _reply(item)) is not None]
            else:
                response = _reply(message)
        if response:
            stdout.write((json.dumps(response, separators=(',', ':')) + '\n').encode('utf-8'))
            stdout.flush()
