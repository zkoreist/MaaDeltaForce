import unittest
from unittest.mock import patch

import pywintypes

from agent import native_focus


class LaunchFocusTests(unittest.TestCase):
    def setUp(self):
        self.current = 10
        self.owners = {10: (1, 1), 20: (2, 2), 30: (3, 3), 40: (4, 4)}
        self.input_tick = self.enterContext(patch.object(native_focus.win32api, "GetLastInputInfo", return_value=100))
        self.enterContext(patch.object(native_focus.win32gui, "GetForegroundWindow", side_effect=lambda: self.current))
        self.enterContext(patch.object(native_focus.win32gui, "IsWindow", side_effect=self.owners.__contains__))
        self.enterContext(patch.object(native_focus.win32process, "GetWindowThreadProcessId", side_effect=self.owners.__getitem__))
        self.enterContext(patch.object(native_focus.win32gui, "IsWindowVisible", return_value=True))
        self.enterContext(patch.object(native_focus.win32gui, "IsIconic", return_value=False))
        self.ready = self.enterContext(patch.object(native_focus, "desktop_ready", return_value=True))
        self.idle = self.enterContext(patch.object(native_focus, "idle_seconds", return_value=20))
        self.restore = self.enterContext(patch.object(native_focus.win32gui, "SetForegroundWindow"))
        self.focus = native_focus.LaunchFocus()

    def test_cold_start_then_game_can_each_yield_to_busy_office(self):
        self.restore.side_effect = lambda hwnd: setattr(self, "current", hwnd)
        self.focus.before_transition()  # Cold launcher start
        self.current = 20
        self.focus.check_target(20)
        self.assertEqual(self.current, 10)
        self.focus.before_transition(20)  # Click that starts the game
        self.input_tick.return_value += 1  # User typing in office while game loads
        self.focus.observe_previous_window()
        self.current = 30
        self.focus.check_target(30)
        self.focus.finish_startup()
        self.assertEqual(self.current, 10)
        self.assertEqual([c.args for c in self.restore.call_args_list], [(10,), (10,)])

    def test_verified_menu_click_tick_carries_into_quick_login_and_rejects_later_input(self):
        focus = native_focus.LaunchFocus(allow_idle_launcher=True)
        focus.check_target(10, launcher=True)
        focus.before_transition(10)
        self.input_tick.return_value = 105
        self.current = 20  # The previously idle library's verified QQ dialog took focus.
        focus.after_menu_switch(105)
        focus.check_target(20, launcher=True)
        self.restore.assert_not_called()
        focus.before_transition(20)
        self.input_tick.return_value = 106
        with self.assertRaisesRegex(RuntimeError, "新的输入"):
            focus.after_menu_switch(105)

    def test_refused_restore_allows_only_idle_owned_window_and_stops_on_input(self):
        self.restore.side_effect = pywintypes.error(5, "SetForegroundWindow", "denied")
        self.focus.before_transition()
        self.current = 20
        self.focus.check_target(20)
        self.focus.before_transition(20)
        self.current = 30  # Game launches while the launcher was still foreground
        self.focus.check_target(30)
        self.focus.finish_startup()
        self.focus.check_target(30)
        self.input_tick.return_value += 1
        with self.assertRaisesRegex(RuntimeError, "用户输入"):
            self.focus.check_target(30)
        self.assertEqual(self.restore.call_count, 2)

    def test_null_foreground_during_restore_can_settle_on_office_without_another_request(self):
        self.focus.before_transition()
        self.current = 20
        self.restore.side_effect = lambda _: setattr(self, "current", 0)
        with patch.object(native_focus.time, "sleep", side_effect=lambda _: setattr(self, "current", 10)) as poll:
            self.focus.check_target(20, launcher=True)
        self.restore.assert_called_once_with(10)
        self.assertEqual(poll.call_count, 1)
        self.assertEqual(self.current, 10)

    def test_null_foreground_wait_stops_on_lock_input_other_launcher_window_or_timeout(self):
        self.owners[40] = (4, 2)
        self.restore.side_effect = lambda _: setattr(self, "current", 0)
        for reason, expected in (("lock", "锁定"), ("input", "用户输入"),
                                 ("popup", "焦点交还结果"), ("timeout", "焦点交还结果")):
            with self.subTest(reason=reason):
                self.current = 10
                self.ready.return_value = True
                self.input_tick.return_value = 100
                self.restore.reset_mock()
                self.focus.before_transition()
                self.current = 20
                def during_handoff(_):
                    if reason == "lock":
                        self.ready.return_value = False
                    elif reason == "input":
                        self.input_tick.return_value = 101
                        self.current = 10
                    elif reason == "popup":
                        self.current = 40
                with patch.object(native_focus.time, "sleep", side_effect=during_handoff) as poll:
                    with self.assertRaisesRegex(RuntimeError, expected):
                        self.focus.check_target(20, launcher=True)
                self.restore.assert_called_once_with(10)
                self.assertLessEqual(sum(c.args[0] for c in poll.call_args_list), 0.51)

    def test_user_taking_over_or_switching_to_another_app_is_never_overridden(self):
        self.focus.before_transition(20)
        self.current = 40
        self.focus.check_target(30)
        self.restore.assert_not_called()
        self.current = 30
        self.input_tick.return_value += 1
        with self.assertRaisesRegex(RuntimeError, "用户输入"):
            self.focus.check_target(30)
        self.restore.assert_not_called()

    def test_refused_restore_stops_when_an_active_typist_continues(self):
        self.idle.return_value = 0.2
        self.focus.before_transition()
        self.current = 20
        with patch.object(native_focus.time, "sleep", side_effect=lambda _: setattr(self.input_tick, "return_value", 101)):
            with self.assertRaisesRegex(RuntimeError, "用户输入"):
                self.focus.check_target(20)
        self.restore.assert_called_once_with(10)

    def test_game_exit_yields_a_previously_verified_launcher_but_not_another_app(self):
        self.restore.side_effect = lambda hwnd: setattr(self, "current", hwnd)
        self.focus.check_target(20, launcher=True)
        self.focus.before_transition(30)
        self.current = 40
        self.focus.after_exit()
        self.restore.assert_not_called()
        self.current = 10
        self.focus.before_transition(30)
        self.current = 20
        self.focus.after_exit()
        self.assertEqual(self.current, 10)
        self.restore.assert_called_once_with(10)

    def test_reused_previous_hwnd_and_lock_remain_blocked(self):
        self.focus.before_transition()
        self.owners[10] = (9, 9)
        self.current = 30
        with self.assertRaisesRegex(RuntimeError, "办公窗口不可用"):
            self.focus.check_target(30)
        self.ready.return_value = False
        with self.assertRaisesRegex(RuntimeError, "锁定"):
            self.focus.check_target(30)
        self.restore.assert_not_called()

    def test_unrequested_activation_after_startup_or_foreground_popup_stops(self):
        self.focus.before_transition(20)
        self.focus.check_target(30)
        self.focus.finish_startup()
        self.current = 30
        with self.assertRaisesRegex(RuntimeError, "切到前台"):
            self.focus.check_target(30)
        self.owners[40] = (4, 3)  # Separate window from the same game process
        self.current = 40
        with self.assertRaisesRegex(RuntimeError, "其他窗口"):
            self.focus.check_target(30)
        self.restore.assert_not_called()

    def test_verify_three_visits_can_start_from_library_after_each_game_exit(self):
        self.current = 20  # WeGame is already visible and in front.
        for _ in range(3):
            focus = native_focus.LaunchFocus(allow_idle_launcher=True)
            focus.check_target(20, launcher=True)
            focus.before_transition(20)
            self.current = 40  # Same installation, separate verified QQ-login window.
            focus.check_target(40, launcher=True)
            focus.before_transition(40)
            self.current = 20
            focus.check_target(20, launcher=True)
            focus.before_transition(20)
            self.current = 30
            focus.check_target(30)
            focus.before_verified_exit(30)
            self.current = 20  # The game releases its focus back to the library.
            focus.after_exit()
        self.restore.assert_not_called()

    def test_verify_input_or_unrelated_foreground_cannot_create_initial_permission(self):
        self.current = 20
        focus = native_focus.LaunchFocus(allow_idle_launcher=True)
        self.input_tick.return_value += 1
        with self.assertRaisesRegex(RuntimeError, "用户输入"):
            focus.check_target(20, launcher=True)
        focus = native_focus.LaunchFocus(allow_idle_launcher=True)
        self.current = 40
        with self.assertRaisesRegex(RuntimeError, "切到前台"):
            focus.check_target(40, launcher=True)
        self.current = 20
        focus.check_target(20, launcher=True)
        focus.before_transition(20)
        self.current = 40
        self.input_tick.return_value += 1
        with self.assertRaisesRegex(RuntimeError, "用户输入"):
            focus.check_target(40, launcher=True)
        self.restore.assert_not_called()

    def test_verify_owned_popup_can_receive_messages_with_its_verified_owner_foreground(self):
        self.current = 20
        self.owners[40] = (4, 2)
        focus = native_focus.LaunchFocus(allow_idle_launcher=True)
        focus.check_target(20, launcher=True)
        focus.before_transition(20)
        with patch.object(native_focus.win32gui, "GetAncestor", return_value=20):
            focus.check_target(40, launcher=True)
        with patch.object(native_focus.win32gui, "GetAncestor", return_value=40):
            with self.assertRaisesRegex(RuntimeError, "其他窗口"):
                focus.check_target(40, launcher=True)
        self.restore.assert_not_called()

    def test_verified_exit_after_foreground_game_returns_to_previous_office_only(self):
        self.restore.side_effect = lambda hwnd: setattr(self, "current", hwnd)
        focus = native_focus.LaunchFocus(allow_idle_launcher=True)
        focus.check_target(20, launcher=True)  # Binding started from office 10.
        focus.before_transition(20)
        self.current = 30
        focus.before_verified_exit(30)
        self.current = 40  # User switched to an unrelated app while closing.
        focus.after_exit()
        self.restore.assert_not_called()
        self.current = 30
        focus.before_verified_exit(30)
        self.current = 20
        focus.after_exit()
        self.restore.assert_called_once_with(10)
        self.input_tick.return_value += 1
        self.current = 30
        focus.before_verified_exit(30)
        self.current = 20
        focus.after_exit()
        self.restore.assert_called_once_with(10)
