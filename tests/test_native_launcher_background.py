from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw
import pywintypes
import win32con

from agent import native_launcher as launcher
from agent import native_launcher_replay as background


class BackgroundLauncherTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("agent.native_client.game_process_running", return_value=False))
        self.frame = Image.new("RGB", (320, 240), "#242424")
        self.point = (150, 60)
        self.draw_button(self.point, "Change Account")
        patch_image = self.crop(self.point, launcher.PATCH_SIZE)
        self.step = launcher.LauncherStep(Path("wegame.exe"), "Launcher", self.frame.size, self.point, patch_image)
        self.replay = background.BackgroundLauncherReplay()
        self.windows = self.enterContext(patch.object(launcher, "_matching_windows", return_value=[11]))
        self.active = self.enterContext(patch.object(launcher, "_active_window", return_value=False))
        self.foreground = self.enterContext(patch("win32gui.GetForegroundWindow", return_value=99))
        self.enterContext(patch("win32process.GetWindowThreadProcessId", side_effect=lambda hwnd: (1, hwnd)))
        self.enterContext(patch.object(launcher, "_ensure_input_allowed"))
        self.enterContext(patch.object(background, "_target_at", return_value=(12, 1234)))
        self.enterContext(patch.object(background, "capture_background_client", side_effect=lambda _: self.frame.copy()))
        self.ready = self.enterContext(patch.object(background, "desktop_ready", return_value=True))
        self.iconic = self.enterContext(patch("win32gui.IsIconic", return_value=False))
        self.post = self.enterContext(patch("win32gui.PostMessage"))
        self.enterContext(patch.object(background.time, "sleep"))
        for name in ("win32gui.SetForegroundWindow", "win32api.SetCursorPos", "win32api.mouse_event",
                     "win32gui.ShowWindow", "agent.native_launcher._grab_rect"):
            self.enterContext(patch(name, side_effect=AssertionError("foreground IO")))

    def crop(self, point, size):
        left, top = launcher._patch_origin(point, self.frame.size, size)
        return self.frame.crop((left, top, left + size[0], top + size[1]))

    def draw_button(self, point, title):
        ImageDraw.Draw(self.frame).text((point[0] - 35, point[1] - 6), title, fill="white")

    def test_requires_visual_advance_before_second_click(self):
        self.draw_button((150, 160), "Open library")
        second = replace(self.step, point=(150, 160), image=self.crop((150, 160), launcher.PATCH_SIZE))
        self.assertTrue(self.replay.click(self.step, second, lambda: None))
        clicks = [(c.args[0], c.args[1]) for c in self.post.call_args_list
                  if c.args[1] in (win32con.WM_LBUTTONUP, win32con.WM_LBUTTONDOWN)]
        self.assertEqual(clicks, [(12, win32con.WM_LBUTTONDOWN), (12, win32con.WM_LBUTTONUP)])
        self.post.reset_mock()
        self.assertFalse(self.replay.click(second, None, lambda: None))
        self.post.assert_not_called()
        # Dropping a hover highlight can change many pixels while leaving
        # every letter in place. This alone must not unlock the next click.
        draw = ImageDraw.Draw(self.frame)
        draw.rectangle((102, 40, 197, 79), fill="#515151")
        self.draw_button(self.point, "Change Account")
        self.assertFalse(self.replay.click(second, None, lambda: None))
        self.post.assert_not_called()
        ImageDraw.Draw(self.frame).rectangle((100, 40, 200, 80), fill="#343477")
        self.assertTrue(self.replay.click(second, None, lambda: None))

    def test_blank_capture_fails_without_input(self):
        self.frame = Image.new("RGB", self.frame.size)
        self.assertFalse(self.replay.click(self.step, None, lambda: None))
        self.post.assert_not_called()

    def replay_wegame_login(self, *, select_account=True):
        exe = Path("wegame.exe").resolve()
        account = replace(self.step, exe=exe, window_class="AccountPicker", account_row=True,
                          image=self.crop(self.point, launcher.ACCOUNT_ROW_SIZE))
        login = replace(self.step, exe=exe, window_class="TWINCONTROL")
        self.draw_button((150, 160), "Delta Force")
        library = replace(self.step, exe=exe.parent / "qbblinktrial" / "browser.exe", window_class="CefTopWindow",
                          point=(150, 160), image=self.crop((150, 160), launcher.PATCH_SIZE))
        selecting = select_account

        def windows(step):
            if step is account:
                return [10]
            if step is login:
                return [] if selecting else [11]
            return [22]  # library visible behind the QQ login dialog throughout

        self.windows.side_effect = windows
        self.enterContext(patch("win32gui.GetWindowText", return_value="WeGame"))
        if select_account:
            self.assertTrue(self.replay.click(account, login, lambda: None))
            selecting = False
        self.assertTrue(self.replay.click(login, library, lambda: None))
        self.post.reset_mock()
        return login, library

    def test_preexisting_library_becomes_ready_after_verified_qq_login(self):
        login, library = self.replay_wegame_login()
        with patch.object(launcher, "_wegame_library_window", return_value=22) as ready:
            self.assertTrue(self.replay.click(library, None, lambda: None))
        self.assertGreaterEqual(ready.call_count, 2)
        ready.assert_called_with(login.exe, login, library)
        self.assertEqual(sum(c.args[1] == win32con.WM_LBUTTONDOWN for c in self.post.call_args_list), 1)

    def test_login_dialog_reappearing_before_click_keeps_library_untouched(self):
        _, library = self.replay_wegame_login()
        with patch.object(launcher, "_wegame_library_window", side_effect=[22, None]):
            self.assertFalse(self.replay.click(library, None, lambda: None))
        self.assertTrue(all(c.args[1] == win32con.WM_MOUSEMOVE for c in self.post.call_args_list))

    def test_login_handoff_requires_this_visits_account_selection(self):
        _, library = self.replay_wegame_login(select_account=False)
        with patch.object(launcher, "_wegame_library_window", return_value=22) as ready:
            self.assertFalse(self.replay.click(library, None, lambda: None))
            ready.assert_not_called()
        self.post.assert_not_called()

    def test_recorded_intermediate_wegame_dialog_uses_visual_change(self):
        _, step = self.replay_wegame_login()
        ImageDraw.Draw(self.frame).rectangle((100, 135, 200, 185), fill="#242424")
        self.draw_button(step.point, "Continue")
        step = replace(step, image=self.crop(step.point, launcher.PATCH_SIZE))
        with (patch("win32gui.GetWindowText", return_value="Continue"),
              patch.object(launcher, "_wegame_library_window") as ready):
            self.assertTrue(self.replay.click(step, None, lambda: None))
            ready.assert_not_called()

    def test_duplicate_account_text_does_not_click(self):
        row = replace(self.step, account_row=True, image=self.crop(self.point, launcher.ACCOUNT_ROW_SIZE))
        self.draw_button((self.point[0], 150), "Change Account")
        with self.assertRaisesRegex(RuntimeError, "多个匹配"):
            self.replay.click(row, None, lambda: None)
        self.assertTrue(all(c.args[1] == win32con.WM_MOUSEMOVE for c in self.post.call_args_list))

    def test_moved_account_row_and_recorded_hover_must_both_match(self):
        row = replace(self.step, account_row=True, image=self.crop(self.point, launcher.ACCOUNT_ROW_SIZE))
        self.frame = Image.new("RGB", self.frame.size, "#545454")
        destination = (self.point[0], 150)
        self.draw_button(destination, "Change Account")

        def hover(hwnd, message, wparam, y):
            if message == win32con.WM_MOUSEMOVE and y == destination[1]:
                self.frame = Image.new("RGB", self.frame.size, "#242424")
                self.draw_button(destination, "Change Account")

        self.post.side_effect = hover
        with patch.object(background, "_target_at", side_effect=lambda hwnd, p: (12, p[1])):
            self.assertTrue(self.replay.click(row, None, lambda: None))
        self.assertEqual([call.args[3] for call in self.post.call_args_list
                          if call.args[1] == win32con.WM_LBUTTONDOWN], [destination[1]])

    def test_ambiguous_minimized_locked_and_foreground_targets_are_rejected(self):
        for mock, value, normal in [
            (self.windows, [11, 22], [11]), (self.ready, False, True),
            (self.active, True, False), (self.iconic, True, False),
        ]:
            with self.subTest(value=value):
                mock.return_value = value
                with self.assertRaises(RuntimeError):
                    self.replay.click(self.step, None, lambda: None)
                self.post.assert_not_called()
                mock.return_value = normal

    def test_cold_start_once_without_foreground_fallback(self):
        self.windows.return_value = []
        profile = launcher.NativeProfile("123456", self.step.exe, (self.step,))
        with (patch("agent.native_power.desktop_ready", return_value=True),
              patch.object(launcher.time, "monotonic", side_effect=[0, 1, 42]),
              patch.object(launcher, "_start_launcher") as start,
              self.assertRaisesRegex(RuntimeError, "后台启动器第 1 步")):
            launcher.launch_native_profile(profile, lambda: None, background=True)
        start.assert_called_once_with(profile.launcher, background=True)
        self.post.assert_not_called()

    def test_failed_mouse_release_is_not_retried(self):
        profile = launcher.NativeProfile("123456", self.step.exe, (self.step,))
        def post(hwnd, message, wparam, lparam):
            if message == win32con.WM_LBUTTONUP:
                raise pywintypes.error(5, "PostMessage", "synthetic failure")
        self.post.side_effect = post
        with (patch("agent.native_power.desktop_ready", return_value=True),
              self.assertRaisesRegex(RuntimeError, "投递消息失败")):
            launcher.launch_native_profile(profile, lambda: None, background=True)
        self.assertEqual(sum(c.args[1] == win32con.WM_LBUTTONDOWN for c in self.post.call_args_list), 1)
