import ctypes
import unittest
from unittest.mock import Mock, patch

import pywintypes

from agent import native_power as power


class NativeWakeTimerTests(unittest.TestCase):
    def setUp(self):
        self.create = self.enterContext(patch.object(power, "_create_timer", return_value=19))
        self.arm = self.enterContext(patch.object(power, "_set_timer", return_value=True))
        self.cancel = self.enterContext(patch.object(power, "_cancel_timer"))
        self.close = self.enterContext(patch.object(power, "_close_handle"))
        self.policy = self.enterContext(patch.object(power, "_wake_policy_allows_timer", return_value=None))

    def test_uses_absolute_filetime_and_cancels_once(self):
        due = []
        def record(handle, utc_time, period, callback, data, resume):
            due.append((handle, utc_time._obj.value, period, callback, data, resume))
            return True
        self.arm.side_effect = record
        # Stale last-error must not be mistaken for a currently unsupported timer.
        ctypes.set_last_error(50)
        timer = power.NativeWakeTimer(2_000_000_000.125)
        self.assertEqual(due, [(19, 136444736001250000, 0, None, None, True)])
        timer.close()
        timer.close()
        self.cancel.assert_called_once_with(19)
        self.close.assert_called_once_with(19)

    def test_reports_not_supported_on_success_and_closes_handle(self):
        def unsupported(*args):
            ctypes.set_last_error(50)
            return True
        self.arm.side_effect = unsupported
        with self.assertRaises(OSError) as exc:
            power.NativeWakeTimer(2_000_000_000)
        self.assertEqual(exc.exception.winerror, 50)
        self.cancel.assert_called_once_with(19)
        self.close.assert_called_once_with(19)

    def test_arm_error_and_invalid_time(self):
        for invalid in (float("nan"), float("inf"), 1e308, -11644473600):
            with self.assertRaises(ValueError):
                power.NativeWakeTimer(invalid)
        self.create.assert_not_called()
        self.arm.return_value = False
        with self.assertRaises(OSError):
            power.NativeWakeTimer(2_000_000_000)
        self.close.assert_called_once_with(19)

    def test_blocking_policy_declines_before_arming(self):
        self.policy.return_value = False
        with self.assertRaisesRegex(OSError, "电源计划"):
            power.NativeWakeTimer(2_000_000_000)
        self.create.assert_not_called()


class NativePowerChecks(unittest.TestCase):
    def test_active_ac_and_dc_wake_policies(self):
        supply = self.enterContext(patch.object(power.win32api, "GetSystemPowerStatus"))
        self.enterContext(patch.object(power, "_active_scheme", return_value=0))
        free = self.enterContext(patch.object(power, "_free_scheme"))
        ac = self.enterContext(patch.object(power, "_read_ac"))
        dc = self.enterContext(patch.object(power, "_read_dc"))
        for source, index, expected in ((1, 1, True), (1, 2, False), (0, 0, False), (0, 8, None)):
            with self.subTest(source=source, index=index):
                supply.return_value = {"ACLineStatus": source}
                selected, other = (ac, dc) if source == 1 else (dc, ac)
                def read(*args):
                    args[-1]._obj.value = index
                    return 0
                ac.reset_mock()
                dc.reset_mock()
                selected.side_effect = read
                self.assertIs(power._wake_policy_allows_timer(), expected)
                selected.assert_called_once()
                other.assert_not_called()
        self.assertEqual(free.call_count, 4)
        supply.return_value = {"ACLineStatus": 255}
        self.assertIsNone(power._wake_policy_allows_timer())

    def test_only_active_unlocked_normal_desktop_is_ready(self):
        desktop = Mock()
        opener = self.enterContext(patch.object(power.win32service, "OpenInputDesktop", return_value=desktop))
        name = self.enterContext(patch.object(power.win32service, "GetUserObjectInformation"))
        query = self.enterContext(patch.object(power, "_query_session"))
        release = self.enterContext(patch.object(power, "_free_session"))
        info = power._SessionInfoPrefix()
        def session(_server, _session, _cls, data, size):
            data._obj.value = ctypes.addressof(info)
            size._obj.value = ctypes.sizeof(info)
            return True
        query.side_effect = session
        for version, state, flags, screen, expected in (
            (1, 0, 1, "Default", True), (1, 0, 0, "Default", False),
            (1, 4, 1, "Default", False), (1, 0, -1, "Default", False),
            (1, 0, 1, "Winlogon", False), (2, 0, 1, "Default", False),
        ):
            with self.subTest(version=version, state=state, flags=flags, screen=screen):
                info.level = version
                info.data.level1.state = state
                info.data.level1.flags = flags
                name.return_value = screen
                self.assertEqual(power.desktop_ready(), expected)
        self.assertEqual(release.call_count, 6)
        self.assertEqual(desktop.CloseDesktop.call_count, 2)
        info.level = 1
        opener.side_effect = pywintypes.error(5, "OpenInputDesktop", "Access denied")
        self.assertFalse(power.desktop_ready())

    def test_idle_across_tick_wrap_and_disconnected_session(self):
        session = self.enterContext(patch.object(power.win32ts, "WTSQuerySessionInformation", return_value=0))
        last = self.enterContext(patch.object(power.win32api, "GetLastInputInfo", return_value=0xfffffff0))
        self.enterContext(patch.object(power.win32api, "GetTickCount", return_value=16))
        self.assertEqual(power.idle_seconds(), 0.032)
        last.return_value = 17
        self.assertIsNone(power.idle_seconds())
        session.return_value = 4
        last.reset_mock()
        self.assertIsNone(power.idle_seconds())
        last.assert_not_called()

    def test_display_requests_full_screen_and_query_errors_are_busy(self):
        power_state = self.enterContext(patch.object(power, "_query_power"))
        shell_state = self.enterContext(patch.object(power, "_query_notification"))
        for state, expected in [(1, False), (2, True), (3, True), (4, True), (5, False), (7, True)]:
            def state_query(result):
                result._obj.value = state
                return 0
            shell_state.side_effect = state_query
            power_state.return_value = 0
            self.assertEqual(power.display_in_use(), expected)
        shell_state.side_effect = None
        shell_state.return_value = -1
        self.assertTrue(power.display_in_use())
        shell_state.reset_mock()
        power_state.return_value = -1
        self.assertTrue(power.display_in_use())
        def display_request(level, source, count, dest, size):
            dest._obj.value = 2
            return 0
        power_state.side_effect = display_request
        self.assertTrue(power.display_in_use())
        shell_state.assert_not_called()

    def test_visit_gate_requires_all_three_checks(self):
        ready = self.enterContext(patch.object(power, "desktop_ready", return_value=True))
        idle = self.enterContext(patch.object(power, "idle_seconds", return_value=power.DESKTOP_IDLE_SECONDS - 1))
        busy = self.enterContext(patch.object(power, "display_in_use", return_value=False))
        self.assertFalse(power.visit_can_start())
        idle.return_value = None
        self.assertFalse(power.visit_can_start())
        idle.return_value = power.DESKTOP_IDLE_SECONDS
        self.assertTrue(power.visit_can_start())
        busy.return_value = True
        self.assertFalse(power.visit_can_start())
        ready.return_value = False
        idle.reset_mock()
        self.assertFalse(power.visit_can_start())
        idle.assert_not_called()

    def test_scoped_awake_restores_previous_state_after_error(self):
        with patch.object(power, "_set_execution_state", side_effect=[0x80000001, 0x80000003]) as request:
            with self.assertRaisesRegex(ValueError, "visit"):
                with power.keep_awake_for_visit():
                    raise ValueError("visit")
            self.assertEqual([c.args[0] for c in request.call_args_list], [0x80000003, 0x80000001])
        with patch.object(power, "_set_execution_state", return_value=0):
            with self.assertRaises(OSError):
                with power.keep_awake_for_visit():
                    self.fail("an unprotected visit must not start")
