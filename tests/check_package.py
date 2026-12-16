#!/usr/bin/env python3
"""Build and exercise the distributable wheel without accessing package indexes."""

from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
import http.client


REPO_ROOT = Path(__file__).resolve().parents[1]
FAKE_AO = REPO_ROOT / 'tests' / 'fixtures' / 'fake_ao.py'
STATIC_RESOURCES = {
    '/': ('index.html', 'text/html'),
    '/quota': ('quota.html', 'text/html'),
    '/navigation.css': ('navigation.css', 'text/css'),
    '/style.css': ('style.css', 'text/css'),
    '/app.js': ('app.js', 'text/javascript'),
    '/graph-model.js': ('graph-model.js', 'text/javascript'),
    '/graph-view.js': ('graph-view.js', 'text/javascript'),
    '/quota.css': ('quota.css', 'text/css'),
    '/quota.js': ('quota.js', 'text/javascript'),
    '/strategy': ('strategy.html', 'text/html'),
    '/strategy.css': ('strategy.css', 'text/css'),
    '/strategy.js': ('strategy.js', 'text/javascript'),
}
HTTP_TIMEOUT = 4
PROCESS_TIMEOUT = 120
SERVER_START_TIMEOUT = 10


class CheckFailure(Exception):
    """A package check step failed with a user-actionable diagnostic."""


def _clean_python_env():
    env = os.environ.copy()
    env.pop('PYTHONPATH', None)
    env.pop('PYTHONHOME', None)
    return env


def _run(command, *, cwd, env=None, timeout=PROCESS_TIMEOUT, ok_exit_codes=(0,)):
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise CheckFailure(
            f'Command timed out after {timeout}s: {command!r}\n'
            f'stdout: {_display_output(error.stdout)}\n'
            f'stderr: {_display_output(error.stderr)}'
        ) from None
    if result.returncode not in ok_exit_codes:
        raise CheckFailure(
            f'Command failed with exit code {result.returncode}: {command!r}\n'
            f'stdout: {_display_output(result.stdout)}\n'
            f'stderr: {_display_output(result.stderr)}'
        )
    return result


def _display_output(value):
    if value is None:
        return '(empty)'
    if isinstance(value, bytes):
        value = value.decode('utf-8', errors='replace')
    value = value.strip()
    if not value:
        return '(empty)'
    return value[-4000:]


def _check_build_tools():
    missing = []
    for name in ('pip', 'setuptools', 'wheel'):
        try:
            available = importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):
            available = False
        if not available:
            missing.append(name)
    if missing:
        raise CheckFailure(
            'Missing local packaging tools: ' + ', '.join(missing) + '. '
            'Install these tools locally and rerun; this check never downloads dependencies.'
        )


def _write_fixture(root):
    db_path = root / 'db.json'
    db_path.write_text(
        json.dumps({'data': {'view': 'current-diagnostic', 'agents': []}}),
        encoding='utf-8',
    )
    config = {
        'schema_version': 1,
        'ao_cli': str(FAKE_AO),
        'current_host_id': 'machine',
        'sources': [{
            'authority_id': 'auth',
            'profile_id': 'profile',
            'db': str(db_path),
            'host_map': {'here': 'machine'},
            'local_only': False,
        }],
        'bindings_file': None,
    }
    config_path = root / 'config.json'
    config_path.write_text(json.dumps(config), encoding='utf-8')
    return config_path


def _start_installed_server(python, config_path, *, cwd, env):
    server_code = (
        'import sys\n'
        'from opena2a.directory import load_config\n'
        'from opena2a.server import create_server\n'
        'server = create_server(load_config(sys.argv[1]), port=0)\n'
        'print(server.server_port, flush=True)\n'
        'server.serve_forever()\n'
    )
    process = subprocess.Popen(
        [str(python), '-u', '-c', server_code, str(config_path)],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    output_queue = queue.Queue()

    def read_port_line():
        try:
            output_queue.put(process.stdout.readline())
        except Exception as error:  # pragma: no cover - defensive pipe diagnostics
            output_queue.put(error)

    reader = threading.Thread(target=read_port_line, daemon=True)
    reader.start()
    try:
        line = output_queue.get(timeout=SERVER_START_TIMEOUT)
    except queue.Empty:
        _stop_server(process)
        raise CheckFailure(
            f'Installed server did not print its selected port within {SERVER_START_TIMEOUT}s.'
        ) from None
    if isinstance(line, Exception):
        _stop_server(process)
        raise CheckFailure(f'Could not read installed server port: {line}') from None
    if not line:
        _stop_server(process)
        code = process.returncode
        raise CheckFailure(
            f'Installed server exited before printing its port (exit code {code}).'
        )
    try:
        port = int(line.strip())
    except ValueError:
        _stop_server(process)
        raise CheckFailure(f'Installed server printed an invalid port: {line.strip()!r}') from None
    if not 1 <= port <= 65535:
        _stop_server(process)
        raise CheckFailure(f'Installed server selected an invalid port: {port}')
    return process, port


def _stop_server(process):
    """Stop only the server process started by this check."""
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
    for stream in (process.stdout, process.stderr):
        if stream is not None:
            stream.close()


def _request(port, method, path):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=HTTP_TIMEOUT)
    try:
        connection.request(method, path)
        response = connection.getresponse()
        return response.status, response.getheader('Content-Type', ''), response.read()
    finally:
        connection.close()


def _check_wheel_contract(members, metadata, packaged_snapshot):
    required = [
        'opena2a/demo_snapshot.json',
        *(f'opena2a/web/{filename}' for filename, _ in STATIC_RESOURCES.values()),
        'opena2a/data/systemd/opena2a-web.service',
        'opena2a/data/aa-map.toml',
        'opena2a/data/labels.toml',
        'opena2a/data/static-models.toml',
        'opena2a/data/rules/tiers.toml',
        'opena2a/data/accounts.example.toml',
        'opena2a/data/purchase-prices.example.toml',
        'opena2a/catalog/costbook.py',
        'opena2a/data/rules/quota.toml',
        'opena2a/quota/collect.py',
        'opena2a/quota/monthly_capacity.py',
        'opena2a/quota/usage.py',
        'opena2a/sessions/claude_branch_reader.py',
        'opena2a/cli_session.py',
        'opena2a/cli_registry.py',
        'opena2a/mcp_server.py',
        'opena2a/cli_mcp.py',
        'opena2a/cli_agent.py',
        'opena2a/ops/agent_init.py',
        'opena2a/ops/agent_send.py',
        'opena2a/registry/__init__.py',
        'opena2a/registry/schema.py',
        'opena2a/registry/store.py',
        'opena2a/registry/collect.py',
        'opena2a/registry/rebind.py',
        'opena2a/registry/recovery.py',
        'opena2a/registry/prune.py',
        'opena2a/cli_recommend.py',
        'opena2a/cli_dispatch.py',
        'opena2a/data/rules/recommend.toml',
        'opena2a/data/strategy-expectations.example.toml',
        'opena2a/data/rsi.example.toml',
        'opena2a/strategy.py',
        'opena2a/strategy_lifecycle.py',
        'opena2a/strategy_version.py',
        'opena2a/strategy_view.py',
        'opena2a/strategy_review.py',
        'opena2a/strategy_review_diff.py',
        'opena2a/router/__init__.py',
        'opena2a/router/rules.py',
        'opena2a/router/records.py',
        'opena2a/router/dispatch_audit.py',
        'opena2a/router/capacity.py',
        'opena2a/router/recommend.py',
        'opena2a/router/launch.py',
        'opena2a/router/reservations.py',
        'opena2a/router/telemetry.py',
        'opena2a/router/warm.py',
    ]
    missing = [name for name in required if name not in members]
    if missing:
        raise CheckFailure('Wheel is missing packaged demo files: ' + ', '.join(missing))
    if 'Version: 0.2.0a1' not in metadata:
        raise CheckFailure('Wheel metadata does not declare version 0.2.0a1.')
    if 'JarvanAI' not in metadata:
        raise CheckFailure('Wheel metadata is missing JarvanAI.')
    if 'https://github.com/JarvanAI/opena2a' not in metadata:
        raise CheckFailure('Wheel metadata is missing the JarvanAI repository URL.')
    if 'License-Expression: MIT AND Apache-2.0' not in metadata:
        raise CheckFailure('Wheel metadata is missing the mixed MIT and Apache-2.0 license expression.')
    for license_file in ('LICENSE', 'LICENSE.agent-handoff', 'LICENSE.cospan'):
        if f'License-File: {license_file}\n' not in metadata:
            raise CheckFailure(f'Wheel metadata is missing {license_file}.')
    if not isinstance(packaged_snapshot, dict) or packaged_snapshot.get('demo') is not True:
        raise CheckFailure('Packaged demo snapshot does not set demo true.')
    public_fields = {'key', 'name', 'brand', 'role', 'description', 'observed_at', 'worktree_path',
                     'host_status', 'memberships', 'project', 'workspace', 'branch', 'model', 'effort',
                     'session_id', 'orca_session_id', 'binding_state'}
    agents = packaged_snapshot.get('agents')
    if not agents or any(set(agent) != public_fields for agent in agents):
        raise CheckFailure('Packaged demo agents do not match the public directory fields.')


def _check_installed_subagent(entrypoint, package, *, cwd, env):
    _run([str(entrypoint), 'subagent', '--help'], cwd=cwd, env=env, timeout=15)
    subagent = package / 'subagent'
    pin = json.loads((subagent / 'UPSTREAM_PIN.json').read_bytes())
    vendor = package / 'vendor' / 'cospan'
    installed = {path.relative_to(vendor).as_posix(): sha256(path.read_bytes()).hexdigest()
                 for path in vendor.rglob('*') if path.is_file()}
    if installed != pin['files'] or len(installed) != pin['file_count']:
        raise CheckFailure('Installed subagent engine does not match its pinned files and SHA-256 digests.')
    if not (subagent / 'mcp.mjs').is_file():
        raise CheckFailure('Installed subagent wrapper is missing.')
    isolated = {**env, 'OPENA2A_DATA_DIR': str(cwd / 'subagent-data')}
    result = _run([str(entrypoint), 'subagent', 'mcp', '--list-tools'], cwd=cwd, env=isolated,
                  timeout=15, ok_exit_codes=(0, 2))
    if result.returncode == 2:
        if result.stderr.startswith(('node_missing:', 'node_too_old:')):
            print('Skipped installed subagent MCP listing because Node.js >= 20.6 is unavailable.')
            return
        raise CheckFailure(f'Installed subagent MCP failed: {_display_output(result.stderr)}')
    tools = json.loads(result.stdout)
    expected = {f'opena2a_subagent_{verb}' for verb in
                ('send', 'wait', 'observe', 'continue', 'result', 'cancel', 'status', 'ask')}
    if len(tools) != 8 or {tool['name'] for tool in tools} != expected:
        raise CheckFailure('Installed subagent MCP tool listing does not match the expected tools.')


def test_wheel_contains_daemon_package_rules_and_unit(members, entrypoint, *, cwd, env):
    required = {
        'opena2a/cli_daemon.py',
        'opena2a/daemon/__init__.py',
        'opena2a/daemon/delivery.py',
        'opena2a/daemon/events.py',
        'opena2a/daemon/orca.py',
        'opena2a/daemon/service.py',
        'opena2a/daemon/strategy.py',
        'opena2a/quota/retention.py',
        'opena2a/data/rules/daemon.toml',
        'opena2a/data/systemd/opena2a.service',
    }
    missing = sorted(required - members)
    if missing:
        raise CheckFailure('Wheel is missing daemon files: ' + ', '.join(missing))
    result = _run([str(entrypoint), 'daemon', '--help'], cwd=cwd, env=env, timeout=15)
    if not all(flag in result.stdout for flag in ('--once', '--health', '--ack')):
        raise CheckFailure('Installed daemon help is missing a supported mode.')


def _check_playbooks(members, entrypoint, *, cwd, env):
    resource_dir = 'opena2a/data/playbooks/'
    source_dir = REPO_ROOT / resource_dir
    required = {
        'opena2a/cli_playbook.py',
        'opena2a/ops/__init__.py',
        'opena2a/ops/playbooks.py',
        'opena2a/ops/a2aops.py',
        'opena2a/ops/dsh.py',
        'opena2a/data/a2aops/patch.yml',
        'opena2a/data/a2aops/harness.mjs',
        'opena2a/data/strategy_review/patch.yml',
        'opena2a/data/strategy_review/harness.mjs',
        resource_dir + 'index.toml',
        *(resource_dir + path.name for path in source_dir.glob('P-*.md')),
    }
    missing = sorted(required - members)
    if missing:
        raise CheckFailure('Wheel is missing playbook files: ' + ', '.join(missing))

    def cli(*args):
        return _run([str(entrypoint), 'playbook', *args, '--json'], cwd=cwd, env=env, timeout=15)

    installed = {row['id'] for row in json.loads(cli('list').stdout)['playbooks']}
    if 'P-strategy-rule-checklist' not in installed:
        raise CheckFailure('Installed playbook list is missing the strategy rule checklist.')
    for book_id in sorted(installed):
        content = json.loads(cli('show', book_id).stdout)['body']
        if content != (source_dir / (book_id + '.md')).read_text(encoding='utf-8'):
            raise CheckFailure(f'Installed playbook {book_id} differs from source.')


def _free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def _start_demo_cli(entrypoint, *, cwd, env):
    """Start the installed console script outside the repository."""
    port = _free_port()
    process = subprocess.Popen(
        [str(entrypoint), '--demo', '--no-open', '--host', '127.0.0.1', '--port', str(port)],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + SERVER_START_TIMEOUT
    while time.monotonic() < deadline:
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            raise CheckFailure(
                'Installed --demo exited before serving.\n'
                f'stdout: {_display_output(stdout)}\n'
                f'stderr: {_display_output(stderr)}'
            )
        try:
            status, _, _ = _request(port, 'GET', '/api/directory')
        except (OSError, http.client.HTTPException):
            time.sleep(0.05)
            continue
        if status == 200:
            return process, port
        time.sleep(0.05)
    _stop_server(process)
    raise CheckFailure(f'Installed --demo did not serve HTTP within {SERVER_START_TIMEOUT}s.')


def _check_static(port, failures):
    web_root = REPO_ROOT / 'opena2a' / 'web'
    for route, (filename, expected_mime) in STATIC_RESOURCES.items():
        source_path = web_root / filename
        if not source_path.is_file():
            failures.append(f'Source asset is missing: {source_path}')
        try:
            status, content_type, body = _request(port, 'GET', route)
        except (OSError, http.client.HTTPException) as error:
            failures.append(f'GET {route} failed: {error}')
            continue
        if status != 200:
            failures.append(f'GET {route} returned HTTP {status}, expected 200.')
            continue
        actual_mime = content_type.split(';', 1)[0].strip()
        if actual_mime != expected_mime:
            failures.append(
                f'GET {route} returned MIME {actual_mime!r}, expected {expected_mime!r}.'
            )
        if not source_path.is_file():
            continue
        source_hash = sha256(source_path.read_bytes()).hexdigest()
        response_hash = sha256(body).hexdigest()
        if response_hash != source_hash:
            failures.append(
                f'GET {route} content hash differs from {source_path} '
                f'(response {response_hash}, source {source_hash}).'
            )


def _check_http(port, failures):
    try:
        status, content_type, body = _request(port, 'GET', '/api/directory')
        if status != 200:
            failures.append(f'GET /api/directory returned HTTP {status}, expected 200.')
        if content_type.split(';', 1)[0].strip() != 'application/json':
            failures.append(f'GET /api/directory returned unexpected Content-Type: {content_type!r}.')
        try:
            payload = json.loads(body)
        except (UnicodeError, ValueError):
            failures.append('GET /api/directory did not return valid JSON.')
        else:
            if not isinstance(payload, dict):
                failures.append('GET /api/directory JSON was not an object.')
                payload = {}
            if payload.get('schema_version') != 1:
                failures.append('GET /api/directory did not return schema_version 1.')
            sources = payload.get('sources')
            if (not isinstance(sources, list) or len(sources) != 1
                    or not isinstance(sources[0], dict) or sources[0].get('status') != 'ok'):
                failures.append('GET /api/directory did not read the fake AO fixture successfully.')
    except (OSError, http.client.HTTPException) as error:
        failures.append(f'GET /api/directory failed: {error}')

    _check_static(port, failures)


def _check_installed_demo(entrypoint, packaged_snapshot, *, cwd, env, failures):
    marker = Path(cwd) / 'ao-was-launched'
    process = None
    try:
        process, port = _start_demo_cli(entrypoint, cwd=cwd, env=env)
        status, content_type, body = _request(port, 'GET', '/api/directory')
        if status != 200:
            failures.append(f'Installed --demo GET /api/directory returned HTTP {status}.')
            return
        if content_type.split(';', 1)[0].strip() != 'application/json':
            failures.append(f'Installed --demo returned unexpected Content-Type: {content_type!r}.')
        try:
            payload = json.loads(body)
        except (UnicodeError, ValueError):
            failures.append('Installed --demo did not return JSON.')
            return
        if payload != packaged_snapshot:
            failures.append('Installed --demo served a snapshot that differs from the packaged file.')
        if payload.get('demo') is not True:
            failures.append('Installed --demo response did not set demo true.')
        strategy_status, strategy_type, strategy_body = _request(port, 'GET', '/api/strategy')
        if (strategy_status != 200 or not strategy_type.startswith('application/json')
                or json.loads(strategy_body) != {'demo': True, 'snapshot': None, 'routes': []}):
            failures.append('Installed demo strategy API did not return the offline state.')
        _check_static(port, failures)
        index_status, _, index_body = _request(port, 'GET', '/')
        if index_status != 200 or b'id="demo-banner"' not in index_body or b'Synthetic demo data.' not in index_body:
            failures.append('Installed demo page is missing the bilingual synthetic banner.')
    except (OSError, http.client.HTTPException, CheckFailure, ValueError) as error:
        failures.append(str(error))
    finally:
        if process is not None:
            _stop_server(process)
    if marker.exists():
        failures.append('Installed --demo launched an AO executable.')


def check_package():
    _check_build_tools()
    if not FAKE_AO.is_file():
        raise CheckFailure(f'Fake AO fixture is missing: {FAKE_AO}')

    with tempfile.TemporaryDirectory(prefix='opena2a-package-check-') as temp_name:
        temp = Path(temp_name)
        wheelhouse = temp / 'wheelhouse'
        wheelhouse.mkdir()
        venv = temp / 'venv'
        env = _clean_python_env()

        _run(
            [
                sys.executable, '-m', 'pip', 'wheel', '--no-deps',
                '--no-build-isolation', '--no-index', '--wheel-dir', str(wheelhouse), '.',
            ],
            cwd=REPO_ROOT,
            env=env,
        )
        wheels = list(wheelhouse.glob('*.whl'))
        if len(wheels) != 1:
            raise CheckFailure(f'Expected one wheel in {wheelhouse}, found {len(wheels)}.')
        wheel_path = wheels[0]
        with zipfile.ZipFile(wheel_path) as wheel:
            members = set(wheel.namelist())
            for license_file in ('LICENSE', 'LICENSE.agent-handoff', 'LICENSE.cospan'):
                paths = [name for name in members if name.endswith('/licenses/' + license_file)]
                if len(paths) != 1 or wheel.read(paths[0]) != (REPO_ROOT / license_file).read_bytes():
                    raise CheckFailure(f'Wheel license file is absent or altered: {license_file}.')
            metadata_name = next((name for name in members if name.endswith('.dist-info/METADATA')), '')
            metadata = wheel.read(metadata_name).decode('utf-8') if metadata_name else ''
            packaged_snapshot = json.loads(wheel.read('opena2a/demo_snapshot.json')) if 'opena2a/demo_snapshot.json' in members else None
        _check_wheel_contract(members, metadata, packaged_snapshot)
        packaged_tests = sorted(
            member for member in members if 'tests' in member.rstrip('/').split('/')
        )
        if packaged_tests:
            raise CheckFailure(
                'Test-only paths were included in the wheel: '
                + ', '.join(packaged_tests[:10])
            )

        _run([sys.executable, '-m', 'venv', str(venv)], cwd=temp, env=env, timeout=60)
        venv_python = venv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        entrypoint = venv / ('Scripts/opena2a.exe' if os.name == 'nt' else 'bin/opena2a')
        _run(
            [str(venv_python), '-m', 'pip', 'install', '--no-index', '--no-deps', str(wheel_path)],
            cwd=temp,
            env=env,
            timeout=60,
        )

        import_result = _run(
            [
                str(venv_python), '-c',
                'import json, opena2a, sys; '
                'print(json.dumps({"prefix": sys.prefix, "module": opena2a.__file__}))',
            ],
            cwd=temp,
            env=env,
            timeout=15,
        )
        try:
            imported = json.loads(import_result.stdout)
            module_path = Path(imported['module']).resolve()
            module_path.relative_to(venv.resolve())
        except (KeyError, ValueError, OSError, json.JSONDecodeError):
            raise CheckFailure(
                'Installed import did not resolve to the temporary virtual environment. '
                f'Reported: {import_result.stdout.strip()!r}'
            ) from None
        if 'site-packages' not in module_path.parts:
            raise CheckFailure(f'Installed module is outside site-packages: {module_path}')
        _run([str(entrypoint), '--help'], cwd=temp, env=env, timeout=15)
        if not any(name.endswith('/LICENSE.agent-handoff') for name in members):
            raise CheckFailure('Wheel is missing the migrated Agent Handoff license.')
        for command in ('handoff', 'continue', 'distill', 'search'):
            executable = entrypoint.with_name('session-' + command + entrypoint.suffix)
            _run([str(executable), '--help'], cwd=temp, env=env, timeout=15)
            _run([str(entrypoint), 'handoff', command, '--help'], cwd=temp, env=env, timeout=15)
            _run([str(entrypoint), 'session', command, '--help'], cwd=temp, env=env, timeout=15)
        for command in (('setup',), ('bundle', 'export'), ('bundle', 'import'),
                        ('session', 'inspect'), ('session', 'read'), ('session', 'relocate'),
                        ('agent', 'init'), ('agent', 'send'), ('agent', 'check'), ('agent', 'reply'),
                        ('registry', 'rebind'), ('registry', 'remove'), ('registry', 'prune'),
                        ('rootorc', 'backup'), ('rootorc', 'takeover'),
                        ('strategy', 'version'), ('strategy', 'review'), ('strategy', 'lifecycle'), ('dispatch', 'audit'),
                        ('quota', 'switch-complete'), ('quota', 'capacity'), ('quota', 'usage'), ('models', 'cost')):
            _run([str(entrypoint), *command, '--help'], cwd=temp, env=env, timeout=15)
        for command in ('recommend', 'report', 'dispatch', 'registry'):
            _run([str(entrypoint), command, '--help'], cwd=temp, env=env, timeout=15)
        result = _run([str(entrypoint), 'mcp', '--help'], cwd=temp, env=env, timeout=15)
        if not all(flag in result.stdout for flag in ('--serve', '--list-tools')):
            raise CheckFailure('Installed MCP help is missing a supported mode.')
        result = _run([str(entrypoint), 'mcp', '--list-tools'], cwd=temp, env=env, timeout=15)
        tools = json.loads(result.stdout)
        if len(tools) != 11 or {tool['name'] for tool in tools} != {
            'opena2a_recommend', 'opena2a_registry_list', 'opena2a_registry_show',
            'opena2a_quota_capacity', 'opena2a_quota_usage', 'opena2a_models_cost',
            'opena2a_strategy_check', 'opena2a_daemon_health', 'opena2a_session_search',
            'opena2a_playbook_read', 'opena2a_capabilities_list',
        }:
            raise CheckFailure('Installed MCP tool listing does not match the expected tools.')
        _check_installed_subagent(entrypoint, module_path.parent, cwd=temp, env=env)
        result = _run([str(entrypoint), 'agy', 'switch', '--help'], cwd=temp, env=env, timeout=15)
        if not all(flag in result.stdout for flag in ('--confirm', '--pause-until', '--event-id', '--step')):
            raise CheckFailure('Installed agy switch help is missing a supported option.')
        test_wheel_contains_daemon_package_rules_and_unit(members, entrypoint, cwd=temp, env=env)
        _check_playbooks(members, entrypoint, cwd=temp, env=env)

        config_path = _write_fixture(temp)
        server_process, port = _start_installed_server(
            venv_python, config_path, cwd=temp, env=env
        )
        failures = []
        try:
            _check_http(port, failures)
        finally:
            _stop_server(server_process)

        outside = temp / 'outside-cwd'
        outside.mkdir()
        (outside / 'config.json').write_text('{', encoding='utf-8')
        marker = outside / 'ao-was-launched'
        (outside / 'ao').write_text(f'#!/bin/sh\necho launched > "{marker}"\nexit 99\n', encoding='utf-8')
        os.chmod(outside / 'ao', 0o755)
        demo_env = _clean_python_env()
        demo_env['PATH'] = f'{outside}{os.pathsep}{demo_env.get("PATH", "")}'
        demo_failures = []
        _check_installed_demo(entrypoint, packaged_snapshot, cwd=outside, env=demo_env, failures=demo_failures)
        failures.extend(demo_failures)

        if failures:
            raise CheckFailure('\n'.join(failures))

        return wheel_path.name, module_path


def main():
    try:
        wheel_name, module_path = check_package()
    except CheckFailure as error:
        print(f'Package check failed: {error}', file=sys.stderr)
        return 1
    except (OSError, subprocess.SubprocessError, zipfile.BadZipFile) as error:
        print(f'Package check failed unexpectedly: {type(error).__name__}: {error}', file=sys.stderr)
        return 1
    except Exception as error:
        print(f'Package check failed unexpectedly: {type(error).__name__}: {error}', file=sys.stderr)
        return 1
    print(f'Package check passed: {wheel_name}')
    print(f'Installed module: {module_path}')
    print('Verified installed CLI help, /api/directory, installed --demo, and all Web UI resources against source SHA-256.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
