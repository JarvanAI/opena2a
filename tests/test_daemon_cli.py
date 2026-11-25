from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.store import open_db

NOW = '2031-05-01T12:00:00Z'


class DaemonCliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.data = self.root / 'data'
        self.config = self.root / 'config'
        self.config.mkdir()
        self.enterContext(patch.dict(os.environ, {'OPENA2A_DATA_DIR': str(self.data),
                                                'OPENA2A_CONFIG_DIR': str(self.config)}))

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(['daemon', *args])
        return code, out.getvalue(), err.getvalue()

    def test_once_and_health_keep_modes_distinct(self):
        code, output, err = self.invoke('--health', '--json')
        self.assertEqual((code, err), (1, ''))
        self.assertEqual(json.loads(output)['status'], 'not_started')
        self.assertFalse(self.data.exists())
        from opena2a.daemon.orca import RuntimeSnapshot
        with (patch('opena2a.daemon.service.observe_runtime', return_value=RuntimeSnapshot()),
              patch('opena2a.daemon.service.collect_quota', side_effect=AssertionError('no configured accounts'))):
            code, output, err = self.invoke('--once', '--dry-run')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(output)['mode'], 'once')
        code, output, err = self.invoke('--health', '--json')
        self.assertEqual((code, err), (1, ''))
        self.assertEqual(json.loads(output)['status'], 'once')

    def test_daemon_ack_updates_only_matching_receipt(self):
        first, second = ('receipt_' + char * 32 for char in ('a', 'b'))
        with closing(open_db()) as conn, conn:
            conn.execute("""
                INSERT INTO daemon_events(id, fingerprint, code, severity, scope, scope_key, evidence, first_at, last_at)
                VALUES('evt_fixture', 'fixture', 'idle', 'rootorc', 'session', 'fixture', 'fixture', ?, ?)
            """, (NOW, NOW))
            for recipient, receipt in (('1' * 64, first), ('2' * 64, second)):
                conn.execute("INSERT INTO daemon_deliveries(event_id, recipient_key, receipt_id) VALUES('evt_fixture', ?, ?)",
                             (recipient, receipt))
        code, original, err = self.invoke('--ack', first)
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(self.invoke('--ack', first), (code, original, err))
        self.assertEqual(self.invoke('--ack', 'receipt_' + 'f' * 32)[0], 1)
        with closing(open_db()) as conn:
            values = dict(conn.execute('SELECT receipt_id, ack_at FROM daemon_deliveries'))
        self.assertIsNotNone(values[first])
        self.assertIsNone(values[second])

    def test_summary_accepts_explicit_config_and_uses_its_human_channel(self):
        from opena2a.daemon.delivery import HumanChannel

        config = self.root / 'summary.toml'
        config.write_text('human_channel = "auto"\n', encoding='utf-8')
        config.chmod(0o600)
        summary = {'type': 'daily_summary', 'day': '2031-05-01', 'at': NOW,
                   'automatic_completed': 1, 'ongoing_failures': 2, 'human_required': 3}
        channel = HumanChannel(self.data, mode='file')
        self.assertEqual(channel.summary(summary), 'recorded')

        with patch('opena2a.cli_daemon.HumanChannel', wraps=HumanChannel) as make_channel:
            code, output, err = self.invoke('--summary', '--json', '--config', str(config))
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(output), summary)
        make_channel.assert_called_once_with(self.data, mode='auto')

    def test_once_smoke_with_synthetic_runtime_and_external_sources(self):
        from opena2a.daemon import orca, service
        from opena2a.quota.collect import SOURCES
        from test_daemon_orca import SyntheticRuntime
        fixture = Path(__file__).parent / 'fixtures' / 'quota'
        at = '2026-09-09T10:00:00Z'
        codex = self.root / 'synthetic-codex'
        profile = codex / 'accounts' / 'profiles' / 'fixture-codex'
        profile.mkdir(parents=True)
        (codex / 'accounts' / 'current_profile').write_text('fixture-codex', encoding='utf-8')
        (profile / 'usage.json').write_text((fixture / 'codex-auth-usage.json').read_text(encoding='utf-8')
                                          .replace('2026-09-09T10:00:00+08:00', at), encoding='utf-8')
        (codex / 'sessions').mkdir()
        (codex / 'sessions' / 'synthetic.jsonl').write_bytes((fixture / 'codex-session-new.jsonl').read_bytes())
        (self.config / 'accounts.toml').write_text("""
[[account]]
id = "<codex-a>"
agent = "codex"
plan = "plus"
codex_profile = "fixture-codex"

[[account]]
id = "<agy-a>"
agent = "antigravity"
agy_account = "fixture-agy-a"

[[account]]
id = "<grok-a>"
agent = "grok"
grok_account = "fixture-grok-id"
""", encoding='utf-8')
        config = self.root / 'daemon-fixture.toml'
        config.write_text('human_channel = "file"\n[[recipients]]\nname = "fixture-rootorc"\nmailbox = "run:run-1"\n', encoding='utf-8')
        config.chmod(0o600)
        runtime = SyntheticRuntime()
        runtime.terminals[-1]['lastOutputAt'] = '2026-09-09T12:00:00Z'
        quota_calls = []

        def command(argv, *, timeout):
            if argv[1:] == ['account', 'list', '--json']:
                quota_calls.append('orca')
                return (fixture / 'orca-account-list.json').read_text(encoding='utf-8')
            if argv[0] == 'grok-switch':
                self.assertEqual(argv, ['grok-switch', 'list', '--json', '--offline'])
                quota_calls.append('grok-switch')
                return '{"activeAccountId":"fixture-grok-id"}'
            if argv[0] == 'agy-auth':
                self.assertEqual(argv, ['agy-auth', 'usage', '--all', '--json'])
                quota_calls.append('agy-auth')
                return (fixture / 'agy-auth-usage.json').read_text(encoding='utf-8')
            if argv[0] == '/fixture/orca-ide':
                return runtime(argv, timeout=timeout)
            self.fail('unexpected external command')

        def serve(**kwargs):
            return service.serve(**kwargs, clock=lambda: at, runner=command)

        with (patch.dict(os.environ, {'CODEX_HOME': str(codex)}),
              patch.object(orca, 'resolve_orca', return_value='/fixture/orca-ide'),
              patch('opena2a.quota.collect.resolve_orca', return_value='/fixture/orca-ide'),
              patch('opena2a.cli_daemon.serve', side_effect=serve)):
            code, out, err = self.invoke('--once', '--dry-run', '--config', str(config))
        self.assertEqual((code, err), (0, ''))
        payload = json.loads(out)
        self.assertEqual(set(payload['source_costs']), set(SOURCES))
        self.assertEqual({name: row['status'] for name, row in payload['source_costs'].items()},
                         dict.fromkeys(SOURCES, 'ok'))
        self.assertEqual(quota_calls, ['agy-auth', 'grok-switch', 'orca'])
        self.assertEqual(payload['source_costs']['agy-auth']['network_calls'], 1)
        self.assertEqual(payload['source_costs']['grok-switch']['network_calls'], 0)
        self.assertEqual(payload['event_count'], 1)
        self.assertEqual(payload['delivery'], ['simulated_mail'])
        self.assertTrue((self.data / 'daemon-health.json').is_file())
        self.assertFalse((self.data / 'human-alerts.jsonl').exists())
        self.assertNotIn('fixture-rootorc', out)
        self.assertNotIn('run-1', out)

    def test_unit_limits_restarts_and_skips_config_errors(self):
        unit = Path(__file__).resolve().parents[1] / 'opena2a/data/systemd/opena2a.service'
        sections = {section.split(']', 1)[0]: section.splitlines()[1:]
                    for section in unit.read_text(encoding='utf-8').split('[') if section}
        self.assertIn('Restart=on-failure', sections['Service'])
        self.assertIn('RestartSec=60', sections['Service'])
        self.assertIn('RestartPreventExitStatus=2', sections['Service'])
        self.assertIn('StartLimitIntervalSec=600', sections['Unit'])
        self.assertIn('StartLimitBurst=5', sections['Unit'])

    def test_daemon_health_and_unit_use_sanitized_environment(self):
        from opena2a.daemon.service import health
        from opena2a.runner import resolve_orca
        unit = Path(__file__).resolve().parents[1] / 'opena2a/data/systemd/opena2a.service'
        source = unit.read_text(encoding='utf-8')
        for directive in ('Type=simple', 'ExecStart=%h/.local/bin/opena2a daemon', 'Restart=on-failure',
                          'UMask=0077', 'KillMode=control-group'):
            self.assertIn(directive, source)
        for sensitive in ('ORCA_TERMINAL_HANDLE', 'ORCA_CLI_COMMAND', '/home/', 'fixture@example.com'):
            self.assertNotIn(sensitive, source)
        target = self.root / '.config/orca/cli/bin/orca-ide'
        if os.name == 'nt':
            target = target.with_suffix('.exe')
        target.parent.mkdir(parents=True)
        target.touch(mode=0o700)
        with patch.dict(os.environ, {'HOME': str(self.root), 'USERPROFILE': str(self.root), 'PATH': ''}, clear=True):
            self.assertEqual(os.path.normcase(resolve_orca() or ''), os.path.normcase(str(target)))
        self.data.mkdir()
        (self.data / 'daemon-health.json').write_text(json.dumps({
            'mode': 'continuous', 'last_iteration_at': NOW, 'unexpected': 'fixture@example.com',
            'sources': {'orca': {'at': NOW, 'status': 'fixture@example.com'}},
            'degraded': ['registry_unconfigured', 'fixture@example.com'],
        }), encoding='utf-8')
        status, payload = health(self.data, now='2031-05-01T12:02:59Z')
        self.assertEqual(status, 0)
        self.assertEqual(payload['sources']['orca']['status'], 'unknown')
        self.assertNotIn('fixture@example.com', repr(payload))
        self.assertEqual(health(self.data, now='2031-05-01T12:03:01Z')[0], 1)
