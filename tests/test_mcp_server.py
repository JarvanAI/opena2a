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
from opena2a.router.records import record_finish, record_start
from opena2a.store import open_db, open_db_readonly
from opena2a.timeutil import format_utc


TOOLS = {
    'opena2a_recommend', 'opena2a_registry_list', 'opena2a_registry_show',
    'opena2a_quota_capacity', 'opena2a_quota_usage', 'opena2a_models_cost',
    'opena2a_strategy_check', 'opena2a_daemon_health', 'opena2a_session_search',
    'opena2a_playbook_read', 'opena2a_capabilities_list',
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
    def test_handshake_negotiates_versions_and_keeps_stdout_framed(self):
        for requested, expected in (
            ('2024-11-05', '2024-11-05'),
            ('2025-03-26', '2025-03-26'),
            ('2025-06-18', '2025-06-18'),
            ('2099-01-01', '2025-06-18'),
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
        tools = json.loads(listed.stdout)
        self.assertEqual(len(tools), len(TOOLS))
        self.assertEqual({tool['name'] for tool in tools}, TOOLS)
        for tool in tools:
            with self.subTest(tool=tool['name']):
                self.assertEqual(tool.get('annotations'), {
                    'readOnlyHint': True, 'destructiveHint': False,
                    'idempotentHint': True, 'openWorldHint': False,
                })
        schemas = {tool['name']: tool['inputSchema'] for tool in tools}
        self.assertEqual(schemas['opena2a_recommend']['properties']['include_reservations'],
                         {'type': 'boolean', 'default': False})
        self.assertEqual(schemas['opena2a_recommend']['properties']['difficulty'],
                         {'type': 'string', 'minLength': 1, 'enum': ['standard', 'hard']})
        self.assertEqual(schemas['opena2a_recommend']['properties']['domain'],
                         {'type': 'string', 'minLength': 1, 'enum': ['security', '3d']})
        text = {'type': 'string', 'minLength': 1}
        for name, properties in (
            ('quota_usage', {'days': {'type': 'integer', 'minimum': 1, 'maximum': 365, 'default': 30},
                             'agent': text, 'model': text}),
            ('models_cost', {'months': {'type': 'integer', 'minimum': 1, 'maximum': 24, 'default': 3},
                             'account': text, 'model': text}),
            ('strategy_check', {}),
        ):
            with self.subTest(schema=name):
                self.assertEqual(schemas['opena2a_' + name], {
                    'type': 'object', 'properties': properties, 'required': [], 'additionalProperties': False,
                })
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

    def tool_reply(self, name, /, **arguments):
        from opena2a.mcp_server import serve

        incoming = io.BytesIO(json.dumps(call('opena2a_' + name, **arguments)).encode() + b'\n')
        outgoing = io.BytesIO()
        serve(incoming, outgoing)
        return json.loads(outgoing.getvalue())

    def tool_result(self, name, /, **arguments):
        reply = self.tool_reply(name, **arguments)
        self.assertIn('result', reply, reply)
        return reply['result']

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
            with conn:
                conn.execute('INSERT INTO quota_reservations '
                             '(reservation_id, account, pool, estimated_points, created_at, expires_at) '
                             'VALUES (?, ?, ?, ?, ?, ?)', ('fixture', account, 'default', 3, observed_at, reset_at))
            changes_before = conn.execute('SELECT COUNT(*) FROM decisions').fetchone()[0]
            args = {'role': 'worker', 'task': 'implement'}
            with (
                patch('opena2a.cli_recommend._clock', return_value=(observed_at, now.astimezone().date())),
                patch('opena2a.cli_recommend.request_refresh') as refresh,
                patch('opena2a.router.reservations.acquire_reservation') as acquire,
            ):
                recommendation = self.tool('recommend', **args)
                plain = self.tool('recommend', **args, include_reservations=False)
                with_reservations = self.tool('recommend', **args, include_reservations=True)
            refresh.assert_not_called()
            acquire.assert_not_called()
            changes_after = conn.execute('SELECT COUNT(*) FROM decisions').fetchone()[0]
            self.assertEqual([row[0] for row in conn.execute('SELECT reservation_id FROM quota_reservations')],
                             ['fixture'])
        self.assertEqual(recommendation['role'], 'worker')
        self.assertEqual(recommendation['task_kind'], 'implement')
        self.assertEqual(recommendation['primary']['account'], account)
        quota = recommendation['primary']['quota']
        self.assertIn(95, [window['used_percent'] for window in quota['windows']])
        self.assertNotIn('reserved_points', quota)
        self.assertEqual(plain['primary']['quota'], quota)
        self.assertEqual(with_reservations['primary']['quota']['active_reservations'], 1)
        self.assertEqual(with_reservations['primary']['quota']['reserved_points'], 3)
        self.assertEqual(changes_after, changes_before)

    def test_recommend_mcp_supports_3d_orthogonal_and_legacy_parameters(self):
        (self.config / 'accounts.toml').write_text(
            '[[account]]\nid = "<test-codex>"\nagent = "codex"\nplan = "prolite"\n', encoding='utf-8',
        )
        with closing(open_db()):
            pass
        for args, expected in (
            ({'role': 'suborc', 'task': 'review', 'difficulty': 'hard'}, ('review', 'hard', None)),
            ({'role': 'suborc', 'task': 'design', 'difficulty': 'hard', 'domain': '3d'}, ('design', 'hard', '3d')),
            ({'role': 'suborc', 'task': 'frontier', 'specialty': 'security'}, ('design', 'hard', 'security')),
            ({'role': 'suborc', 'task': '3d'}, ('design', 'hard', '3d')),
            ({'role': 'suborc', 'task': '3d', 'specialty': 'security'}, ('design', 'hard', 'security')),
        ):
            with self.subTest(args=args):
                payload = self.tool('recommend', **args)
                self.assertEqual((payload['task_kind'], payload['difficulty'], payload['domain']), expected)
        for bad_args in (
            {'role': 'suborc', 'task': 'design', 'difficulty': 'extreme'},
            {'role': 'suborc', 'task': 'design', 'domain': 'unknown'},
            {'role': 'suborc', 'task': 'design', 'domain': 'security', 'specialty': '3d'},
            {'role': 'suborc', 'task': 'frontier', 'difficulty': 'standard'},
            {'role': 'suborc', 'task': 'research', 'difficulty': 'standard'},
            {'role': 'suborc', 'task': '3d', 'difficulty': 'standard'},
            {'role': 'suborc', 'task': '3d', 'domain': 'security'},
        ):
            with self.subTest(bad_args=bad_args):
                reply = self.tool_reply('recommend', **bad_args)
                self.assertEqual(reply['error']['code'], -32602)

    def test_quota_usage_reads_cached_data_without_syncing(self):
        now = datetime(2030, 3, 10, 12, tzinfo=UTC)
        with closing(open_db()) as conn, conn:
            for agent, model, age in (
                ('codex', 'fixture-a', 0), ('codex', 'fixture-b', 1),
                ('claude', 'fixture-a', 1), ('codex', 'fixture-older', 31),
            ):
                started = format_utc(now - timedelta(days=age, hours=2))
                conn.execute('INSERT INTO usage_sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', (
                    f'{agent}-{model}', agent, model, started, None, 50, 100, 150, 10, 10, 10,
                    'agentsview', format_utc(now), 'fixture',
                ))

        with (
            patch('opena2a.store.open_db_readonly', wraps=open_db_readonly) as read_db,
            patch('opena2a.quota.usage.utc_now', return_value=now),
            patch('opena2a.quota.usage.sync_usage') as sync,
            patch('subprocess.Popen') as popen,
        ):
            unfiltered = self.tool('quota_usage')
            self.assertEqual(unfiltered['days'], 30)
            self.assertEqual({(row['agent'], row['model']) for row in unfiltered['rows']}, {
                ('claude', 'fixture-a'), ('codex', 'fixture-a'), ('codex', 'fixture-b'),
            })
            self.assertEqual(len(self.tool('quota_usage', agent='codex')['rows']), 2)
            self.assertEqual(len(self.tool('quota_usage', model='fixture-a')['rows']), 2)
            self.assertEqual(self.tool('quota_usage', days=1, agent='codex', model='fixture-a'), {
                'days': 1, 'rows': [{'agent': 'codex', 'model': 'fixture-a', 'sessions': 1,
                                     'input_tokens': 50, 'output_tokens': 100, 'cache_read_tokens': 150,
                                     'cache_write_tokens': 10, 'cache_hit_ratio': 0.75,
                                     'median_tokens_per_second': 10}],
            })
            full = self.tool('quota_usage', days=365)
            self.assertEqual((full['days'], len(full['rows'])), (365, 4))
        self.assertEqual(read_db.call_count, 5)
        sync.assert_not_called()
        popen.assert_not_called()

    def test_models_cost_reads_cached_report_and_filters_account_and_model(self):
        now = datetime(2030, 3, 10, 12, tzinfo=UTC)
        (self.config / 'purchase-prices.toml').write_text('[task_usage]\nbilled_output = 50\n', encoding='utf-8')
        first, second = '<test-a>', '<test-b>'
        sol, astra = 'gpt-6.2-sol', 'gpt-6.2-astra'
        with closing(open_db()) as conn:
            for account, model, age in ((first, sol, 0), (first, astra, 0), (second, sol, 0), (second, astra, 100)):
                route_id = f'{account}-{model}'
                candidate = {'candidate_id': 'fixture', 'agent': 'codex', 'account': account, 'model': model,
                             'effort': 'high', 'quota': {'pool': 'default'}, 'worker': None}
                start = format_utc(now - timedelta(days=age, minutes=6))
                end = format_utc(now - timedelta(days=age, minutes=1))
                with conn:
                    conn.execute('INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?)', (
                        route_id, start, 'worker', 'implement', 1, json.dumps({'primary': candidate, 'fallbacks': []}),
                    ))
                record_start(conn, route_id, 'fixture', start, [])
                record_finish(conn, route_id, 'fixture', end, [], 'completed')

        with (
            patch('opena2a.store.open_db_readonly', wraps=open_db_readonly) as read_db,
            patch('opena2a.catalog.costbook.utc_now', return_value=now),
        ):
            report = self.tool('models_cost')
            self.assertEqual(set(report), {'months', 'rows', 'task_usage', 'attribution'})
            self.assertEqual(report['months'], 3)
            self.assertEqual(report['task_usage']['billed_output'], 50)
            self.assertEqual(report['attribution'], 'Artificial Analysis (https://artificialanalysis.ai)')
            self.assertEqual({(row['account'], row['model']) for row in report['rows']},
                             {(first, sol), (first, astra), (second, sol)})
            self.assertEqual(len(self.tool('models_cost', account=first)['rows']), 2)
            self.assertEqual(len(self.tool('models_cost', model=sol)['rows']), 2)
            filtered = self.tool('models_cost', months=1, account=first, model=sol)
            self.assertEqual(filtered['months'], 1)
            row, = filtered['rows']
            self.assertEqual((row['account'], row['model']), (first, sol))
            self.assertEqual(set(row['costs']), {f'M{index}' for index in range(8)})
            full = self.tool('models_cost', months=24)
            self.assertEqual((full['months'], len(full['rows'])), (24, 4))
        self.assertEqual(read_db.call_count, 5)

    def test_strategy_check_reads_expectations_and_rule_lifecycle(self):
        from opena2a.strategy import audit

        (self.config / 'accounts.toml').write_text('account = []\n', encoding='utf-8')
        expectations = self.config / 'strategy-expectations.toml'
        expectations.write_text(
            'version = 1\n[[expectation]]\nid = "fixture-dispatch"\nkind = "dispatch_recorded"\n'
            'origin = "Human 2030-01-01"\nsummary = "Fixture expectation"\n', encoding='utf-8',
        )
        expectations.chmod(0o600)
        with closing(open_db()):
            pass
        data = audit()
        with patch('opena2a.strategy.open_db_readonly', wraps=open_db_readonly) as read_db:
            report = self.tool('strategy_check')
        read_db.assert_called_once_with(None)
        self.assertTrue(report['configured'])
        self.assertEqual(report['results'][0]['id'], 'fixture-dispatch')
        self.assertEqual(report, {**data['expectations'], 'rule_lifecycle': data['rule_lifecycle']})
        self.assertFalse((self.data / 'strategy').exists())

    def test_rejects_invalid_reservations_and_read_only_tool_arguments(self):
        cases = [
            ('recommend', {'role': 'worker', 'task': 'implement', 'include_reservations': value})
            for value in (1, 'false', None)
        ]
        cases += [('quota_usage', {'days': value}) for value in (0, 366, True)]
        cases += [('models_cost', {'months': value}) for value in (0, 25, True)]
        cases += [('models_cost', {'prices_path': 'fixture.toml'}), ('strategy_check', {'extra': True})]
        for name, arguments in cases:
            with self.subTest(name=name, arguments=arguments):
                self.assertEqual(self.tool_reply(name, **arguments)['error']['code'], -32602)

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

    def test_capabilities_list_filters_sanitizes_and_degrades_gracefully(self):
        with patch('opena2a.mcp_server._resolve_capvault', return_value=None):
            self.assertEqual(self.tool('capabilities_list'), {'available': False, 'capabilities': []})

        fake_addr = 'fixture' + '@' + 'corp.invalid'
        fake_payload = {
            'schema_version': 1,
            'updated_at': '2030-01-01T00:00:00Z',
            'vault_file': '/private/local/capabilities.enc.yaml',
            'capabilities': {
                'deepseek_baiyao_primary': {
                    'name': 'Company DeepSeek',
                    'scope': 'company-baiyao',
                    'category': 'llm_api',
                    'sync_magpie': True,
                    'purpose': f'Owner contact {fake_addr}',
                    'secret': 'ENC[AES256_GCM,should_never_leak]',
                    'nested': {'api_key': 'bad', 'contact': fake_addr, 'tags': ['ok', 'ENC[AES256_GCM,drop]']},
                    'source_doc': 'private.md',
                    'has_secret': True,
                },
                'huggingface_personal': {
                    'name': 'HuggingFace',
                    'scope': 'personal',
                    'category': 'tool',
                    'sync_magpie': False,
                    'purpose': 'Datasets',
                    'has_secret': True,
                },
            },
        }
        fake_proc = subprocess.CompletedProcess(['capvault', 'catalog'], 0, json.dumps(fake_payload), '')
        with (patch('opena2a.mcp_server._resolve_capvault', return_value='/usr/bin/capvault'),
              patch('subprocess.run', return_value=fake_proc)):
            res = self.tool('capabilities_list', scope='company-baiyao')
        self.assertTrue(res['available'])
        self.assertEqual(len(res['capabilities']), 1)
        item = res['capabilities'][0]
        self.assertEqual(item['id'], 'deepseek_baiyao_primary')
        self.assertEqual(item['magpie_id'], 'deepseek-baiyao-primary')
        self.assertNotIn('secret', item)
        self.assertNotIn('source_doc', item)
        self.assertNotIn('vault_file', res)
        self.assertNotIn(fake_addr, json.dumps(res))
        self.assertIn('<email>', item['purpose'])
        self.assertEqual(item['nested'], {'contact': '<email>', 'tags': ['ok']})
        self.assertEqual(self.tool_reply('capabilities_list', category='invalid')['error']['code'], -32602)
        self.assertEqual(self.tool_reply('capabilities_list', extra=True)['error']['code'], -32602)


if __name__ == '__main__':
    unittest.main()
