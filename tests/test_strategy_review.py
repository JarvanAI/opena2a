from dataclasses import replace
import json
import os
from pathlib import Path
import stat
import tempfile
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch

from opena2a.daemon.service import private_lock
from opena2a.strategy_config import LlmReviewSettings
from opena2a.strategy_review_diff import build_diff
from opena2a import strategy_review as review
from test_strategy_review_diff import route, snapshot


GOOD = {
    'verdict': 'ok', 'summary': '策略核对完成',
    'findings': [{'severity': 'info', 'category': 'other', 'scope': 'rootorc/design',
                  'rule_id': None, 'message': '检查候选顺序'}],
}


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'strategy'
        self.enterContext(patch.dict(os.environ, {'OPENA2A_CONFIG_DIR': str(self.root.parent)}))
        self.settings = replace(LlmReviewSettings(), enabled=True)
        self.provider = Mock()
        self.provider.review.return_value = GOOD

    def diff(self, task='design'):
        return build_diff(snapshot(), snapshot([route(task)]), 'confirmed')

    def run_review(self, diff=None, *, now='2030-01-02T12:00:00Z', **options):
        return review.run_review(self.root, diff or self.diff(), self.settings, self.provider, now=now, **options)

    def index(self):
        return json.loads((self.root / 'review-index.json').read_text(encoding='utf-8'))

    def test_validates_every_output_field_and_does_not_persist_raw_invalid_output(self):
        (self.root.parent / 'private-markers.txt').write_text('private-marker-fixture\n', encoding='utf-8')
        invalid = [
            {**GOOD, 'verdict': []}, {**GOOD, 'extra': True},
            *({**GOOD, 'summary': summary} for summary in ('', 'x' * 161, 'line\nbreak', 'private-marker-fixture')),
            {**GOOD, 'findings': GOOD['findings'] * 6},
            *({**GOOD, 'findings': [{**GOOD['findings'][0], **bad}]} for bad in (
                {'rule_id': 'fixture'}, {'severity': 'critical'}, {'category': 'fixture'}, {'scope': 'rootorc/design?'},
                {'message': 'x' * 141}, {'message': 'fixture' + '@example.com'}, {'extra': 1},
            )),
        ]
        for result in invalid:
            self.provider.review.return_value = result
            self.assertEqual(self.run_review(refresh=True, ignore_limit=True)['error_code'], 'review_invalid_output')
        self.assertFalse(list((self.root / 'reviews').glob('*.json')))
        self.assertNotIn('private-marker-fixture', (self.root / 'review-index.json').read_text(encoding='utf-8'))

    def test_cache_hit_uses_no_quota_and_writes_only_private_json(self):
        self.assertIsNone(review.cached_review(self.root, self.diff(), self.settings))
        self.assertFalse(self.root.exists())
        first = self.run_review()
        self.assertEqual(first['status'], 'ok')
        self.assertEqual(first['result'], GOOD)
        self.assertEqual(self.run_review()['status'], 'cached')
        self.provider.review.assert_called_once()
        self.assertEqual(sum(self.index()['daily_calls'].values()), 1)
        for directory in (self.root, self.root / 'reviews'):
            if os.name == 'posix':
                self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        for path in [*(self.root / 'reviews').iterdir(), self.root / 'review-index.json', self.root / 'review.lock']:
            if os.name == 'posix':
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_limits_follow_local_days_and_skip_local_failures(self):
        self.settings = replace(self.settings, max_daily_calls=1)
        self.provider.review.side_effect = review.ReviewError('review_credential_missing', attempted=False)
        self.assertEqual(self.run_review()['error_code'], 'review_credential_missing')
        self.assertEqual(sum(self.index()['daily_calls'].values()), 0)
        self.provider.review.side_effect = None
        self.assertEqual(self.run_review(self.diff('review'))['status'], 'ok')
        self.assertEqual(self.run_review(self.diff('validate'))['error_code'], 'review_daily_limit')
        self.assertEqual(self.run_review(self.diff('validate'), now='2030-01-03T12:00:00Z')['status'], 'ok')
        self.assertEqual(self.provider.review.call_count, 3)

    def test_failure_cooldown_and_refresh_cannot_replace_success(self):
        first = self.run_review()
        self.provider.review.side_effect = review.ReviewError('review_timeout')
        self.assertEqual(self.run_review(refresh=True)['error_code'], 'review_timeout')
        self.assertEqual(review.cached_review(self.root, self.diff(), self.settings), first)
        other = self.diff('review')
        self.assertEqual(self.run_review(other)['error_code'], 'review_timeout')
        self.assertEqual(self.run_review(other)['error_code'], 'review_cooldown')
        self.provider.review.assert_called()
        self.assertEqual(self.provider.review.call_count, 3)

    def test_lock_is_released_and_concurrency_reserves_capacity(self):
        self.settings = replace(self.settings, max_daily_calls=1, cooldown_minutes=0)
        entered, leave = Event(), Event()
        results = []

        def provider(*args, **kwargs):
            entered.set()
            if not leave.wait(5):
                raise AssertionError('test did not release Provider')
            return GOOD

        self.provider.review.side_effect = provider
        worker = Thread(target=lambda: results.append(self.run_review()))
        worker.start()
        try:
            self.assertTrue(entered.wait(5))
            with private_lock(self.root / 'review.lock', blocking=False):
                self.assertEqual(sum(self.index()['daily_calls'].values()), 1)
            self.assertEqual(self.run_review()['error_code'], 'review_cooldown')
            self.assertEqual(self.run_review(self.diff('review'))['error_code'], 'review_daily_limit')
        finally:
            leave.set()
            worker.join(5)
        self.assertEqual(results[0]['status'], 'ok')

    def test_disabled_empty_and_automatic_cooldown_skip_provider(self):
        self.settings = replace(self.settings, enabled=False)
        self.assertEqual(self.run_review(automatic=True)['error_code'], 'review_disabled')
        empty = build_diff(snapshot(), snapshot(), 'confirmed')
        self.assertEqual(self.run_review(empty)['error_code'], 'review_no_changes')
        self.assertFalse(self.root.exists())
        self.settings = replace(self.settings, enabled=True)
        self.assertEqual(self.run_review(automatic=True)['status'], 'ok')
        self.assertEqual(self.run_review(self.diff('review'), automatic=True)['error_code'], 'review_cooldown')
        self.assertEqual(self.run_review(self.diff('review'), automatic=True, refresh=True)['status'], 'ok')

    def test_stopped_queue_does_not_reserve_or_call_provider(self):
        stop = Event()
        stop.set()
        result = self.run_review(stop=stop, automatic=True)
        self.assertEqual((result['status'], result['error_code']), ('skipped', 'review_stopped'))
        self.assertFalse(self.root.exists())
        self.provider.review.assert_not_called()
