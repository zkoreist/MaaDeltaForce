from __future__ import annotations

import unittest

from agent.accounts import MAX_ACCOUNT_SLOTS, MAX_REBIND_RETRIES, REBIND_RETRY_DELAY, AccountRunExit, RotationSchedule


class RotationScheduleTests(unittest.TestCase):
    def test_rejects_invalid_account_counts(self) -> None:
        for invalid in (0, MAX_ACCOUNT_SLOTS + 1, True, 2.5):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                RotationSchedule(invalid)

    def test_initial_pass_then_earliest_deadline_with_fair_ties(self) -> None:
        schedule = RotationSchedule(3)
        for slot, due in ((1, 500), (2, 300), (3, 300)):
            self.assertEqual(schedule.next_account(), (slot, 0))
            self.assertTrue(schedule.record_result(slot, AccountRunExit.FINISHED, 100, due))

        self.assertEqual(schedule.next_account(), (2, 300))
        schedule.record_result(2, AccountRunExit.PARTIAL, 300, 290)
        self.assertEqual(schedule.next_account(), (3, 300))
        schedule.record_result(3, AccountRunExit.FINISHED, 300, 600)
        self.assertEqual(schedule.next_account(), (2, 300))
        schedule.record_result(2, AccountRunExit.FINISHED, 310, 700)
        self.assertEqual(schedule.next_account(), (1, 500))

    def test_login_or_verification_suspends_only_affected_accounts(self) -> None:
        schedule = RotationSchedule(2)
        self.assertFalse(schedule.record_result(1, AccountRunExit.NEEDS_LOGIN, 100))
        self.assertEqual(schedule.next_account(), (2, 0))
        self.assertFalse(schedule.record_result(2, AccountRunExit.NEEDS_SECURITY_VERIFICATION, 101))
        self.assertIsNone(schedule.next_account())

    def test_unconfirmed_exit_halts_all_accounts(self) -> None:
        schedule = RotationSchedule(2)
        self.assertFalse(schedule.record_result(1, AccountRunExit.UNSAFE_TO_SWITCH, 100))
        self.assertIsNone(schedule.next_account())

    def test_unstarted_visit_keeps_its_place_without_spending_retries(self) -> None:
        schedule = RotationSchedule(2)
        for _ in range(MAX_REBIND_RETRIES + 1):
            self.assertTrue(schedule.record_result(1, AccountRunExit.DESKTOP_UNAVAILABLE, 100))
        self.assertEqual(schedule.next_account(), (1, 0))
        self.assertTrue(schedule.record_result(1, AccountRunExit.FINISHED, 100, 300))
        self.assertEqual(schedule.next_account(), (2, 0))

    def test_retry_budget_is_per_account_and_resets_on_success(self) -> None:
        schedule = RotationSchedule(2)
        for i in range(MAX_REBIND_RETRIES):
            self.assertTrue(schedule.record_result(1, AccountRunExit.FAILED, 100 + i, 200))
        self.assertTrue(schedule.record_result(2, AccountRunExit.FAILED, 300))
        self.assertEqual(schedule.next_account(), (1, 100 + MAX_REBIND_RETRIES - 1 + REBIND_RETRY_DELAY))

        schedule.record_result(1, AccountRunExit.FINISHED, 110, 220)
        for i in range(MAX_REBIND_RETRIES):
            self.assertTrue(schedule.record_result(1, AccountRunExit.FAILED, 300 + i))
        self.assertFalse(schedule.record_result(1, AccountRunExit.FAILED, 400))
        self.assertEqual(schedule.next_account(), (2, 300 + REBIND_RETRY_DELAY))

    def test_missing_or_invalid_waits_cannot_spin(self) -> None:
        for invalid in (None, 0, -1, float('nan'), float('inf')):
            with self.subTest(invalid=invalid):
                schedule = RotationSchedule(1)
                for i in range(MAX_REBIND_RETRIES):
                    self.assertTrue(schedule.record_result(1, AccountRunExit.PARTIAL, 100 + i, invalid))
                    self.assertEqual(schedule.next_account(), (1, 100 + i + REBIND_RETRY_DELAY))
                self.assertFalse(schedule.record_result(1, AccountRunExit.PARTIAL, 120, invalid))
                self.assertIsNone(schedule.next_account())
