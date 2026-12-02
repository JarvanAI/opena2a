from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from types import SimpleNamespace as NS

from opena2a.store import MIGRATIONS, open_db, open_db_readonly

NOW = '2030-01-01T12:00:00Z'
END = '2030-01-01T12:15:00Z'


def candidate(account, used=94):
    window = NS(estimate=NS(period='weekly', median_points=None), row=NS(used_percent=used), status='ok')
    return NS(account=account, quota=NS(pool='default', capacity=NS(limiting_period=None), windows=(window,)))


class ReservationTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'routing.sqlite'
        self.conn = self.enterContext(closing(open_db(self.path)))

    def test_migration_and_unmigrated_readonly(self):
        from opena2a.router.reservations import active_reservations

        with closing(open_db_readonly(self.path)) as reader:
            self.assertEqual(active_reservations(reader, '<fixture>', 'default', now=NOW), (0, 0.0))
        self.assertEqual(self.conn.execute('PRAGMA busy_timeout').fetchone()[0], 5000)
        self.assertEqual(self.conn.execute('PRAGMA user_version').fetchone()[0], len(MIGRATIONS))
        with self.conn:
            self.conn.execute('DROP TABLE quota_reservations')
        with closing(open_db_readonly(self.path)) as reader:
            self.assertEqual(active_reservations(reader, '<fixture>', 'default', now=NOW), (0, 0.0))

    def test_atomic_spillover_pinning_and_exhaustion(self):
        from opena2a.router.reservations import acquire_reservation, active_reservations, ReservationError

        choices = (candidate('<first>'), candidate('<second>'))
        ready = Barrier(2)

        def reserve():
            with closing(open_db(self.path)) as conn:
                ready.wait(timeout=5)
                return acquire_reservation(conn, candidates=choices, estimated_points_fn=lambda _: 5, now=NOW)

        with ThreadPoolExecutor(2) as workers:
            calls = [workers.submit(reserve) for _ in range(2)]
            results = [call.result(timeout=10) for call in calls]
        self.assertEqual({way.account for _, way in results}, {'<first>', '<second>'})
        self.assertEqual(len({rid for rid, _ in results}), 2)
        self.assertEqual(active_reservations(self.conn, '<first>', 'default', now=NOW), (1, 5.0))
        for shortlist in (choices, choices[:1]):
            with self.assertRaisesRegex(ReservationError, '^quota_pool_reserved$'):
                acquire_reservation(self.conn, candidates=shortlist, estimated_points_fn=lambda _: 5, now=NOW)

    def test_first_dispatch_can_reserve_a_nearly_exhausted_pool(self):
        from opena2a.router.reservations import acquire_reservation, active_reservations, ReservationError

        almost_full, fallback = candidate('<first>', 98), candidate('<second>')

        def reserve(*choices):
            return acquire_reservation(self.conn, candidates=choices, estimated_points_fn=lambda _: 5, now=NOW)

        _, first = reserve(almost_full, fallback)
        self.assertIs(first, almost_full)
        self.assertEqual(active_reservations(self.conn, almost_full.account, 'default', now=NOW), (1, 5.0))
        _, second = reserve(almost_full, fallback)
        self.assertIs(second, fallback)
        with self.assertRaisesRegex(ReservationError, '^quota_pool_reserved$'):
            reserve(almost_full, candidate('<exhausted>', 100))

    def test_ttl_cap_binding_and_targeted_idempotent_release(self):
        from opena2a.router.reservations import (
            acquire_reservation, active_reservations, bind_reservation, release_reservation,
        )

        choice = (candidate('<first>', 0),)
        for ttl in (15, 90):
            rid, _ = acquire_reservation(self.conn, candidates=choice, estimated_points_fn=lambda _: 5,
                                         ttl_minutes=ttl, now=NOW)
            with self.conn:
                bind_reservation(self.conn, rid, route_id='r-fixture', dispatch_id=f'ctx_{ttl}', now=NOW)
        self.assertEqual(active_reservations(self.conn, '<first>', 'default', now=END), (0, 0.0))
        with self.conn:
            for _ in range(2):
                release_reservation(self.conn, route_id='r-fixture', dispatch_id='ctx_15', now=NOW)
        self.assertEqual(active_reservations(self.conn, '<first>', 'default', now=NOW), (1, 5.0))

    def test_reservation_evidence_is_opt_in_and_strategy_isolated(self):
        from opena2a.catalog.build import Catalog
        from opena2a.quota.collect import _save_run
        from opena2a.quota.forecast import load_quota_rules
        from opena2a.quota.model import ParseResult
        from opena2a.router.recommend import RouteRequest, recommend
        from opena2a.router.reservations import acquire_reservation
        from opena2a.router.rules import load_route_rules
        from opena2a.strategy import _choice, evaluate_routes
        from test_router_recommend import CODEX, combo

        rows = [combo('codex', 'gpt-6.2-sol', 'high', 'medium')]
        kwargs = dict(accounts=[CODEX], catalog=Catalog(rows, [], None, {}), rules=load_route_rules(),
                      quota_rules=load_quota_rules(), now=NOW, today=date(2030, 1, 1))
        _save_run(self.conn, 'codex-auth', NOW, ParseResult(active={'codex': CODEX.id}), None)
        request = RouteRequest('worker', 'implement', difficulty='standard')
        plain = recommend(self.conn, request, **kwargs).primary
        self.assertIsNotNone(plain)
        acquire_reservation(self.conn, candidates=[plain], estimated_points_fn=lambda _: 5, now=NOW)
        observed = recommend(self.conn, request, include_reservations=True, **kwargs).primary
        self.assertEqual(_choice(observed), _choice(plain))
        self.assertEqual(observed.quota.to_payload()['reserved_points'], 5.0)
        self.assertEqual(observed.quota.to_payload()['active_reservations'], 1)
        strategy = dict(evaluate_routes(self.conn, **kwargs))[request].primary
        self.assertEqual(_choice(strategy), _choice(plain))
        self.assertNotIn('reserved_points', strategy.quota.to_payload())
        self.assertNotIn('worktree_path', _choice(strategy))
