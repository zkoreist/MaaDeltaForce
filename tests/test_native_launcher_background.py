from __future__ import annotations

import hashlib
import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw
import pywintypes
import win32con

from agent import native_launcher as launcher
from agent import native_launcher_replay as background
from agent import wegame_start_probe as probe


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

    def test_only_an_explicit_loan_can_complete_the_recorded_avatar_switch(self):
        avatar = replace(self.step, wegame_avatar=True)
        switch = replace(self.step, point=(120, 150))
        next_step = replace(self.step, login_entry=True)
        self.enterContext(patch.object(launcher, "_replay_avatar", return_value=self.point))
        self.enterContext(patch.object(launcher, "_library_ready", return_value=True))
        clock = self.enterContext(patch.object(background.time, "monotonic", return_value=100.0))
        fallback = Mock(return_value=123)
        focus = Mock()
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                clock.return_value = 100
                replay = background.BackgroundLauncherReplay(focus, menu_fallback=fallback if enabled else None)
                self.assertTrue(replay.click(avatar, switch, lambda: None))
                self.assertFalse(replay.click(switch, next_step, lambda: None))
                self.assertFalse(replay.try_avatar_switch(switch, next_step, lambda: None))
                clock.return_value += 9
                self.assertFalse(replay.try_avatar_switch(replace(switch), next_step, lambda: None))
                self.assertEqual(replay.try_avatar_switch(switch, next_step, lambda: None), enabled)
                self.assertFalse(replay.account_selected)
                self.assertFalse(replay.try_avatar_switch(switch, next_step, lambda: None))
        fallback.assert_called_once_with(avatar, switch, 11)
        focus.after_menu_switch.assert_called_once_with(123)

    def test_matching_background_switch_marks_the_same_handoff_without_a_foreground_input_tick(self):
        self.draw_button((150, 160), "Switch user")
        switch = replace(self.step, point=(150, 160), image=self.crop((150, 160), launcher.PATCH_SIZE))
        avatar = replace(self.step, wegame_avatar=True)
        next_step = replace(self.step, login_entry=True)
        self.enterContext(patch.object(launcher, "_replay_avatar", return_value=self.point))
        focus = Mock()
        replay = background.BackgroundLauncherReplay(focus, menu_fallback=Mock())
        self.assertTrue(replay.click(avatar, switch, lambda: None))
        self.assertFalse(replay.click(switch, next_step, lambda: None))
        focus.after_menu_switch.assert_not_called()
        ImageDraw.Draw(self.frame).rectangle((100, 40, 200, 80), fill="#343477")
        self.assertTrue(replay.click(switch, next_step, lambda: None))
        focus.after_menu_switch.assert_called_once_with()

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

    def test_owned_picker_closes_on_already_selected_account(self):
        exe = Path("wegame.exe").resolve()
        account = replace(self.step, exe=exe, window_class="AccountPicker", account_row=True,
                          image=self.crop(self.point, launcher.ACCOUNT_ROW_SIZE))
        login = replace(self.step, exe=exe, window_class="TWINCONTROL")
        for owner, valid, reopen, accepted in ((11, True, False, True), (11, False, False, False),
                                               (19, True, False, False), (11, True, True, False)):
            with self.subTest(owner=owner, valid=valid, reopen=reopen):
                replay = background.BackgroundLauncherReplay()
                visible = True
                self.windows.side_effect = lambda step: ([10] if visible else []) if step is account else [11]
                box = 15, 10, 33, 30
                proof = [(box, hashlib.sha256(self.frame.crop(box).tobytes()).hexdigest())]
                def confirm(*args):
                    nonlocal visible
                    self.assertEqual(args[0:2], (exe, 11))
                    self.assertEqual(args[4], login.point)
                    if reopen:
                        visible = True
                    return proof if valid else None
                with (patch("win32gui.GetAncestor", return_value=owner),
                      patch("win32gui.GetWindowText", return_value="WeGame"),
                      patch("win32gui.IsWindowEnabled", return_value=True),
                      patch.object(background, "read_login_proof", side_effect=confirm) as read):
                    self.assertTrue(replay.click(account, login, lambda: None))
                    self.post.reset_mock()
                    self.assertFalse(replay.click(login, None, lambda: None))
                    self.post.assert_not_called()
                    visible = False
                    self.assertEqual(replay.click(login, None, lambda: None), accepted)
                    self.assertEqual(read.call_count, int(owner == 11))
                    self.assertEqual(sum(c.args[1] == win32con.WM_LBUTTONDOWN for c in self.post.call_args_list),
                                     int(accepted))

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

    def prepare_selected_game(self):
        login, library = self.replay_wegame_login()
        self.library_ready = self.enterContext(patch.object(launcher, "_wegame_library_window", return_value=22))
        self.draw_button((60, 165), "Delta tile")
        self.draw_button((245, 185), "Start game")
        self.draw_button((190, 90), "Delta Force")
        self.heading = (150, 75, 237, 106)
        self.proof = [(self.heading, hashlib.sha256(self.frame.crop(self.heading).tobytes()).hexdigest())]
        tile = replace(library, point=(60, 165), image=self.crop((60, 165), launcher.PATCH_SIZE))
        start = replace(library, point=(245, 185), image=self.crop((245, 185), launcher.PATCH_SIZE))
        self.assertTrue(self.replay.click(tile, start, lambda: None))
        self.post.reset_mock()
        return login, tile, start

    def test_reselecting_open_game_uses_verified_tile_heading_and_start_once(self):
        login, tile, start = self.prepare_selected_game()
        with patch.object(background, "read_start_proof", return_value=self.proof) as read:
            self.assertTrue(self.replay.click(start, None, lambda: None))
            self.assertFalse(self.replay.click(start, None, lambda: None))
        read.assert_called_once_with(login.exe, 22, tile.point, start.point)
        self.assertEqual(sum(c.args[1] == win32con.WM_LBUTTONDOWN for c in self.post.call_args_list), 1)
        self.assertEqual(sum(c.args[1] == win32con.WM_LBUTTONUP for c in self.post.call_args_list), 1)

    def test_unchanged_library_never_advances_unproven_or_intermediate_control(self):
        _, tile, start = self.prepare_selected_game()
        with patch.object(background, "read_start_proof", return_value=None) as read:
            self.assertFalse(self.replay.click(start, tile, lambda: None))
            self.assertFalse(self.replay.click(replace(start), None, lambda: None))
            read.assert_not_called()
            self.assertFalse(self.replay.click(start, None, lambda: None))
            read.assert_called_once()
        self.assertTrue(all(c.args[1] == win32con.WM_MOUSEMOVE for c in self.post.call_args_list))

    def test_game_heading_changed_between_ocr_and_click_rejects_start(self):
        _, _, start = self.prepare_selected_game()
        def change_game(*_):
            ImageDraw.Draw(self.frame).rectangle(self.heading, fill="red")
            return self.proof
        with patch.object(background, "read_start_proof", side_effect=change_game):
            self.assertFalse(self.replay.click(start, None, lambda: None))
        self.assertTrue(all(c.args[1] == win32con.WM_MOUSEMOVE for c in self.post.call_args_list))

    def test_qq_dialog_returning_or_game_starting_during_ocr_vetoes_click(self):
        _, _, start = self.prepare_selected_game()
        self.library_ready.side_effect = [22, 22, None]
        with patch.object(background, "read_start_proof", return_value=self.proof):
            self.assertFalse(self.replay.click(start, None, lambda: None))
            self.library_ready.side_effect = None
            with self.assertRaisesRegex(RuntimeError, "已出现游戏窗口"):
                self.replay.click(start, None, lambda: 58)
        self.assertTrue(all(c.args[1] == win32con.WM_MOUSEMOVE for c in self.post.call_args_list))

    def test_probe_requires_unique_left_tile_detail_and_calibrated_start_in_both_frames(self):
        from agent import wegame_binding_controls as controls
        tile = controls.Word("三角洲行动", 30, 42, 44, 12, .99)
        title = controls.Word("三角洲行动", 170, 65, 56, 22, .99)
        start = controls.Word("启动游戏", 200, 170, 44, 12, .99)
        def page(*words):
            return controls.Page(22, (2, 22), self.frame.copy(), list(words))
        good = page(tile, title, start)
        def probe_with(frames, click=start.point):
            with (patch.object(probe, "private_ocr_resource", return_value=nullcontext(None)),
                  patch.object(controls, "resolve_wegame_launcher"), patch.object(controls, "physical_pixels", nullcontext),
                  patch.object(controls.BindingControls, "_check"), patch.object(controls.BindingControls, "_screens", return_value=(None, 22)),
                  patch.object(launcher, "_library_ready", return_value=True),
                  patch.object(controls.BindingControls, "_page", side_effect=frames)):
                return probe._read_proof(Path("wegame.exe"), 22, tile.point, click)
        self.assertTrue(probe.heading_matches(self.frame, probe_with([good, good])))
        for other in (page(tile, start), page(title, start), page(tile, replace(title, text="其他游戏"), start),
                      page(replace(tile, x=tile.x+8), title, start), replace(good, owner=(2, 99))):
            with self.subTest(other=other.words):
                self.assertIsNone(probe_with([good, other]))
        self.assertIsNone(probe_with([good, good], (start.point[0]+8, start.point[1])))
        with self.assertRaisesRegex(RuntimeError, "多个同名控件"):
            probe_with([good, page(tile, title, start, start)])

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
