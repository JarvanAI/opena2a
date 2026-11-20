from contextlib import closing
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from opena2a.quota.accounts import Account
from opena2a.quota.collect import QuotaRow

NOW = '2031-05-01T12:00:00Z'
RESET = '2031-05-01T13:00:00Z'
CLAUDE = Account('<claude-fixture>', 'claude', 'pro', None, None, True)
AGY = Account('<agy-fixture>', 'antigravity', 'ultra', None, None, True, agyw_profile='fixture')
FIVE_HOURS = QuotaRow(CLAUDE.id, 'claude', 'default', '5h', 90, RESET, NOW, 'orca', 0, (), 'ok')
WEEKLY = replace(FIVE_HOURS, period='weekly', used_percent=95)


class RootorcBackupTests(unittest.TestCase):
    def test_claude_backup_thresholds_require_fresh_attribution(self):
        from opena2a.ops.rootorc_handoff import quota_threshold

        self.assertEqual(quota_threshold([FIVE_HOURS], CLAUDE.id, NOW), 'threshold')
        self.assertEqual(quota_threshold([WEEKLY], CLAUDE.id, NOW), 'threshold')
        self.assertEqual(quota_threshold([replace(FIVE_HOURS, flags=('stale',))], CLAUDE.id, NOW), 'stale')
        self.assertEqual(quota_threshold([replace(FIVE_HOURS, resets_at=NOW)], CLAUDE.id, NOW), 'stale')
        self.assertEqual(quota_threshold([FIVE_HOURS], '<claude-unattributed>', NOW), 'stale')
        self.assertEqual(quota_threshold([replace(FIVE_HOURS, used_percent=100)], CLAUDE.id, NOW), 'exhausted')

    def test_backup_routes_skip_paused_and_exhausted_pools(self):
        from opena2a.ops.rootorc_handoff import backup_routes

        rows = [
            dict(agent='antigravity', model='claude-opus-5-5', cli_model_id='opus-fixture',
                 effort=None, pool='claude-gpt'),
            dict(agent='antigravity', model='gemini-4-carbon', cli_model_id='carbon-fixture',
                 effort='high', pool='gemini'),
        ]
        routes = backup_routes(rows, [AGY], date(2031, 5, 1))
        self.assertEqual([item['model'] for item in routes], ['claude-opus-5-5', 'gemini-4-carbon'])
        paused = replace(AGY, paused_until=date(2031, 5, 2))
        self.assertEqual(backup_routes(rows, [paused], date(2031, 5, 1)), [])
        self.assertEqual(backup_routes(rows, [paused], date(2031, 5, 2)), routes)
        pro = replace(AGY, plan='pro')
        self.assertEqual([item['model'] for item in backup_routes(rows, [pro], date(2031, 5, 1))],
                         ['gemini-4-carbon'])

    def test_backup_start_is_once_per_rootorc(self):
        from opena2a.ops.operation_plan import OperationPlans
        from opena2a.ops.rootorc_handoff import start_backup

        with TemporaryDirectory() as tmproot:
            store = OperationPlans(Path(tmproot), clock=lambda: NOW)
            route = {'account': AGY.id, 'pool': 'gemini'}
            plan_id = store.create({'runtime': 'fixture-runtime', 'routes': [route]})
            host = Mock()
            host.operator.return_value = (('fixture', 'fixture', 'rootorc'), 'term_owner', 'i', (2, 3))
            host.launch_backup.return_value = 'term_backup'
            store.authorize(plan_id, host, pid=10)
            self.assertEqual(start_backup(store, plan_id, host, route), 'launched')
            self.assertEqual(start_backup(store, plan_id, host, route), 'launched')
            host.launch_backup.assert_called_once()
