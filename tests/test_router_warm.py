import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import sys
import unittest
from unittest.mock import patch

from opena2a.registry import AgentRegistry, AuthorityScope, observation_from_mapping
from opena2a.router.launch import LaunchError, LaunchSpec, launch_argv
from test_registry_collect import RUNTIME, live_terminal, proc_process
from test_router_recommend import CODEX, ULTRA

OLDER = '2030-01-01T10:00:00Z'
NEWER = '2030-01-01T11:00:00Z'


class WarmTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / 'registry' / 'agents.sqlite3'
        self.directory = self.root / 'directory.json'
        self.directory.write_text(json.dumps({
            'schema_version': 2, 'current_host_id': 'local', 'bindings_file': None,
            'sources': [{'authority_id': 'local', 'profile_id': 'fixture', 'db': str(self.db),
                         'host_map': {}, 'local_only': True}],
        }), encoding='utf-8')
        self.scope = AuthorityScope('local', 'fixture')
        self.terminals, self.agents, self.runs, self.workers = {}, [], [], []
        self.moved_runtime = False
        self.truncated = False
        self.calls = []
        self.enterContext(patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'term_current', 'ORCA_ENVIRONMENT': 'local',
                                                 'ORCA_PAIRING_CODE': ''}))
        self.enterContext(patch('opena2a.daemon.orca.resolve_orca', return_value='orca-fixture'))

    def add_worker(self, name='older', *, at=OLDER, **fields):
        terminal = live_terminal(f'term_{name}', f'inc-{name}', worktreePath=str(self.root))
        diag = {k: terminal[k] for k in ('incarnationId', 'tabId', 'leafId', 'worktreeId', 'worktreePath',
                                        'executionHostId', 'connected', 'writable', 'orphaned')}
        diag.update(terminalHandle=terminal['handle'], runtimeId=RUNTIME, surface='terminal', bindingState='live')
        row = dict(agent_name=name, brand='codex', model='fixture-model', effort='high',
                   observed_at=at, role='worker', binding_diagnostics=diag)
        AgentRegistry(self.db).observe(observation_from_mapping(self.scope, row | fields))
        self.terminals[terminal['handle']] = terminal
        self.agents.append(dict(kind='terminal', worktreeId=terminal['worktreeId'],
                                paneKey=f"{terminal['tabId']}:{terminal['leafId']}",
                                state='done', waitingOnHuman=False))
        return terminal

    def orca(self, argv, *, timeout):
        command, action, *args = argv[1:]
        self.calls.append((command, action))
        identity = RUNTIME
        if command == 'status':
            result = {'runtime': {'state': 'ready', 'reachable': True, 'runtimeId': RUNTIME}}
        elif (command, action) == ('terminal', 'show'):
            identity = 'runtime-moved' if self.moved_runtime else RUNTIME
            result = {'terminal': self.terminals[args[1]]}
        elif (command, action) == ('agent', 'list'):
            result = {'agents': self.agents, 'truncated': self.truncated}
        elif (command, action) == ('orchestration', 'run-list'):
            result = {'runs': self.runs, 'nextCursor': None}
        elif (command, action) == ('orchestration', 'worker-list'):
            result = {'scope': {'source': 'all'}, 'workers': self.workers,
                      'page': {'hasMore': False, 'nextCursor': None}}
        elif (command, action) == ('worktree', 'show'):
            result = {'worktree': {'path': str(self.root)}}
        else:
            raise AssertionError(argv[:3])
        return json.dumps({'ok': True, '_meta': {'runtimeId': identity}, 'result': result})

    def find(self, *, account=CODEX, method='orca', worktree=None):
        from opena2a.router.warm import find_warm_terminal

        spec = LaunchSpec(method, account.agent, account.id, 'fixture-model', 'high')
        candidate = NS(launch=spec, agent=account.agent, model='fixture-model', effort='high')
        return find_warm_terminal(candidate, worktree_path=worktree or self.root, account=account,
                                  runner=self.orca, config_path=self.directory)

    def test_missing_registry_is_read_only_and_skips_orca(self):
        handle, reason = self.find()
        self.assertIsNone(handle)
        self.assertTrue(reason)
        self.assertFalse(self.db.exists())
        self.assertEqual(self.calls, [])

    def test_latest_exact_match_excludes_roles_self_and_run_coordinators(self):
        self.add_worker()
        self.add_worker('newer', at=NEWER)
        self.add_worker('root', at=NEWER, role='rootorc')
        self.add_worker('retired', at=NEWER, role='retired')
        self.add_worker('unknown-model', at=NEWER, model=None)
        self.add_worker('unknown-effort', at=NEWER, effort=None)
        self.add_worker('wrong-model', at=NEWER, model='different-model')
        self.add_worker('wrong-effort', at=NEWER, effort='low')
        self.add_worker('wrong-brand', at=NEWER, brand='cursor')
        self.add_worker('current', at=NEWER)
        self.add_worker('run-owner', at=NEWER)
        self.runs = [{'id': 'run_fixture', 'coordinator_handle': 'term_run-owner'}]

        before = self.db.read_bytes()
        alias = self.root / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(self.find(worktree=alias), ('term_newer', None))
        self.assertEqual(self.find(worktree='current'), ('term_newer', None))
        self.assertEqual(self.db.read_bytes(), before)
        self.assertIsNone(self.find(worktree=self.root / 'other')[0])
        self.agents[1]['state'] = 'working'
        self.assertEqual(self.find(), ('term_older', None))
        self.agents[0]['state'] = 'working'
        self.assertIsNone(self.find()[0])

    def test_live_binding_fences(self):
        terminal = self.add_worker()
        for key, value in (('handle', 'term_drifted'), ('incarnationId', 'inc-drifted'),
                           ('tabId', 'tab-drifted'), ('leafId', 'leaf-drifted'), ('worktreeId', 'tree-drifted'),
                           ('worktreePath', '/synthetic/other'), ('runtimeId', 'runtime-drifted'),
                           ('surface', 'chat'), ('bindingState', 'stale'), ('connected', False),
                           ('writable', False), ('orphaned', True)):
            with self.subTest(key=key), patch.dict(terminal, {key: value}):
                self.assertIsNone(self.find()[0])
        self.moved_runtime = True
        self.assertIsNone(self.find()[0])

    def test_idle_projection_and_unsettled_dispatch_each_block_reuse(self):
        self.add_worker()
        self.agents[0]['waitingOnHuman'] = True
        self.assertIsNone(self.find()[0])
        self.agents[0]['waitingOnHuman'] = False
        self.agents[0]['state'] = 'idle'
        for key in ('resource', 'agentTerminalHandle'):
            target = {'terminalHandle': 'term_older'} if key == 'resource' else 'term_older'
            self.workers = [{key: target, 'terminalState': 'retained', 'dispatchStatus': 'dispatched'}]
            self.assertIsNone(self.find()[0])
        self.workers[0].update(terminalState='active', dispatchStatus='completed')
        self.assertIsNone(self.find()[0])
        self.workers[0].update(terminalState='retained')
        self.assertEqual(self.find(), ('term_older', None))
        self.truncated = True
        self.assertIsNone(self.find()[0])

    def agy_process(self):
        proc = self.root / 'proc'
        proc.mkdir()
        shell = proc_process(proc, 100, 1, 100, 101, ['shell'])
        shell.joinpath('environ').write_bytes(b'ORCA_TERMINAL_HANDLE=term_older\0ORCA_PANE_KEY=tab-a:leaf-term_older\0')
        return proc, proc_process(proc, 101, 100, 101, 101, ['agy', '--model', 'fixture-model-high'], start=11)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux host process evidence')
    def test_isolated_home_is_verified_on_the_foreground_process(self):
        self.add_worker(brand='antigravity')
        proc, agy = self.agy_process()
        home = self.root / '.agyw' / 'homes' / ULTRA.agyw_profile
        home.parent.mkdir(parents=True)
        resolved_home = self.root / 'isolated-home'
        resolved_home.mkdir()
        home.symlink_to(resolved_home, target_is_directory=True)
        with (patch('opena2a.registry.collect._PROC', proc),
              patch('opena2a.router.warm.default_home', return_value=self.root)):
            agy.joinpath('environ').write_bytes(f'HOME={home.parent / "other"}\0'.encode())
            self.assertIsNone(self.find(account=ULTRA, method='agyw')[0])
            agy.joinpath('environ').write_bytes(f'HOME={home}\0'.encode())
            self.assertEqual(self.find(account=ULTRA, method='agyw'), ('term_older', None))
            self.assertIsNone(self.find(account=ULTRA, method='agyw', worktree=self.root / 'other')[0])

    def test_generic_antigravity_requires_verified_default_home_on_local_linux(self):
        terminal = self.add_worker(brand='antigravity')
        proc, agy = self.agy_process()
        with (patch('opena2a.registry.collect._PROC', proc),
              patch('opena2a.router.warm.default_home', return_value=self.root),
              patch('opena2a.router.warm.sys', NS(platform='linux'))):
            agy.joinpath('environ').write_bytes(f'HOME={self.root / "isolated-home"}\0'.encode())
            self.assertEqual(self.find(account=ULTRA), (None, 'warm_account_unverified'))
            agy.joinpath('environ').write_bytes(f'HOME={self.root}\0'.encode())
            self.assertEqual(self.find(account=ULTRA), ('term_older', None))
            terminal['accountHomeMode'] = 'isolated'
            self.assertEqual(self.find(account=ULTRA), (None, 'warm_account_unverified'))

    def test_generic_antigravity_requires_reported_default_home_away_from_local_linux(self):
        terminal = self.add_worker(brand='antigravity')
        directory = json.loads(self.directory.read_text(encoding='utf-8'))
        for environment, host, platform in (
            ('local', 'remote-fixture', 'linux'), ('local', 'local', 'darwin'),
            ('remote-runtime', 'local', 'linux'),
        ):
            with (self.subTest(environment=environment, host=host, platform=platform),
                  patch.dict(os.environ, {'ORCA_ENVIRONMENT': environment}),
                  patch('opena2a.router.warm._location', return_value=(directory, environment, None)),
                  patch('opena2a.router.warm.sys', NS(platform=platform)),
                  patch('opena2a.router.warm.read_pane_home') as read_home):
                terminal.update(executionHostId=host, accountHomeMode=None)
                self.assertEqual(self.find(account=ULTRA), (None, 'warm_account_unverified'))
                terminal['accountHomeMode'] = 'isolated'
                self.assertEqual(self.find(account=ULTRA), (None, 'warm_account_unverified'))
                terminal['accountHomeMode'] = 'default'
                self.assertEqual(self.find(account=ULTRA), ('term_older', None))
                read_home.assert_not_called()

    def test_launch_argv_accepts_verified_orca_terminal_without_worktree(self):
        spec = LaunchSpec('orca', 'codex', CODEX.id, 'fixture-model', 'high')
        self.assertEqual(launch_argv(spec, worktree='current', terminal='term_warm', spec_file='fixture.spec'),
                         ['orca', 'orchestration', 'worker-start', '--terminal', 'term_warm',
                          '--spec-file', 'fixture.spec'])
        with self.assertRaisesRegex(LaunchError, 'launch_terminal_invalid'):
            launch_argv(spec, worktree='current', terminal='invalid;terminal', spec_file='fixture.spec')
