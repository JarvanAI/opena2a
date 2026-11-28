from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from opena2a.daemon.events import event_view, open_tool_failure, write_disposition
from opena2a.quota.accounts import Account
from opena2a.store import open_db

NOW = '2031-05-01T12:00:00Z'
LATER = '2031-05-01T12:05:00Z'
AGY = Account('<agy-a>', 'antigravity', 'ultra', 'fixture-account-source', None, True, 'fixture-profile')


class ToolFailureTests(unittest.TestCase):
    def setUp(self):
        self.conn = self.enterContext(closing(open_db(Path(self.enterContext(TemporaryDirectory())) / 'db.sqlite')))

    def open_ids(self):
        return [row[0] for row in self.conn.execute(
            "SELECT id FROM daemon_events WHERE code = 'tool_failed' AND closed_at IS NULL ORDER BY rowid")]

    def test_one_event_per_failure_until_it_is_resolved(self):
        open_tool_failure(self.conn, 'agy_launch', 'launch_statusline_skipped', NOW, agent='antigravity')
        open_tool_failure(self.conn, 'agy_launch', 'launch_statusline_skipped', LATER, agent='antigravity')
        open_tool_failure(self.conn, 'agy_switch', 'plan_expired', NOW, agent='antigravity')
        first, other = self.open_ids()
        view = event_view(self.conn, first, minimal=True)
        self.assertEqual((view['code'], view['scope'], view['evidence'], view['playbook']),
                         ('tool_failed', 'local', 'agy_launch:launch_statusline_skipped', 'P-tool-failure'))

        self.assertEqual(write_disposition(self.conn, other, 'escalate', 'manual_review', now=LATER), 'escalated')
        open_tool_failure(self.conn, 'agy_switch', 'plan_expired', LATER)
        self.assertEqual(self.open_ids(), [first, other])

        self.assertEqual(write_disposition(self.conn, first, 'resolve', 'recovered', now=LATER), 'resolved')
        open_tool_failure(self.conn, 'agy_launch', 'launch_statusline_skipped', LATER)
        self.assertEqual(self.open_ids()[:1], [other])
        self.assertEqual(len(self.open_ids()), 2)
        self.assertNotIn(first, self.open_ids())

    def test_only_fixed_tools_and_codes_are_recorded(self):
        for tool, code in (('bash', 'plan_expired'), ('agy_switch', 'fixture private text'), ('agy_switch', '')):
            with self.subTest(tool=tool, code=code), self.assertRaises(ValueError):
                open_tool_failure(self.conn, tool, code, NOW)
        self.assertEqual(self.open_ids(), [])

    def test_repairs_are_bound_to_the_failure_they_fix(self):
        from opena2a.ops.repairs import repairs_for

        view = {'code': 'tool_failed', 'evidence': 'agy_launch:launch_statusline_skipped'}
        self.assertEqual(repairs_for(view), ('agy_display_settings',))
        for other in ({**view, 'evidence': 'agy_launch:launch_unavailable'},
                      {**view, 'evidence': 'agy_switch:plan_expired'},
                      {**view, 'code': 'stalled'}, {'code': 'tool_failed', 'evidence': 'unknown'}):
            with self.subTest(view=other):
                self.assertEqual(repairs_for(other), ())

    def test_report_never_fails_the_tool(self):
        from opena2a.ops.repairs import report_failure

        with patch('opena2a.ops.repairs.open_db', side_effect=OSError('fixture')):
            self.assertIsNone(report_failure('agy_launch', 'launch_unavailable'))


class ProfileStatusLineTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.home)}))
        command = self.home / 'fixture-status'
        command.write_text('#!/bin/sh\n', encoding='utf-8')
        command.chmod(0o700)
        self.shared = {'statusLine': {'command': str(command)}, 'title': {'command': f'{command} --no-color'}}
        source = self.home / '.gemini/antigravity-cli/settings.json'
        source.parent.mkdir(parents=True)
        source.write_text(json.dumps({**self.shared, 'model': 'fixture'}), encoding='utf-8')

    def settings(self, profile):
        return self.home / '.agyw/homes' / profile / '.gemini/antigravity-cli/settings.json'

    def test_tracked_profiles_bootstrapped_without_agy_launch_get_the_status_line(self):
        from opena2a.ops.repairs import sync_agy_profiles

        bootstrapped = self.settings(AGY.agyw_profile)
        bootstrapped.parent.mkdir(parents=True)
        bootstrapped.write_text('{"trustedWorkspaces": {"/fixture": true}}', encoding='utf-8')
        untracked = replace(AGY, id='<agy-b>', agyw_profile='fixture-untracked', tracked=False)
        other_agent = replace(AGY, id='<codex-a>', agent='codex', agyw_profile='fixture-codex')
        for profile in ('fixture-untracked', 'fixture-codex'):
            self.settings(profile).parent.mkdir(parents=True)
        new = replace(AGY, id='<agy-c>', agyw_profile='fixture-not-bootstrapped')
        self.assertEqual(sync_agy_profiles(self.home, [AGY, untracked, other_agent, new]), [])
        self.assertEqual(json.loads(bootstrapped.read_text(encoding='utf-8')),
                         {'trustedWorkspaces': {'/fixture': True}, **self.shared})
        self.assertEqual(stat.S_IMODE(bootstrapped.stat().st_mode), 0o600)
        self.assertFalse(self.settings('fixture-untracked').exists())
        self.assertFalse(self.settings('fixture-codex').exists())
        self.assertFalse((self.home / '.agyw/homes/fixture-not-bootstrapped').exists())

    def test_unsynced_profiles_are_returned(self):
        from opena2a.ops.repairs import sync_agy_profiles

        target = self.settings(AGY.agyw_profile)
        target.parent.mkdir(parents=True)
        target.symlink_to(self.home / 'fixture-elsewhere.json')
        self.assertEqual(sync_agy_profiles(self.home, [AGY]), [AGY.agyw_profile])

    def test_display_repair_checks_every_tracked_profile(self):
        from opena2a.ops.repairs import run_repair

        self.settings(AGY.agyw_profile).parent.mkdir(parents=True)
        with (patch('opena2a.ops.agy_switch_host.default_home', return_value=self.home),
              patch('opena2a.ops.repairs.load_accounts', return_value=[AGY])):
            self.assertTrue(run_repair('agy_display_settings'))
            self.assertEqual(json.loads(self.settings(AGY.agyw_profile).read_text(encoding='utf-8')), self.shared)
            self.settings(AGY.agyw_profile).unlink()
            self.settings(AGY.agyw_profile).symlink_to(self.home / 'fixture-elsewhere.json')
            self.assertFalse(run_repair('agy_display_settings'))


if __name__ == '__main__':
    unittest.main()
