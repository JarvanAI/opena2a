"""Exercise relocation against synthetic process, Orca, Registry and file evidence."""

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import stat
from struct import pack
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.daemon.service import DaemonConfig, DaemonError, LockBusy
from opena2a.ops.coordination import CoordinationError, registry_record
from opena2a.ops.operation_plan import OperationPlans, PlanError
from opena2a.ops.playbooks import PlaybookError
from opena2a.ops.rootorc_handoff import RootorcHost
from opena2a.ops.session_relocate import RelocateError, RelocationHost, execute, resume, rollback
from opena2a.runner import CommandError
from opena2a.sessions.relocation import RelocationError, claude_config_root, claude_startup, project_dir
from test_rootorc_bind import seed_coordinator

RUNTIME = 'fixture-runtime'
RUN = 'run-fixture'
NOW = '2031-05-01T12:00:00Z'
SID = '00000000-0000-4000-8000-000000000003'
IDENTITY = ['fixture-authority', 'fixture-profile', 'fixture-rootorc']


class FakeRuntime:
    runtime_id = RUNTIME
    executable = 'fixture-orca'
    capabilities = {'terminal.prompt-delivery.v1'}

    def __init__(self, fixture):
        self.fixture = fixture
        self.terminal_rows = {}
        self.writes = []
        self.version = '2.1.328'
        self.version_commands = []
        self.draft = ''
        self.tail = ['❯']
        self.limited = False
        self.provider = 'structured'
        self.launch_unknown = False
        self.verify_transfer = True
        self.verify_registry = True
        self.run_state = {'id': RUN, 'coordinator_handle': 'term_source', 'consumer_generation': 1}
        self.registry = None
        self.other_registry_records = []

    def query(self, *args, timeout=None):
        area, operation, *more = args
        if (area, operation) == ('terminal', 'list'):
            return {'terminals': list(self.terminal_rows.values()), 'truncated': False}
        if (area, operation) == ('terminal', 'show'):
            return {'terminal': self.terminal_rows[more[1]]}
        if (area, operation) == ('terminal', 'read'):
            screen = {'handle': more[1], 'source': 'screen', 'status': 'running',
                      'truncated': False, 'limited': self.limited, 'tail': self.tail}
            if self.draft is not None:
                screen['draft'] = self.draft
            return {'terminal': screen}
        if (area, operation) == ('worktree', 'show'):
            if more[1] == 'id:workspace-source':
                return {'worktree': {'id': 'workspace-source', 'path': str(self.fixture.source),
                                     'isBare': False, 'isArchived': False, 'hostId': 'local'}}
            if more[1] not in ('fixture-target', 'id:workspace-target'):
                raise AssertionError('worktree must use its id selector on apply')
            return {'worktree': {'id': 'workspace-target', 'path': str(self.fixture.target),
                                 'isBare': False, 'isArchived': False, 'hostId': 'local'}}
        if (area, operation) == ('orchestration', 'run-list'):
            return {'runs': [self.run_state] if self.run_state else [], 'nextCursor': None}
        if (area, operation) in (('orchestration', 'run-show'), ('orchestration', 'run-current')):
            return {'run': dict(self.run_state)}
        if (area, operation) == ('orchestration', 'run-use'):
            self.writes.append(args)
            if self.verify_transfer:
                self.run_state.update(coordinator_handle=more[3], consumer_generation=self.run_state['consumer_generation'] + 1)
            return {}
        if (area, operation) == ('terminal', 'send'):
            self.writes.append(args)
            if self.provider != 'old-host':
                self.fixture.exit_source()
            return {'send': {'accepted': True, 'prompt': {'provider': self.provider,
                             'processIncarnation': self.terminal_rows['term_source']['incarnationId']}}}
        if (area, operation) == ('terminal', 'create'):
            self.writes.append(args)
            if self.launch_unknown:
                raise CommandError('timeout')
            self.fixture.install_terminal('replacement', self.fixture.target, 200)
            return {'terminal': self.terminal_rows['term_replacement']}
        if (area, operation) == ('terminal', 'close'):
            self.writes.append(args)
            self.terminal_rows.pop(more[1])
            return {}
        raise AssertionError(args)

    def run(self, command, *, timeout):
        if command[1:] == ['--version']:
            self.version_commands.append(command[0])
            return self.version if command[0] != self.executable else '1.4.263'
        if command[-1] == 'list':
            records = [self.registry] if self.registry else []
            return json.dumps({'view': 'current-diagnostic', 'agents': records + self.other_registry_records})
        if 'show' in command:
            return json.dumps(self.registry)
        if 'observe' in command:
            self.writes.append(('registry', 'observe'))
            observation = json.loads(Path(command[-1]).read_text(encoding='utf-8'))
            if self.verify_registry:
                self.registry = dict(self.registry, **observation)
            return json.dumps({'result': 'REGISTERED', 'readBackVerified': True})
        raise AssertionError(command)


@unittest.skipUnless(sys.platform == 'linux', 'Linux host process evidence')
class NativeRelocationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.source = self.root / 'source-worktree'
        self.target = self.root / 'target-worktree'
        self.proc = self.root / 'proc'
        self.config = self.root / 'claude-config'
        for path in (self.source, self.target, self.proc, self.config / 'sessions'):
            path.mkdir(parents=True)
        self.config.chmod(0o700)
        self.executable = self.root / 'claude'
        self.executable.touch(mode=0o700)
        self.plugin = str(self.root / 'fixture-plugin')
        project = project_dir(self.config, self.source)
        self.transcript = project / (SID + '.jsonl')
        (project / 'memory').mkdir(parents=True)
        (project / 'memory' / 'scope.md').write_text('Synthetic memory', encoding='utf-8')
        self.initial = json.dumps({'sessionId': SID, 'type': 'user'}) + '\n'
        self.transcript.write_text(self.initial, encoding='utf-8')
        self.retained = [self.config / 'file-history' / SID, self.config / 'session-env' / SID,
                         self.config / 'history.jsonl']
        for path in self.retained[:2]:
            path.mkdir(parents=True)
            (path / 'marker').write_text('Synthetic retained file', encoding='utf-8')
        self.retained[2].write_text('Synthetic index', encoding='utf-8')
        self.runtime = FakeRuntime(self)
        self.install_terminal('source', self.source, 100, claude=True)
        source = self.runtime.terminal_rows['term_source']
        self.runtime.registry = dict(zip(('authority_id', 'profile_id', 'agent_name'), IDENTITY),
                                     brand='claude', role='rootorc', view='current-diagnostic',
                                     binding_diagnostics=self.diagnostics(source))
        bindings = self.root / 'bindings.json'
        bindings.write_text(json.dumps(dict(schema_version=1, projects=[], runs=[], tasks=[], assignments=[])), encoding='utf-8')
        directory = dict(schema_version=1, ao_cli='fixture-ao', current_host_id='fixture-host',
                         sources=[dict(authority_id=IDENTITY[0], profile_id=IDENTITY[1],
                                       db=None, host_map={}, local_only=True)], bindings_file=str(bindings))
        self.enterContext(patch('opena2a.ops.agy_switch_host.load_daemon_config',
                                return_value=DaemonConfig(directory=directory, runtime_id=RUNTIME)))
        self.host = RelocationHost(proc=self.proc, runner=self.runtime.run, home=self.root)
        self.enterContext(patch.object(self.host, 'reader', return_value=self.runtime))
        self.enterContext(patch.object(self.host, 'operator', side_effect=lambda pid, _runtime: (
            (tuple(IDENTITY), 'term_operator', 'inc-operator', (300, 300)) if pid == 301 else None)))
        self.store = OperationPlans(self.root / 'operation-state', clock=lambda: NOW)

    def install_terminal(self, label, path, shell, *, claude=False):
        id_label = 'target' if label == 'replacement' else label
        row = {'handle': 'term_' + label, 'incarnationId': 'inc-' + label,
               'worktreeId': 'workspace-' + id_label, 'worktreePath': str(path), 'ptyId': 'pty-' + label,
               'tabId': 'tab-' + label, 'leafId': 'leaf-' + label,
               'rootProcessId': shell, 'connected': True, 'writable': True, 'orphaned': False,
               'agentIdentity': 'claude' if claude else None, 'agentWait': None, 'title': '-fixture'}
        self.runtime.terminal_rows[row['handle']] = row
        self.process(shell, shell, path, 'shell', shell + int(claude), row)
        if claude:
            self.process(shell + 1, shell, path, 'claude', shell + 1, row)
        return row

    def process(self, pid, shell, path, name, foreground, row, *, plugin=True, parent=None, group=None):
        folder = self.proc / str(pid)
        folder.mkdir(exist_ok=True)
        fields = ['S', str(parent if parent is not None else shell if pid != shell else 0),
                  str(group if group is not None else pid), str(shell), str(shell + 5), str(foreground)]
        fields.extend(['0'] * 13 + [str(pid)])
        (folder / 'stat').write_text(f"{pid} ({name}) {' '.join(fields)}\n", encoding='utf-8')
        values = {'HOME': str(self.root), 'PATH': str(self.root), 'CLAUDE_CONFIG_DIR': str(self.config),
                  'ORCA_TERMINAL_HANDLE': row['handle'], 'ORCA_PANE_KEY': row['tabId'] + ':' + row['leafId']}
        if plugin:
            values['ORCA_CLAUDE_AGENT_VIEW_PLUGIN_DIR'] = self.plugin
        (folder / 'environ').write_bytes(b'\0'.join(f'{key}={val}'.encode() for key, val in values.items()))
        if name == 'claude':
            (folder / 'cwd').symlink_to(path, target_is_directory=True)
            (folder / 'exe').symlink_to(self.executable)
            command = [str(self.executable), '--resume', SID, '--effort', 'high']
            if plugin:
                command.extend(('--plugin-dir', self.plugin))
            (folder / 'cmdline').write_bytes(b'\0'.join(arg.encode() for arg in command) + b'\0')
            (self.config / 'sessions' / f'{pid}.json').write_text(json.dumps(
                dict(pid=pid, cwd=str(path), sessionId=SID, status='idle')), encoding='utf-8')

    def exit_source(self):
        from shutil import rmtree

        rmtree(self.proc / '101')
        self.process(100, 100, self.source, 'shell', 100, self.runtime.terminal_rows['term_source'])
        with self.transcript.open('a') as handle:
            handle.write(self.initial)

    def diagnostics(self, row):
        return dict(runtimeId=RUNTIME, terminalHandle=row['handle'], incarnationId=row['incarnationId'],
                    worktreeId=row['worktreeId'], worktreePath=row['worktreePath'],
                    tabId=row['tabId'], leafId=row['leafId'])

    def plan(self):
        spec = self.host.inspect('term_source', 'fixture-target')
        plan_id = self.store.create(spec)
        self.store.authorize(plan_id, self.host, pid=301)
        return plan_id, spec

    def mutations(self, action):
        return [row for row in self.runtime.writes if row[:2] == action]

    def linked_config(self):
        link = self.root / '.claude'
        link.symlink_to(self.config, target_is_directory=True)
        environ = self.proc / '101' / 'environ'
        environ.write_bytes(environ.read_bytes().replace(os.fsencode(self.config), os.fsencode(link)))
        return link

    def change_source_env(self, **changes):
        environ = self.proc / '101' / 'environ'
        entries = dict(os.fsdecode(item).split('=', 1) for item in environ.read_bytes().split(b'\0') if item)
        for name, value in changes.items():
            if value is None:
                entries.pop(name, None)
            else:
                entries[name] = str(value)
        environ.write_bytes(b'\0'.join(os.fsencode(f'{name}={value}') for name, value in entries.items()))

    def native_executable(self, *, deleted):
        native = self.root / 'claude.exe'
        native.touch(mode=0o700)
        proc = self.proc / '101'
        cmdline = proc / 'cmdline'
        cmdline.write_bytes(cmdline.read_bytes().replace(os.fsencode(self.executable) + b'\0',
                                                        os.fsencode(native) + b'\0', 1))
        exe = proc / 'exe'
        exe.unlink()
        exe.symlink_to(native.with_name('claude.exe (deleted)') if deleted else native)
        stat = self.proc / '101' / 'stat'
        stat.write_text(stat.read_text(encoding='utf-8').replace('(claude)', '(claude.exe)'), encoding='utf-8')
        return native

    def wrapped_claude(self, label, source, shell):
        row = self.runtime.terminal_rows['term_' + label]
        row['agentIdentity'] = 'claude'
        row.pop('rootProcessId', None)
        wrapper, agent = shell + 1, shell + 20
        self.process(shell, shell, source, 'shell', wrapper, row)
        self.process(wrapper, shell, source, 'fixture-wrapper', wrapper, row)
        self.process(agent, agent, source, 'claude', agent, row, parent=1)
        inner = self.root / 'claude.exe'
        inner.touch(mode=0o700)
        proc = self.proc / str(agent)
        (proc / 'exe').unlink()
        (proc / 'exe').symlink_to(inner)
        cmdline = proc / 'cmdline'
        cmdline.write_bytes(cmdline.read_bytes().replace(os.fsencode(self.executable) + b'\0',
                                                        os.fsencode(inner) + b'\0', 1))
        return inner

    def test_registry_identity_resolves_active_record_shared_with_retired_record(self):
        self.runtime.other_registry_records.append(dict(
            self.runtime.registry, agent_name='fixture-retired', role='retired'))
        _, endpoint = self.host.endpoint(self.runtime, 'term_source')

        self.assertEqual(self.host.registry_identity(self.runtime, endpoint), IDENTITY)

    def test_registry_identity_rejects_two_non_retired_records(self):
        self.runtime.other_registry_records.append(dict(
            self.runtime.registry, agent_name='fixture-worker', role='worker'))
        _, endpoint = self.host.endpoint(self.runtime, 'term_source')

        with self.assertRaisesRegex(RelocateError, '^registry_unverified$') as caught:
            self.host.registry_identity(self.runtime, endpoint)
        self.assertEqual(caught.exception.reason, 'multiple_records')

    def test_registry_identity_reports_the_failed_check(self):
        _, endpoint = self.host.endpoint(self.runtime, 'term_source')
        directory = self.host.config.directory
        bindings = Path(directory['bindings_file'])
        for reason, changes in (
            ('directory_source_error', {'brand': None}),
            ('binding_mismatch', {'binding_diagnostics': dict(self.runtime.registry['binding_diagnostics'],
                                                              worktreeId='other-tree')}),
            ('host_not_local', {'binding_diagnostics': dict(self.runtime.registry['binding_diagnostics'],
                                                            executionHostId='other-host')}),
            ('role_not_rootorc', {'role': 'worker'}),
            ('run_membership_missing', {}),
        ):
            with self.subTest(reason=reason), patch.dict(self.runtime.registry, changes):
                with self.assertRaisesRegex(RelocateError, '^registry_unverified$') as caught:
                    self.host.registry_identity(self.runtime, endpoint, run='fixture-run')
                self.assertEqual((caught.exception.code, caught.exception.reason), ('registry_unverified', reason))
        bindings.unlink()
        with self.assertRaisesRegex(RelocateError, '^registry_unverified$') as caught:
            self.host.registry_identity(self.runtime, endpoint)
        self.assertEqual(caught.exception.reason, 'bindings_error')

    def test_registry_identity_reports_unresolved_assignments_for_backup(self):
        _, endpoint = self.host.endpoint(self.runtime, 'term_source')
        bindings = Path(self.host.config.directory['bindings_file'])
        data = json.loads(bindings.read_text(encoding='utf-8'))
        data['projects'].append({'project_id': 'fixture-project', 'name': 'Fixture'})
        data['assignments'].append(dict(
            agent=dict(authority_id=IDENTITY[0], profile_id=IDENTITY[1], agent_name='absent-agent'),
            project_id='fixture-project', run=None, task_id=None, worktree_path=None, origin_ref='fixture-ref',
        ))
        bindings.write_text(json.dumps(data), encoding='utf-8')
        with self.assertRaisesRegex(RelocateError, '^registry_unverified$') as caught:
            self.host.registry_identity(self.runtime, endpoint, run=RUN)
        self.assertEqual(caught.exception.reason, 'unresolved_assignments')

    def test_inspect_reports_why_the_run_coordinator_is_unregistered(self):
        self.runtime.registry = None
        with self.assertRaisesRegex(RelocateError, '^registry_unverified$') as caught:
            self.host.inspect('term_source', 'fixture-target')
        self.assertEqual(caught.exception.reason, 'record_missing')
        with patch.object(self.host, 'config', DaemonConfig(runtime_id=RUNTIME)):
            with self.assertRaisesRegex(RelocateError, '^registry_unverified$') as caught:
                self.host.inspect('term_source', 'fixture-target')
        self.assertEqual(caught.exception.reason, 'directory_unconfigured')

    def test_session_cli_includes_registry_reason(self):
        with (patch('opena2a.ops.session_relocate.RelocationHost.inspect',
                    side_effect=RelocateError('registry_unverified', reason='record_missing')),
              redirect_stdout(StringIO()) as out):
            self.assertEqual(main(['session', 'relocate', '--terminal', 'term_source',
                                   '--to', 'fixture-target', '--dry-run']), 2)
        self.assertEqual(json.loads(out.getvalue()), {'code': 'registry_unverified', 'reason': 'record_missing'})

    def test_registry_identity_returns_none_for_retired_only_binding(self):
        self.runtime.registry['role'] = 'retired'
        _, endpoint = self.host.endpoint(self.runtime, 'term_source')

        self.assertIsNone(self.host.registry_identity(self.runtime, endpoint))

    def test_wrapped_source_exit_resume_and_target_readiness(self):
        from shutil import rmtree

        inner = self.wrapped_claude('source', self.source, 100)
        self.runtime.run_state = self.runtime.registry = None
        plan, spec = self.plan()
        self.assertEqual(spec['shell'], [100, 100])
        self.assertEqual(spec['process'], [120, 120])
        self.assertEqual(spec['launcher'], 'wrapped')
        self.assertEqual(spec['argv'], [str(self.executable), '--effort', 'high', '--resume', SID])
        self.assertEqual(self.runtime.version_commands[-1], str(inner))
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'operator_exit_required')
        self.assertFalse(self.host.source_exited(spec))
        rmtree(self.proc / '120')
        self.assertFalse(self.host.source_exited(spec))
        self.exit_source()
        self.assertTrue(self.host.source_exited(spec))
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'waiting_for_resume')
        with patch('opena2a.ops.session_relocate.Path.cwd', return_value=self.target), patch('os.execve') as launch:
            resume(self.store, plan, self.host, pid=200)
        self.assertEqual(launch.call_args.args[0], str(self.executable))
        self.wrapped_claude('replacement', self.target, 200)
        self.assertTrue(self.host.replacement_ready(spec, self.store.read(plan)['replacement']))

    def test_wrapped_launch_rejects_path_entry_pointing_to_inner_binary(self):
        inner = self.wrapped_claude('source', self.source, 100)
        self.executable.unlink()
        self.executable.hardlink_to(inner)
        with self.assertRaisesRegex(RelocateError, 'launcher_unverified'):
            self.host.inspect('term_source', 'fixture-target')

    def test_same_tty_claude_under_a_wrapper_is_classified_as_wrapped(self):
        row = self.runtime.terminal_rows['term_source']
        self.process(101, 100, self.source, 'fixture-wrapper', 101, row)
        self.process(102, 100, self.source, 'claude', 101, row, parent=101, group=101)
        inner = self.root / 'claude.exe'
        inner.touch(mode=0o700)
        exe = self.proc / '102' / 'exe'
        exe.unlink()
        exe.symlink_to(inner)
        spec = self.host.inspect('term_source', 'fixture-target')
        self.assertEqual(spec['launcher'], 'wrapped')
        self.assertEqual(spec['argv'][0], str(self.executable))

    def test_wrapped_claude_checks_children_in_its_own_session(self):
        self.wrapped_claude('source', self.source, 100)
        row = self.runtime.terminal_rows['term_source']
        self.process(121, 120, self.source, 'fixture-mcp', 120, row, parent=120, group=120)
        fds = self.proc / '121' / 'fd'
        fds.mkdir()
        (fds / '0').symlink_to('socket:[1]')
        with self.assertRaisesRegex(RelocateError, 'session_busy'):
            self.host.inspect('term_source', 'fixture-target')
        (fds / '1').symlink_to('pipe:[2]')
        spec = self.host.inspect('term_source', 'fixture-target')
        self.assertEqual(spec['launcher'], 'wrapped')

    def test_rollback_waits_for_a_detached_claude_after_the_target_tab_disappears(self):
        from shutil import rmtree

        plan, spec = self.plan()
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'waiting_for_resume')
        self.wrapped_claude('replacement', self.target, 200)
        self.assertEqual(rollback(self.store, plan, self.host, pid=301), 'restore_binding_or_stop_replacement')
        del self.runtime.terminal_rows['term_replacement']
        rmtree(self.proc / '200')
        rmtree(self.proc / '201')
        self.assertEqual(rollback(self.store, plan, self.host, pid=301), 'restore_binding_or_stop_replacement')
        self.assertTrue(Path(spec['destination']).is_file())
        rmtree(self.proc / '220')
        self.assertEqual(rollback(self.store, plan, self.host, pid=301), 'rolled_back')

    def test_path_launcher_rejects_other_writes_on_the_file_or_any_ancestor(self):
        self.executable.chmod(0o722)
        with self.assertRaisesRegex(RelocateError, 'launcher_unverified'):
            self.host.inspect('term_source', 'fixture-target')
        self.executable.chmod(0o700)
        self.root.chmod(0o702)
        with self.assertRaisesRegex(RelocateError, 'launcher_unverified'):
            self.host.inspect('term_source', 'fixture-target')
        self.root.chmod(0o700)
        self.native_executable(deleted=False)
        target = self.linked_launcher()
        target.parent.parent.chmod(0o777)
        with self.assertRaisesRegex(RelocateError, 'launcher_unverified'):
            self.host.inspect('term_source', 'fixture-target')
        target.parent.parent.chmod(0o1777)
        self.host.inspect('term_source', 'fixture-target')

    def linked_launcher(self):
        directory = self.root / 'shared-root' / 'wrappers'
        directory.mkdir(parents=True)
        target = directory / 'fixture-launcher'
        self.executable.rename(target)
        self.executable.symlink_to(target.relative_to(self.root))
        return target

    def test_path_launcher_accepts_a_symlink_into_a_group_and_acl_writable_directory(self):
        self.wrapped_claude('source', self.source, 100)
        target = self.linked_launcher()
        target.parent.parent.chmod(0o755)
        target.parent.chmod(0o775)

        def set_acl(named_permissions):
            acl = pack('<I', 2) + b''.join(pack('<HHI', tag, perm, who) for tag, perm, who in (
                (1, 7, 0xffffffff), (2, named_permissions, os.getuid() + 1), (4, 5, 0xffffffff),
                (16, 7, 0xffffffff), (32, 5, 0xffffffff),
            ))
            os.setxattr(target.parent, 'system.posix_acl_access', acl)

        set_acl(7)
        lstat = Path.lstat

        def private_ancestor(path):
            info = lstat(path)
            if path in self.root.parents:
                return SimpleNamespace(st_uid=info.st_uid, st_mode=info.st_mode & ~stat.S_IWGRP)
            return info

        with patch.object(Path, 'lstat', private_ancestor):
            spec = self.host.inspect('term_source', 'fixture-target')
            set_acl(5)
            self.assertIs(self.host.inspect('term_source', 'fixture-target')['launcher_shared_write'], False)
        self.assertEqual(spec['launcher'], 'wrapped')
        self.assertIs(spec['launcher_shared_write'], True)
        self.assertEqual(spec['argv'][0], str(self.executable))
        self.assertEqual(spec['launcher_identity']['links'][0]['destination'], os.readlink(self.executable))
        self.assertEqual(spec['launcher_identity']['target']['path'], str(target))

    def test_launcher_warning_is_visible_in_plan_preview_and_status_without_identity(self):
        self.wrapped_claude('source', self.source, 100)
        target = self.linked_launcher()
        target.parent.chmod(0o775)
        args = ['session', 'relocate']
        with (patch('opena2a.ops.session_relocate.RelocationHost', return_value=self.host),
              patch.dict(os.environ, {'OPENA2A_DATA_DIR': str(self.root)})):
            with redirect_stdout(StringIO()) as output:
                self.assertEqual(main([*args, '--terminal', 'term_source', '--to', 'fixture-target']), 0)
            pending = json.loads(output.getvalue())
            self.assertEqual(pending['code'], 'awaiting_approval')
            with redirect_stdout(StringIO()) as output:
                self.assertEqual(main([*args, '--status', pending['plan_id']]), 0)
            status = json.loads(output.getvalue())
        for view in (pending, status):
            self.assertIs(view['launcher_shared_write'], True)
            self.assertEqual(view['config_env'], 'explicit')
            self.assertNotIn('source_env', view)
            self.assertNotIn('launcher_identity', view)
            self.assertNotIn(str(target), json.dumps(view))

    def test_path_launcher_rejects_foreign_owners_of_links_and_targets(self):
        self.native_executable(deleted=False)
        target = self.linked_launcher()
        lstat = Path.lstat
        for foreign in (self.executable, target):
            with self.subTest(foreign=foreign.name):
                def foreign_entry_owner(path):
                    info = lstat(path)
                    if path == foreign:
                        return SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid + 1)
                    return info

                with (patch.object(Path, 'lstat', foreign_entry_owner),
                      self.assertRaisesRegex(RelocateError, 'launcher_unverified')):
                    self.host.inspect('term_source', 'fixture-target')

    def test_path_launcher_requires_a_present_executable_target(self):
        self.native_executable(deleted=False)
        self.executable.chmod(0o600)
        with self.assertRaisesRegex(RelocateError, 'launcher_unverified'):
            self.host.inspect('term_source', 'fixture-target')
        self.executable.unlink()
        with self.assertRaisesRegex(RelocateError, 'launcher_unverified'):
            self.host.inspect('term_source', 'fixture-target')
        self.executable.symlink_to('missing-launcher')
        with self.assertRaisesRegex(RelocateError, 'launcher_unverified'):
            self.host.inspect('term_source', 'fixture-target')

    def test_path_launcher_pins_directory_links_and_enforces_linux_link_limit(self):
        self.native_executable(deleted=False)
        final = self.root / 'fixture-launcher'
        self.executable.rename(final)
        names = [self.executable, *(self.root / f'link-{index}' for index in range(1, 40))]
        for link, target in zip(names, [*names[1:], final]):
            link.symlink_to(target.name)
        spec = self.host.inspect('term_source', 'fixture-target')
        self.assertEqual(len(spec['launcher_identity']['links']), 40)

        alias = self.root / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        environ = self.proc / '100' / 'environ'
        environ.write_bytes(environ.read_bytes().replace(os.fsencode(f'PATH={self.root}\0'),
                                                         os.fsencode(f'PATH={alias}\0')))
        with self.assertRaisesRegex(RelocateError, 'launcher_unverified'):
            self.host.inspect('term_source', 'fixture-target')
        self.executable.unlink()
        self.executable.symlink_to(names[2].name)
        spec = self.host.inspect('term_source', 'fixture-target')
        self.assertEqual(len(spec['launcher_identity']['links']), 40)
        self.assertEqual(spec['launcher_identity']['links'][0]['path'], str(alias))

        names[-1].unlink()
        names[-1].symlink_to(self.executable.name)
        with self.assertRaisesRegex(RelocateError, 'launcher_unverified'):
            self.host.inspect('term_source', 'fixture-target')

    def test_resume_rejects_legacy_inner_argv_and_later_symlink(self):
        plan, spec = self.plan()
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'waiting_for_resume')
        saved = self.store.read(plan)
        legacy = {key: value for key, value in spec.items() if key != 'launcher'}
        legacy['argv'] = [str(self.root / 'claude.exe'), *spec['argv'][1:]]
        self.store.save(dict(saved, spec=legacy))
        with patch('opena2a.ops.session_relocate.Path.cwd', return_value=self.target), patch('os.execve') as launch:
            with self.assertRaisesRegex(RelocateError, 'launcher_unverified'):
                resume(self.store, plan, self.host, pid=200)
            self.store.save(dict(saved, spec=dict(spec, launcher_identity=[1, 2, 3, 4])))
            with self.assertRaisesRegex(RelocateError, 'launcher_unverified'):
                resume(self.store, plan, self.host, pid=200)
            self.store.save(saved)
            self.executable.rename(self.root / 'launcher')
            self.executable.symlink_to(self.root / 'launcher')
            with self.assertRaisesRegex(RelocateError, 'launcher_changed'):
                resume(self.store, plan, self.host, pid=200)
        launch.assert_not_called()

    def test_resume_rechecks_the_approved_link_chain_and_target_metadata(self):
        self.wrapped_claude('source', self.source, 100)
        target = self.linked_launcher()
        self.runtime.registry = self.runtime.run_state = None
        plan, _ = self.plan()
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'operator_exit_required')
        (self.proc / '120' / 'stat').unlink()
        self.exit_source()
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'waiting_for_resume')
        with patch('opena2a.ops.session_relocate.Path.cwd', return_value=self.target), patch('os.execve') as launch:
            resume(self.store, plan, self.host, pid=200)
            self.assertEqual(launch.call_args.args[0], str(self.executable))
            launch.reset_mock()

            original = target.stat()
            os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns + 1000000))
            with self.assertRaisesRegex(RelocateError, 'launcher_changed'):
                resume(self.store, plan, self.host, pid=200)
            os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))

            target.chmod(0o755)
            with self.assertRaisesRegex(RelocateError, 'launcher_changed'):
                resume(self.store, plan, self.host, pid=200)
            target.chmod(0o700)

            alternative = target.with_name('alternate-launcher')
            alternative.hardlink_to(target)
            self.executable.unlink()
            self.executable.symlink_to(alternative)
            with self.assertRaisesRegex(RelocateError, 'launcher_changed'):
                resume(self.store, plan, self.host, pid=200)
        launch.assert_not_called()
        self.assertEqual(rollback(self.store, plan, self.host, pid=301), 'rolled_back')

    def test_apply_rejects_a_launcher_with_a_new_inode_before_exit(self):
        plan, _ = self.plan()
        original = self.executable.stat()
        self.executable.rename(self.root / 'old-launcher')
        self.executable.touch(mode=0o700)
        os.utime(self.executable, ns=(original.st_atime_ns, original.st_mtime_ns))
        with self.assertRaisesRegex(RelocateError, 'launcher_changed'):
            execute(self.store, plan, self.host, pid=301)
        self.assertEqual(self.runtime.writes, [])

    def test_idle_stdio_child_is_allowed_but_active_turns_and_tasks_are_busy(self):
        row = self.runtime.terminal_rows['term_source']
        self.process(102, 100, self.source, 'fixture-mcp', 101, row, parent=101, group=101)
        fds = self.proc / '102' / 'fd'
        fds.mkdir()
        (fds / '0').symlink_to('socket:[1]')
        (fds / '1').symlink_to('pipe:[2]')
        self.host.inspect('term_source', 'fixture-target')

        session = self.config / 'sessions' / '101.json'
        idle = json.loads(session.read_text(encoding='utf-8'))
        for evidence in ({'status': 'running'}, {'activeTool': 'fixture-tool'}, {'backgroundTasks': ['fixture-task']}):
            with self.subTest(evidence=evidence):
                session.write_text(json.dumps(dict(idle, **evidence)), encoding='utf-8')
                with self.assertRaisesRegex(RelocateError, 'session_busy'):
                    self.host.inspect('term_source', 'fixture-target')
        session.write_text(json.dumps(idle), encoding='utf-8')
        self.runtime.tail = ['❯', 'esc to interrupt']
        with self.assertRaisesRegex(RelocateError, 'session_busy'):
            self.host.inspect('term_source', 'fixture-target')
        self.runtime.tail = ['❯']
        (fds / '2').symlink_to('socket:[3]')
        self.host.inspect('term_source', 'fixture-target')
        for tty in ('/dev/pts/0', '/dev/tty'):
            with self.subTest(stderr=tty):
                (fds / '2').unlink()
                (fds / '2').symlink_to(tty)
                with self.assertRaisesRegex(RelocateError, 'session_busy'):
                    self.host.inspect('term_source', 'fixture-target')
        (fds / '2').unlink()
        (fds / '1').unlink()
        (fds / '1').symlink_to('/dev/pts/0')
        with self.assertRaisesRegex(RelocateError, 'session_busy'):
            self.host.inspect('term_source', 'fixture-target')

    def test_only_absent_or_empty_screen_draft_allows_preview(self):
        for draft in (None, ''):
            with self.subTest(draft=draft):
                self.runtime.draft = draft
                self.host.inspect('term_source', 'fixture-target')
        for draft in (' ', {}, [], 0):
            with self.subTest(draft=draft):
                self.runtime.draft = draft
                with self.assertRaisesRegex(RelocateError, 'session_busy'):
                    self.host.inspect('term_source', 'fixture-target')

    def test_config_root_link_requires_a_private_owned_directory(self):
        link = self.linked_config()
        spec = self.host.inspect('term_source', 'fixture-target')
        self.assertEqual(spec['config'], str(self.config))
        self.assertNotIn(str(link), spec['files'])
        for mode in (0o720, 0o702):
            with self.subTest(mode=mode):
                self.config.chmod(mode)
                with self.assertRaisesRegex(RelocateError, 'claude_config_unverified'):
                    self.host.inspect('term_source', 'fixture-target')
        self.config.chmod(0o700)
        with (patch('opena2a.sessions.relocation.os.getuid', return_value=self.config.stat().st_uid + 1),
              self.assertRaisesRegex(RelocationError, 'claude_config_unverified')):
            claude_config_root(link)
        lstat = Path.lstat

        def foreign_link_owner(path):
            info = lstat(path)
            if path == link:
                return SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid + 1)
            return info

        with (patch.object(Path, 'lstat', foreign_link_owner),
              self.assertRaisesRegex(RelocationError, 'claude_config_unverified')):
            claude_config_root(link)
        parent_link = self.root / 'external-config-parent'
        parent_link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(RelocationError, 'claude_config_unverified'):
            claude_config_root(parent_link / link.name)
        link.unlink()
        link.symlink_to(self.transcript)
        with self.assertRaisesRegex(RelocateError, 'claude_config_unverified'):
            self.host.inspect('term_source', 'fixture-target')

    def test_config_sessions_directory_cannot_be_linked(self):
        sessions = self.config / 'sessions'
        elsewhere = sessions.rename(self.root / 'external-session-state')
        sessions.symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaisesRegex(RelocateError, 'claude_session_unverified'):
            self.host.inspect('term_source', 'fixture-target')

    def test_deleted_native_binary_resumes_with_current_version_checked_installation(self):
        native = self.native_executable(deleted=True)
        self.runtime.version = '2.2.0'
        with self.assertRaisesRegex(RelocateError, 'unsupported_version'):
            self.host.inspect('term_source', 'fixture-target')
        self.assertEqual(self.runtime.version_commands[-1], str(native))
        self.runtime.version = '2.1.328'
        spec = self.host.inspect('term_source', 'fixture-target')
        self.assertEqual(spec['argv'][0], str(self.executable))
        native.parent.chmod(0o720)
        with self.assertRaisesRegex(RelocateError, 'claude_executable_unverified'):
            self.host.inspect('term_source', 'fixture-target')
        native.parent.chmod(0o700)
        native.chmod(0o722)
        with self.assertRaisesRegex(RelocateError, 'claude_executable_unverified'):
            self.host.inspect('term_source', 'fixture-target')
        native.unlink()
        with self.assertRaisesRegex(RelocateError, 'claude_executable_unverified'):
            self.host.inspect('term_source', 'fixture-target')

    def test_native_binary_can_be_named_claude_exe(self):
        native = self.native_executable(deleted=False)
        spec = self.host.inspect('term_source', 'fixture-target')
        self.assertEqual(spec['argv'][0], str(self.executable))
        self.assertEqual(spec['launcher'], 'direct')
        self.assertEqual(self.runtime.version_commands[-1], str(native))

    def test_rootorc_backup_rechecks_linked_config_and_deleted_binary(self):
        self.linked_config()
        native = self.native_executable(deleted=True)
        native.unlink()
        host = RootorcHost(proc=self.proc, runner=self.runtime.run, home=self.root)
        account = SimpleNamespace(id='fixture-claude', agent='claude', tracked=True)
        with (patch.object(host, 'reader', return_value=self.runtime),
              patch.object(host, 'registry_identity', return_value=IDENTITY),
              patch('opena2a.quota.accounts.load_accounts', return_value=[account]),
              patch('opena2a.ops.rootorc_handoff._system_quota', return_value='threshold') as quota):
            spec = host.prepare_backup('term_source', account, [])
            self.assertEqual(spec['config'], str(self.config))
            self.assertEqual(host.verify_claude(spec, [account], NOW, 10), 'threshold')
            record = {'spec': spec, 'replacement': 'term_replacement'}
            quota.return_value = 'exhausted'
            self.assertEqual(host.takeover_source(record), 'exhausted')
            self.config.chmod(0o720)
            self.assertFalse(host.system_claude(SimpleNamespace(pid=101), self.config))
            with self.assertRaisesRegex(PlanError, 'claude_account_unverified'):
                host.takeover_source(record)
            with self.assertRaisesRegex(RelocateError, 'claude_config_unverified'):
                host.verify_claude(spec, [account], NOW, 10)
        self.assertEqual(self.runtime.version_commands, [])
        self.assertEqual(self.runtime.writes, [])

    def test_cli_reports_fixed_relocation_codes(self):
        for error, expected in (
            (RelocationError('session_unverified'), 'session_unverified'),
            (RelocateError('session_busy'), 'session_busy'),
            (PlaybookError('playbook_index_invalid'), 'playbook_index_invalid'),
            (DaemonError('config_invalid'), 'config_invalid'),
            (ValueError('unclassified detail'), 'relocation_unavailable'),
        ):
            with (self.subTest(error=type(error)), patch('opena2a.ops.session_relocate.RelocationHost.inspect', side_effect=error),
                  redirect_stdout(StringIO()) as out):
                self.assertEqual(main(['session', 'relocate', '--terminal', 'term_source',
                                       '--to', 'fixture-target', '--dry-run']), 2)
                self.assertEqual(json.loads(out.getvalue()), {'code': expected})

    def test_host_dry_run_validates_proc_versions_splits_memory_and_title(self):
        target_memory = project_dir(self.config, self.target) / 'memory'
        target_memory.mkdir(parents=True)
        (target_memory / 'scope.md').write_text('Synthetic collision', encoding='utf-8')
        spec = self.host.inspect('term_source', 'fixture-target')
        self.assertEqual(spec['plugin_dir'], self.plugin)
        self.assertEqual(spec['base_argv'], [str(self.executable), '--effort', 'high'])
        self.assertEqual(spec['memory'], {'files': ['scope.md'], 'conflicts': ['scope.md']})
        self.assertFalse(spec['title'].startswith('-'))
        with (patch('opena2a.ops.session_relocate.RelocationHost', return_value=self.host),
              patch.dict(os.environ, {'OPENA2A_DATA_DIR': str(self.root)}), redirect_stdout(StringIO()) as out):
            self.assertEqual(main(['session', 'relocate', '--terminal', 'term_source', '--to', 'fixture-target',
                                   '--dry-run']), 0)
        view = json.loads(out.getvalue())
        self.assertEqual(view['memory'], {'files': 1, 'conflicts': 1})
        self.assertEqual(view['launcher'], 'direct')
        self.assertEqual(view['config_env'], 'explicit')
        self.assertNotIn(str(self.executable), out.getvalue())
        self.assertFalse((self.root / 'session-relocate').exists())
        self.runtime.draft = 'fixture draft'
        with self.assertRaisesRegex(RelocateError, 'session_busy'):
            self.host.inspect('term_source', 'fixture-target')
        self.runtime.draft = ''
        self.runtime.version = '2.2.0'
        with self.assertRaisesRegex(RelocateError, 'unsupported_version'):
            self.host.inspect('term_source', 'fixture-target')
        self.runtime.version = '2.1.328'
        self.runtime.terminal_rows['term_split'] = dict(self.runtime.terminal_rows['term_source'], handle='term_split')
        with self.assertRaisesRegex(RelocateError, 'split_tab'):
            self.host.inspect('term_source', 'fixture-target')
        self.assertEqual(self.runtime.writes, [])

    def test_registered_source_exits_once_and_native_resume_rebinds_both(self):
        plan, spec = self.plan()
        with self.assertRaisesRegex(RelocateError, 'self_relocation'):
            execute(self.store, plan, self.host, pid=101)
        self.assertEqual(self.runtime.writes, [])
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'waiting_for_resume')
        self.assertEqual((self.store.root / (plan + '.pre-exit')).read_text(encoding='utf-8'), self.initial)
        self.assertEqual((self.store.root / (plan + '.post-exit')).read_text(encoding='utf-8'), self.initial * 2)
        for path in self.retained[:2]:
            self.assertEqual((path / 'marker').read_text(encoding='utf-8'), 'Synthetic retained file')
        self.assertEqual(self.retained[2].read_text(encoding='utf-8'), 'Synthetic index')
        with patch('opena2a.ops.session_relocate.Path.cwd', return_value=self.target), patch('os.execve') as launch:
            resume(self.store, plan, self.host, pid=200)
        executable, argv, env = launch.call_args.args
        self.assertEqual(executable, str(self.executable))
        self.assertEqual(argv.count('--resume'), 1)
        self.assertIn(self.plugin, argv)
        self.assertEqual(env['ORCA_CLAUDE_AGENT_VIEW_PLUGIN_DIR'], self.plugin)
        self.assertEqual(env['CLAUDE_CONFIG_DIR'], str(self.config))
        row = self.install_terminal('replacement', self.target, 200, claude=True)
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'continue_from_replacement')
        self.assertEqual(execute(self.store, plan, self.host, pid=201), 'relocated')
        self.assertEqual(len(self.mutations(('terminal', 'send'))), 1)
        self.assertEqual(self.runtime.run_state['coordinator_handle'], row['handle'])
        self.assertEqual(self.runtime.registry['binding_diagnostics'], self.diagnostics(row))
        self.assertEqual(self.runtime.registry['agent_name'], IDENTITY[-1])
        self.assertEqual(Path(spec['destination']).read_text(encoding='utf-8'), self.initial * 2)

    def test_native_relocation_rebinds_sqlite_without_ao(self):
        directory = self.host.config.directory
        directory['sources'][0].update(host_map={'fixture-execution': 'fixture-host'}, local_only=False)
        self.runtime.registry['binding_diagnostics']['executionHostId'] = 'fixture-execution'
        seed_coordinator(directory, self.root / 'registry.sqlite3', self.runtime.registry,
                         model='old-model', tab_title='Old tab')
        run = self.runtime.run

        def version_only(command, *, timeout):
            self.assertEqual(command[1:], ['--version'])
            return run(command, timeout=timeout)

        with patch.object(self.runtime, 'run', side_effect=version_only):
            plan, _ = self.plan()
            self.assertEqual(execute(self.store, plan, self.host, pid=301), 'waiting_for_resume')
            with patch('opena2a.ops.session_relocate.Path.cwd', return_value=self.target), patch('os.execve'):
                resume(self.store, plan, self.host, pid=200)
            row = self.install_terminal('replacement', self.target, 200, claude=True)
            row.update(branch='fixture-target-branch', title='Replacement tab', model='not a model\x00')
            self.assertEqual(execute(self.store, plan, self.host, pid=301), 'continue_from_replacement')
            self.assertEqual(execute(self.store, plan, self.host, pid=201), 'relocated')
            bound = registry_record(directory, IDENTITY, self.runtime)
        self.assertEqual(len(self.mutations(('terminal', 'send'))), 1)
        self.assertEqual(self.runtime.run_state['coordinator_handle'], row['handle'])
        self.assertEqual(bound['binding_diagnostics']['terminalHandle'], row['handle'])
        self.assertEqual(bound['worktree_path'], str(self.target))
        self.assertNotIn('executionHostId', row)
        self.assertEqual(bound['execution_host_id'], 'fixture-execution')
        self.assertEqual((bound['branch'], bound['tab_title'], bound['model'], bound['effort']),
                         ('fixture-target-branch', 'Replacement tab', None, 'high'))

    def test_resume_preserves_an_inherited_config_and_discards_target_overrides(self):
        alias = self.root / '.claude'
        alias.symlink_to(self.config, target_is_directory=True)
        cmdline = self.proc / '101' / 'cmdline'
        cmdline.write_bytes(cmdline.read_bytes().replace(b'--plugin-dir\0' + os.fsencode(self.plugin) + b'\0', b''))
        self.change_source_env(CLAUDE_CONFIG_DIR=None, ORCA_CLAUDE_AGENT_VIEW_PLUGIN_DIR=None)
        plan, spec = self.plan()
        self.assertEqual(spec['config'], str(self.config))
        self.assertNotIn('CLAUDE_CONFIG_DIR', spec['source_env'])
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'waiting_for_resume')
        overrides = {'HOME': str(self.target), 'CLAUDE_CONFIG_DIR': str(self.target),
                     'ORCA_CLAUDE_AGENT_VIEW_PLUGIN_DIR': 'different-plugin', 'FIXTURE_TARGET_ENV': 'retained'}
        with (patch.dict(os.environ, overrides), patch('opena2a.ops.session_relocate.Path.cwd', return_value=self.target),
              patch('os.execve') as launch):
            resume(self.store, plan, self.host, pid=200)
        _, argv, env = launch.call_args.args
        self.assertEqual(env['HOME'], str(self.root))
        self.assertNotIn('CLAUDE_CONFIG_DIR', env)
        self.assertNotIn('ORCA_CLAUDE_AGENT_VIEW_PLUGIN_DIR', env)
        self.assertNotIn('--plugin-dir', argv)
        self.assertEqual(env['FIXTURE_TARGET_ENV'], 'retained')

    def test_resume_preserves_an_explicit_config_alias_and_rechecks_its_target(self):
        link = self.linked_config()
        home = self.root / 'home-alias'
        home.symlink_to(self.root, target_is_directory=True)
        cmdline = self.proc / '101' / 'cmdline'
        cmdline.write_bytes(cmdline.read_bytes().replace(b'--plugin-dir\0' + os.fsencode(self.plugin) + b'\0', b''))
        self.change_source_env(HOME=home)
        plan, spec = self.plan()
        self.assertEqual(spec['config'], str(self.config))
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'waiting_for_resume')
        alternate = self.root / 'alternate-config'
        alternate.mkdir(mode=0o700)
        with (patch('opena2a.ops.session_relocate.Path.cwd', return_value=self.target),
              patch('os.execve') as launch):
            resume(self.store, plan, self.host, pid=200)
            _, argv, env = launch.call_args.args
            self.assertEqual(env['CLAUDE_CONFIG_DIR'], str(link))
            self.assertEqual(env['HOME'], str(home))
            self.assertEqual(env['ORCA_CLAUDE_AGENT_VIEW_PLUGIN_DIR'], self.plugin)
            self.assertNotIn('--plugin-dir', argv)
            launch.reset_mock()
            link.unlink()
            link.symlink_to(alternate, target_is_directory=True)
            with self.assertRaisesRegex(RelocateError, 'claude_config_unverified'):
                resume(self.store, plan, self.host, pid=200)
            launch.assert_not_called()
        self.assertEqual(rollback(self.store, plan, self.host, pid=301), 'rolled_back')

    def test_old_config_plan_can_roll_back_but_cannot_start_relocation(self):
        plan, spec = self.plan()
        spec.pop('source_env', None)
        self.store.save(dict(self.store.read(plan), spec=spec))
        with self.assertRaisesRegex(RelocateError, 'claude_config_unverified'):
            execute(self.store, plan, self.host, pid=301)
        self.assertEqual(rollback(self.store, plan, self.host, pid=301), 'rolled_back')
        self.assertEqual(self.runtime.writes, [])

    def test_replacement_screen_detects_setup_before_claude_registers_a_session(self):
        plan, spec = self.plan()
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'waiting_for_resume')
        replacement = self.store.read(plan)['replacement']
        self.runtime.terminal_rows[replacement['handle']]['waitingOnHuman'] = True
        self.runtime.limited = True
        self.runtime.writes.clear()
        for prompt in (
            'Choose the text style that looks best with your terminal',
            'Select a color theme',
            'Claude Code onboarding',
            'Select login method',
            '/login',
            'Do you trust the files in this folder?',
            '❯ 1. Yes, I trust this folder',
            f'Error: No conversation found with session ID: {SID}',
        ):
            with self.subTest(prompt=prompt):
                self.runtime.tail = [prompt, *([''] * 12)]
                with self.assertRaisesRegex(RelocateError, 'replacement_onboarding'):
                    self.host.replacement_ready(spec, replacement)
        self.assertEqual(self.runtime.writes, [])

    def test_onboarding_blocks_further_apply_and_status_recommends_rollback(self):
        plan, _ = self.plan()
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'waiting_for_resume')
        self.runtime.tail = ['Select login method']
        self.runtime.writes.clear()
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'replacement_onboarding')
        self.runtime.tail = ['❯']
        with (patch('opena2a.ops.operation_plan.OperationPlans', return_value=self.store),
              patch('opena2a.ops.session_relocate.RelocationHost', return_value=self.host),
              patch('opena2a.cli_session.os.getpid', return_value=301)):
            for action in ('--apply', '--status'):
                with redirect_stdout(StringIO()) as output:
                    self.assertEqual(main(['session', 'relocate', action, plan]), 0)
                view = json.loads(output.getvalue())
                self.assertEqual(view['code'], 'replacement_onboarding')
                self.assertEqual(view['recommended_action'], 'rollback')
        self.assertEqual(self.runtime.writes, [])
        self.assertIn('term_source', self.runtime.terminal_rows)
        self.assertEqual(rollback(self.store, plan, self.host, pid=301), 'rolled_back')
        self.assertTrue(self.transcript.is_file())

    def test_unregistered_exit_requires_operator_and_then_continues(self):
        self.runtime.run_state = self.runtime.registry = None
        plan, _ = self.plan()
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'operator_exit_required')
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'operator_exit_required')
        self.assertEqual(self.runtime.writes, [])
        self.exit_source()
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'waiting_for_resume')
        self.assertEqual(self.mutations(('terminal', 'send')), [])

    def test_old_host_receipt_is_unknown_and_never_replayed(self):
        self.runtime.provider = 'old-host'
        plan, _ = self.plan()
        with self.assertRaisesRegex(RelocateError, 'exit_result_unknown'):
            execute(self.store, plan, self.host, pid=301)
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'waiting_for_exit')
        self.assertEqual(len(self.mutations(('terminal', 'send'))), 1)

    def test_rollback_checks_failed_or_still_live_native_replacement(self):
        from shutil import rmtree

        plan, spec = self.plan()
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'waiting_for_resume')
        self.install_terminal('replacement', self.target, 200, claude=True)
        self.runtime.draft = 'fixture trust prompt'
        self.assertEqual(rollback(self.store, plan, self.host, pid=301), 'restore_binding_or_stop_replacement')
        self.assertTrue(Path(spec['destination']).is_file())
        self.assertEqual(self.mutations(('terminal', 'close')), [])
        self.process(200, 200, self.target, 'shell', 200, self.runtime.terminal_rows['term_replacement'])
        rmtree(self.proc / '201')
        self.assertEqual(rollback(self.store, plan, self.host, pid=301), 'rolled_back')
        self.assertTrue(self.transcript.is_file())
        self.assertNotIn('term_replacement', self.runtime.terminal_rows)
        self.assertIn('term_source', self.runtime.terminal_rows)

    def test_move_and_binding_failures_keep_recovery_visible(self):
        plan, spec = self.plan()
        with patch('opena2a.ops.session_relocate.os.link', side_effect=OSError('synthetic move failure')):
            with self.assertRaises(OSError):
                execute(self.store, plan, self.host, pid=301)
        self.assertEqual(self.store.read(plan)['phase'], 'move_pending')
        os.link(self.transcript, spec['destination'])
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'waiting_for_resume')
        self.assertFalse(self.transcript.exists())
        self.install_terminal('replacement', self.target, 200, claude=True)
        self.runtime.verify_transfer = False
        with self.assertRaisesRegex(CoordinationError, 'run_binding_unverified'):
            execute(self.store, plan, self.host, pid=201)
        self.assertEqual(self.mutations(('registry', 'observe')), [])
        self.runtime.verify_transfer = True
        self.runtime.verify_registry = False
        with self.assertRaisesRegex(CoordinationError, 'registry_binding_unverified'):
            execute(self.store, plan, self.host, pid=201)
        self.assertIn('term_source', self.runtime.terminal_rows)
        self.runtime.verify_registry = True
        self.assertEqual(execute(self.store, plan, self.host, pid=201), 'relocated')

    def test_launch_replacement_skips_processes_that_disappear_during_shell_matching(self):
        plan, spec = self.plan()
        self.install_terminal('transient_a', self.source, 300)
        self.install_terminal('transient_b', self.source, 400)
        read_environment = self.host.environment
        disappeared = {300: FileNotFoundError, 400: ProcessLookupError}

        def environment(process):
            if process.pid in disappeared:
                raise disappeared[process.pid]
            return read_environment(process)

        with patch.object(self.host, 'environment', side_effect=environment) as read:
            replacement = self.host.launch_replacement(spec, plan)

        self.assertEqual(replacement, {'handle': 'term_replacement', 'incarnation': 'inc-replacement',
                                       'shell': [200, 200]})
        self.assertTrue(disappeared.keys() <= {call.args[0].pid for call in read.call_args_list})
        self.assertEqual(len(self.mutations(('terminal', 'create'))), 1)

    def test_unknown_launch_is_fenced(self):
        plan, _ = self.plan()
        self.runtime.launch_unknown = True
        with self.assertRaises(CommandError):
            execute(self.store, plan, self.host, pid=301)
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'launch_result_unknown')
        self.assertEqual(rollback(self.store, plan, self.host, pid=301), 'launch_result_unknown')
        self.assertEqual(len(self.mutations(('terminal', 'create'))), 1)
        self.assertIn('term_source', self.runtime.terminal_rows)

    def test_reused_handle_with_new_incarnation_cannot_act_or_close(self):
        plan, _ = self.plan()
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'waiting_for_resume')
        self.runtime.terminal_rows['term_replacement']['incarnationId'] = 'inc-replaced'
        with self.assertRaisesRegex(RelocateError, 'operator_required'):
            execute(self.store, plan, self.host, pid=200)
        with self.assertRaisesRegex(RelocateError, 'replacement_changed'):
            rollback(self.store, plan, self.host, pid=301)
        with patch('opena2a.ops.session_relocate.Path.cwd', return_value=self.target), patch('os.execve') as launch:
            with self.assertRaisesRegex(RelocateError, 'target_unverified'):
                resume(self.store, plan, self.host, pid=200)
        launch.assert_not_called()
        self.assertEqual(self.mutations(('terminal', 'close')), [])

    def test_session_and_target_locks_span_approved_plans(self):
        from opena2a.ops.session_relocate import _relocation_locked

        plan, spec = self.plan()
        for change in ({'session': 'fixture-other-session'}, {'target': 'fixture-other-target'}):
            second = self.store.create(dict(spec, **change))
            self.store.authorize(second, self.host, pid=301)
            with _relocation_locked(self.store, plan):
                for operation in (execute, rollback):
                    with self.assertRaises(LockBusy):
                        operation(self.store, second, self.host, pid=301)
        self.assertEqual(self.runtime.writes, [])

    def test_memory_checks_links_only_inside_destination(self):
        from opena2a.ops.session_relocate import memory_inventory

        alias = self.root / 'alias'
        alias.symlink_to(self.target, target_is_directory=True)
        source = project_dir(self.config, self.source) / 'memory'
        dest = alias / 'memory'
        self.assertEqual(memory_inventory(source, dest), {'files': ['scope.md'], 'conflicts': []})
        dest.mkdir()
        (dest / 'scope.md').symlink_to(source / 'scope.md')
        with self.assertRaisesRegex(RelocateError, 'memory_path_unverified'):
            memory_inventory(source, dest)

    def test_confirmed_closed_tab_still_requires_its_process_tree_to_be_gone(self):
        from shutil import rmtree

        plan, spec = self.plan()
        self.assertEqual(execute(self.store, plan, self.host, pid=301), 'waiting_for_resume')
        self.install_terminal('replacement', self.target, 200, claude=True)
        del self.runtime.terminal_rows['term_replacement']
        rmtree(self.proc / '200')
        self.assertEqual(rollback(self.store, plan, self.host, pid=301), 'restore_binding_or_stop_replacement')
        self.assertTrue(Path(spec['destination']).exists())
        rmtree(self.proc / '201')
        self.assertEqual(rollback(self.store, plan, self.host, pid=301), 'rolled_back')
        self.assertEqual(self.mutations(('terminal', 'close')), [])

    def test_approval_expiry_scope_change_and_unapproved_revocation(self):
        plan, spec = self.plan()
        (project_dir(self.config, self.target) / 'memory').mkdir(parents=True)
        (project_dir(self.config, self.target) / 'memory' / 'scope.md').touch()
        with self.assertRaisesRegex(RelocateError, 'plan_changed'):
            execute(self.store, plan, self.host, pid=301)
        unapproved = self.store.create(spec)
        with self.assertRaisesRegex(PlanError, 'human_confirmation_required'):
            self.store.authorize(unapproved, self.host, pid=101, human=True, asked_at='2031-05-01T11:59:59Z')
        self.store.authorize(unapproved, self.host, pid=301, revoke=True)
        with self.assertRaisesRegex(PlanError, 'approval_revoked'):
            self.store.authorize(unapproved, self.host, pid=301)
        later = OperationPlans(self.store.root, clock=lambda: '2031-05-01T12:31:00Z')
        with self.assertRaisesRegex(PlanError, 'plan_expired'):
            execute(later, plan, self.host, pid=301)
        self.store.authorize(plan, self.host, pid=301, revoke=True)
        with self.assertRaisesRegex(PlanError, 'approval_revoked'):
            execute(self.store, plan, self.host, pid=301)
        self.assertEqual(rollback(self.store, plan, self.host, pid=301), 'rolled_back')
        self.assertEqual(self.runtime.writes, [])

    def test_startup_only_accepts_the_expected_plugin_and_session(self):
        argv = (str(self.executable), '--effort', 'high', '--plugin-dir', self.plugin, '-r', SID)
        self.assertEqual(claude_startup(argv, SID, plugin=self.plugin),
                         ((str(self.executable), '--effort', 'high'), self.plugin))
        with self.assertRaisesRegex(RelocationError, 'startup_unverified'):
            claude_startup(argv, SID, plugin='/fixture/wrong')
        with self.assertRaisesRegex(RelocationError, 'session_changed'):
            claude_startup((str(self.executable), '--resume', 'wrong'), SID)

    def test_host_drops_initial_prompt_and_preserves_option_values(self):
        cmdline = self.proc / '101' / 'cmdline'
        cmdline.write_bytes(cmdline.read_bytes() + b'Fixture prompt\nspanning lines\0')
        spec = self.host.inspect('term_source', 'fixture-target')
        self.assertEqual(spec['argv'], [str(self.executable), '--effort', 'high', '--resume', SID])
        self.assertEqual(spec['plugin_dir'], self.plugin)
