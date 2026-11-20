from dataclasses import replace
import unittest

from opena2a.quota.collect import QuotaRow
from test_daemon_delivery import START


VERSIONS = {'grok-switch': '0.5.0', 'grok': '1.0.89'}
GLOBAL = '<grok-global>'
TARGET = '<grok-next>'
ROW = QuotaRow(TARGET, 'grok', 'default', 'weekly', 30, '2031-05-05T12:00:00Z', START,
               'grok-switch', 0, (), 'ok')


class GrokPlaybookTests(unittest.TestCase):
    def advise(self, **changes):
        from opena2a.ops.grok import advise_isolation

        params = dict(versions=VERSIONS, global_account=GLOBAL, target=TARGET, rows=(ROW,), now=START,
                      quota_checks={'expired': (0, 0), 'near_expiry': (0, 0), 'unauthorized': (0, 0)},
                      shared_lock_verified=True, approved=True)
        return advise_isolation(**(params | changes))

    def test_missing_read_only_quota_or_shared_lock_keeps_advice_only(self):
        for evidence in (
            dict(quota_checks=None),
            dict(quota_checks={'expired': (0, 0), 'near_expiry': (0, 0), 'unauthorized': (1, 0)}),
            dict(shared_lock_verified=False),
        ):
            self.assertEqual(self.advise(**evidence), 'advice_only')

    def test_fresh_non_global_account_and_case_approval_are_required(self):
        self.assertEqual(self.advise(), 'isolation_review_ready')
        self.assertEqual(self.advise(approved=False), 'approval_required')
        self.assertEqual(self.advise(target=GLOBAL), 'target_unverified')
        self.assertEqual(self.advise(global_account=None), 'target_unverified')
        for rows in ((), (replace(ROW, used_percent=100),), (replace(ROW, flags=('stale',)),)):
            self.assertEqual(self.advise(rows=rows), 'quota_unavailable')
        self.assertEqual(self.advise(versions={}), 'unsupported_version')

    def test_unavailable_oauth_requires_human_review(self):
        from opena2a.ops.grok import isolation_result

        for error in ('invalid_grant', 'reauthRequired'):
            self.assertEqual(isolation_result(GLOBAL, TARGET, active=GLOBAL, isolated=TARGET, error=error),
                             'human_required')
        self.assertEqual(isolation_result(GLOBAL, TARGET, active=GLOBAL, isolated=TARGET), 'verified')
        self.assertEqual(isolation_result(GLOBAL, TARGET, active=TARGET, isolated=TARGET), 'outcome_unknown')
