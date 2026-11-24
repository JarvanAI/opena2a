from contextlib import closing
from datetime import UTC, datetime, timedelta
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from opena2a.catalog.aa import save_snapshot
from opena2a.catalog.inventory import collect
from opena2a.handoff.search.base import SearchEnvelope, SearchHit
from opena2a.quota.collect import _save_run
from opena2a.quota.model import Observation, ParseResult
from opena2a.registry import AgentObservation, AgentRegistry
from opena2a.store import open_db
from opena2a.timeutil import format_utc


TOOLS = {
    'opena2a_recommend', 'opena2a_registry_list', 'opena2a_registry_show',
    'opena2a_quota_capacity', 'opena2a_daemon_health', 'opena2a_session_search',
    'opena2a_playbook_read',
}


def rpc(method, params=None, *, request_id=1):
    message = {'jsonrpc': '2.0', 'method': method}
    if request_id is not None:
        message['id'] = request_id
    if params is not None:
        message['params'] = params
    return message


def call(name, /, **arguments):
    return rpc('tools/call', {'name': name, 'arguments': arguments})


def cli(*args, wire=b''):
    return subprocess.run(
        [sys.executable, '-m', 'opena2a', 'mcp', *args],
        input=wire, capture_output=True, timeout=10,
    )


class StdioTests(unittest.TestCase):
    def test_handshake_negotiates_both_versions_and_keeps_stdout_framed(self):
        for requested, expected in (
            ('2024-11-05', '2024-11-05'),
            ('2025-03-26', '2025-03-26'),
            ('2099-01-01', '2025-03-26'),
        ):
            with self.subTest(requested=requested):
                requests = [
                    rpc('initialize', {'protocolVersion': requested, 'capabilities': {},
                                       'clientInfo': {'name': 'fixture', 'version': '1'}}),
                    rpc('notifications/initialized', request_id=None),
                    rpc('ping', request_id='回执'),
                    rpc('tools/list', request_id=3),
                    {**call('opena2a_playbook_read'), 'id': 4},
                ]
                completed = cli(wire=''.join(json.dumps(item) + '\n' for item in requests).encode('utf-8'))
                self.assertEqual(completed.returncode, 0, completed.stderr.decode())
                self.assertEqual(completed.stderr, b'')
                initialized, pong, listed, called = map(json.loads, completed.stdout.splitlines())
                handshake = initialized['result']
                self.assertEqual(handshake['protocolVersion'], expected)
                self.assertEqual(handshake['capabilities'], {'tools': {}})
                self.assertEqual(handshake['serverInfo']['name'], 'opena2a')
                self.assertTrue(handshake['serverInfo']['version'])
                self.assertEqual(pong, {'jsonrpc': '2.0', 'id': '回执', 'result': {}})
                self.assertEqual({tool['name'] for tool in listed['result']['tools']}, TOOLS)
                self.assertFalse(called['result']['isError'])

    def test_list_tools_and_explicit_serve(self):
        listed = cli('--list-tools')
        self.assertEqual(listed.returncode, 0, listed.stderr.decode())
        self.assertEqual({tool['name'] for tool in json.loads(listed.stdout)}, TOOLS)
        explicit = cli('--serve', wire=b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
        self.assertEqual(explicit.returncode, 0, explicit.stderr.decode())
        self.assertEqual(json.loads(explicit.stdout)['result'], {})

    def test_bad_frames_and_invalid_calls_return_fixed_rpc_errors(self):
        requests = [
            b'{bad-json', b'\xff', b'{"value":NaN}', b'42',
            json.dumps(rpc('unknown', request_id=2)).encode(),
            json.dumps(call('unknown')).encode(),
            json.dumps(call('opena2a_recommend', role='worker')).encode(),
            json.dumps(call('opena2a_daemon_health', extra=True)).encode(),
            json.dumps(call('opena2a_quota_capacity', months=True)).encode(),
            json.dumps(call('opena2a_quota_capacity', months=0)).encode(),
            json.dumps(call('opena2a_quota_capacity')).encode(),
            json.dumps(call('opena2a_session_search', query='--reveal')).encode(),
            json.dumps(rpc('tools/call', {'name': 'opena2a_daemon_health', 'arguments': None})).encode(),
            json.dumps([rpc('ping'), rpc('ping', request_id=None), rpc('missing', request_id=3)]).encode(),
        ]
        completed = cli(wire=b'\n'.join(requests) + b'\n')
        self.assertEqual(completed.returncode, 0, completed.stderr.decode())
        self.assertEqual(completed.stderr, b'')
        *errors, batch = map(json.loads, completed.stdout.splitlines())
        self.assertEqual(
            [reply['error']['code'] for reply in errors],
            [-32700, -32700, -32700, -32600, -32601, *([-32602] * 8)],
        )
        self.assertEqual(errors[0]['id'], None)
        self.assertEqual(errors[4]['id'], 2)
        self.assertEqual(batch, [{'jsonrpc': '2.0', 'id': 1, 'result': {}},
                                 {'jsonrpc': '2.0', 'id': 3,
                                  'error': {'code': -32601, 'message': 'Method not found'}}])


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.root / 'config'
        self.data = self.root / 'data'
        self.config.mkdir()
        self.enterContext(patch.dict(os.environ, {
            'OPENA2A_CONFIG_DIR': str(self.config), 'OPENA2A_DATA_DIR': str(self.data),
        }))

    def tool_result(self, name, /, **arguments):
        from opena2a.mcp_server import serve

        incoming = io.BytesIO(json.dumps(call('opena2a_' + name, **arguments)).encode() + b'\n')
        outgoing = io.BytesIO()
        serve(incoming, outgoing)
        return json.loads(outgoing.getvalue())['result']

    def tool(self, name, /, **arguments):
        result = self.tool_result(name, **arguments)
        self.assertFalse(result['isError'], result)
        return json.loads(result['content'][0]['text'])

    def test_playbook_list_and_read(self):
        name = self.tool('playbook_read')['playbooks'][0]['id']
        book = self.tool('playbook_read', name=name)
        self.assertEqual(book['id'], name)
        self.assertTrue(book['body'])

    def test_registry_filters_configured_scope_and_only_returns_safe_fields(self):
        db = self.root / 'registry' / 'registry.sqlite'
        (self.config / 'ao-directory.json').write_text(json.dumps({
            'schema_version': 2, 'sources': [{'authority_id': 'auth', 'profile_id': 'fixture', 'db': str(db)}],
        }), encoding='utf-8')
        store = AgentRegistry(db)
        for profile, name, project in (
            ('fixture', 'test-agent', '测试'),
            ('fixture', 'other-agent', 'other'),
            ('elsewhere', 'different-scope', '测试'),
        ):
            store.observe(AgentObservation(
                'auth', profile, name, 'codex', datetime.now(UTC), role='worker', project=project,
                description='private fixture secret', worktree_path='/private/fixture',
                binding_diagnostics={'runtimeId': 'runtime-fixture', 'terminalHandle': f'term_{name}',
                                     'incarnationId': 'inc-fixture', 'tabId': 'tab-fixture',
                                     'leafId': 'leaf-fixture', 'worktreeId': 'tree-fixture'},
            ))
        filters = {'brand': 'openai-codex', 'role': 'worker', 'state': 'unavailable', 'project': '测试'}
        agents = self.tool('registry_list', **filters)['agents']
        self.assertEqual([agent['agent_name'] for agent in agents], ['test-agent'])
        agent = self.tool('registry_show', agent_name='test-agent')
        self.assertEqual(agents, [agent])
        self.assertEqual(agent['project'], '测试')
        self.assertFalse({'description', 'worktree_path', 'binding_ref', 'binding_diagnostics',
                          'authority_id', 'profile_id', 'aliases'} & agent.keys())

    def test_quota_capacity_reads_observations_and_filters_account_and_model(self):
        observed_at = format_utc(datetime.now(UTC) - timedelta(seconds=1))
        with closing(open_db()) as conn, conn:
            run = conn.execute('INSERT INTO quota_runs (source, started_at, ok) VALUES (?, ?, 1)',
                               ('orca', observed_at)).lastrowid
            for account in ('<test-a>', '<test-b>'):
                conn.execute('INSERT INTO quota_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                             (run, account, 'codex', 'default', 'weekly', 37, None, observed_at))
        rows = self.tool('quota_capacity', months=2, account='<test-a>')['rows']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['account'], '<test-a>')
        self.assertEqual(rows[0]['max_used_percent'], 37)
        self.assertEqual(self.tool('quota_capacity', months=2, model='gpt-6.2-sol'), {'rows': []})

    def test_recommend_reads_cached_data_without_recording_or_refreshing(self):
        account = '<test-codex>'
        (self.config / 'accounts.toml').write_text(
            f'[[account]]\nid = "{account}"\nagent = "codex"\nplan = "prolite"\n', encoding='utf-8',
        )
        cache = self.root / 'models.json'
        cache.write_text(json.dumps({'models': [
            {'slug': 'gpt-6.2-sol', 'visibility': 'list', 'supported_reasoning_levels': ['high']},
        ]}), encoding='utf-8')
        now = datetime.now(UTC) - timedelta(seconds=1)
        observed_at = format_utc(now)
        reset_at = format_utc(now + timedelta(days=1))
        with closing(open_db()) as conn:
            collect(conn, agents=['codex'], codex_cache_path=cache, now=now)
            save_snapshot(conn, 5, [{
                'slug': 'gpt-6-2-sol-high', 'name': 'Fixture model',
                'evaluations': {'artificial_analysis_intelligence_index': 50},
            }], observed_at)
            _save_run(conn, 'codex-auth', observed_at, ParseResult(active={'codex': account}), None)
            _save_run(conn, 'orca', observed_at, ParseResult([
                Observation(account, 'codex', 'default', 'weekly', 95, reset_at, observed_at),
            ]), None)
            changes_before = conn.execute('SELECT COUNT(*) FROM decisions').fetchone()[0]
            with patch('opena2a.cli_recommend.request_refresh') as refresh:
                recommendation = self.tool('recommend', role='worker', task='implement')
                refresh.assert_not_called()
            changes_after = conn.execute('SELECT COUNT(*) FROM decisions').fetchone()[0]
        self.assertEqual(recommendation['role'], 'worker')
        self.assertEqual(recommendation['task_kind'], 'implement')
        self.assertEqual(recommendation['primary']['account'], account)
        self.assertIn(95, [window['used_percent'] for window in recommendation['primary']['quota']['windows']])
        self.assertEqual(changes_after, changes_before)

    def test_health_and_provider_filtered_session_metadata(self):
        self.assertEqual(self.tool('daemon_health'), {'status': 'not_started'})
        envelope = SearchEnvelope('fixture', 'agentsview', None, [
            SearchHit('codex:a', 'codex', 1, 'unneeded text'),
            SearchHit('claude:b', 'claude', 1, 'unneeded text'),
            SearchHit('claude-code:c', 'claude-code', 1, 'unneeded text'),
        ])
        with patch('opena2a.handoff.search.router.search_sessions', return_value=envelope):
            payload = self.tool('session_search', query='fixture', provider='claude-code', limit=1)
        self.assertEqual(payload['total_hits'], 1)
        self.assertEqual([hit['session_id'] for hit in payload['results']], ['claude:b'])
        self.assertNotIn('snippet', payload['results'][0])

    def test_backend_failure_is_an_mcp_error_without_original_text(self):
        failure = 'private message fixture@example.com'
        with patch('opena2a.ops.playbooks.load_playbooks', side_effect=RuntimeError(failure)):
            result = self.tool_result('playbook_read')
        self.assertTrue(result['isError'])
        self.assertEqual(json.loads(result['content'][0]['text']), {'error': 'tool_failed'})


if __name__ == '__main__':
    unittest.main()
