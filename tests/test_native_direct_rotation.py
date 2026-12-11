from __future__ import annotations

import json
import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from agent import native_launcher as launcher
from agent import native_launcher_replay, wegame_entry


class NativeDirectRotationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.exe = self.root / "WeGame.exe"
        self.exe.touch()
        self.now = 0.0
        self.hwnd = None
        self.events = []
        self.visible_row = None
        self.process = self.enterContext(patch("agent.native_client.game_process_running", return_value=False))
        self.enterContext(patch.object(launcher, "_physical_pixels", nullcontext))
        self.enterContext(patch.object(launcher, "time", Mock(monotonic=lambda: self.now, sleep=self.advance)))
        self.enterContext(patch.multiple(launcher, STEP_TIMEOUT=2, DIRECT_START_GRACE=2))
        self.enterContext(patch.object(launcher, "_start_launcher", side_effect=AssertionError("unexpected cold start")))
        self.windows = self.enterContext(patch.object(
            launcher, "_matching_windows", side_effect=lambda s: [] if s.direct_after else [55]))
        self.find_library = launcher._wegame_library_window
        self.library = self.enterContext(patch.object(launcher, "_wegame_library_window", return_value=66))
        self.protocol = self.enterContext(patch.object(wegame_entry, "launch_wegame_game"))
        self.enterContext(patch("agent.native_power.desktop_ready", return_value=True))
        self.enterContext(patch("win32gui.IsIconic", return_value=False))
        replay = self.enterContext(patch.object(native_launcher_replay, "BackgroundLauncherReplay"))
        self.click = replay.return_value.click
        self.click.side_effect = self.click_visible

    def advance(self, seconds):
        self.now += seconds

    def steps(self, slot):
        def step(label, point, size, **flags):
            image = Image.new("RGB", size, "#303030")
            ImageDraw.Draw(image).text((2, 4), label, fill="white")
            return launcher.LauncherStep(self.exe, "Login", (1024, 720), point, image, **flags)

        return (
            step(f"QQ {slot:08d}", (100, 80), launcher.ACCOUNT_ROW_SIZE, account_row=True),
            step("Quick login", (110, 120), launcher.PATCH_SIZE, direct_after=True),
            replace(step("Delta Force", (60, 270), launcher.PATCH_SIZE), window_class="Library"),
            replace(step("Launch game", (520, 500), launcher.PATCH_SIZE), window_class="Library"),
        )

    def load_slot(self, slot):
        steps = self.steps(slot)
        launcher.save_native_profile(slot, str(120000 + slot), self.exe, steps, self.root, wegame_direct=True)
        return launcher.load_native_profile(slot, self.root)

    def click_visible(self, step, next_step, check):
        check()  # Last check immediately before the actual launcher sends its click.
        if step.account_row:
            if not launcher._same_control(step.image, self.visible_row):
                return False
            self.events.append("matched account")
        elif step.direct_after:
            self.events.append("quick login")
        elif next_step is not None:
            self.events.append("game tile")
        else:
            self.events.append("launch button")
            self.hwnd = 1001
        return True

    def launch(self, profile):
        return launcher.launch_native_profile(profile, lambda: self.hwnd, background=True)

    def test_v1_stays_in_recorded_mode_and_v2_retains_login_boundary(self):
        steps = self.steps(1)
        old_steps = tuple(replace(s, direct_after=False) for s in steps)
        launcher.save_native_profile(1, "120001", self.exe, old_steps, self.root)
        def manifest(slot):
            return json.loads((launcher.native_profile_dir(slot, self.root) / "profile.json").read_text("utf-8"))
        old = manifest(1)
        self.assertEqual(old["version"], 1)
        self.assertNotIn("wegame_direct", old)
        self.assertFalse(any("direct_after" in s for s in old["steps"]))
        self.assertFalse(launcher.load_native_profile(1, self.root).wegame_direct)
        new = self.load_slot(2)
        self.assertEqual(manifest(2)["version"], 2)
        self.assertTrue(new.wegame_direct)
        self.assertEqual([s.direct_after for s in new.steps], [False, True, False, False])

    def test_two_slots_each_request_exactly_once_after_their_own_row_and_stable_library(self):
        def request(wegame, *, background):
            self.assertEqual(wegame, self.exe)
            self.assertTrue(background)
            self.assertEqual(self.events, ["matched account", "quick login"])
            self.assertGreaterEqual(self.library.call_count, 2)
            self.events.append("protocol")
            self.hwnd = 1100 + self.protocol.call_count
        self.protocol.side_effect = request
        for slot in (1, 2):
            profile = self.load_slot(slot)
            self.visible_row = self.steps(slot)[0].image
            self.events.clear()
            self.hwnd = None
            self.library.reset_mock()
            self.assertEqual(self.launch(profile), 1100 + slot)
            self.assertEqual(self.events, ["matched account", "quick login", "protocol"])
            self.assertEqual(self.protocol.call_count, slot)

    def test_wrong_row_blocks_quick_login_and_all_launch_requests(self):
        self.visible_row = self.steps(2)[0].image
        with self.assertRaisesRegex(RuntimeError, "未匹配|未确认"):
            self.launch(self.load_slot(1))
        self.assertEqual(self.events, [])
        self.protocol.assert_not_called()

    def dual_entry_profile(self):
        self.enterContext(patch("win32gui.GetWindowText", return_value="WeGame"))
        row, login, tile, start = self.steps(1)
        helper = self.root / "qbblinktrial" / "browser.exe"
        row = replace(row, window_class="TWINCONTROL", login_entry=True)
        login = replace(login, window_class="TWINCONTROL")
        tile = replace(tile, exe=helper)
        return launcher.NativeProfile("120001", self.exe, (tile, row, login, tile, replace(start, exe=helper)), True)

    def test_live_qq_dialog_has_priority_over_cached_library_and_still_requires_correct_row(self):
        profile = self.dual_entry_profile()
        self.process.return_value = False
        self.windows.side_effect = lambda step: [55] if step.exe == self.exe else [66]
        self.enterContext(patch.object(launcher, "_library_ready", return_value=True))
        self.protocol.side_effect = lambda *a, **kw: setattr(self, "hwnd", 1003)
        self.visible_row = self.steps(2)[0].image
        with self.assertRaisesRegex(RuntimeError, "未确认|未匹配"):
            self.launch(profile)
        self.assertEqual(self.events, [])
        self.protocol.assert_not_called()
        self.visible_row = profile.steps[1].image
        self.windows.side_effect = lambda s: ([] if "quick login" in self.events else [55]) if s.exe == self.exe else [66]
        self.assertEqual(self.launch(profile), 1003)
        self.assertEqual(self.events, ["matched account", "quick login"])

    def test_login_appearing_during_library_match_switches_to_login_before_click(self):
        profile = self.dual_entry_profile()
        login_open = False
        def windows(step):
            if step.exe == self.exe:
                return [55] if login_open and "quick login" not in self.events else []
            return [66]
        self.windows.side_effect = windows
        self.enterContext(patch.object(launcher, "_library_ready", return_value=True))
        def click(step, next_step, check):
            nonlocal login_open
            if step.exe != self.exe:
                login_open = True
            return self.click_visible(step, next_step, check)
        self.click.side_effect = click
        self.protocol.side_effect = lambda *a, **kw: setattr(self, "hwnd", 1004)
        self.visible_row = profile.steps[1].image
        self.assertEqual(self.launch(profile), 1004)
        self.assertEqual(self.events, ["matched account", "quick login"])

    def test_disabled_dual_entry_library_never_receives_input(self):
        profile = self.dual_entry_profile()
        self.windows.side_effect = lambda s: [] if s.exe == self.exe else [66]
        self.enterContext(patch.object(launcher, "_library_ready", return_value=False))
        with self.assertRaisesRegex(RuntimeError, "未确认|未匹配"):
            self.launch(profile)
        self.click.assert_not_called()
        self.protocol.assert_not_called()

    def test_guided_v1_waits_for_qq_dialog_to_leave_then_clicks_library_without_protocol(self):
        switch, row, login, tile, start = self.dual_entry_profile().steps
        opener = replace(login, direct_after=False, login_entry=True)
        steps = (switch, opener, replace(row, login_entry=False), replace(login, direct_after=False), tile, start)
        launcher.save_native_profile(1, "120001", self.exe, steps, self.root)
        profile = launcher.load_native_profile(1, self.root)
        self.assertFalse(profile.wegame_direct)
        login_at = None
        def login_present():
            return login_at is None or self.now - login_at < 0.5
        def windows(step):
            if step.exe == self.exe:
                return [55] if login_present() else []
            return [66]
        def ready(hwnd):
            # Library is visible behind login, then briefly disabled while loading.
            return hwnd == 55 or login_present() or self.now - login_at >= 0.85
        self.windows.side_effect = windows
        self.enterContext(patch.object(launcher, "_library_ready", side_effect=ready))
        def click(step, next_step, check):
            nonlocal login_at
            check()
            if step.login_entry:
                label = "open QQ list"
            elif step.account_row:
                self.assertTrue(launcher._same_control(step.image, row.image))
                label = "matched account"
            elif step.exe == self.exe:
                label = "quick login"
                login_at = self.now
            else:
                self.assertFalse(login_present())
                self.assertTrue(ready(66))
                label = "game tile" if next_step is not None else "launch button"
                if next_step is None:
                    self.hwnd = 1005
            self.events.append(label)
            return True
        self.click.side_effect = click
        self.assertEqual(self.launch(profile), 1005)
        self.assertEqual(self.events, ["open QQ list", "matched account", "quick login", "game tile", "launch button"])
        self.protocol.assert_not_called()
        self.library.assert_not_called()  # No protocol readiness / grace period.
        self.assertLess(self.now, 5)

    def test_existing_login_dialog_prevents_protocol_and_library_clicks(self):
        profile = self.load_slot(1)
        self.visible_row = profile.steps[0].image
        self.library.return_value = None
        self.windows.side_effect = lambda _: [55]
        with self.assertRaisesRegex(RuntimeError, "未确认 QQ 登录"):
            self.launch(profile)
        self.assertEqual(self.events, ["matched account", "quick login"])
        self.protocol.assert_not_called()

    def test_recorded_webhelper_class_proves_library_only_after_login_leaves(self):
        profile = self.load_slot(1)
        login = profile.steps[1]
        helper = self.root / "qbblinktrial" / "browser.exe"
        library = replace(profile.steps[2], exe=helper, window_class="RecordedClass")
        self.enterContext(patch("win32gui.EnumWindows", side_effect=lambda visit, arg: visit(66, arg)))
        self.enterContext(patch("win32gui.IsWindowVisible", return_value=True))
        self.enterContext(patch("win32gui.IsWindowEnabled", return_value=True))
        popup = self.enterContext(patch("win32gui.GetWindow", return_value=66))
        title = self.enterContext(patch("win32gui.GetWindowText", return_value="WeGame"))
        self.enterContext(patch("win32gui.GetClassName", return_value="RecordedClass"))
        exe = self.enterContext(patch.object(launcher, "_window_exe", return_value=helper))
        self.assertIsNone(self.find_library(self.exe, login))
        self.assertEqual(self.find_library(self.exe, login, library), 66)
        popup.return_value = 77
        self.assertIsNone(self.find_library(self.exe, login, library))
        popup.return_value = 66
        self.windows.side_effect = lambda _: [55]
        self.assertIsNone(self.find_library(self.exe, login, library))
        self.windows.side_effect = lambda _: []
        title.return_value = "快捷登录"
        self.assertIsNone(self.find_library(self.exe, login, library))
        title.return_value = "WeGame"
        outside = self.root / "other" / "qbblinktrial" / "browser.exe"
        exe.return_value = outside
        self.assertIsNone(self.find_library(self.exe, login, replace(library, exe=outside)))

    def test_library_replaced_before_dispatch_aborts_without_protocol(self):
        profile = self.load_slot(1)
        self.visible_row = profile.steps[0].image
        self.library.side_effect = [66, 66, 77]
        with self.assertRaisesRegex(RuntimeError, "游戏库或登录窗口已变化"):
            self.launch(profile)
        self.protocol.assert_not_called()
        self.assertEqual(self.events, ["matched account", "quick login"])

    def test_login_reappearing_before_fallback_click_stops_both_buttons(self):
        profile = self.load_slot(1)
        self.visible_row = profile.steps[0].image
        def click(step, next_step, check):
            if step.window_class == "Library":
                self.windows.side_effect = lambda _: [88]
            return self.click_visible(step, next_step, check)
        self.click.side_effect = click
        with self.assertRaisesRegex(RuntimeError, "登录窗口重新出现"):
            self.launch(profile)
        self.protocol.assert_called_once()
        self.assertEqual(self.events, ["matched account", "quick login"])

    def test_recorded_library_handoff_needs_two_observations_and_no_protocol(self):
        profile = self.load_slot(1)
        self.visible_row = profile.steps[0].image
        self.library.return_value = None
        with patch.object(launcher, "_recorded_library_window", side_effect=[70, None, 71, 71]) as recorded:
            self.assertEqual(self.launch(profile), 1001)
            self.assertEqual(recorded.call_count, 4)
        self.protocol.assert_not_called()
        self.assertEqual(self.events, ["matched account", "quick login", "game tile", "launch button"])

    def test_recorded_library_rejects_foreign_install_login_or_blocking_modal(self):
        profile = self.load_slot(1)
        login, step = profile.steps[1:3]
        self.windows.side_effect = lambda s: [] if s == login else [77]
        with patch.object(launcher, "_library_ready", return_value=False) as ready:
            self.assertIsNone(launcher._recorded_library_window(self.exe, login, step))
            ready.return_value = True
            self.assertEqual(launcher._recorded_library_window(self.exe, login, step), 77)
            foreign = replace(step, exe=self.root / "other" / "WeGame.exe")
            self.assertIsNone(launcher._recorded_library_window(self.exe, login, foreign))
            helper = replace(step, exe=self.root / "qbblink" / "browser.exe")
            with patch("win32gui.GetWindowText", return_value="WeGame") as title:
                self.assertIsNone(launcher._recorded_library_window(self.exe, login, helper))
                title.return_value = "Recorded library"
                self.assertEqual(launcher._recorded_library_window(self.exe, login, helper), 77)
            self.windows.side_effect = lambda _: [77]
            self.assertIsNone(launcher._recorded_library_window(self.exe, login, step))

    def test_unrequested_process_or_window_during_login_is_never_claimed(self):
        profile = self.load_slot(1)
        self.visible_row = profile.steps[0].image
        for stage in ("library_loading", "before_dispatch"):
            with self.subTest(stage=stage):
                self.events.clear()
                self.hwnd = None
                self.process.return_value = False
                self.library.reset_mock()
                def inspect_library(*_):
                    if stage == "library_loading":
                        self.process.return_value = True  # Process, no window yet
                    elif self.library.call_count == 2:
                        self.hwnd = 987  # Window arrived after checking the stable library
                    return 66
                self.library.side_effect = inspect_library
                with self.assertRaisesRegex(RuntimeError, "尚未请求启动游戏"):
                    self.launch(profile)
                self.assertEqual(self.events, ["matched account", "quick login"])
                self.protocol.assert_not_called()

    def test_unsent_request_does_not_authorize_adoption_during_fallback(self):
        profile = self.load_slot(1)
        self.visible_row = profile.steps[0].image
        self.protocol.side_effect = OSError("activation failed")
        def click(step, next_step, check):
            if step.window_class == "Library":
                self.process.return_value = True
            return self.click_visible(step, next_step, check)
        self.click.side_effect = click
        with self.assertRaisesRegex(RuntimeError, "尚未请求启动游戏"):
            self.launch(profile)
        self.assertEqual(self.events, ["matched account", "quick login"])
        self.protocol.assert_called_once()

    def test_request_failure_or_no_game_uses_recorded_library_steps_once(self):
        profile = self.load_slot(1)
        self.visible_row = profile.steps[0].image
        for failure in (OSError("activation failed"), None):
            with self.subTest(failure=failure):
                self.hwnd = None
                self.events.clear()
                self.protocol.reset_mock()
                self.protocol.side_effect = failure
                self.assertEqual(self.launch(profile), 1001)
                self.assertEqual(self.events, ["matched account", "quick login", "game tile", "launch button"])
                self.protocol.assert_called_once()

    def test_process_appearing_between_fallback_match_and_click_suppresses_duplicate_launch(self):
        profile = self.load_slot(1)
        self.visible_row = profile.steps[0].image

        def click(step, next_step, check):
            if step.window_class == "Library":
                # The process starts while the tile is being matched. Its game
                # window arrives on the next poll after that process is seen.
                def new_process():
                    self.hwnd = 1002
                    return True
                self.process.side_effect = new_process
            return self.click_visible(step, next_step, check)
        self.click.side_effect = click
        self.assertEqual(self.launch(profile), 1002)
        self.assertEqual(self.events, ["matched account", "quick login"])
        self.protocol.assert_called_once()
