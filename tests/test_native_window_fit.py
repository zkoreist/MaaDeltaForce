import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

import win32con

from agent import native_client


class NativeWindowFitTests(unittest.TestCase):
    def setUp(self):
        self.game = object.__new__(native_client.NativeClient)
        self.game.hwnd = 47
        self.game._launch_focus = Mock()
        self.game._resize_requested = False
        self.game._managed_client_size = None
        self.game.background_error = ""
        self.game.check_window = Mock()
        self.game._background_window_error = Mock(return_value="")
        self.enterContext(patch.object(native_client, "physical_pixels", nullcontext))
        self.permission = self.enterContext(patch("agent.native_launcher._ensure_input_allowed"))
        self.size = (1280, 960)
        self.enterContext(patch.object(native_client.win32gui, "GetClientRect", side_effect=lambda _: (0, 0, *self.size)))
        # A negatively positioned monitor with 16x39 total physical frame borders.
        self.enterContext(patch.object(native_client.win32gui, "GetWindowRect", return_value=(-1500, -50, -204, 949)))
        self.resize = self.enterContext(patch.object(native_client.win32gui, "SetWindowPos"))
        self.clock = 100
        self.enterContext(patch.object(native_client.time, "monotonic", side_effect=lambda: self.clock))
        self.sleep = self.enterContext(patch.object(native_client.time, "sleep", side_effect=self.advance))

    def advance(self, seconds):
        self.clock += seconds

    def test_one_async_resize_accounts_for_borders_and_preserves_position_and_focus(self):
        def fit(*_):
            self.size = (1280, 720)
        self.resize.side_effect = fit
        self.game.fit_background_window()
        self.game.fit_background_window()
        flags = (win32con.SWP_NOMOVE | win32con.SWP_NOACTIVATE | win32con.SWP_NOZORDER
                 | win32con.SWP_NOOWNERZORDER | win32con.SWP_ASYNCWINDOWPOS)
        self.resize.assert_called_once_with(self.game.hwnd, 0, 0, 0, 1296, 759, flags)
        self.assertGreaterEqual(self.clock, 100.6)
        self.assertEqual(self.game._managed_client_size, (1280, 720))
        self.size = (1280, 960)
        with self.assertRaisesRegex(RuntimeError, "尺寸已改变"):
            self.game.require_background()

    def test_already_widescreen_sends_no_request(self):
        self.size = (1920, 1080)
        self.game.fit_background_window()
        self.assertEqual(self.game._managed_client_size, self.size)
        self.resize.assert_not_called()

    def test_attached_game_or_lost_desktop_or_permission_cannot_be_resized(self):
        self.game._launch_focus = None
        with self.assertRaisesRegex(RuntimeError, "本轮启动"):
            self.game.fit_background_window()
        self.game._launch_focus = Mock()
        self.game._background_window_error.return_value = "桌面已锁定"
        with self.assertRaisesRegex(RuntimeError, "锁定"):
            self.game.fit_background_window()
        self.game.background_error = ""
        self.game._background_window_error.return_value = ""
        self.permission.side_effect = PermissionError("游戏权限更高")
        with self.assertRaises(PermissionError):
            self.game.fit_background_window()
        self.resize.assert_not_called()

    def test_client_ignoring_or_reverting_resize_never_allows_input(self):
        def briefly_resized(seconds):
            self.advance(seconds)
            self.size = (1280, 720) if self.clock < 100.5 else (1280, 960)
        self.sleep.side_effect = briefly_resized
        with self.assertRaisesRegex(RuntimeError, "未在原位保持"):
            self.game.fit_background_window()
        with self.assertRaisesRegex(RuntimeError, "未在原位保持"):
            self.game.fit_background_window()
        self.assertIsNone(self.game._managed_client_size)
        self.resize.assert_called_once()
