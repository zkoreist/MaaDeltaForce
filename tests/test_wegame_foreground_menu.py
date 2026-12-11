import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent import wegame_foreground_menu as menu


class BorrowedMenuTests(unittest.TestCase):
    def setUp(self):
        self.library, self.office = 20, 10
        self.current = self.office
        self.cursor = (8, 9)
        self.tick = 123
        self.taken = False
        self.launcher = Path("C:/WeGame/wegame.exe")
        self.helper = self.launcher.parent / "qbblinktrial/browser.exe"
        self.enterContext(patch.object(menu, "resolve_wegame_launcher", return_value=self.launcher))
        self.enterContext(patch.object(menu, "require_stopped_game"))
        self.enterContext(patch.object(menu, "desktop_ready", return_value=True))
        self.idle = self.enterContext(patch.object(menu, "can_borrow_foreground", return_value=True))
        self.enterContext(patch.object(menu, "_watch_devices", return_value=nullcontext(lambda: self.taken)))
        self.enterContext(patch.object(menu, "_window_identity", side_effect=lambda hwnd:(hwnd, hwnd, hwnd) if hwnd else None))
        self.enterContext(patch.object(menu.win32gui, "GetForegroundWindow", side_effect=lambda:self.current))
        self.enterContext(patch.object(menu.win32gui, "SetForegroundWindow",
                                      side_effect=lambda hwnd:setattr(self, "current", hwnd)))
        self.enterContext(patch.object(menu.win32gui, "GetCursorPos", side_effect=lambda:self.cursor))
        self.enterContext(patch.object(menu.win32api, "SetCursorPos", side_effect=lambda p:setattr(self, "cursor", p)))
        self.enterContext(patch.object(menu.win32api, "GetLastInputInfo", side_effect=lambda:self.tick))
        self.enterContext(patch.object(menu.win32gui, "GetWindowText", return_value="WeGame"))
        self.enterContext(patch.object(menu.win32gui, "IsWindowVisible", return_value=True))
        self.enterContext(patch.object(menu.win32gui, "IsIconic", return_value=False))
        self.enterContext(patch.object(menu.win32gui, "GetClassName", return_value="CefTopWindow"))
        self.enterContext(patch.object(menu.launcher, "_window_exe", return_value=self.helper))
        self.enterContext(patch.object(menu.launcher, "_library_ready", return_value=True))
        self.enterContext(patch.object(menu.launcher, "_matching_windows", return_value=[self.library]))
        self.check = Mock()

    def step(self, avatar):
        return SimpleNamespace(account_row=False, login_entry=False, direct_after=False,
                               exe=self.helper, wegame_avatar=avatar)

    def test_returns_office_and_cursor_after_two_verified_clicks(self):
        def click(step, guard, *, can_activate):
            self.assertEqual(self.current, self.library)
            self.assertFalse(can_activate())
            self.cursor = (200, 300)
            self.tick += 1  # The process itself moved the mouse.
            guard()
            self.tick += 1
            return True

        with (patch.object(menu.launcher, "_click_if_matches", side_effect=click),
              menu.borrow_library_menu(self.library, self.check) as lease):
            self.assertTrue(lease.click(self.step(True)))
            lease.check()
            self.assertTrue(lease.click(self.step(False)))
            with self.assertRaisesRegex(RuntimeError, "超出"):
                lease.click(self.step(False))
        self.assertEqual((self.current, self.cursor), (self.office, (8, 9)))

    def test_input_while_matching_never_clicks_or_restores_over_user(self):
        def user_arrives(step, guard, **_):
            self.taken = True
            self.cursor = (50, 70)
            self.current = 33
            guard()
            self.fail("input checks must precede sending the click")

        with (patch.object(menu.launcher, "_click_if_matches", side_effect=user_arrives),
              self.assertRaisesRegex(RuntimeError, "接管"),
              menu.borrow_library_menu(self.library, self.check) as lease):
            lease.click(self.step(True))
        self.assertEqual((self.current, self.cursor), (33, (50, 70)))

    def test_delayed_return_can_pass_through_no_foreground_after_single_request(self):
        handoff = iter([0, self.office])
        def request(hwnd):
            if hwnd == self.library:
                self.current = hwnd
        with (patch.object(menu.win32gui, "SetForegroundWindow", side_effect=request) as requests,
              patch.object(menu.time, "sleep", side_effect=lambda _:setattr(self, "current", next(handoff)))):
            with menu.borrow_library_menu(self.library, self.check):
                self.cursor = (40, 50)
        self.assertEqual([c.args for c in requests.call_args_list], [(self.library,), (self.office,)])
        self.assertEqual((self.current, self.cursor), (self.office, (8, 9)))

    def test_hardware_takeover_during_return_prevents_cursor_restore_or_retry(self):
        def request(hwnd):
            if hwnd == self.library:
                self.current = hwnd
        def take_over(_):
            self.current, self.cursor, self.taken = 33, (56, 72), True
        with (patch.object(menu.win32gui, "SetForegroundWindow", side_effect=request) as requests,
              patch.object(menu.time, "sleep", side_effect=take_over)):
            with menu.borrow_library_menu(self.library, self.check) as lease:
                pass
        self.assertIsNone(lease.returned_input_tick)
        self.assertEqual([c.args for c in requests.call_args_list], [(self.library,), (self.office,)])
        self.assertEqual((self.current, self.cursor), (33, (56, 72)))

    def test_returned_tick_includes_cursor_restore_only_after_trusted_handoff(self):
        def restore_cursor(point):
            self.cursor, self.tick = point, self.tick+1
        with patch.object(menu.win32api, "SetCursorPos", side_effect=restore_cursor):
            with menu.borrow_library_menu(self.library, self.check) as lease:
                self.assertIsNone(lease.returned_input_tick)
                self.cursor = (244, 144)
            self.assertEqual(lease.returned_input_tick, 124)
            with menu.borrow_library_menu(self.library, self.check) as changed:
                self.current = 33
            self.assertIsNone(changed.returned_input_tick)

    def test_cli_error_retains_both_failed_action_and_failed_restore(self):
        def request(hwnd):
            if hwnd == self.library:
                self.current = hwnd
        with (patch.object(menu.win32gui, "SetForegroundWindow", side_effect=request),
              patch.object(menu.time, "sleep") as waiting,
              self.assertRaisesRegex(RuntimeError, "切换按钮不可见.*无法确认办公窗口已恢复"),
              menu.borrow_library_menu(self.library, self.check)):
            raise ValueError("切换按钮不可见")
        self.assertEqual(waiting.call_count, 10)

    def test_hover_uses_verified_client_point_and_accounts_for_own_move(self):
        def move(point):
            self.cursor = point
            self.tick += 1
        with (patch.object(menu.win32gui, "GetClientRect", return_value=(0,0,960,540)),
              patch.object(menu.win32gui, "ClientToScreen", side_effect=lambda hwnd,p:(p[0]+8,p[1]+4)),
              patch.object(menu.launcher, "_root_at", return_value=self.library) as owner,
              patch.object(menu.win32api, "SetCursorPos", side_effect=move), patch.object(menu.time, "sleep"),
              menu.borrow_library_menu(self.library, self.check) as lease):
            with self.assertRaisesRegex(RuntimeError, "客户区"):
                lease.hover((960, 3))
            self.assertTrue(lease.hover((600, 110)))
            lease.check()
            self.assertEqual(self.cursor, (608, 114))
            owner.return_value = 99
            with self.assertRaisesRegex(RuntimeError, "遮挡"):
                lease.hover((599, 110))
            self.assertEqual(self.cursor, (608, 114))
        self.assertEqual((self.current, self.cursor), (self.office, (8, 9)))

    def test_hardware_input_during_hover_preserves_users_cursor(self):
        def take_over(_):
            self.taken = True
            self.cursor = (142, 70)
        with (patch.object(menu.win32gui, "GetClientRect", return_value=(0,0,960,540)),
              patch.object(menu.win32gui, "ClientToScreen", side_effect=lambda hwnd,p:p),
              patch.object(menu.launcher, "_root_at", return_value=self.library),
              patch.object(menu.time, "sleep", side_effect=take_over), self.assertRaisesRegex(RuntimeError, "接管"),
              menu.borrow_library_menu(self.library, self.check) as lease):
            lease.hover((600, 110))
        self.assertEqual(self.cursor, (142, 70))

    def test_changed_idle_or_game_state_prevents_borrow(self):
        self.idle.return_value = False
        with self.assertRaises(menu.ForegroundEntryBusy), menu.borrow_library_menu(self.library, self.check):
            self.fail("busy")
        self.assertEqual(self.current, self.office)
        self.idle.return_value = True
        with (patch.object(menu, "require_stopped_game", side_effect=RuntimeError("occupied")),
              self.assertRaisesRegex(RuntimeError, "occupied"), menu.borrow_library_menu(self.library, self.check)):
            self.fail("running")
        self.assertEqual(self.current, self.office)
