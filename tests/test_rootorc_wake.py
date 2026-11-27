"""Verify D43 using a synthetic terminal and a real readiness/receipt path."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from opena2a.daemon.delivery import HumanChannel, OrcaTransport
from opena2a.daemon.orca import Endpoint, RegistryConfig, RuntimeSnapshot, Session, _key
from opena2a.daemon.service import DaemonConfig, DaemonRules, run_cycle
from opena2a.ops.operation_plan import OperationPlans, PlanError
from opena2a.ops.rootorc_handoff import RootorcHost, backup_title, notify_backup
from opena2a.quota.forecast import load_quota_rules
from opena2a.runner import CommandError
from opena2a.store import open_db
from test_rootorc_backup import CLAUDE, FIVE_HOURS, NOW


class WakeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = OperationPlans(self.root / 'rootorc-backup', clock=lambda: NOW)
        self.identity = ['fixture-authority', 'fixture-profile', 'fixture-rootorc']
        self.spec = {'runtime': 'fixture-runtime', 'workspace': 'worktree-fixture', 'worktree': str(self.root),
                     'handle': 'term_source', 'incarnation': 'inc-source', 'registry': self.identity,
                     'account': CLAUDE.id}
        self.plan = self.store.create(self.spec)
        self.host = object.__new__(RootorcHost)
        self.host.config = DaemonConfig()
        self.host.reader = Mock()
        self.reader = self.host.reader.return_value
        self.reader.capabilities = {'terminal.prompt-delivery.v1'}
        self.endpoint = Endpoint('term_backup', 'inc-backup', self.spec['workspace'], str(self.root),
                                 'codex', True, True, False, 'default', (), NOW)
        self.row = {'title': backup_title(self.plan), 'leafId': 'fixture-leaf', 'tabId': 'fixture-tab'}
        self.host.endpoint = Mock(return_value=(self.row, self.endpoint))
        self.host.operator = Mock(return_value=(tuple(self.identity), 'term_operator', 'inc-op', (2, 3)))
        self.host.registry_identity = Mock(return_value=None)
        self.host._backup_process = Mock()
        self.host.takeover_source = Mock(return_value='exhausted')
        self.store.authorize(self.plan, self.host, pid=3)
        with self.store.locked(self.plan) as record:
            record.update(phase='handoff_ready', replacement=self.endpoint.handle,
                          launch_incarnation=self.endpoint.incarnation,
                          backup_incarnation=self.endpoint.incarnation, route={'agent': 'codex'})
            self.store.save(record)
        self.tail = ['›']
        self.draft = ''
        self.state = 'idle'
        self.block_send = False
        self.reader.query.side_effect = self.query

    def query(self, service, action, *args, **kwargs):
        if (service, action) == ('orchestration', 'worker-list'):
            return {'workers': [], 'scope': {'source': 'all'}, 'page': {'hasMore': False, 'nextCursor': None}}
        if (service, action) == ('orchestration', 'run-list'):
            return {'runs': [], 'nextCursor': None}
        if (service, action) == ('agent', 'list'):
            return {'truncated': False, 'agents': [{'kind': 'terminal', 'state': self.state,
                     'worktreeId': self.endpoint.workspace, 'paneKey': 'fixture-tab:fixture-leaf'}]}
        if (service, action) == ('terminal', 'read'):
            return {'terminal': {'handle': self.endpoint.handle, 'source': 'screen', 'status': 'running',
                                 'truncated': False, 'draft': self.draft, 'tail': self.tail}}
        if (service, action) == ('terminal', 'send'):
            if self.block_send:
                raise CommandError('agent_prompt_blocked')
            return {'send': {'accepted': True, 'prompt': {'provider': 'structured',
                                                        'processIncarnation': self.endpoint.incarnation}}}
        raise AssertionError((service, action, args))

    def writes(self):
        return [call.args for call in self.reader.query.call_args_list if call.args[1] == 'send']

    def test_only_plan_owned_idle_empty_prompt_gets_one_command(self):
        notify_backup(self.store, self.plan, self.host)
        notify_backup(self.store, self.plan, self.host)
        record = self.store.read(self.plan)
        self.assertEqual((record['activation_notice'], record['takeover_due']), ('submitted', True))
        sent, = self.writes()
        self.assertEqual(sent[:4], ('terminal', 'send', '--terminal', 'term_backup'))
        self.assertEqual(sent[5], f'opena2a rootorc takeover --plan-id {self.plan} --prepare')

    def test_manual_takeover_binding_cannot_be_used_by_daemon_wake(self):
        with self.store.locked(self.plan) as record:
            record['manual_takeover'] = True
            self.store.save(record)
        with self.assertRaisesRegex(PlanError, 'replacement_unverified'):
            self.host.wake_backup(record, approve=lambda: None)
        notify_backup(self.store, self.plan, self.host)
        self.assertEqual(self.writes(), [])

    def test_unready_or_changed_endpoint_goes_to_human_without_input(self):
        cases = (
            ('title', lambda: self.row.update(title='different-tab')),
            ('draft', lambda: setattr(self, 'draft', 'fixture draft')),
            ('busy', lambda: setattr(self, 'state', 'working')),
            ('trust', lambda: setattr(self, 'tail', ['Do you trust the files in this folder?', '›'])),
            ('registered', lambda: setattr(self.host.registry_identity, 'return_value', self.identity)),
        )
        for name, change in cases:
            with self.subTest(name=name):
                self.row['title'] = backup_title(self.plan)
                self.draft, self.tail, self.state = '', ['›'], 'idle'
                self.host.registry_identity.return_value = None
                with self.store.locked(self.plan) as record:
                    record.pop('activation_notice', None)
                    self.store.save(record)
                change()
                notify_backup(self.store, self.plan, self.host)
                self.assertEqual(self.store.read(self.plan)['activation_notice'], 'human')
                self.assertTrue(self.store.read(self.plan)['takeover_due'])
        self.assertEqual(self.writes(), [])

    def test_blocked_prompt_is_never_retried_and_due_reaches_human_same_cycle(self):
        self.block_send = True
        cfg = RegistryConfig({'fixture': True}, 'local', self.spec['runtime'], b'x' * 32)
        scope = '1' * 64
        owner = _key(cfg.secret, 'recipient', *self.identity)
        session = Session(_key(cfg.secret, cfg.runtime_id, 'terminal', 'term_source', 'inc-source'),
                          'claude', owner=owner, scope=scope, session_ref={'terminal_handle': 'term_source'})
        snapshot = RuntimeSnapshot('active', True, scope, (session,), registry_config=cfg,
                                   runtime_id=cfg.runtime_id, routing_ready=True)
        other = self.store.create(dict(self.spec, runtime='other-fixture'))
        with self.store.locked(other) as record:
            record.update(phase='transfer_pending', handoff_missing=True, takeover_due=True)
            self.store.save(record)
        channel = HumanChannel(self.root, mode='file')
        transport = OrcaTransport(snapshot, channel, budget=0)
        rows = [replace(FIVE_HOURS, used_percent=100)]
        with (closing(open_db(self.root / 'fixture.sqlite')) as conn,
              patch('opena2a.daemon.service.observe_runtime', return_value=snapshot),
              patch('opena2a.daemon.service.latest_quota', return_value=rows),
              patch('opena2a.ops.rootorc_handoff.load_accounts', return_value=[CLAUDE]),
              patch('opena2a.ops.rootorc_handoff.RootorcHost', return_value=self.host)):
            run_cycle(conn, root=self.root, registry=cfg, accounts=[], rules=DaemonRules(),
                      quota_rules=load_quota_rules(), now=NOW, transport=transport, runner=Mock())
            self.assertEqual({row[0] for row in conn.execute('SELECT code FROM daemon_events')},
                             {'rootorc_backup_ready', 'rootorc_takeover_due'})
            self.assertIn('rootorc_takeover_due', channel.path.read_text(encoding='utf-8'))
        notify_backup(self.store, self.plan, self.host)
        self.assertEqual(self.store.read(self.plan)['activation_notice'], 'human')
        self.assertEqual(len(self.writes()), 1)
