"""Exercise handoff and D41 transfers against synthetic on-host evidence."""

from contextlib import closing, redirect_stdout
from datetime import timedelta
from io import StringIO
import json
import os
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import sys
import unittest
from unittest.mock import patch

from opena2a.daemon.service import DaemonConfig
from opena2a.ops.coordination import CoordinationError, registry_record
from opena2a.ops.operation_plan import OperationPlans, PlanError
from opena2a.ops.rootorc_handoff import (
    RootorcHost, backup_title, prepare_takeover, read_takeover, record_handoff, take_over,
)
from opena2a.runner import CommandError
from opena2a.sessions.relocation import project_dir
from opena2a.timeutil import utc_now
from test_rootorc_backup import NOW
from test_rootorc_bind import seed_coordinator

RUNTIME = 'fixture-runtime'
RUN = 'run-fixture'
SID = '00000000-0000-4000-8000-000000000004'
IDENTITY = ['fixture-authority', 'fixture-profile', 'fixture-rootorc']
APPROVED = ('--approved-by', 'human', '--asked-at', NOW)


@unittest.skipUnless(sys.platform == 'linux', 'Linux host process evidence')
class TakeoverTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.worktree = self.root / 'worktree'
        self.worktree.mkdir()
        self.proc = self.root / 'proc'
        self.proc.mkdir()
        self.store = OperationPlans(self.root / 'rootorc-backup', clock=lambda: NOW)
        config = self.root / '.claude'
        config.mkdir(mode=0o700)
        project = project_dir(config, self.worktree)
        project.mkdir(parents=True)
        self.source = project / (SID + '.jsonl')
        self.write_dialogue()
        self.accounts = self.root / 'accounts.toml'
        self.accounts.write_text('[[account]]\nid = "<claude-test>"\nagent = "claude"\ntracked = true\n', encoding='utf-8')
        profile = self.root / '.codex' / 'accounts'
        profile.mkdir(parents=True)
        (profile / 'current_profile').write_text('fixture-codex\n', encoding='utf-8')
        self.spec = {'runtime': RUNTIME, 'run': RUN, 'registry': IDENTITY,
                     'handle': 'term_source', 'incarnation': 'inc-source', 'workspace': 'fixture-worktree',
                     'worktree': str(self.worktree), 'session': SID, 'config': str(config), 'account': '<claude-test>'}
        self.plan = self.store.create(self.spec)
        self.rows = {}
        self.make_terminal('source', 'claude', 100, 'Source')
        self.make_terminal('backup', 'codex', 200, backup_title(self.plan))
        self.registry = dict(zip(('authority_id', 'profile_id', 'agent_name'), IDENTITY),
                             view='current-diagnostic', brand='claude', role='rootorc',
                             binding_diagnostics=self.diagnostics('source', execution_host='fixture-host-key'))
        self.run_state = {'id': RUN, 'coordinator_handle': 'term_source', 'consumer_generation': 4}
        self.tasks = [{'id': 'task-fixture'}]
        self.dispatches = [{'dispatchId': 'dispatch-fixture', 'agentTerminalHandle': 'term_worker'}]
        self.writes = []
        self.registry_fails = False
        self.run_lost = False
        self.quota_used = 100
        self.reader = SimpleNamespace(query=self.query, run=self.run_cli, runtime_id=RUNTIME,
                                      local_accounts=self.local_accounts, capabilities=set())
        self.bindings = self.root / 'bindings.json'
        self.set_memberships(RUN)
        directory = dict(schema_version=1, ao_cli='fake-ao', current_host_id='fixture-host',
                         bindings_file=str(self.bindings), sources=[
                             dict(authority_id=IDENTITY[0], profile_id=IDENTITY[1], db=None,
                                  host_map={'fixture-host-key': 'fixture-host'}, local_only=True)])
        with patch('opena2a.ops.agy_switch_host.load_daemon_config',
                   return_value=DaemonConfig(directory=directory, runtime_id=RUNTIME)):
            self.host = RootorcHost(proc=self.proc, runner=self.run_cli, home=self.root, account_path=self.accounts)
        self.enterContext(patch.object(self.host, 'reader', return_value=self.reader))
        self.enterContext(patch.object(self.host, 'operator', side_effect=lambda pid, _runtime: (
            (tuple(IDENTITY), 'term_source', 'inc-source', (100, 100)) if pid == 102 else None)))
        self.store.authorize(self.plan, self.host, pid=102)
        with self.store.locked(self.plan) as record:
            record.update(phase='handoff_ready', replacement='term_backup', backup_incarnation='inc-backup',
                          launch_incarnation='inc-backup', route={'agent': 'codex', 'cli_model': 'gpt-6.2-astra',
                                                                 'profile': 'fixture-codex'})
            self.store.save(record)

    def set_memberships(self, *run_ids):
        keys = [dict(source='orca', session_ref=RUNTIME, run_id=run) for run in run_ids]
        self.bindings.write_text(json.dumps(dict(
            schema_version=1, projects=[dict(project_id='fixture', name='Fixture')],
            runs=[dict(key, project_id='fixture', title='Fixture', origin_ref='fixture') for key in keys],
            tasks=[], assignments=[dict(agent={k: v for k, v in zip(
                ('authority_id', 'profile_id', 'agent_name'), IDENTITY)},
                project_id='fixture', run=key, task_id=None, worktree_path=str(self.worktree),
                origin_ref='fixture') for key in keys])), encoding='utf-8')

    def write_dialogue(self, anchor=True):
        lines = [('fixture-old', 'Synthetic earlier context')]
        if anchor:
            lines.append(('fixture-anchor', 'Synthetic checkpoint'))
        lines.append(('fixture-followup', 'Synthetic public continuation after the checkpoint'))
        self.source.write_text(''.join(json.dumps({'sessionId': SID, 'uuid': turn_id, 'type': 'user',
                                                   'message': {'content': text}}) + '\n' for turn_id, text in lines), encoding='utf-8')

    def make_terminal(self, name, agent, shell, title):
        handle = 'term_' + name
        row = self.rows[handle] = {'handle': handle, 'title': title, 'tabId': 'tab-' + name,
            'leafId': 'leaf-' + name, 'incarnationId': 'inc-' + name, 'rootProcessId': shell,
            'ptyId': 'pty-' + name, 'worktreeId': 'fixture-worktree', 'worktreePath': str(self.worktree),
            'agentIdentity': agent, 'agentWait': None, 'writable': True, 'connected': True, 'orphaned': False}
        for pid, parent, name in ((shell, 0, 'shell'), (shell + 1, shell, agent), (shell + 2, shell + 1, 'opena2a')):
            folder = self.proc / str(pid)
            folder.mkdir()
            fields = ['S', str(parent), str(pid), str(shell), str(shell + 5), str(shell + 2), *(['0'] * 13), str(pid)]
            (folder / 'stat').write_text(f"{pid} ({name}) {' '.join(fields)}\n", encoding='utf-8')
            env = {'ORCA_TERMINAL_HANDLE': handle, 'ORCA_PANE_KEY': row['tabId'] + ':' + row['leafId']}
            (folder / 'environ').write_bytes(b'\0'.join(f'{key}={value}'.encode() for key, value in env.items()))
            (folder / 'cmdline').write_bytes(f'{name}\0--model\0gpt-6.2-astra\0'.encode())

    def diagnostics(self, terminal, *, execution_host=None):
        row = self.rows['term_' + terminal]
        binding = {key: row[key] for key in ('incarnationId', 'tabId', 'leafId', 'worktreeId', 'worktreePath')}
        binding.update(terminalHandle=row['handle'], runtimeId=RUNTIME)
        if execution_host:
            binding['executionHostId'] = execution_host
        return binding

    def query(self, service, action, *args, **kwargs):
        if (service, action) == ('terminal', 'list'):
            return {'terminals': list(self.rows.values()), 'truncated': False}
        if (service, action) == ('terminal', 'show'):
            return {'terminal': self.rows[args[1]]}
        if (service, action) == ('orchestration', 'worker-list'):
            return {'scope': {'source': 'all'}, 'workers': self.dispatches,
                    'page': {'hasMore': False, 'nextCursor': None}}
        if (service, action) == ('orchestration', 'run-show'):
            return {'run': dict(self.run_state)}
        if (service, action) == ('orchestration', 'run-use'):
            self.writes.append((service, action, args))
            self.run_state.update(coordinator_handle=args[3], consumer_generation=self.run_state['consumer_generation'] + 1)
            if self.run_lost:
                raise CommandError('timeout')
            return {}
        raise AssertionError((service, action, args))

    def local_accounts(self):
        now = utc_now()
        window = {'usedPercent': self.quota_used, 'resetsAt': int((now + timedelta(hours=1)).timestamp() * 1000)}
        return {'claude': {'accounts': [], 'activeAccountId': None},
                'rateLimits': {'claude': {'status': 'ok', 'updatedAt': int(now.timestamp() * 1000),
                    'session': window, 'weekly': window, 'usageMetadata': {'authProvenance': 'system'}}}}

    def run_cli(self, command, *, timeout):
        if command[-1] == 'list':
            return json.dumps({'view': 'current-diagnostic', 'agents': [self.registry]})
        if 'show' in command:
            return json.dumps(self.registry)
        if 'observe' in command:
            self.writes.append(('registry', 'observe'))
            if self.registry_fails:
                raise CommandError('timeout')
            observed = json.loads(Path(command[-1]).read_text(encoding='utf-8'))
            self.registry = dict(self.registry, **observed)
            return json.dumps({'result': 'REGISTERED', 'readBackVerified': True})
        raise AssertionError(command)

    def envelope(self):
        folder = self.root / 'private-handoff'
        folder.mkdir(mode=0o700)
        path = folder / 'envelope.json'
        path.write_text(json.dumps({'protocol': 'A2A-Handoff-v1', 'summary': 'Synthetic handoff'}), encoding='utf-8')
        path.chmod(0o600)
        return path

    def pages(self, receipt):
        offset, chunks = 0, []
        while offset < receipt['characters']:
            page = read_takeover(self.store, self.plan, self.host, pid=202, digest=receipt['digest'],
                                 offset=offset, limit=17)
            offset = page['next_offset']
            chunks.append(page['text'])
        return ''.join(chunks)

    def prepared(self):
        receipt = prepare_takeover(self.store, self.plan, self.host, pid=202)
        self.pages(receipt)
        return receipt

    def test_complete_handoff_uses_exact_anchor_and_preserves_run_tasks_and_name(self):
        file = self.envelope()
        self.assertEqual(record_handoff(self.store, self.plan, self.host, pid=102, envelope=file,
                                       anchor='fixture-anchor'), 'handoff_recorded')
        receipt = prepare_takeover(self.store, self.plan, self.host, pid=202)
        self.assertFalse(receipt['handoff_missing'])
        with self.assertRaisesRegex(PlanError, 'handoff_cursor_invalid'):
            read_takeover(self.store, self.plan, self.host, pid=202, digest=receipt['digest'], offset=1, limit=1)
        with self.assertRaisesRegex(PlanError, 'handoff_digest_changed'):
            read_takeover(self.store, self.plan, self.host, pid=202, digest='wrong', offset=0, limit=1)
        body = self.pages(receipt)
        self.assertIn('Synthetic handoff', body)
        self.assertIn('Synthetic public continuation', body)
        self.assertNotIn('Synthetic earlier context', body)
        self.assertEqual((self.store.root / (self.plan + '.dialogue')).stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(take_over(self.store, self.plan, self.host, pid=202), 'taken_over')
        self.assertEqual([write[:2] for write in self.writes], [('orchestration', 'run-use'), ('registry', 'observe')])
        self.assertEqual(self.run_state, {'id': RUN, 'coordinator_handle': 'term_backup', 'consumer_generation': 5})
        self.assertEqual(self.registry['agent_name'], IDENTITY[-1])
        self.assertEqual(self.registry['role'], 'rootorc')
        self.assertEqual(self.registry['binding_diagnostics']['executionHostId'], 'fixture-host-key')
        self.assertEqual(self.tasks, [{'id': 'task-fixture'}])
        self.assertEqual(self.dispatches, [{'dispatchId': 'dispatch-fixture', 'agentTerminalHandle': 'term_worker'}])
        self.quota_used = 0
        with self.assertRaisesRegex(PlanError, 'replacement_required'):
            take_over(self.store, self.plan, self.host, pid=102)
        self.assertEqual(take_over(self.store, self.plan, self.host, pid=202), 'taken_over')
        self.assertEqual(len(self.writes), 2)

    def test_native_takeover_rebinds_sqlite_and_persists_replacement_metadata(self):
        directory = self.host.config.directory
        seed_coordinator(directory, self.root / 'registry.sqlite3', self.registry,
                         model='sonnet', branch='predecessor-branch')
        self.rows['term_backup'].update(branch='replacement-branch', effort='high')
        with self.store.locked(self.plan) as record:
            record['route'].update(model='gpt-6.2-astra', cli_model='gpt-6.2-astra-high')
            self.store.save(record)
        with patch.object(self.reader, 'run', side_effect=AssertionError('ao launched')):
            self.prepared()
            self.assertEqual(take_over(self.store, self.plan, self.host, pid=202), 'taken_over')
            bound = registry_record(directory, IDENTITY, self.reader)
            self.assertEqual(take_over(self.store, self.plan, self.host, pid=202), 'taken_over')
            self.assertEqual(registry_record(directory, IDENTITY, self.reader), bound)
        self.assertEqual([write[:2] for write in self.writes], [('orchestration', 'run-use')])
        self.assertEqual(self.run_state['coordinator_handle'], 'term_backup')
        self.assertEqual(bound['binding_diagnostics']['terminalHandle'], 'term_backup')
        self.assertEqual(bound['execution_host_id'], 'fixture-host-key')
        self.assertEqual((bound['branch'], bound['tab_title'], bound['model'], bound['effort']),
                         ('replacement-branch', self.rows['term_backup']['title'], 'gpt-6.2-astra', 'high'))

    def test_prepare_attaches_markdown_once_before_predecessor_dialogue(self):
        path = self.envelope()
        path.write_text('# Synthetic handoff\n\nContinue the task.', encoding='utf-8')
        args = ('takeover', '--plan-id', self.plan, '--prepare', '--handoff-file', str(path))
        code, receipt = self.invoke(202, *args)
        self.assertEqual((code, receipt['code'], receipt['handoff_source'], receipt['handoff_missing']),
                         (0, 'handoff_prepared', 'attached_file', False))
        self.assertFalse(self.store.read(self.plan)['handoff_missing'])
        path.unlink()
        self.assertEqual(self.invoke(202, *args), (0, receipt))
        body = self.pages(receipt)
        self.assertTrue(body.startswith('# Synthetic handoff\n\nContinue the task.\n\n'))
        self.assertIn('Synthetic public continuation', body)

    def test_prepare_validates_attachment_and_accepts_handoff_envelope(self):
        path = self.envelope()
        args = ('takeover', '--plan-id', self.plan)
        self.assertEqual(self.invoke(202, *args, '--read', '--handoff-file', str(path)),
                         (2, {'code': 'invalid_arguments'}))
        attachment = ('--prepare', '--handoff-file', str(path))
        path.chmod(0o644)
        self.assertEqual(self.invoke(202, *args, *attachment), (2, {'code': 'handoff_file_unverified'}))
        path.chmod(0o600)
        content = path.read_text(encoding='utf-8')
        for invalid in (b'  \n', b'\xff', b'{"protocol": "A2A-Handoff-v1", "summary": " "}'):
            path.write_bytes(invalid)
            self.assertEqual(self.invoke(202, *args, *attachment), (2, {'code': 'handoff_envelope_invalid'}))
        link = path.with_name('link.json')
        link.symlink_to(path)
        self.assertEqual(self.invoke(202, *args, '--prepare', '--handoff-file', str(link)),
                         (2, {'code': 'handoff_file_unverified'}))
        path.write_text(content, encoding='utf-8')
        receipt = prepare_takeover(self.store, self.plan, self.host, pid=202, handoff_file=path)
        self.assertEqual(receipt['handoff_source'], 'attached_file')
        self.assertEqual(json.loads(self.pages(receipt).split('\n\n', 1)[0]), json.loads(content))

    def test_attaching_handoff_preserves_missing_status_when_dialogue_read_fails(self):
        path = self.envelope()
        with patch.object(self.host, 'read_predecessor', side_effect=PlanError('history_unavailable')):
            receipt = prepare_takeover(self.store, self.plan, self.host, pid=202, handoff_file=path)
        self.assertTrue(receipt['handoff_missing'])
        self.assertEqual(receipt['coverage'], 'history_unavailable')
        self.assertEqual(json.loads(self.pages(receipt)), json.loads(path.read_text(encoding='utf-8')))

    def test_prepare_accepts_plain_text_starting_with_a_brace(self):
        path = self.envelope()
        path.write_text('{placeholder} is the synthetic argument.', encoding='utf-8')
        receipt = prepare_takeover(self.store, self.plan, self.host, pid=202, handoff_file=path)
        self.assertTrue(self.pages(receipt).startswith(path.read_text(encoding='utf-8') + '\n\n'))

    def test_partial_transfer_journals_both_sides_and_replays_without_rebinding_run(self):
        self.prepared()
        self.registry_fails = True
        with self.assertRaisesRegex(CommandError, 'timeout'):
            take_over(self.store, self.plan, self.host, pid=202)
        record = self.store.read(self.plan)
        self.assertEqual(record['phase'], 'transfer_pending')
        self.assertEqual(record['before_generation'], 4)
        self.assertEqual(record['transfer_recovery']['run_side'], 'replacement')
        self.assertTrue(record['transfer_recovery']['registry_matches_old'])
        self.assertEqual(record['transfer_recovery']['next_operator'], 'backup')
        self.registry_fails = False
        self.quota_used = 0
        self.assertEqual(take_over(self.store, self.plan, self.host, pid=202), 'taken_over')
        self.assertEqual([write[:2] for write in self.writes].count(('orchestration', 'run-use')), 1)

    def test_wrong_registry_brand_prevents_any_run_write(self):
        self.prepared()
        self.registry['binding_diagnostics'] = self.diagnostics('backup')
        with self.assertRaisesRegex(CoordinationError, 'registry_binding_conflict'):
            take_over(self.store, self.plan, self.host, pid=202)
        self.assertEqual(self.store.read(self.plan)['phase'], 'conflict')
        self.assertEqual(self.writes, [])

    def invoke(self, pid, *args):
        from opena2a.cli_rootorc import main

        with (patch('opena2a.cli_rootorc.RootorcHost', return_value=self.host),
              patch('opena2a.cli_rootorc.OperationPlans', return_value=self.store),
              patch('opena2a.cli_rootorc.os.getpid', return_value=pid),
              redirect_stdout(StringIO()) as output):
            result = main(args)
        return result, json.loads(output.getvalue())

    def manual_caller(self, phase='planned'):
        self.make_terminal('manual', 'antigravity', 300, 'Manually opened tab')
        (self.proc / '301' / 'cmdline').write_bytes(b'agy\0--model\0fixture-manual-model\0')
        with self.store.locked(self.plan) as record:
            record['phase'] = phase
            record.pop('backup_incarnation')
            if phase == 'planned':
                for field in ('replacement', 'launch_incarnation', 'route'):
                    record.pop(field)
            self.store.save(record)
        return ('takeover', '--plan-id', self.plan)

    def test_manual_tab_completes_planned_handoff(self):
        self.assert_manual_handoff('planned')

    def test_manual_tab_completes_launched_handoff_with_a_different_route(self):
        self.assert_manual_handoff('launched')

    def assert_manual_handoff(self, phase):
        args = self.manual_caller(phase)
        status, packet = self.invoke(302, *args, '--prepare')
        self.assertEqual((status, packet['code']), (0, 'handoff_prepared'))
        self.assertEqual(self.store.read(self.plan)['phase'], 'handoff_ready')
        self.assertEqual(self.invoke(302, *args, '--commit'), (2, {'code': 'handoff_read_required'}))
        status, page = self.invoke(302, *args, '--read', '--digest', packet['digest'])
        self.assertEqual(status, 0)
        self.assertIn('Synthetic public continuation', page['text'])
        self.assertEqual(self.invoke(302, *args, '--commit'), (0, {'code': 'taken_over'}))
        self.assertEqual(self.run_state['coordinator_handle'], 'term_manual')
        self.assertEqual(self.registry['brand'], 'antigravity')
        self.assertEqual(self.registry['binding_diagnostics']['terminalHandle'], 'term_manual')
        record = self.store.read(self.plan)
        self.assertEqual((record['phase'], record['replacement'], record['backup_incarnation'],
                          record['replacement_brand']), ('taken_over', 'term_manual', 'inc-manual', 'antigravity'))

    def test_planned_takeover_rejects_predecessor_wrong_worktree_worker_and_unknown_agent(self):
        args = self.manual_caller()
        self.assertEqual(self.invoke(102, *args, '--prepare')[1]['code'], 'replacement_required')
        row = self.rows['term_manual']
        other = self.root / 'other-worktree'
        other.mkdir()
        row['worktreePath'] = str(other)
        self.assertEqual(self.invoke(302, *args, '--prepare')[1]['code'], 'replacement_unverified')
        row['worktreePath'] = str(self.worktree)
        self.dispatches = [{'terminalState': 'active', 'resource': {'terminalHandle': 'term_manual'}}]
        self.assertEqual(self.invoke(302, *args, '--prepare')[1]['code'], 'replacement_not_independent')
        self.dispatches = []
        row['agentIdentity'] = 'fixture-unknown'
        self.assertEqual(self.invoke(302, *args, '--prepare')[1]['code'], 'replacement_unverified')
        self.assertEqual(self.writes, [])

    def test_plan_direct_commit_uses_verified_human_approval_before_exhaustion(self):
        args = (*self.manual_caller(), '--commit', '--direct')
        self.quota_used = 50
        self.assertEqual(self.invoke(302, *args)[1]['code'], 'handoff_read_required')
        for invalid in ('2031-05-01T12:00:01Z', '2031-05-01', 'invalid'):
            self.assertEqual(self.invoke(302, *args, '--approved-by', 'human', '--asked-at', invalid)[1]['code'],
                             'human_confirmation_required')
        self.assertEqual(self.invoke(999, *args, *APPROVED)[1]['code'], 'replacement_required')
        self.assertEqual(self.writes, [])
        self.assertEqual(self.invoke(302, *args, *APPROVED), (0, {'code': 'taken_over'}))
        self.assertEqual(self.store.read(self.plan)['phase'], 'taken_over')
        self.assertFalse((self.store.root / (self.plan + '.dialogue')).exists())

    def test_human_plan_prepare_before_exhaustion_keeps_conflict_checks(self):
        args = self.manual_caller()
        self.quota_used = 50
        self.assertEqual(self.invoke(302, *args, '--prepare')[1]['code'], 'claude_limit_unverified')
        status, packet = self.invoke(302, *args, '--prepare', *APPROVED)
        self.assertEqual((status, packet['code']), (0, 'handoff_prepared'))
        self.assertEqual(self.invoke(302, *args, '--read', '--digest', packet['digest'])[0], 0)
        self.assertEqual(self.invoke(302, *args, '--commit')[1]['code'], 'claude_limit_unverified')
        self.run_state['coordinator_handle'] = 'term_third_party'
        self.assertEqual(self.invoke(302, *args, '--commit', *APPROVED)[1]['code'], 'run_binding_conflict')
        self.assertEqual(self.writes, [])

    def test_plan_direct_commit_accepts_private_handoff_at_exhaustion(self):
        args = (*self.manual_caller(), '--commit', '--direct', '--handoff-file', str(self.envelope()))
        self.assertEqual(self.invoke(302, *args), (0, {'code': 'taken_over'}))
        self.assertFalse((self.store.root / (self.plan + '.dialogue')).exists())

    def test_takeover_verifies_the_caller_pane_when_the_tab_is_split(self):
        args = self.manual_caller()
        self.make_terminal('neighbor', 'codex', 400, 'Another pane')
        self.rows['term_neighbor']['tabId'] = self.rows['term_manual']['tabId']
        self.assertEqual(self.invoke(302, *args, '--commit', '--direct', *APPROVED), (0, {'code': 'taken_over'}))
        self.assertEqual(self.registry['binding_diagnostics']['leafId'], 'leaf-manual')

    def test_reconcile_remains_bound_to_the_prepared_replacement(self):
        self.prepared()
        self.make_terminal('manual', 'antigravity', 300, 'Manually opened tab')
        args = ('takeover', '--plan-id', self.plan, '--reconcile')
        self.assertEqual(self.invoke(302, *args), (2, {'code': 'replacement_required'}))
        self.assertEqual(self.invoke(202, *args)[1]['code'], 'handoff_ready')

    def test_new_caller_cannot_commit_using_previous_replacements_read_receipt(self):
        self.prepared()
        self.make_terminal('manual', 'antigravity', 300, 'Manually opened tab')
        args = ('takeover', '--plan-id', self.plan)
        self.assertEqual(self.invoke(302, *args, '--commit')[1]['code'], 'handoff_read_required')
        self.assertEqual(self.invoke(302, *args, '--commit', '--direct')[1]['code'], 'handoff_read_required')
        status, packet = self.invoke(302, *args, '--prepare')
        self.assertEqual((status, packet['code']), (0, 'handoff_prepared'))
        self.assertEqual(self.invoke(302, *args, '--commit')[1]['code'], 'handoff_read_required')
        self.assertEqual(self.invoke(302, *args, '--read', '--digest', packet['digest'])[0], 0)
        self.assertEqual(self.invoke(302, *args, '--commit'), (0, {'code': 'taken_over'}))

    def test_agent_takeover_preview_and_commit_without_live_predecessor(self):
        self.manual_caller()
        self.rows.pop('term_source')
        args = ('takeover', '--agent', IDENTITY[-1], '--commit', *APPROVED)
        self.assertEqual(self.invoke(302, *args, '--dry-run'), (0, dict(
            code='preview', agent=IDENTITY, run=RUN, from_handle='term_source', to_handle='term_manual')))
        self.assertEqual(self.writes, [])
        self.assertEqual([record['id'] for record in self.store.records()], [self.plan])
        status, view = self.invoke(302, *args)
        self.assertEqual((status, view['code'], view['agent'], view['run']), (0, 'taken_over', IDENTITY, RUN))
        record = self.store.read(view['plan_id'])
        self.assertEqual((record['phase'], record['spec']['mode'], record['spec']['brand'],
                          record['approval']['by']), ('taken_over', 'direct', 'claude', 'human'))
        self.assertEqual(self.store.read(self.plan)['superseded_by'], view['plan_id'])
        self.assertEqual(self.store.read(self.plan)['phase'], 'closed')
        self.assertEqual(self.invoke(302, 'takeover', '--agent', IDENTITY[-1], '--commit'), (0, view))
        self.assertEqual(len(self.writes), 2)

    def test_agent_takeover_dry_run_does_not_create_a_plan_directory(self):
        self.store = OperationPlans(self.root / 'fresh-backup-store', clock=lambda: NOW)
        self.make_terminal('manual', 'codex', 300, 'Manually opened tab')
        args = ('takeover', '--agent', IDENTITY[-1], '--commit', *APPROVED)
        self.assertEqual(self.invoke(302, *args, '--dry-run')[1]['code'], 'preview')
        self.assertFalse(self.store.root.exists())
        status, view = self.invoke(302, *args)
        self.assertEqual((status, view['code']), (0, 'taken_over'))
        self.assertEqual([record['id'] for record in self.store.records()], [view['plan_id']])

    def test_agent_takeover_checks_verified_rootorc_role_without_human_approval(self):
        self.manual_caller()
        with patch.object(self.host, 'operator', return_value=(tuple(IDENTITY), 'term_manual', 'inc-manual', (300, 300))):
            status, view = self.invoke(302, 'takeover', '--agent', IDENTITY[-1], '--commit')
        self.assertEqual((status, view['code']), (0, 'taken_over'))
        self.assertEqual(self.store.read(view['plan_id'])['approval']['by'], 'rootorc')

    def test_agent_takeover_compares_worktrees_by_resolved_path(self):
        self.manual_caller()
        alias = self.root / 'worktree-alias'
        alias.symlink_to(self.worktree, target_is_directory=True)
        self.registry['binding_diagnostics']['worktreePath'] = str(alias)
        status, view = self.invoke(302, 'takeover', '--agent', IDENTITY[-1], '--commit', *APPROVED)
        self.assertEqual((status, view['code']), (0, 'taken_over'))
        self.assertEqual(self.registry['binding_diagnostics']['worktreePath'], str(self.worktree))

    def test_agent_chain_handoff_recovers_half_transfer_with_returned_plan_id(self):
        self.manual_caller('launched')
        self.registry['brand'] = 'antigravity'
        self.rows['term_manual']['agentIdentity'] = 'grok'
        self.registry_fails = True
        status, view = self.invoke(302, 'takeover', '--agent', IDENTITY[-1], '--commit', *APPROVED)
        self.assertEqual((status, view['code']), (2, 'transfer_pending'))
        record = self.store.read(view['plan_id'])
        self.assertEqual((record['phase'], record['spec']['brand'], record['replacement_brand']),
                         ('transfer_pending', 'antigravity', 'grok'))
        self.assertEqual(self.store.read(self.plan)['phase'], 'launched')
        self.make_terminal('third', 'codex', 400, 'Other independent tab')
        args = ('takeover', '--plan-id', view['plan_id'])
        self.assertEqual(self.invoke(402, *args, '--commit', '--direct', *APPROVED)[1]['code'],
                         'replacement_required')
        self.assertEqual(self.invoke(302, *args, '--reconcile')[1]['recovery']['registry_side'], 'predecessor')
        self.registry_fails = False
        self.assertEqual(self.invoke(302, *args, '--commit'), (0, {'code': 'taken_over'}))
        self.assertEqual(self.registry['brand'], 'grok')
        self.assertEqual(self.store.read(self.plan)['phase'], 'closed')
        self.assertEqual(sum(write[:2] == ('orchestration', 'run-use') for write in self.writes), 1)

    def test_agent_takeover_rejects_unapproved_invalid_or_ambiguous_input(self):
        self.manual_caller()
        args = ('takeover', '--agent', IDENTITY[-1])
        for flag in ('--prepare', '--read', '--reconcile', '--rollback'):
            self.assertEqual(self.invoke(302, *args, flag, *APPROVED), (2, {'code': 'invalid_arguments'}))
        self.assertEqual(self.invoke(302, *args, '--commit')[1]['code'], 'human_confirmation_required')
        self.set_memberships(RUN, 'run-other')
        self.assertEqual(self.invoke(302, *args, '--commit', *APPROVED)[1]['code'], 'run_unverified')
        self.assertEqual(self.writes, [])

    def test_revoked_half_transfer_reconciles_and_rolls_back_only_from_original(self):
        self.prepared()
        self.registry_fails = True
        with self.assertRaises(CommandError):
            take_over(self.store, self.plan, self.host, pid=202)
        self.store.authorize(self.plan, self.host, pid=102, revoke=True)
        status, observed = self.invoke(202, 'backup', '--status', self.plan)
        self.assertEqual(status, 0)
        self.assertEqual(observed['recovery']['run_side'], 'replacement')
        self.assertNotIn('term_backup', json.dumps(observed))
        args = ('takeover', '--plan-id', self.plan)
        self.assertEqual(self.invoke(202, *args, '--commit')[1]['code'], 'approval_revoked')
        status, facts = self.invoke(102, *args, '--reconcile')
        self.assertEqual(status, 0)
        self.assertEqual(facts['recovery']['next_operator'], 'predecessor')
        self.assertEqual(self.invoke(202, *args, '--rollback')[1]['code'], 'predecessor_required')
        self.assertEqual(self.invoke(102, *args, '--rollback')[1]['code'], 'closed')
        self.assertEqual(self.run_state['coordinator_handle'], 'term_source')
        self.assertEqual(self.run_state['consumer_generation'], 6)
        self.assertEqual(self.registry['binding_diagnostics'], self.diagnostics('source', execution_host='fixture-host-key'))

    def test_lost_reply_checks_generation_before_registry_write(self):
        self.prepared()
        self.run_lost = True
        with self.assertRaisesRegex(CommandError, 'timeout'):
            take_over(self.store, self.plan, self.host, pid=202)
        self.assertEqual(self.store.read(self.plan)['phase'], 'transfer_pending')
        self.run_lost = False
        self.run_state['consumer_generation'] = 4
        with self.assertRaisesRegex(CoordinationError, 'run_binding_conflict'):
            take_over(self.store, self.plan, self.host, pid=202)
        self.assertEqual(self.store.read(self.plan)['phase'], 'conflict')
        self.assertEqual([entry[:2] for entry in self.writes], [('orchestration', 'run-use')])

    def test_preflight_read_failure_does_not_claim_transfer(self):
        self.prepared()
        run_cli = self.run_cli

        def unavailable(args, *, timeout):
            if 'show' in args:
                raise CommandError('timeout')
            return run_cli(args, timeout=timeout)

        self.reader.run = unavailable
        with self.assertRaisesRegex(CommandError, 'timeout'):
            take_over(self.store, self.plan, self.host, pid=202)
        record = self.store.read(self.plan)
        self.assertEqual(record['phase'], 'handoff_ready')
        self.assertEqual(record['transfer_recovery']['registry_side'], 'unavailable')
        self.assertEqual(self.writes, [])

    def test_third_party_run_and_worker_are_fenced(self):
        self.dispatches = [{'agentTerminalHandle': 'term_backup', 'terminalState': 'active', 'runId': 'run-ancestor'}]
        with self.assertRaisesRegex(PlanError, 'replacement_not_independent'):
            prepare_takeover(self.store, self.plan, self.host, pid=202)
        self.dispatches = []
        self.prepared()
        self.run_state['coordinator_handle'] = 'term_third_party'
        with self.assertRaisesRegex(CoordinationError, 'run_binding_conflict'):
            take_over(self.store, self.plan, self.host, pid=202)
        record = self.store.read(self.plan)
        self.assertEqual(record['phase'], 'conflict')
        self.assertEqual(record['transfer_recovery']['next_operator'], 'rootorc_or_human')
        self.assertEqual(self.writes, [])

    def test_handoff_cli_validates_permissions_envelope_and_anchor(self):
        path = self.envelope()
        args = ('handoff', '--plan-id', self.plan, '--file', str(path), '--after', 'fixture-anchor')
        self.assertEqual(self.invoke(202, *args)[1]['code'], 'predecessor_required')
        path.parent.chmod(0o755)
        self.assertEqual(self.invoke(102, *args)[1]['code'], 'handoff_file_unverified')
        path.parent.chmod(0o700)
        path.chmod(0o644)
        self.assertEqual(self.invoke(102, *args)[1]['code'], 'handoff_file_unverified')
        path.chmod(0o600)
        path.write_text('{ malformed envelope', encoding='utf-8')
        self.assertEqual(self.invoke(102, *args)[1]['code'], 'handoff_envelope_invalid')
        path.write_text(json.dumps({'protocol': 'A2A-Handoff-v1', 'summary': 'Synthetic handoff'}), encoding='utf-8')
        self.assertEqual(self.invoke(102, *args[:-1], 'bad-anchor')[1]['code'], 'handoff_anchor_unverified')
        self.assertEqual(self.invoke(102, *args)[1]['code'], 'handoff_recorded')
        _, ready = self.invoke(202, 'takeover', '--plan-id', self.plan, '--prepare')
        cache = self.store.root / (self.plan + '.dialogue')
        cache.write_text('synthetic changed digest', encoding='utf-8')
        code, result = self.invoke(202, 'takeover', '--plan-id', self.plan, '--read', '--digest', ready['digest'])
        self.assertEqual((code, result['code']), (2, 'handoff_digest_changed'))
        self.assertEqual(self.writes, [])

    def test_missing_handoff_uses_verified_anchor_and_reaches_human(self):
        from opena2a.daemon.delivery import HumanChannel, OrcaTransport, advance_delivery
        from opena2a.daemon.events import detect_events, DetectionRules
        from opena2a.daemon.orca import RegistryConfig, RuntimeSnapshot, recipients_for
        from opena2a.ops.rootorc_handoff import emit_takeover_events
        from opena2a.store import open_db

        record_handoff(self.store, self.plan, self.host, pid=102, anchor='fixture-anchor')
        receipt = prepare_takeover(self.store, self.plan, self.host, pid=202)
        self.assertTrue(receipt['handoff_missing'])
        body = self.pages(receipt)
        self.assertIn('Synthetic public continuation', body)
        self.assertNotIn('Synthetic earlier context', body)
        channel = HumanChannel(self.root, mode='file')
        registry = RegistryConfig(None, 'local', RUNTIME, b'x' * 32)
        snapshot = RuntimeSnapshot(runtime_id=RUNTIME, scope='1' * 64, registry_config=registry, routing_ready=True)
        with closing(open_db(self.root / 'events.sqlite')) as conn:
            emit_takeover_events(conn, self.store.records(), snapshot, NOW)
            from dataclasses import replace
            other_runtime = replace(snapshot, runtime_id='another-fixture', scope='2' * 64)
            self.assertEqual(detect_events(conn, other_runtime, [], now=NOW, rules=DetectionRules()), [])
            event, = detect_events(conn, snapshot, [], now=NOW, rules=DetectionRules())
            targets = recipients_for(event, snapshot, active_accounts={})
            self.assertEqual(targets, ())
            advance_delivery(conn, event, targets, now=NOW, transport=OrcaTransport(snapshot, channel, budget=0),
                             notify_only=True)
        self.assertIn('rootorc_handoff_missing', channel.path.read_text(encoding='utf-8'))
        self.assertEqual(take_over(self.store, self.plan, self.host, pid=202), 'taken_over')

    def test_bad_saved_anchor_and_ambiguous_branch_fall_back_to_dialogue_adapter(self):
        record_handoff(self.store, self.plan, self.host, pid=102, anchor='fixture-anchor')
        self.write_dialogue(anchor=False)
        # The two unlinked turns are ambiguous to the branch reader but readable by the adapter.
        receipt = prepare_takeover(self.store, self.plan, self.host, pid=202)
        self.assertTrue(receipt['handoff_missing'])
        self.assertEqual(receipt['coverage'], 'adapter_current_segment')
        self.assertIn('Synthetic earlier context', self.pages(receipt))
        self.assertEqual(take_over(self.store, self.plan, self.host, pid=202), 'taken_over')

    def test_reset_after_completed_takeover_keeps_owner_and_marks_event_complete(self):
        from opena2a.daemon.events import event_view
        from opena2a.daemon.orca import RegistryConfig, RuntimeSnapshot, Session, _key
        from opena2a.ops.rootorc_handoff import poll_backups
        from opena2a.quota.forecast import load_quota_rules
        from opena2a.store import open_db

        self.prepared()
        self.assertEqual(take_over(self.store, self.plan, self.host, pid=202), 'taken_over')
        self.quota_used = 0
        registry = RegistryConfig({'fixture': True}, 'local', RUNTIME, b'x' * 32)
        owner = _key(registry.secret, 'recipient', *IDENTITY)
        scope = '1' * 64
        session = Session('2' * 64, 'codex', owner=owner, scope=scope, session_ref={'terminal_handle': 'term_backup'})
        snapshot = RuntimeSnapshot('active', True, scope, (session,), registry_config=registry,
                                   runtime_id=RUNTIME, routing_ready=True)
        with closing(open_db(self.root / 'events.sqlite')) as conn:
            poll_backups(conn, root=self.root, snapshot=snapshot, rows=[], quota_rules=load_quota_rules(),
                         now=NOW, runner=self.run_cli)
            event_id, = conn.execute("SELECT id FROM daemon_events WHERE code = 'rootorc_takeover_complete'").fetchone()
            complete = event_view(conn, event_id)
            self.assertIsNone(complete['playbook'])
            self.assertEqual(complete['terminal_handle'], 'term_backup')
        self.assertEqual(self.run_state['coordinator_handle'], 'term_backup')
        self.assertEqual(len(self.writes), 2)

    def test_absent_history_allows_g1_takeover(self):
        self.source.unlink()
        receipt = self.prepared()
        self.assertEqual(receipt['coverage'], 'history_unavailable')
        self.assertEqual(receipt['characters'], 0)
        self.assertTrue(receipt['handoff_missing'])
        self.assertEqual(take_over(self.store, self.plan, self.host, pid=202), 'taken_over')

    def test_builtin_branch_reader_preserves_correction_and_folds_duplicate_report(self):
        notification = ('<task-notification><task-id>fixture-task</task-id>'
                        '<tool-use-id>fixture-tool</tool-use-id><summary>Synthetic report</summary>'
                        '</task-notification>')
        rows = [
            ('root', None, 'user', 'Synthetic initial request'),
            ('old', 'root', 'assistant', 'Synthetic abandoned reply'),
            ('correction', 'old', 'user', 'Synthetic human correction'),
            ('new', 'root', 'assistant', 'Synthetic selected reply'),
            ('report', 'new', 'user', notification),
            ('copy', 'report', 'user', notification),
        ]
        records = [dict(type=role, uuid=uid, parentUuid=parent, message={'content': body},
                        **({'origin': {'kind': 'human'}} if uid == 'correction' else {}))
                   for uid, parent, role, body in rows]
        records.append({'type': 'last-prompt', 'leafUuid': 'copy'})
        self.source.write_text(''.join(json.dumps(row) + '\n' for row in records), encoding='utf-8')
        receipt = self.prepared()
        body = self.pages(receipt)
        # Partial coverage flags the unverified branch provenance despite preserving the correction.
        self.assertEqual(receipt['coverage'], 'claude_branch_reader_partial')
        self.assertIn('[user_text; off-branch-unverified; lines=3;', body)
        self.assertLess(body.index('Synthetic human correction'), body.index('Synthetic selected reply'))
        self.assertNotIn('Synthetic abandoned reply', body)
        self.assertEqual(body.count(notification), 1)

    def test_clean_branch_reports_complete_coverage_and_allows_takeover(self):
        records = [
            dict(type='user', uuid='root', parentUuid=None, message={'content': 'Synthetic initial request'}),
            dict(type='assistant', uuid='reply', parentUuid='root', message={'content': 'Synthetic public reply'}),
        ]
        self.source.write_text(''.join(json.dumps(row) + '\n' for row in records), encoding='utf-8')
        receipt = prepare_takeover(self.store, self.plan, self.host, pid=202)
        self.assertEqual(receipt['coverage'], 'claude_branch_reader')
        body = self.pages(receipt)
        self.assertLess(body.index('Synthetic initial request'), body.index('Synthetic public reply'))
        self.assertEqual(take_over(self.store, self.plan, self.host, pid=202), 'taken_over')

    def test_ambiguous_unhinted_fork_falls_back_to_history_unavailable_instead_of_aborting(self):
        records = [
            dict(type='user', uuid='root', parentUuid=None, message={'content': 'Synthetic initial request'}),
            dict(type='assistant', uuid='reply-a', parentUuid='root', message={'content': 'Reply A'}),
            dict(type='assistant', uuid='reply-b', parentUuid='root', message={'content': 'Reply B'}),
        ]
        self.source.write_text(''.join(json.dumps(row) + '\n' for row in records), encoding='utf-8')
        receipt = prepare_takeover(self.store, self.plan, self.host, pid=202)
        self.assertEqual(receipt['coverage'], 'history_unavailable')
        self.assertTrue(receipt['handoff_missing'])

    def test_nested_agy_caller_requires_the_approved_isolated_home(self):
        self.rows['term_backup']['agentIdentity'] = 'antigravity'
        process = self.proc / '201'
        (process / 'stat').write_text((process / 'stat').read_text(encoding='utf-8').replace('(codex)', '(agy)'), encoding='utf-8')
        (process / 'cmdline').write_bytes(b'agy\0--model\0gemini-4-carbon-high\0')
        with self.store.locked(self.plan) as record:
            record['route'] = {'agent': 'antigravity', 'cli_model': 'gemini-4-carbon-high', 'profile': 'fixture-agy'}
            self.store.save(record)
        record = self.store.read(self.plan)
        evidence = (process / 'environ').read_bytes()
        for pid, parent, name in ((203, 201, 'bash'), (204, 203, 'timeout'), (205, 204, 'python3')):
            folder = self.proc / str(pid)
            folder.mkdir()
            fields = ['S', str(parent), str(pid), '203', '206', '205', *(['0'] * 13), str(pid)]
            (folder / 'stat').write_text(f"{pid} ({name}) {' '.join(fields)}\n", encoding='utf-8')
            (folder / 'environ').write_bytes(evidence)
        (process / 'environ').write_bytes(evidence + b'\0HOME=' + str(self.root).encode())
        with self.assertRaisesRegex(PlanError, 'backup_account_unavailable'):
            self.host.backup_caller(record, 205)
        self.assertEqual(self.host.takeover_caller(record, 205).handle, 'term_backup')
        expected = self.root / '.agyw' / 'homes' / 'fixture-agy'
        expected.mkdir(parents=True)
        (process / 'environ').write_bytes(evidence + b'\0HOME=' + str(expected).encode())
        self.assertEqual(self.host.backup_caller(record, 205).handle, 'term_backup')

    def test_codex_takeover_caller_can_run_without_a_tty(self):
        tool = self.proc / '202' / 'stat'
        tool.write_text(tool.read_text(encoding='utf-8').replace('201 202 200 205 202', '201 202 202 0 -1'), encoding='utf-8')
        record = self.store.read(self.plan)
        self.assertEqual(self.host.backup_caller(record, 202).handle, 'term_backup')
        self.assertEqual(self.host.takeover_caller(record, 202).handle, 'term_backup')
        tool.write_text(tool.read_text(encoding='utf-8').replace('201 202 202 0 -1', '200 202 202 0 -1'), encoding='utf-8')
        with self.assertRaisesRegex(PlanError, 'backup_start_unverified'):
            self.host.backup_caller(record, 202)


@unittest.skipUnless(os.name == 'posix', 'POSIX passwd lookup')
class RootorcHomeTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.isolated = self.home / '.agyw' / 'homes' / 'fixture-agy'
        self.enterContext(patch('pwd.getpwuid', return_value=SimpleNamespace(pw_dir=str(self.home))))
        self.enterContext(patch.dict(os.environ, OPENA2A_DATA_DIR='', OPENA2A_CONFIG_DIR=''))
        self.data = self.home / '.local' / 'share' / 'opena2a'
        self.data.mkdir(mode=0o700, parents=True)
        self.config = self.home / '.config' / 'opena2a'
        self.store = OperationPlans(self.data / 'rootorc-backup')
        self.plan = self.store.create(dict(runtime=RUNTIME, handle='term_source', incarnation='inc-source'))

    def invoke(self, home, *args):
        from opena2a.cli_rootorc import main

        home.mkdir(parents=True, exist_ok=True)
        with patch.dict(os.environ, HOME=str(home)), redirect_stdout(StringIO()) as output:
            result = main(args)
        return result, json.loads(output.getvalue())

    def prepare(self, home):
        return self.invoke(home, 'takeover', '--plan-id', self.plan, '--prepare')

    def test_agyw_takeover_uses_passwd_home_and_store(self):
        from opena2a.daemon.delivery import atomic_private_text

        atomic_private_text(self.config / 'daemon.toml', f'runtime_id = "{RUNTIME}"\n')
        packet = dict(digest='fixture-digest', characters=0, coverage='history_unavailable', handoff_missing=True)
        with self.store.locked(self.plan) as record:
            record.update(phase='handoff_ready', approval={}, packet=packet, replacement='term_fixture',
                          backup_incarnation='inc-fixture', launch_incarnation='inc-fixture')
            self.store.save(record)
        with patch.object(RootorcHost, 'takeover_caller', autospec=True) as caller:
            caller.return_value = SimpleNamespace(handle='term_fixture', incarnation='inc-fixture', agent='codex')
            self.assertEqual(self.prepare(self.isolated), (0, dict(packet, code='handoff_prepared')))
        host, record, _ = caller.call_args.args
        self.assertEqual(host.home, self.home)
        self.assertEqual(host.runtime, RUNTIME)
        self.assertEqual(host.account_path, self.config / 'accounts.toml')
        self.assertEqual(host.root, self.data / 'session-relocate')
        self.assertEqual(record['id'], self.plan)
        self.assertEqual(list(self.isolated.iterdir()), [])

    def test_agyw_backup_status_reads_the_real_daemon_key_and_database(self):
        from opena2a.daemon.events import _open
        from opena2a.daemon.service import _service_secret
        from opena2a.ops.rootorc_handoff import READY, _source_key
        from opena2a.store import open_db

        key = _service_secret(self.data)
        source = _source_key(key, self.store.read(self.plan)['spec'])
        with closing(open_db(self.data / 'opena2a.sqlite')) as conn, conn:
            _open(conn, READY, 'session', source, '{}', NOW)
        status, view = self.invoke(self.isolated, 'backup', '--status', self.plan)
        self.assertEqual(status, 0, view)
        self.assertEqual(view['open_events'], [READY])

    def test_takeover_rejects_unrelated_home(self):
        self.assertEqual(self.prepare(self.home / 'unrelated'), (2, {'code': 'default_home_required'}))

    def test_takeover_rejects_invalid_agyw_profile(self):
        self.assertEqual(self.prepare(self.isolated.with_name('invalid.profile')),
                         (2, {'code': 'default_home_required'}))

    def test_takeover_rejects_agyw_home_resolving_outside_profiles(self):
        other = self.home / 'unrelated'
        other.mkdir()
        self.isolated.parent.mkdir(parents=True)
        self.isolated.symlink_to(other, target_is_directory=True)
        self.assertEqual(self.prepare(self.isolated), (2, {'code': 'default_home_required'}))
