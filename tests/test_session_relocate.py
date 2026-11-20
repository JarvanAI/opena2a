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
              patch('opena2a.cli_session.RelocationHost') as host):
            host.return_value.inspect.return_value = {'runtime': 'fixture-runtime'}
            args = ['session', 'relocate', '--terminal', 'term_fixture', '--to', 'fixture-target']
            self.assertEqual(main([*args, '--dry-run']), 0)
            self.assertEqual(json.loads(output.getvalue())['code'], 'preview')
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
