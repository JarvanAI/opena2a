from contextlib import closing
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from opena2a.catalog.build import Catalog
from opena2a.quota.collect import _save_run
from opena2a.quota.forecast import load_quota_rules
from opena2a.quota.model import ParseResult
from opena2a.router.recommend import RouteRequest, recommend
from opena2a.router.records import record_finish, record_start, save_decision
from opena2a.router.rules import load_route_rules
from opena2a.store import open_db, open_db_readonly
from test_router_recommend import CODEX, ULTRA, combo

NOW = '2030-01-10T12:00:00Z'
TODAY = date(2030, 1, 10)


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'routing.sqlite'
        self.conn = self.enterContext(closing(open_db(self.path)))
        self.rules = load_route_rules()
        self.rows = [
            dict(combo('antigravity', 'gemini-4-neon', 'medium', 'medium', pool='gemini'), tok_per_sec=100),
            dict(combo('codex', 'gpt-6.2-sol', 'high', 'medium', cost=1), tok_per_sec=10, ttft_s=2.5),
            dict(combo('codex', 'gpt-6.2-sol', 'xhigh', 'medium', cost=2), tok_per_sec=120),
        ]
        _save_run(self.conn, 'codex-auth', NOW, ParseResult(active={'codex': CODEX.id}), None)

    def route(self):
        return recommend(self.conn, RouteRequest('suborc', 'investigation'), accounts=[ULTRA, CODEX],
                         rules=self.rules, quota_rules=load_quota_rules(), catalog=Catalog(self.rows, [], None, {}),
                         now=NOW, today=TODAY)

    def outcome(self, choice, candidate, status, *, task='investigation', rating=None, at=NOW):
        from dataclasses import replace
        from uuid import uuid4

        choice = replace(choice, route_id='r-' + uuid4().hex, task_kind=task)
        save_decision(self.conn, choice, at, self.rules.version)
        record_start(self.conn, choice.route_id, candidate.candidate_id, at, [])
        record_finish(self.conn, choice.route_id, candidate.candidate_id, at, [], status, rating)

    def test_quality_falls_back_until_five_task_samples_and_flags_union_of_bad_outcomes(self):
        from opena2a.router.telemetry import load_telemetry

        choice = self.route()
        target = next(item for item in choice.fallbacks if item.effort == 'high')
        for status, task, rating in (
            ('completed', 'investigation', None), ('completed', 'investigation', None),
            ('completed', 'investigation', None), ('rework', 'investigation', 'negative'),
            ('rejected', 'design', None), ('failed', 'design', None),
        ):
            self.outcome(choice, target, status, task=task, rating=rating)
        self.outcome(choice, target, 'failed', at='2029-11-01T12:00:00Z')
        with closing(open_db_readonly(self.path)) as reader:
            key = ('codex', 'gpt-6.2-sol', 'high', 'gpt-6.2-sol')
            stats = load_telemetry(reader, self.rows, task_kind='investigation', now=NOW)[key]
            self.assertEqual([stats[k] for k in (
                'total', 'completed', 'failed', 'rework_or_rejected', 'negative_ratings', 'success_rate',
            )], [6, 3, 1, 2, 1, 0.5])
            self.assertIn('quality_degraded', stats['advisory_flags'])
            self.outcome(choice, target, 'completed')
            stats = load_telemetry(reader, self.rows, task_kind='investigation', now=NOW)[key]
            self.assertEqual((stats['total'], stats['success_rate']), (5, 0.8))
            self.assertNotIn('quality_degraded', stats['advisory_flags'])

    @unittest.skipUnless(hasattr(time, 'tzset'), 'requires local timezone switching')
    def test_cache_window_uses_local_dates_before_utc_midnight(self):
        from opena2a.router.telemetry import load_telemetry

        self.addCleanup(time.tzset)
        self.enterContext(patch.dict(os.environ, {'TZ': 'UTC-8'}))
        time.tzset()
        now = '2030-01-09T18:00:00Z'
        with self.conn:
            self.conn.executemany('INSERT INTO cache_stats VALUES (?, ?, ?, ?, ?, ?)', [
                ('2030-01-10', 'gpt-6.2-sol', 25, 75, 0, now),
                ('2030-01-03', 'gpt-6.2-sol', 100, 0, 0, now),
            ])
        stats = load_telemetry(self.conn, self.rows, task_kind='investigation', now=now)
        self.assertEqual(stats['codex', 'gpt-6.2-sol', 'high', 'gpt-6.2-sol']['cache_hit_rate'], 0.75)

    def test_shadow_rank_can_change_while_live_rank_and_configured_default_stay_fixed(self):
        choice = self.route()
        day = datetime.fromisoformat(NOW).astimezone().date()
        with self.conn:
            self.conn.executemany('INSERT INTO cache_stats VALUES (?, ?, ?, ?, ?, ?)', [
                (day.isoformat(), ' GPT-6.2-SOL ', 100_000, 20_000, 0, NOW),
                ((day - timedelta(days=6)).isoformat(), 'gpt-6.2-sol', 50_000, 0, 30_000, NOW),
                ((day - timedelta(days=7)).isoformat(), 'GPT-6.2-SOL', 0, 999_999, 0, NOW),
                ((day + timedelta(days=1)).isoformat(), 'gpt-6.2-sol', 0, 999_999, 0, NOW),
                (day.isoformat(), 'Gemini-4-Neon-Medium', 50, 100, 50, NOW),
            ])
        current = self.route()
        self.assertEqual((current.primary.model, current.primary.telemetry['shadow_rank']), ('gemini-4-neon', 1))
        self.assertEqual(current.primary.telemetry['cache_hit_rate'], 0.5)
        self.assertEqual([item.effort for item in current.fallbacks], [item.effort for item in choice.fallbacks])
        slow, fast = current.fallbacks
        self.assertEqual([slow.effort, fast.effort], ['high', 'xhigh'])
        self.assertEqual(slow.telemetry['ttft_s'], 2.5)
        self.assertEqual(slow.telemetry['cache_hit_rate'], 0.1)
        self.assertEqual(set(slow.telemetry['advisory_flags']), {'slow_speed', 'low_cache_hit'})
        self.assertEqual((slow.telemetry['shadow_rank'], fast.telemetry['shadow_rank']), (3, 2))
        save_decision(self.conn, current, NOW, self.rules.version)
        stored = json.loads(self.conn.execute('SELECT payload FROM decisions').fetchone()[0])
        self.assertEqual(stored['fallbacks'][0]['telemetry'], slow.telemetry)
