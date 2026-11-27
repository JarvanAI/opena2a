from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from opena2a.__main__ import main

NOW = '2031-05-01T12:00:00Z'


class RelocatePlanTests(unittest.TestCase):
    def test_relocate_dry_run_and_busy_session_are_read_only(self):
        from opena2a.ops.session_relocate import RelocateError

        with (TemporaryDirectory() as tmp, StringIO() as output, redirect_stdout(output),
              patch.dict('os.environ', {'OPENA2A_DATA_DIR': tmp}),
              patch('opena2a.ops.session_relocate.RelocationHost') as host):
            host.return_value.inspect.return_value = dict(runtime='fixture-runtime', launcher='wrapped',
                                                         launcher_shared_write=True, source_env={'HOME': tmp})
            args = ['session', 'relocate', '--terminal', 'term_fixture', '--to', 'fixture-target']
            self.assertEqual(main([*args, '--dry-run']), 0)
            view = json.loads(output.getvalue())
            self.assertEqual(view['code'], 'preview')
            self.assertEqual(view['launcher'], 'wrapped')
            self.assertIs(view['launcher_shared_write'], True)
            self.assertEqual(view['config_env'], 'inherited')
            self.assertNotIn(tmp, output.getvalue())
            self.assertFalse((Path(tmp) / 'session-relocate').exists())
            host.return_value.inspect.side_effect = RelocateError('session_busy')
            self.assertEqual(main(args), 2)
            self.assertFalse((Path(tmp) / 'session-relocate').exists())

    def test_relocate_approval_is_bound_to_plan(self):
        from opena2a.ops.operation_plan import OperationPlans, PlanError
        from unittest.mock import Mock

        with TemporaryDirectory() as tmp:
            store = OperationPlans(Path(tmp), clock=lambda: NOW)
            approved = store.create({'runtime': 'fixture-runtime', 'target': 'fixture-first'})
            pending = store.create({'runtime': 'fixture-runtime', 'target': 'fixture-second'})
            host = Mock()
            host.operator.return_value = (('authority', 'profile', 'fixture-rootorc'), 'term_operator', 'i', (8, 1))
            store.authorize(approved, host, pid=7)
            self.assertEqual(store.read(approved)['approval']['by'], 'rootorc')
            self.assertIsNone(store.read(pending)['approval'])
            store.authorize(approved, host, pid=7, revoke=True)
            self.assertTrue(store.read(approved)['revoked'])
            with self.assertRaisesRegex(PlanError, 'approval_revoked'):
                store.authorize(approved, host, pid=7)
            host.terminal.return_value = ('term_requester', 'i', (8, 1))
            store.authorize(pending, host, pid=7, human=True, asked_at=NOW)
            self.assertEqual(store.read(pending)['approval']['by'], 'human')
            unexpected = store.create({'runtime': 'fixture-runtime'})
            host.operator.return_value = None
            with self.assertRaisesRegex(PlanError, 'approval_required'):
                store.authorize(unexpected, host, pid=7)

class RelocateExecutionTests(unittest.TestCase):
    def setUp(self):
        from opena2a.ops.operation_plan import OperationPlans

        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = OperationPlans(self.root / 'state', clock=lambda: NOW)
        self.source = self.root / 'source' / 'fixture.jsonl'
        self.source.parent.mkdir()
        self.source.write_text('synthetic initial\n', encoding='utf-8')
        self.destination = self.root / 'destination' / 'fixture.jsonl'
        self.destination.parent.mkdir()
        config = self.root / 'fixture-config'
        config.mkdir(mode=0o700)
        (self.source.parent / 'memory').mkdir()
        (self.destination.parent / 'memory').mkdir()
        (self.source.parent / 'memory' / 'unique.md').write_text('synthetic memory', encoding='utf-8')
        (self.source.parent / 'memory' / 'collision.md').write_text('synthetic old', encoding='utf-8')
        (self.destination.parent / 'memory' / 'collision.md').write_text('synthetic target', encoding='utf-8')
        self.plan = {'runtime': 'fixture-runtime', 'handle': 'term_old', 'files': str(self.source),
                     'destination': str(self.destination), 'registry': ['fixture', 'fixture', 'agent'],
                     'run': None, 'session': 'fixture-session', 'target': 'fixture-target',
                     'config': str(config), 'source_env': {'HOME': str(self.root), 'CLAUDE_CONFIG_DIR': str(config)},
                     'launcher': 'direct', 'launcher_shared_write': False,
                     'launcher_identity': {'links': [], 'target': dict(path='fixture-launcher', device=1, inode=2,
                                                                      mtime_ns=3, size=4, mode=0o755)},
                     'memory': {'files': ['collision.md', 'unique.md'], 'conflicts': ['collision.md']}}
        self.plan_id = self.store.create(self.plan)
        from unittest.mock import Mock
        self.host = Mock()
        self.host.inspect.return_value = self.plan
        self.host.operator.return_value = (('fixture', 'fixture', 'rootorc'), 'term_operator', 'i', (100, 1))
        self.host.source_exited.return_value = True
        self.host.launch_replacement.return_value = {
            'handle': 'term_new', 'incarnation': 'fixture-incarnation', 'shell': [20, 1],
        }
        self.host.replacement_ready.return_value = True
        self.store.authorize(self.plan_id, self.host, pid=10)

    def test_claude_relocate_preserves_session_and_memory(self):
        from opena2a.ops.session_relocate import execute
        self.host.exit_source.side_effect = lambda *a: self.source.write_text('synthetic final\n', encoding='utf-8')
        self.assertEqual(execute(self.store, self.plan_id, self.host, pid=10), 'relocated')
        self.assertEqual(self.destination.read_text(encoding='utf-8'), 'synthetic final\n')
        self.assertFalse(self.source.exists())
        self.assertEqual((self.destination.parent / 'memory' / 'unique.md').read_text(encoding='utf-8'), 'synthetic memory')
        self.assertEqual((self.destination.parent / 'memory' / 'collision.md').read_text(encoding='utf-8'), 'synthetic target')
        self.assertEqual(execute(self.store, self.plan_id, self.host, pid=10), 'relocated')
        self.host.exit_source.assert_called_once()

    def test_relocate_failure_keeps_old_tab_and_restores_files(self):
        from opena2a.ops.session_relocate import execute, rollback
        self.host.replacement_ready.return_value = False
        self.assertEqual(execute(self.store, self.plan_id, self.host, pid=10), 'waiting_for_resume')
        self.host.close_source.assert_not_called()
        self.host.rollback_target.return_value = True
        self.assertEqual(rollback(self.store, self.plan_id, self.host, pid=10), 'rolled_back')
        self.assertEqual(self.source.read_text(encoding='utf-8'), 'synthetic initial\n')
        self.assertFalse(self.destination.exists())
        self.assertFalse((self.destination.parent / 'memory' / 'unique.md').exists())
        self.assertTrue((self.destination.parent / 'memory' / 'collision.md').is_file())
        self.host.close_source.assert_not_called()

    def test_duplicate_plan_for_same_transcript_is_rejected(self):
        from opena2a.ops.operation_plan import PlanError
        from opena2a.ops.session_relocate import create_plan

        with self.assertRaisesRegex(PlanError, 'relocation_plan_exists'):
            create_plan(self.store, {**self.plan, 'destination': str(self.root / 'other')})

    def test_rollback_preserves_memory_edited_in_the_replacement(self):
        from opena2a.ops.session_relocate import execute, rollback

        self.host.replacement_ready.return_value = False
        execute(self.store, self.plan_id, self.host, pid=10)
        changed = self.destination.parent / 'memory' / 'unique.md'
        changed.write_text('synthetic new work', encoding='utf-8')
        self.host.rollback_target.return_value = True
        self.assertEqual(rollback(self.store, self.plan_id, self.host, pid=10), 'rolled_back')
        self.assertEqual(changed.read_text(encoding='utf-8'), 'synthetic new work')
