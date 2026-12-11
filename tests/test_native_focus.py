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

    def _return_login_to_office(self, focus, *, switched=True, launcher=True):
        self.current = 10
        self.restore.side_effect = lambda hwnd: setattr(self, "current", hwnd)
        focus.check_target(30, launcher=True)
        focus.before_transition(30)
        if switched:
            focus.after_menu_switch(self.input_tick.return_value)
        self.current = 20
        focus.check_target(20, launcher=launcher)
        self.assertEqual(self.current, 10)

    def test_confirmed_qq_menu_switch_may_return_one_rebound_to_the_same_office(self):
        self.enterContext(patch.object(native_focus.win32gui, "GetClassName", return_value="TWINCONTROL"))
        self.enterContext(patch.object(native_focus.win32gui, "GetWindowText", return_value="WeGame"))
        self.enterContext(patch.object(native_focus.win32gui, "IsWindowVisible", side_effect=lambda h: h != 40))
        self._return_login_to_office(self.focus)
        self.focus.check_target(20, launcher=True)
        self.current = 40  # Windows briefly activates an invisible helper between A and B.
        self.focus.check_target(20, launcher=True)
        self.current = 20
        self.focus.check_target(20, launcher=True)
        self.assertEqual(self.current, 10)
        self.current = 20
        with self.assertRaisesRegex(RuntimeError, "切到前台"):
            self.focus.check_target(20, launcher=True)
        self.assertEqual([call.args for call in self.restore.call_args_list], [(10,), (10,)])

    def test_rebound_expires_on_timeout_user_intervention_or_an_unrelated_transition(self):
        now = self.enterContext(patch.object(native_focus.time, "monotonic", return_value=100.0))
        klass = self.enterContext(patch.object(native_focus.win32gui, "GetClassName", return_value="TWINCONTROL"))
        self.enterContext(patch.object(native_focus.win32gui, "GetWindowText", return_value="WeGame"))
        for reason in ("time", "input", "third", "sibling", "identity", "role", "not_menu", "game", "finish"):
            with self.subTest(reason=reason):
                self.owners[20] = (2, 2)
                self.restore.reset_mock()
                klass.return_value = "TWINCONTROL"
                focus = native_focus.LaunchFocus()
                self._return_login_to_office(focus, switched=reason != "not_menu", launcher=reason != "game")
                target = 20
                if reason == "time":
                    now.return_value += 2.1
                elif reason == "input":
                    self.input_tick.return_value += 1
                elif reason == "third":
                    self.current = 40
                    focus.check_target(20, launcher=True)
                elif reason == "sibling":
                    target = 40
                elif reason == "identity":
                    self.owners[20] = (9, 9)
                elif reason == "role":
                    klass.return_value = "other"
                elif reason == "finish":
                    focus.finish_startup()
                self.current = target
                with self.assertRaisesRegex(RuntimeError, "切到前台"):
                    focus.check_target(target, launcher=reason != "game")
                self.restore.assert_called_once_with(10)

    def test_rebound_stops_if_office_is_hidden_gone_or_windows_refuses_second_return(self):
        self.enterContext(patch.object(native_focus.win32gui, "GetClassName", return_value="TWINCONTROL"))
        self.enterContext(patch.object(native_focus.win32gui, "GetWindowText", return_value="WeGame"))
        for reason in ("hidden", "gone", "refused"):
            with self.subTest(reason=reason):
                self.owners[10] = (1, 1)
                self.restore.reset_mock()
                focus = native_focus.LaunchFocus()
                self._return_login_to_office(focus)
                self.current = 20
                self.restore.side_effect = None
                if reason == "gone":
                    del self.owners[10]
                with patch.object(native_focus.win32gui, "IsWindowVisible", side_effect=lambda h: h != 10 or reason != "hidden"):
                    with self.assertRaisesRegex(RuntimeError, "办公窗口"):
                        focus.check_target(20, launcher=True)
                self.assertEqual(self.restore.call_count, 2 if reason == "refused" else 1)

    def test_null_foreground_during_restore_can_settle_on_office_without_another_request(self):
        self.focus.before_transition()
        self.current = 20
        self.restore.side_effect = lambda _: setattr(self, "current", 0)
        with patch.object(native_focus.time, "sleep", side_effect=lambda _: setattr(self, "current", 10)) as poll:
            self.focus.check_target(20, launcher=True)
        self.restore.assert_called_once_with(10)
        self.assertEqual(poll.call_count, 1)
        self.assertEqual(self.current, 10)

    def test_initial_qq_login_can_release_foreground_before_verified_library_activates(self):
        focus = native_focus.LaunchFocus(allow_idle_launcher=True)
        focus.check_target(10, launcher=True)
        for _ in range(3):
            focus.before_transition(10)
        self.current = 0
        with patch.object(native_focus.time, "sleep", side_effect=lambda _: setattr(self, "current", 20)) as poll:
            focus.check_target(20, launcher=True)
        poll.assert_called_once_with(0.05)
        focus.before_transition(20)
        self.restore.assert_not_called()

    def test_pending_null_foreground_requires_untouched_live_target_and_unlocked_session(self):
        for reason, message in (("input", "用户输入"), ("lock", "锁定"), ("target", "目标窗口已变化"),
                                ("not_pending", "无法确认")):
            with self.subTest(reason=reason):
                self.input_tick.return_value = 100
                self.ready.return_value = True
                self.owners[20] = (2, 2)
                self.current = 10
                focus = native_focus.LaunchFocus(allow_idle_launcher=True)
                focus.check_target(10, launcher=True)
                if reason != "not_pending":
                    focus.before_transition(10)
                self.current = 0
                def settle(_):
                    if reason == "target":
                        self.owners[20] = (9, 9)
                        self.current = 20
                    elif reason == "input":
                        self.input_tick.return_value += 1
                    elif reason == "lock":
                        self.ready.return_value = False
                with patch.object(native_focus.time, "sleep", side_effect=settle) as poll:
                    with self.assertRaisesRegex(RuntimeError, message):
                        focus.check_target(20, launcher=True)
                self.assertLessEqual(poll.call_count, 10)
                if reason == "not_pending":
                    poll.assert_not_called()
        self.restore.assert_not_called()

    def test_explicit_verify_can_activate_one_matched_launcher_on_empty_idle_desktop(self):
        self.current = 0
        focus = native_focus.LaunchFocus(allow_idle_launcher=True)
        self.restore.side_effect = lambda hwnd: setattr(self, "current", hwnd)
        with patch.object(native_focus.time, "sleep"):
            focus.check_target(20, launcher=True)
        self.restore.assert_called_once_with(20)
        focus.before_transition(20)
        self.current = 30
        focus.check_target(30)
        self.restore.assert_called_once_with(20)

    def test_initially_empty_foreground_may_settle_on_verified_launcher_before_first_guard(self):
        self.current = 0
        focus = native_focus.LaunchFocus(allow_idle_launcher=True)
        self.current = 20
        focus.check_target(20, launcher=True)
        focus.before_transition(20)
        self.restore.assert_not_called()

    def test_explicit_verify_activates_library_when_initial_foreground_is_a_stable_hidden_helper(self):
        with patch.object(native_focus.win32gui, "IsWindowVisible", side_effect=lambda h: h != 10):
            focus = native_focus.LaunchFocus(allow_idle_launcher=True)
            self.restore.side_effect = lambda hwnd: setattr(self, "current", hwnd)
            with patch.object(native_focus.time, "sleep") as poll:
                focus.check_target(20, launcher=True)
            self.assertGreaterEqual(len(poll.call_args_list), 10)
            self.restore.assert_called_once_with(20)
            focus.before_transition(20)
            self.current = 30
            focus.check_target(30, launcher=True)
            self.restore.assert_called_once_with(20)

    def test_initial_hidden_helper_never_authorizes_takeover_after_desktop_or_identity_changes(self):
        for reason in ("visible", "switched", "hidden_to_null", "reused", "input", "locked"):
            with self.subTest(reason=reason):
                self.current = 10
                self.owners[10] = (1, 1)
                self.input_tick.return_value = 100
                self.ready.return_value = True
                visible = {20, 30, 40}
                with patch.object(native_focus.win32gui, "IsWindowVisible", side_effect=visible.__contains__):
                    focus = native_focus.LaunchFocus(allow_idle_launcher=True)
                    def during_idle(_):
                        if reason == "visible":
                            visible.add(10)
                        elif reason == "switched":
                            self.current = 30
                        elif reason == "hidden_to_null":
                            self.current = 0
                        elif reason == "reused":
                            self.owners[10] = (9, 9)
                        elif reason == "input":
                            self.input_tick.return_value += 1
                        else:
                            self.ready.return_value = False
                    with patch.object(native_focus.time, "sleep", side_effect=during_idle):
                        with self.assertRaises(RuntimeError):
                            focus.check_target(20, launcher=True)
                self.restore.assert_not_called()

    def test_hidden_office_fails_if_previously_visible_or_if_not_explicitly_verifying(self):
        for explicit, visible_initially in ((False, False), (True, True)):
            with self.subTest(explicit=explicit, visible_initially=visible_initially):
                self.current = 10
                visible = {20}
                if visible_initially:
                    visible.add(10)
                with patch.object(native_focus.win32gui, "IsWindowVisible", side_effect=visible.__contains__):
                    focus = native_focus.LaunchFocus(allow_idle_launcher=explicit)
                    focus.check_target(20, launcher=True)
                    focus.before_transition(20)
                    visible.discard(10)
                    self.current = 20
                    with self.assertRaisesRegex(RuntimeError, "办公窗口不可用"):
                        focus.check_target(20, launcher=True)
                self.restore.assert_not_called()

    def test_verified_switch_keeps_handoff_if_library_focus_flickers_before_or_after_qq_activation(self):
        for when in ("before", "after"):
            with self.subTest(when=when):
                self.current = 10
                focus = native_focus.LaunchFocus(allow_idle_launcher=True)
                focus.check_target(10, launcher=True)
                focus.before_transition(10)
                self.input_tick.return_value += 1
                focus.after_menu_switch(self.input_tick.return_value)
                if when == "before":
                    self.current = 0
                    self.restore.side_effect = lambda hwnd: setattr(self, "current", hwnd)
                    with patch.object(native_focus.time, "sleep"):
                        focus.check_target(10, launcher=True)
                    self.restore.assert_called_once_with(10)
                else:
                    self.current = 20
                    focus.check_target(20, launcher=True)
                    self.current = 10
                    focus.check_target(20, launcher=True)
                self.current = 20
                focus.check_target(20, launcher=True)
                focus.before_transition(20)
                self.current = 30
                focus.check_target(30, launcher=True)
                self.restore.reset_mock()

    def test_switch_handoff_cannot_resume_after_real_office_or_input_during_a_launcher_flicker(self):
        for takeover in ("office", "input"):
            with self.subTest(takeover=takeover):
                self.current = 10
                focus = native_focus.LaunchFocus(allow_idle_launcher=True)
                focus.check_target(10, launcher=True)
                focus.before_transition(10)
                focus.after_menu_switch(self.input_tick.return_value)
                self.current = 20
                focus.check_target(20, launcher=True)
                if takeover == "office":
                    self.current = 40
                    focus.check_target(20, launcher=True)
                    self.current = 20
                    with self.assertRaisesRegex(RuntimeError, "切到前台"):
                        focus.check_target(20, launcher=True)
                else:
                    self.current = 10
                    self.input_tick.return_value += 1
                    with self.assertRaisesRegex(RuntimeError, "用户输入"):
                        focus.check_target(20, launcher=True)
        self.restore.assert_not_called()

    def test_empty_pending_handoff_can_activate_new_library_only_when_no_office_preceded_it(self):
        for has_office in (True, False):
            with self.subTest(has_office=has_office):
                self.current = 10
                focus = native_focus.LaunchFocus(allow_idle_launcher=True)
                focus.check_target(20 if has_office else 10, launcher=True)
                focus.before_transition(20 if has_office else 10)
                self.current = 0
                self.restore.reset_mock()
                self.restore.side_effect = lambda hwnd: setattr(self, "current", hwnd)
                with patch.object(native_focus.time, "sleep"):
                    if has_office:
                        with self.assertRaisesRegex(RuntimeError, "无法确认"):
                            focus.check_target(30, launcher=True)
                        self.restore.assert_not_called()
                    else:
                        focus.check_target(30, launcher=True)
                        self.restore.assert_called_once_with(30)

    def test_initial_empty_verify_cannot_raise_a_hidden_minimized_or_replaced_window(self):
        self.current = 0
        for reason in ("hidden", "minimized", "replaced", "input", "other", "locked"):
            with self.subTest(reason=reason):
                self.current = 0
                self.owners[20] = (2, 2)
                self.input_tick.return_value = 100
                self.ready.return_value = True
                focus = native_focus.LaunchFocus(allow_idle_launcher=True)
                def settle(_):
                    if reason == "replaced":
                        self.owners[20] = (9, 9)
                    elif reason == "input":
                        self.input_tick.return_value += 1
                    elif reason == "other":
                        self.current = 30
                    elif reason == "locked":
                        self.ready.return_value = False
                with (patch.object(native_focus.win32gui, "IsWindowVisible", return_value=reason != "hidden"),
                      patch.object(native_focus.win32gui, "IsIconic", return_value=reason == "minimized"),
                      patch.object(native_focus.time, "sleep", side_effect=settle)):
                    with self.assertRaises(RuntimeError):
                        focus.check_target(20, launcher=True)
        self.restore.assert_not_called()

    def test_denied_empty_desktop_activation_is_tried_once_and_never_enabled_for_normal_runs(self):
        self.current = 0
        with patch.object(native_focus.time, "sleep"):
            for focus, is_launcher in ((native_focus.LaunchFocus(), True),
                                       (native_focus.LaunchFocus(allow_idle_launcher=True), False)):
                with self.assertRaisesRegex(RuntimeError, "无法确认"):
                    focus.check_target(20, launcher=is_launcher)
                self.restore.assert_not_called()
            focus = native_focus.LaunchFocus(allow_idle_launcher=True)
            with self.assertRaisesRegex(RuntimeError, "无法确认"):
                focus.check_target(20, launcher=True)
            self.restore.assert_called_once_with(20)

    def test_verified_launcher_and_its_owned_popup_never_become_office_during_login(self):
        for temporary in (20, 40):
            with self.subTest(temporary=temporary):
                self.current = 10
                self.owners.update({20: (2, 2), 40: (4, 2)})
                focus = native_focus.LaunchFocus(allow_idle_launcher=True)
                focus.check_target(10, launcher=True)
                focus.check_target(20, launcher=True)  # Verified in the background.
                focus.before_transition(10)
                self.current = temporary
                focus.check_target(30, launcher=True)  # A separate-process library can receive messages.
                with patch.object(native_focus.win32gui, "GetAncestor", return_value=20):
                    focus.before_transition(30)
                del self.owners[temporary]  # QQ has now dismissed its temporary window.
                self.current = 30
                focus.check_target(30, launcher=True)
        self.restore.assert_not_called()

    def test_unknown_launcher_sibling_and_popup_covering_a_same_process_click_remain_blocked(self):
        self.owners[40] = (4, 2)
        focus = native_focus.LaunchFocus(allow_idle_launcher=True)
        focus.check_target(10, launcher=True)
        focus.check_target(20, launcher=True)
        focus.before_transition(10)
        self.current = 40
        with patch.object(native_focus.win32gui, "GetAncestor", return_value=40):
            with self.assertRaisesRegex(RuntimeError, "身份未确认"):
                focus.before_transition(30)
        with patch.object(native_focus.win32gui, "GetAncestor", return_value=20):
            with self.assertRaisesRegex(RuntimeError, "其他窗口"):
                focus.before_transition(20)
        self.input_tick.return_value += 1
        with self.assertRaisesRegex(RuntimeError, "用户输入"):
            focus.before_transition(30)
        self.restore.assert_not_called()

    def test_real_office_recorded_after_launcher_start_must_still_exist(self):
        focus = native_focus.LaunchFocus(allow_idle_launcher=True)
        focus.check_target(10, launcher=True)
        focus.before_transition(10)
        self.current = 40
        focus.check_target(20, launcher=True)
        focus.before_transition(20)
        del self.owners[40]
        self.current = 20
        with self.assertRaisesRegex(RuntimeError, "办公窗口不可用"):
            focus.check_target(20, launcher=True)
        self.restore.assert_not_called()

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
