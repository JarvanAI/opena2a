from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from opena2a.catalog.aa import save_snapshot as save_aa
from opena2a.catalog.inventory import collect
from opena2a.daemon.delivery import HumanChannel
from opena2a.router.rules import RULES_PATH
from opena2a.store import open_db

NOW = '2030-01-01T12:00:00Z'
LATER = '2030-01-02T12:00:00Z'


class StrategyWatchTests(unittest.TestCase):
    def setUp(self):
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = workspace / 'data'
        self.config = workspace / 'config'
        self.config.mkdir()
        self.enterContext(patch.dict(os.environ, {
            'OPENA2A_DATA_DIR': str(self.root), 'OPENA2A_CONFIG_DIR': str(self.config),
        }))
        self.conn = self.enterContext(closing(open_db()))
        self.rules_path = workspace / 'rules.toml'
        self.rules_path.write_bytes(RULES_PATH.read_bytes())
        self.enterContext(patch('opena2a.strategy.RULES_PATH', self.rules_path))
        self.write_config('rsi.toml', 'version = 1\nchannel = "feishu"\n')
        self.accounts('fixture-initial')
        self.expect('claude/fable')
        collect(self.conn, agents=['claude'], now=NOW)
        self.sender = self.enterContext(patch.object(HumanChannel, '_send_feishu', return_value=True))
        self.channel = HumanChannel(self.root)
        self.enterContext(patch('opena2a.cli_recommend.collect_quota',
                                side_effect=AssertionError('watch attempted quota collection')))

    def write_config(self, name, content):
        path = self.config / name
        path.write_text(content, encoding='utf-8')
        path.chmod(0o600)

    def accounts(self, identifier):
        self.write_config('accounts.toml', f'[[account]]\nid = "<{identifier}>"\nagent = "claude"\nplan = "pro"\n')
        self.write_config('account-labels.toml', f'[labels]\n"<{identifier}>" = "Private Fixture Display"\n')

    def expect(self, model):
        self.write_config('strategy-expectations.toml', f"""version = 1
[[expectation]]
id = "fixture-exclude"
kind = "exclude"
role = "rootorc"
model = "{model}"
origin = "Human 2030-01-01"
summary = "Fixture private policy"
""")

    def watch(self, at=NOW, **options):
        from opena2a.daemon.strategy import watch_strategy

        return watch_strategy(self.conn, root=self.root, channel=self.channel, now=at, rules_path=self.rules_path, **options)

    def snapshots(self):
        return sorted((self.root / 'strategy').glob('*-auto.json'))

    def test_daemon_watches_all_five_inputs_and_ignores_unchanged_inventory_and_quota(self):
        self.assertEqual(self.watch(), ())
        self.assertEqual(len(self.snapshots()), 1)
        save_aa(self.conn, 5, [{'slug': 'claude-opus-5-5-xhigh', 'name': 'Opus Fixture', 'evaluations': {}}], NOW)
        self.assertEqual(self.watch(), ())
        self.assertEqual(len(self.snapshots()), 2)
        collect(self.conn, agents=['antigravity'], runner=lambda _: 'gemini-4-neon-xhigh\tFixture', now=NOW)
        self.assertEqual(self.watch(), ())
        self.assertEqual(len(self.snapshots()), 3)
        self.accounts('fixture-next')
        self.assertEqual(self.watch(), ())
        self.assertEqual(len(self.snapshots()), 4)
        self.rules_path.write_bytes(self.rules_path.read_bytes() + b'\n# changed fixture\n')
        self.assertEqual(self.watch(), ())
        self.assertEqual(len(self.snapshots()), 5)
        self.expect('claude/haiku')
        self.assertEqual(self.watch(), ())
        self.assertEqual(len(self.snapshots()), 6)
        collect(self.conn, agents=['antigravity'], runner=lambda _: 'gemini-4-neon-xhigh\tFixture', now=LATER)
        with self.conn:
            self.conn.execute('INSERT INTO quota_runs (source, started_at, ok) VALUES (?, ?, ?)', ('orca', LATER, 1))
        self.assertEqual(self.watch(LATER), ())
        self.assertEqual(len(self.snapshots()), 6)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM decisions').fetchone()[0], 0)

    def test_notice_has_only_counts_and_is_throttled_independently_per_category(self):
        from opena2a.strategy import confirm

        self.watch()
        confirm(self.root / 'strategy', self.snapshots()[0].name)
        self.accounts('fixture-moved')
        self.watch()
        self.assertEqual(self.sender.call_count, 1)
        first = self.sender.call_args.args[0]
        self.assertIn('需要 Human 核对', first)
        self.assertNotIn('期望违反', first)
        self.expect('claude/opus')
        self.watch()
        self.assertEqual(self.sender.call_count, 2)
        second = self.sender.call_args.args[0]
        self.assertIn('期望违反', second)
        self.assertNotIn('需要 Human 核对', second)
        self.accounts('fixture-again')
        self.watch()
        self.assertEqual(self.sender.call_count, 2)
        self.accounts('fixture-next-day')
        self.watch(LATER)
        self.assertEqual(self.sender.call_count, 3)
        last = self.sender.call_args.args[0]
        self.assertIn('期望违反', last)
        self.assertIn('需要 Human 核对', last)
        for body, _ in (call.args for call in self.sender.call_args_list):
            self.assertIn('核对策略', body)
            for private in ('Fixture', 'fixture', 'claude', '<', '%', '2030', '12:00'):
                self.assertNotIn(private, body)
        stored = json.loads(self.snapshots()[-1].read_text(encoding='utf-8'))
        self.assertFalse(stored['preview'])

    def enable_reviews(self, extra=''):
        self.write_config('rsi.toml', 'version = 1\nchannel = "feishu"\n[llm_review]\nenabled = true\n' + extra)

    def pending_notice(self):
        path = self.root / 'strategy' / 'rsi-watch.json'
        return json.loads(path.read_text(encoding='utf-8')).get('pending_notice')

    def test_first_violation_defers_and_then_merges_only_fixed_review_details(self):
        self.assert_first_violation_merges(45, '2030-01-01T12:01:01Z')

    def test_completed_review_merges_when_timeout_is_shorter_than_poll_interval(self):
        self.assert_first_violation_merges(30, '2030-01-01T12:01:00Z')

    def assert_first_violation_merges(self, timeout_seconds, next_poll):
        from concurrent.futures import Future

        self.enable_reviews(f'timeout_seconds = {timeout_seconds}\n')
        self.expect('claude/opus')
        jobs = {}
        future = Future()
        with patch('opena2a.daemon.strategy.DshStrategyReviewer') as provider:
            self.assertEqual(self.watch(schedule_review=lambda *args: future, review_jobs=jobs), ())
        provider.return_value.review.assert_not_called()
        self.sender.assert_not_called()
        notice = self.pending_notice()
        self.assertEqual(notice['counts'], {'expectations': 1})
        self.assertEqual(len(notice['cache_key']), 64)
        future.set_result({'status': 'ok', 'result': {
            'verdict': 'suspect_regression', 'summary': 'Fixture deepseek-flash <fixture> 22%',
            'findings': [{'message': 'Fixture free text'}] * 2,
        }})
        self.assertEqual(self.watch(next_poll, review_jobs=jobs), ())
        self.assertIsNone(self.pending_notice())
        self.sender.assert_called_once()
        message = self.sender.call_args.args[0]
        self.assertIn('1 条期望违反（LLM 审查：疑似回归，2 项发现）', message)
        for private in ('Fixture', 'deepseek', '<fixture>', '%', '2030'):
            self.assertNotIn(private, message)

    def test_running_review_and_daemon_restart_both_fall_back_next_cycle(self):
        from concurrent.futures import Future

        self.enable_reviews()
        self.expect('claude/opus')
        jobs = {}
        future = Future()
        self.watch(schedule_review=lambda *args: future, review_jobs=jobs)
        self.assertIsNotNone(self.pending_notice())
        self.watch('2030-01-01T12:00:50Z', review_jobs=jobs)
        self.sender.assert_called_once()
        self.assertNotIn('LLM', self.sender.call_args.args[0])
        self.assertIsNone(self.pending_notice())
        future.set_result({'status': 'failed', 'error_code': 'review_timeout'})
        self.assertEqual(self.watch('2030-01-01T12:01:40Z', review_jobs=jobs), ('strategy_review_timeout',))
        self.sender.assert_called_once()

        self.accounts('fixture-next-day')
        self.watch(LATER, schedule_review=lambda *args: Future(), review_jobs={})
        self.assertIsNotNone(self.pending_notice())
        self.watch('2030-01-02T12:00:05Z', review_jobs={})
        self.assertEqual(self.sender.call_count, 2)
        self.assertNotIn('LLM', self.sender.call_args.args[0])
        self.assertIsNone(self.pending_notice())

    def test_failed_review_and_failed_delivery_preserve_deterministic_notice(self):
        from concurrent.futures import Future
        from opena2a.daemon.delivery import FEISHU_FAILED

        self.enable_reviews()
        self.expect('claude/opus')
        future, jobs = Future(), {}
        self.watch(schedule_review=lambda *args: future, review_jobs=jobs)
        future.set_result({'status': 'failed', 'error_code': 'review_credential_missing'})
        self.sender.side_effect = [False, True]
        self.assertCountEqual(self.watch('2030-01-01T12:00:50Z', review_jobs=jobs),
                              ('strategy_review_unavailable', FEISHU_FAILED))
        self.assertIsNotNone(self.pending_notice())
        self.assertEqual(self.watch('2030-01-01T12:01:40Z', review_jobs=jobs), ())
        self.assertIsNone(self.pending_notice())
        self.assertEqual(self.sender.call_count, 2)
        self.assertEqual(self.sender.call_args_list[0], self.sender.call_args_list[1])
        self.assertEqual(self.sender.call_args.args[0], '策略有 1 条期望违反。回复“核对策略”开始。')

    def test_review_timeout_before_next_poll_sends_deterministic_notice(self):
        from concurrent.futures import Future

        self.enable_reviews()
        self.expect('claude/opus')
        future, jobs = Future(), {}
        self.watch(schedule_review=lambda *args: future, review_jobs=jobs)
        future.set_result({'status': 'failed', 'error_code': 'review_timeout'})
        self.assertEqual(self.watch('2030-01-01T12:01:00Z', review_jobs=jobs), ('strategy_review_timeout',))
        self.assertIsNone(self.pending_notice())
        self.sender.assert_called_once()
        self.assertEqual(self.sender.call_args.args[0], '策略有 1 条期望违反。回复“核对策略”开始。')

    def test_disabled_unchanged_and_comment_only_diffs_never_schedule(self):
        schedule = Mock(side_effect=AssertionError('unexpected review submission'))
        jobs = {}
        self.watch(schedule_review=schedule, review_jobs=jobs)
        self.enable_reviews()
        self.watch(schedule_review=schedule, review_jobs=jobs)
        self.rules_path.write_bytes(self.rules_path.read_bytes() + b'\n# Comment only\n')
        self.watch(schedule_review=schedule, review_jobs=jobs)
        schedule.assert_not_called()

    def test_confirmed_target_never_schedules_even_with_previous_baseline(self):
        from opena2a.strategy import confirm

        self.write_config('rsi.toml', 'version = 1\nbaseline = "previous"\n[llm_review]\nenabled = true\n')
        self.watch()
        self.accounts('fixture-reviewed')
        self.watch()
        target = self.snapshots()[-1]
        confirm(target.parent, target.name)
        (target.parent / 'rsi-watch.json').unlink()

        schedule = Mock()
        self.assertEqual(self.watch(schedule_review=schedule), ())
        schedule.assert_not_called()

    def test_new_snapshot_matching_confirmed_baseline_does_not_schedule(self):
        from opena2a.strategy import confirm

        self.write_config('rsi.toml', 'version = 1\nbaseline = "previous"\n[llm_review]\nenabled = true\n')
        self.watch()
        baseline = self.snapshots()[0]
        confirm(baseline.parent, baseline.name)
        self.accounts('fixture-different')
        self.watch()

        self.accounts('fixture-initial')
        schedule = Mock()
        self.assertEqual(self.watch(schedule_review=schedule), ())
        self.assertEqual(len(self.snapshots()), 3)
        schedule.assert_not_called()

    def test_explicit_cached_review_is_reused_without_scheduling(self):
        from contextlib import redirect_stdout
        from io import StringIO

        from opena2a.cli_strategy import main
        from opena2a.strategy import confirm
        from test_strategy_review import GOOD

        self.enable_reviews()
        self.watch()
        baseline = self.snapshots()[0]
        confirm(baseline.parent, baseline.name)
        self.expect('claude/opus')
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main(['snapshot', '--label', 'review']), 0)
        target = out.getvalue().strip()
        with patch('opena2a.strategy_review.DshStrategyReviewer') as reviewer, redirect_stdout(StringIO()):
            reviewer.return_value.review.return_value = GOOD
            self.assertEqual(main(['review', '--from', baseline.name, '--to', target]), 0)

        schedule = Mock()
        self.assertEqual(self.watch(schedule_review=schedule), ())
        self.assertEqual(len(self.snapshots()), 2)
        self.assertNotEqual(self.snapshots()[-1].name, target)
        schedule.assert_not_called()
        self.sender.assert_called_once()
        self.assertIn('LLM 审查', self.sender.call_args.args[0])

    def test_manual_review_is_reused_for_fresh_auto_snapshot_until_inputs_change(self):
        from contextlib import redirect_stdout
        from io import StringIO

        from opena2a.cli_strategy import main
        from opena2a.strategy import confirm

        self.enable_reviews()
        self.watch()
        baseline = self.snapshots()[0]
        confirm(baseline.parent, baseline.name)
        self.expect('claude/opus')
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main(['snapshot', '--label', 'review']), 0)
        target = out.getvalue().strip()
        with redirect_stdout(StringIO()):
            self.assertEqual(main(['review', '--mark-reviewed', '--from', baseline.name, '--to', target]), 0)

        schedule = Mock()
        self.assertEqual(self.watch(schedule_review=schedule), ())
        self.assertEqual(len(self.snapshots()), 2)
        self.assertNotEqual(self.snapshots()[-1].name, target)
        schedule.assert_not_called()
        self.sender.assert_called_once()
        self.assertEqual(self.sender.call_args.args[0], '策略有 1 条期望违反。回复“核对策略”开始。')

        expectations = self.config / 'strategy-expectations.toml'
        for path, old, new in (
            (self.rules_path, 'request a verified resolution or escalation', 'request a verified disposition'),
            (expectations, 'Fixture private policy', 'Fixture updated policy'),
        ):
            with self.subTest(path=path.name):
                body = path.read_text(encoding='utf-8')
                self.assertIn(old, body)
                path.write_text(body.replace(old, new), encoding='utf-8')
                schedule.reset_mock()
                self.assertEqual(self.watch(schedule_review=schedule), ())
                schedule.assert_called_once()
                path.write_text(body, encoding='utf-8')

        self.accounts('fixture-unreviewed')
        schedule.reset_mock()
        self.assertEqual(self.watch(schedule_review=schedule), ())
        schedule.assert_called_once()

    def test_independent_notice_is_only_for_suspect_regression_and_throttles_daily(self):
        from concurrent.futures import Future

        self.enable_reviews('notify_on = ["suspect_regression"]\n')
        self.watch()
        jobs = {}
        for index, (verdict, time) in enumerate((
            ('needs_human', '2030-01-01T12:00:10Z'),
            ('suspect_regression', '2030-01-01T12:01:00Z'),
            ('suspect_regression', '2030-01-01T12:02:00Z'),
        )):
            future = Future()
            self.write_config('strategy-expectations.toml', f'# Fixture {index}\n' +
                              (self.config / 'strategy-expectations.toml').read_text(encoding='utf-8'))
            with patch('opena2a.daemon.strategy.build_diff') as build:
                build.return_value.has_substantive_changes = True
                build.return_value.cache_key.return_value = 'f' * 64
                self.watch(time, schedule_review=lambda *args: future, review_jobs=jobs)
            future.set_result({'status': 'ok', 'result': {'verdict': verdict, 'findings': []}})
            self.watch(time, review_jobs=jobs)
        self.sender.assert_called_once()
        self.assertIn('策略有 LLM 审查发现疑似回归（0 项发现）', self.sender.call_args.args[0])

    def test_throttled_deterministic_risk_does_not_trigger_independent_notice(self):
        from concurrent.futures import Future

        self.enable_reviews()
        self.expect('claude/opus')
        self.watch()
        self.sender.assert_called_once()
        expectations = self.config / 'strategy-expectations.toml'
        self.write_config(expectations.name, '# Fixture comment\n' + expectations.read_text(encoding='utf-8'))
        future, jobs = Future(), {}
        self.watch('2030-01-01T12:00:50Z', schedule_review=lambda *args: future, review_jobs=jobs)
        future.set_result({'status': 'ok', 'result': {'verdict': 'suspect_regression', 'findings': []}})
        self.watch('2030-01-01T12:01:40Z', review_jobs=jobs)
        self.sender.assert_called_once()
