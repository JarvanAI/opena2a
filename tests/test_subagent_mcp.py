import contextlib
from hashlib import sha256
import io
import json
import os
from pathlib import Path
from queue import Queue
import subprocess
import sys
import tempfile
from threading import Thread
from time import monotonic
import tomllib
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.setup_env import apply_setup


ROOT = Path(__file__).resolve().parents[1]
SUBAGENT = ROOT / 'opena2a' / 'subagent'
VENDOR = SUBAGENT.parent / 'vendor' / 'cospan'
PUBLIC = 'opena2a_subagent_'
READ_ONLY = {'status', 'observe', 'result', 'wait'}
EXECUTION = {'send', 'continue', 'cancel', 'ask'}


class RpcClient:
    def __init__(self, process, framed):
        self.process = process
        self.framed = framed
        self.responses = Queue()
        self.reader = Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        stdout = self.process.stdout
        while line := stdout.readline():
            if self.framed:
                length = int(line.split(b':')[1])
                if stdout.readline() != b'\r\n':
                    raise ValueError('Invalid response frame')
                line = stdout.read(length)
            self.responses.put(json.loads(line))
        self.responses.put(None)

    def send(self, request_id, method, **params):
        payload = json.dumps(dict(jsonrpc='2.0', id=request_id, method=method, params=params),
                             ensure_ascii=False).encode()
        if self.framed:
            payload = f'Content-Length: {len(payload)}\r\n\r\n'.encode() + payload
        else:
            payload += b'\n'
        self.process.stdin.write(payload)
        self.process.stdin.flush()

    def receive(self, request_id):
        response = self.responses.get(timeout=8)
        if response is None:
            raise EOFError(self.process.stderr.read().decode())
        if response['id'] != request_id:
            raise AssertionError(f'Expected response {request_id}: {response}')
        return response['result']


class SubagentTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / 'home'
        self.home.mkdir()
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        self.data = self.root / 'data'
        self.env = {key: os.environ[key] for key in ('PATH', 'SystemRoot') if key in os.environ}
        self.env.update({
            'HOME': str(self.home), 'USERPROFILE': str(self.home), 'APPDATA': str(self.home),
            'OPENA2A_DATA_DIR': str(self.data), 'OPENA2A_CONFIG_DIR': str(self.root / 'config'),
            'PYTHONPATH': str(ROOT),
        })

    def cli(self, *args, env=None):
        return subprocess.run([sys.executable, '-m', 'opena2a', 'subagent', *args],
                              cwd=self.workspace, env=self.env if env is None else env,
                              capture_output=True, text=True, timeout=10)

    def node(self):
        from opena2a.subagent.runtime import SubagentError, resolve_node

        try:
            return resolve_node()
        except SubagentError as exc:
            self.skipTest(str(exc))

    @contextlib.contextmanager
    def server(self, framed=False, depth='0', direct=False):
        node = self.node()
        env = {**self.env, 'OPENA2A_SUBAGENT_DEPTH': depth, 'OPENA2A_SUBAGENT_WAIT_CAP_SEC': '1'}
        if direct:
            env['COSPAN_HOME'] = str(self.data / 'subagents')
            command = [str(node), str(SUBAGENT / 'mcp.mjs')]
        else:
            env.update(COSPAN_HOME=str(self.root / 'standalone'),
                       COSPAN_CONFIG=str(self.root / 'standalone' / 'config.json'))
            command = [sys.executable, '-m', 'opena2a', 'subagent', 'mcp']
        with subprocess.Popen(command, env=env, cwd=self.workspace, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            client = RpcClient(process, framed)
            try:
                yield client
            finally:
                process.stdin.close()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                client.reader.join(timeout=3)

    def test_vendor_matches_sha256_pin(self):
        pin = json.loads((SUBAGENT / 'UPSTREAM_PIN.json').read_text())
        actual = {path.relative_to(VENDOR).as_posix(): sha256(path.read_bytes()).hexdigest()
                  for path in VENDOR.rglob('*') if path.is_file()}
        self.assertEqual(len(actual), 63)
        self.assertEqual(pin['file_count'], len(actual))
        self.assertEqual(actual, pin['files'])

    def test_help_and_cli_allowlist(self):
        help_result = self.cli('--help')
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn('OpenA2A', help_result.stdout)
        self.assertIn('Start a detached worker.', help_result.stdout)
        self.assertNotIn('cospan', help_result.stdout)
        for verb in ('install', 'update', 'hosts', 'flow'):
            self.assertEqual(self.cli(verb).returncode, 2)
        self.assertFalse(self.data.exists())

    def test_list_tools_rebrands_schemas_and_annotations(self):
        self.node()
        result = self.cli('mcp', '--list-tools')
        self.assertEqual(result.returncode, 0, result.stderr)
        tools = json.loads(result.stdout)
        self.assertEqual(len(tools), 8)
        self.assertEqual({tool['name'] for tool in tools}, {PUBLIC + verb for verb in READ_ONLY | EXECUTION})
        self.assertNotIn('cospan', result.stdout.casefold())
        self.assertNotIn('opena2a_subagent_flow', result.stdout)
        for tool in tools:
            readonly = tool['name'].removeprefix(PUBLIC) in READ_ONLY
            self.assertEqual(tool['annotations'], {
                'readOnlyHint': readonly, 'destructiveHint': not readonly,
                'idempotentHint': readonly, 'openWorldHint': not readonly,
            })

    def test_direct_stdio_framing(self):
        for framed in (False, True):
            with self.subTest(framed=framed), self.server(framed=framed, direct=True) as client:
                client.send(1, 'initialize', protocolVersion='2025-11-25', clientInfo={'name': 'Desktop 測試'})
                init = client.receive(1)
                self.assertEqual(init['serverInfo']['name'], 'opena2a-subagent')
                self.assertNotIn('cospan', json.dumps(init).casefold())
                client.send(2, 'ping')
                self.assertEqual(client.receive(2), {})
                client.send(3, 'tools/list')
                self.assertEqual(len(client.receive(3)['tools']), 8)

    @unittest.skipUnless(os.name == 'posix', 'Fake target uses a POSIX shebang')
    def test_fake_worker_lifecycle_and_concurrent_wait(self):
        self.node()
        shim = self.root / 'codex'
        shim.write_text(
            '#!/usr/bin/env node\n'
            'const fs = require("node:fs");\n'
            'const emit = (event) => console.log(JSON.stringify(event));\n'
            'emit({type:"thread.started",thread_id:"fixture"});\n'
            'emit({type:"turn.started"});\n'
            'const timer = setInterval(() => {\n'
            '  if (!fs.existsSync("release")) return;\n'
            '  clearInterval(timer);\n'
            '  emit({type:"item.completed",item:{id:"answer",type:"agent_message",'
            '    text:"cospan stays verbatim. depth=" + process.env.OPENA2A_SUBAGENT_DEPTH}});\n'
            '  emit({type:"turn.completed"});\n'
            '}, 10);\n',
            encoding='utf-8',
        )
        shim.chmod(0o700)
        self.env['CODEX_BIN'] = str(shim)
        self.env['PATH'] = os.pathsep.join((str(self.node().parent), self.env.get('PATH', '')))
        for framed in (False, True):
            with self.subTest(framed=framed), self.server(framed=framed) as client:
                self.exercise_worker(client)
        self.assertFalse((self.root / 'standalone').exists())
        self.assertFalse((self.home / '.cospan').exists())
        self.assertFalse((self.home / '.local').exists())
        self.assertEqual(list(self.workspace.iterdir()), [])
        self.assertTrue(list((self.data / 'subagents').rglob('state.json')))
        self.assertEqual((self.data / 'subagents').stat().st_mode & 0o777, 0o700)

    def exercise_worker(self, client):
        next_id = 0

        def send(verb, **arguments):
            nonlocal next_id
            next_id += 1
            client.send(next_id, 'tools/call', name=PUBLIC + verb,
                        arguments={'cwd': str(self.workspace), **arguments})
            return next_id

        def call(verb, **arguments):
            return client.receive(send(verb, **arguments))

        def launch():
            result = call('send', to='codex', prompt='Fixture prompt', readonly=True, timeout='15s')
            self.assertFalse(result['isError'], result)
            return json.loads(result['content'][0]['text'])['job_id']

        job_ids = []
        try:
            job = launch()
            job_ids.append(job)
            observation = call('observe', id=job)
            self.assertFalse(observation['isError'], observation)
            self.assertIn(job, observation['content'][0]['text'])
            started = monotonic()
            waiting = send('wait', id=job, timeout='30s')
            client.send(99, 'ping')
            self.assertEqual(client.receive(99), {})
            self.assertFalse(call('status', id=job)['isError'])
            waited = client.receive(waiting)
            self.assertLess(monotonic() - started, 4)
            self.assertFalse(waited['isError'], waited)
            self.assertIn('still_running', waited['content'][0]['text'])
            self.assertIn(PUBLIC + 'observe', waited['content'][0]['text'])
            (self.workspace / 'release').touch()
            self.assertFalse(call('wait', id=job)['isError'])
            result = call('result', id=job)
            self.assertFalse(result['isError'], result)
            self.assertIn('cospan stays verbatim. depth=1', result['content'][0]['text'])
            (self.workspace / 'release').unlink()
            second = launch()
            job_ids.append(second)
            waiting = send('wait', id=second, timeout='30s')
            canceling = send('cancel', id=second)
            results = {}
            for _ in range(2):
                response = client.responses.get(timeout=8)
                if response is None:
                    raise EOFError(client.process.stderr.read().decode())
                results[response['id']] = response['result']
            self.assertEqual(set(results), {waiting, canceling})
            self.assertFalse(results[canceling]['isError'])
            self.assertFalse(results[waiting]['isError'])
            job_ids.remove(second)
            job_ids.remove(job)
        finally:
            for job in job_ids:
                client.send(100, 'tools/call', name=PUBLIC + 'cancel',
                            arguments={'cwd': str(self.workspace), 'id': job})

    def test_recursion_guard_on_mcp_and_cli(self):
        with self.server(depth='1') as client:
            for request_id, verb in enumerate(('send', 'continue', 'ask'), 1):
                client.send(request_id, 'tools/call', name=PUBLIC + verb, arguments={})
                result = client.receive(request_id)
                self.assertTrue(result['isError'])
                self.assertIn('subagent_recursion_limit', result['content'][0]['text'])
                cli = self.cli(verb, env={**self.env, 'OPENA2A_SUBAGENT_DEPTH': '1',
                                         'OPENA2A_SUBAGENT_MAX_DEPTH': '1'})
                self.assertEqual(cli.returncode, 2)
                self.assertIn('subagent_recursion_limit', cli.stderr)

    def test_runtime_pins_paths_and_uses_explicit_config_only(self):
        from opena2a.subagent.runtime import build_env, vendored_cospan_bin
        from opena2a.subagent.targets import from_cospan_target, to_cospan_target

        node = self.node()
        with patch.dict(os.environ, {**self.env, 'COSPAN_CONFIG': 'ignored',
                                     'COSPAN_CONFIG_DIR': 'ignored'}, clear=True):
            env = build_env(extra_path=[str(self.root)])
        self.assertEqual(env['COSPAN_HOME'], str(self.data / 'subagents'))
        self.assertEqual(env['COSPAN_BIN'], str(vendored_cospan_bin()))
        self.assertEqual(env['COSPAN_NO_UPDATE_CHECK'], '1')
        self.assertEqual(env['OPENA2A_SUBAGENT_MAX_DEPTH'], '1')
        self.assertEqual(env['OPENA2A_SUBAGENT_WAIT_CAP_SEC'], '240')
        self.assertEqual(env['PATH'].split(os.pathsep)[:2], [str(node.parent), str(self.root)])
        self.assertNotIn('COSPAN_CONFIG', env)
        self.assertNotIn('COSPAN_CONFIG_DIR', env)
        override = build_env(base_env={**self.env, 'COSPAN_CONFIG': 'explicit'})
        self.assertEqual(override['COSPAN_CONFIG'], 'explicit')
        for name in ('antigravity', 'codex', 'claude', 'dsh', 'grok'):
            self.assertEqual(from_cospan_target(to_cospan_target(name)), name)
        self.assertEqual(to_cospan_target('antigravity'), 'agy')

    @unittest.skipUnless(os.name == 'posix', 'Fake Node uses a POSIX shebang')
    def test_doctor_reports_an_unsupported_node_version(self):
        shim = self.root / 'node'
        shim.write_text('#!/bin/sh\necho v20.5.9\n', encoding='utf-8')
        shim.chmod(0o700)
        result = self.cli('doctor', '--check', env={**self.env, 'PATH': str(self.root)})
        self.assertEqual(result.returncode, 2)
        self.assertIn('node_too_old: Found Node.js 20.5.9', result.stderr)
        self.assertFalse(self.data.exists())

    def test_setup_registers_and_unregisters_with_private_backups(self):
        original_toml = (
            '# User settings\n[other]\nnote = """\n[mcp_servers.opena2a-subagent]\n"""\n'
            '# Other integration\n[mcp_servers.existing]\ncommand = "keep" # user note\n'
            '[mcp_servers.opena2a-subagent]\ncommand = "old"\n'
            '[mcp_servers.opena2a-subagent.env]\nPATH = "stale"\nCUSTOM_FLAG = "keep"\n'
            '# Preserve this header comment\n[ui]\ntheme = "dark"\n'
        )
        toml_paths = [self.home / f'.{client}' / 'config.toml' for client in ('codex', 'grok')]
        json_paths = [
            self.home / '.claude.json',
            self.home / 'Library/Application Support/Claude/claude_desktop_config.json',
            self.home / '.gemini/config/mcp_config.json',
            self.home / '.agyw/homes/example/.gemini/config/mcp_config.json',
        ]
        original_json = '{"mcpServers":{"existing":{"command":"keep"}},"flag":true}'
        for paths, original in ((toml_paths, original_toml), (json_paths, original_json)):
            for path in paths:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(original)
        binary_dir = self.home / '.local/node/bin'
        binary_dir.mkdir(parents=True)
        found = {'node': str(binary_dir / 'node'), 'opena2a': str(self.root / 'opena2a')}
        output = io.StringIO()
        def apply(**options):
            return apply_setup(**options, home=self.home, which=found.get, platform='darwin',
                               runner=lambda args, **kwargs: 'v20.6.0')

        with patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(output), \
                patch('opena2a.setup_env.apply_setup', side_effect=apply):
            self.assertEqual(main(['setup', '--apply', '--register-mcp', '--with-subagent', '--json']), 0)
            self.assertNotIn('subagent_skipped', json.loads(output.getvalue()))
            for path in toml_paths + json_paths:
                text = path.read_text()
                if path in toml_paths:
                    servers = tomllib.loads(text)['mcp_servers']
                    self.assertIn('# Preserve this header comment\n[ui]\n', text)
                    self.assertIn('command = "keep" # user note', text)
                    self.assertEqual(servers['opena2a-subagent']['tool_timeout_sec'], 1800)
                    self.assertEqual(servers['opena2a-subagent']['startup_timeout_sec'], 60)
                    self.assertEqual(servers['opena2a-subagent']['env']['CUSTOM_FLAG'], 'keep')
                    if path.parent.name == '.codex':
                        self.assertEqual(
                            servers['opena2a-subagent']['env_vars'],
                            ['OPENA2A_SUBAGENT_DEPTH', 'OPENA2A_SUBAGENT_MAX_DEPTH'],
                        )
                    else:
                        self.assertNotIn('env_vars', servers['opena2a-subagent'])
                else:
                    servers = json.loads(text)['mcpServers']
                    if path.name == 'claude_desktop_config.json':
                        self.assertEqual(servers['opena2a-subagent']['env']['OPENA2A_SUBAGENT_WAIT_CAP_SEC'], '45')
                    else:
                        self.assertNotIn('OPENA2A_SUBAGENT_WAIT_CAP_SEC', servers['opena2a-subagent']['env'])
                self.assertEqual(servers['existing'], {'command': 'keep'})
                self.assertEqual(servers['opena2a']['args'], ['mcp', '--serve'])
                self.assertEqual(servers['opena2a-subagent']['args'], ['subagent', 'mcp'])
                self.assertIn(str(binary_dir), servers['opena2a-subagent']['env']['PATH'].split(os.pathsep))
                backup, = path.parent.glob(path.name + '.bak-*')
                self.assertEqual(backup.read_text(), original_toml if path in toml_paths else original_json)
            output.seek(0)
            output.truncate()
            self.assertEqual(main(['setup', '--apply', '--no-init-config', '--unregister-mcp', 'subagent',
                                   '--json']), 0)
            self.assertEqual(len(json.loads(output.getvalue())['backups']), len(toml_paths + json_paths))
        for path in toml_paths + json_paths:
            text = path.read_text()
            if path in toml_paths:
                before = tomllib.loads(original_toml)
                after = tomllib.loads(text)
                self.assertEqual(after['other'], before['other'])
                self.assertIn('# Other integration\n', text)
                self.assertIn('# Preserve this header comment\n[ui]\n', text)
                servers = after['mcp_servers']
            else:
                servers = json.loads(text)['mcpServers']
            self.assertEqual(set(servers), {'opena2a', 'existing'})

    def test_setup_skips_subagent_if_node_missing_or_old(self):
        for path, version, reason in ((None, None, 'node_missing'),
                                      (self.root / 'node', 'v20.5.1', 'node_too_old')):
            with self.subTest(reason=reason), patch.dict(os.environ, self.env, clear=True):
                found = {'node': str(path)} if path else {}
                result = apply_setup(home=self.home, which=found.get, runner=lambda args, **kw: version,
                                     register_mcp=True, with_subagent=True)
                self.assertEqual(result['subagent_skipped']['code'], reason)
                self.assertFalse(result['tools']['node']['reusable'])
                self.assertEqual(result['tools']['node']['version'], version.lstrip('v') if version else None)
                self.assertEqual(set(json.loads((self.home / '.claude.json').read_text())['mcpServers']),
                                 {'opena2a'})
                self.assertFalse((self.home / '.grok').exists())

    def test_windows_claude_desktop_uses_appdata(self):
        appdata = self.root / 'roaming'
        desktop = appdata / 'Claude' / 'claude_desktop_config.json'
        with patch.dict(os.environ, {**self.env, 'APPDATA': str(appdata)}, clear=True):
            options = dict(home=self.home, platform='win32', init_config=False,
                           which={'node': str(self.root / 'node')}.get, runner=lambda args, **kw: 'v22.0.0')
            apply_setup(**options, register_mcp=True, with_subagent=True)
            self.assertFalse(desktop.parent.exists())
            desktop.parent.mkdir(parents=True)
            apply_setup(**options, register_mcp=True)
            self.assertEqual(set(json.loads(desktop.read_text())['mcpServers']), {'opena2a'})
            apply_setup(**options, register_mcp=True, with_subagent=True)
            self.assertEqual(set(json.loads(desktop.read_text())['mcpServers']),
                             {'opena2a', 'opena2a-subagent'})


if __name__ == '__main__':
    unittest.main()
