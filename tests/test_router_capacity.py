import unittest

from opena2a.quota.accounts import Account
from opena2a.quota.collect import QuotaRow
from opena2a.router.rules import load_route_rules

from opena2a.router import capacity


NOW = '2030-01-01T12:00:00Z'


def window(period, used, *, flags=(), reset='2030-01-01T15:00:00Z'):
    return QuotaRow(
        '<test>', 'codex', 'default', period, used, reset, NOW, 'orca', 0, flags, 'ok',
    )


class CapacityTests(unittest.TestCase):
    def setUp(self):
        self.rules = load_route_rules()

    def test_capacity_uses_task_delta_and_tightest_window(self):
        heavy = [capacity.TaskDelta('weekly', points) for points in (48, 50, 60)]
        light = [capacity.TaskDelta('weekly', points) for points in (3, 5, 7)]
        first = capacity.estimate_capacity([window('weekly', 10)], heavy, self.rules, NOW,
                                           expected_periods=('weekly',))
        second = capacity.estimate_capacity([window('weekly', 70)], light, self.rules, NOW,
                                            expected_periods=('weekly',))
        self.assertEqual(first.tasks_remaining, 1.8)
        self.assertEqual(second.tasks_remaining, 6)
        combined = capacity.estimate_capacity(
            [window('weekly', 70), window('5h', 90)], light + [capacity.TaskDelta('5h', 5)] * 3,
            self.rules, NOW, expected_periods=('5h', 'weekly'),
        )
        self.assertEqual((combined.tasks_remaining, combined.limiting_period), (2, '5h'))

    def test_capacity_unknown_when_samples_or_expected_windows_missing(self):
        deltas = [capacity.TaskDelta('weekly', 5)] * 3
        result = capacity.estimate_capacity([window('weekly', 40)], deltas, self.rules, NOW,
                                            expected_periods=('5h', 'weekly'))
        self.assertIsNone(result.tasks_remaining)
        self.assertEqual(result.quality, 'insufficient_samples')
        windows = {reading.period: reading for reading in result.windows}
        self.assertEqual((windows['weekly'].sample_count, windows['weekly'].tasks_remaining), (3, 12))
        self.assertEqual(windows['5h'].sample_count, 0)
        for flags, reset, expected in [
            (('stale',), None, 'insufficient_samples'),
            ((), NOW, 'insufficient_samples'),
            ((), None, 'exhausted'),
        ]:
            result = capacity.estimate_capacity([window('weekly', 100, flags=flags, reset=reset)], [],
                                                self.rules, NOW, expected_periods=('5h', 'weekly'))
            self.assertEqual(result.quality, expected)

    def test_expected_windows_are_configured_by_plan_and_pool(self):
        for agent, plan, pool, periods in (
            ('codex', 'plus', 'default', ('5h', 'weekly')),
            ('codex', 'prolite', 'default', ('weekly',)),
            ('codex', 'free', 'default', ('monthly',)),
            ('codex', 'pro', 'default', ()),
            ('antigravity', 'pro', 'argon', ('weekly',)),
            ('antigravity', 'ultra', 'gemini', ('5h', 'weekly')),
            ('antigravity', 'ultra', 'argon', ()),
            ('claude', 'pro', 'default', ('5h', 'weekly')),
            ('cursor', 'legacy', 'other', ('monthly',)),
            ('grok', None, 'default', ('weekly',)),
        ):
            with self.subTest(agent=agent, plan=plan, pool=pool):
                account = Account('<test>', agent, plan, None, None, True)
                self.assertEqual(self.rules.expected_periods(account, pool), periods)
