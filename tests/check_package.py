#!/usr/bin/env python3
"""Build and exercise the distributable wheel without accessing package indexes."""

from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import zipfile
import http.client


REPO_ROOT = Path(__file__).resolve().parents[1]
FAKE_AO = REPO_ROOT / 'tests' / 'fixtures' / 'fake_ao.py'
STATIC_RESOURCES = {
    '/': ('index.html', 'text/html'),
    '/style.css': ('style.css', 'text/css'),
    '/app.js': ('app.js', 'text/javascript'),
    '/graph-model.js': ('graph-model.js', 'text/javascript'),
    '/graph-view.js': ('graph-view.js', 'text/javascript'),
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


def _run(command, *, cwd, env=None, timeout=PROCESS_TIMEOUT):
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
    if result.returncode != 0:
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

        config_path = _write_fixture(temp)
        server_process, port = _start_installed_server(
            venv_python, config_path, cwd=temp, env=env
        )
        failures = []
        try:
            _check_http(port, failures)
        finally:
            _stop_server(server_process)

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
    print('Verified --help, /api/directory, and five static resources against source SHA-256.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
