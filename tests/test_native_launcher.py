from __future__ import annotations

import json
import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from agent import native_launcher as native


def button(label: str) -> Image.Image:
    image = Image.new("RGB", native.PATCH_SIZE, "#121218")
    ImageDraw.Draw(image).text((5, 8), label, fill="white")
    return image


class NativeLauncherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch("agent.native_client.game_process_running", return_value=False))
        self.exe = self.root / "wegame.exe"
        self.exe.touch()
        self.step = native.LauncherStep(self.exe, "TestLauncher", (1000, 600), (520, 80), button("Account 12345678"))
        self.profile = native.NativeProfile("123456789", self.exe, (self.step,))

    def save(self, slot: int, uid: str, step: native.LauncherStep | None = None):
        return native.save_native_profile(slot, uid, self.exe, [step or self.step], root=self.root)

    def test_five_profiles_round_trip_and_duplicate_uid_check(self) -> None:
        for slot in range(1, 6):
            self.save(slot, str(12345000 + slot))
        profiles = native.validate_native_profiles(5, self.root)
        self.assertEqual(list(profiles), [1, 2, 3, 4, 5])
        for slot, profile in profiles.items():
            self.assertEqual(profile.uid, str(12345000 + slot))
            self.assertEqual(profile.steps[0].point, (520, 80))
            self.assertEqual(profile.steps[0].image.tobytes(), self.step.image.tobytes())

        self.save(5, profiles[1].uid)
        with self.assertRaisesRegex(ValueError, "相同"):
            native.validate_native_profiles(5, self.root)
        with self.assertRaises(ValueError):
            native.validate_native_profiles(6, self.root)

    def test_invalid_control_does_not_replace_saved_profile(self) -> None:
        self.save(1, self.profile.uid)
        featureless = replace(self.step, image=Image.new("RGB", native.PATCH_SIZE, "gray"))
        with self.assertRaisesRegex(ValueError, "可辨识"):
            self.save(1, "987654321", featureless)
        self.assertEqual(native.load_native_profile(1, self.root).uid, self.profile.uid)

    def test_wegame_library_webhelper_must_belong_to_selected_install(self) -> None:
        helper = self.root / "qbblinktrial" / "browser.exe"
        self.assertTrue(native._launcher_window(helper, self.exe))
        shortcut = self.root / "WeGame.lnk"
        with patch.object(native, "_shortcut_command", return_value=(self.exe, "", self.root)):
            self.assertTrue(native._launcher_window(helper, shortcut))
        self.assertFalse(native._launcher_window(helper, self.root / "other" / "wegame.exe"))
        self.assertFalse(native._launcher_window(self.root / "browser.exe", self.exe))

    def test_standalone_shortcut_and_its_own_webhelper_are_accepted(self) -> None:
        standalone = self.root / "launcher" / "delta_force_launcher.exe"
        helper = standalone.parent / "qbblinktrial" / "browser.exe"
        shortcut = self.root / "三角洲行动.lnk"
        with patch.object(native, "_shortcut_command", return_value=(standalone, "", standalone.parent)):
            self.assertTrue(native._launcher_window(standalone, shortcut))
            self.assertTrue(native._launcher_window(helper, shortcut))
        self.assertFalse(native._launcher_window(self.root / "qbblinktrial" / "browser.exe", standalone))

    def test_saved_manifest_rejects_paths_outside_slot(self) -> None:
        self.save(1, self.profile.uid)
        path = native.native_profile_dir(1, self.root) / "profile.json"
        data = json.loads(path.read_text("utf-8"))
        data["steps"][0]["image"] = "../unrelated.png"
        path.write_text(json.dumps(data), "utf-8")
        with self.assertRaisesRegex(ValueError, "无效的按钮图片路径"):
            native.load_native_profile(1, self.root)

    def test_small_change_in_account_number_rejects_otherwise_matching_row(self) -> None:
        expected = button("QQ12345678")
        self.assertTrue(native._same_control(expected, expected.copy()))
        self.assertFalse(native._same_control(expected, button("QQ12345679")))

    def test_recent_account_moves_to_another_row_and_duplicate_never_clicks(self) -> None:
        point = (180, 40)
        image = Image.new("RGB", native.ACCOUNT_ROW_SIZE, "#333333")
        ImageDraw.Draw(image).text((8, 3), "QQ 12345678", fill="white")
        step = replace(self.step, account_row=True, point=point, image=image)
        self.save(5, self.profile.uid, step)
        self.assertTrue(native.load_native_profile(5, self.root).steps[0].account_row)
        column = Image.new("RGB", (image.width, step.client_size[1]), "#111111")
        # The recorded item was at y=40. The idle item is now centered at 232.
        ImageDraw.Draw(column).text((8, 223), "QQ 12345678", fill="white")
        self.assertEqual(native._row_offsets(image, column), [220])

        self.enterContext(patch.object(native, "_matching_windows", return_value=[1]))
        self.enterContext(patch.object(native, "_ensure_input_allowed"))
        self.enterContext(patch("win32gui.GetForegroundWindow", return_value=1))
        self.enterContext(patch("win32gui.GetClientRect", return_value=(0, 0, *step.client_size)))
        self.enterContext(patch("win32gui.ClientToScreen", side_effect=lambda hwnd, pt: pt))
        self.enterContext(patch("win32gui.GetCursorPos", return_value=(180, 232)))
        self.enterContext(patch.object(native, "_root_at", return_value=1))
        self.enterContext(patch.object(native, "_grab_rect", return_value=column))
        hover = self.enterContext(patch.object(native, "_hover_matches", return_value=True))
        click = self.enterContext(patch("win32api.mouse_event"))
        self.assertTrue(native._click_if_matches(step, lambda: None))
        self.assertEqual(hover.call_args.args[1], (180, 232))
        self.assertEqual(click.call_count, 2)  # press and release

        ImageDraw.Draw(column).text((8, 303), "QQ 12345678", fill="white")
        self.assertEqual(native._row_offsets(image, column), [220, 300])
        click.reset_mock()
        with self.assertRaisesRegex(RuntimeError, "多个匹配"):
            native._click_if_matches(step, lambda: None)
        click.assert_not_called()

    def test_existing_game_or_unexpected_early_window_never_receives_clicks(self) -> None:
        click = self.enterContext(patch.object(native, "_click_if_matches"))
        launch = self.enterContext(patch.object(native, "_start_launcher"))
        self.enterContext(patch.object(native, "_matching_windows", return_value=[]))
        self.enterContext(patch.object(native, "_physical_pixels", nullcontext))
        with self.assertRaisesRegex(RuntimeError, "尚未请求启动游戏"):
            native.launch_native_profile(self.profile, lambda: 42)
        launch.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "尚未请求启动游戏"):
            native.launch_native_profile(self.profile, Mock(side_effect=[None, 42]))
        launch.assert_called_once_with(self.exe)
        click.assert_not_called()

    def test_shared_launcher_does_not_raise_window_over_a_user_who_resumed_work(self):
        self.enterContext(patch.object(native, "_matching_windows", return_value=[11]))
        self.enterContext(patch.object(native, "_active_window", return_value=False))
        self.enterContext(patch.object(native, "_ensure_input_allowed"))
        self.enterContext(patch.object(native, "_physical_pixels", nullcontext))
        self.enterContext(patch.object(native, "_window_exe", return_value=self.root / "editor.exe"))
        self.enterContext(patch("win32gui.GetForegroundWindow", return_value=22))
        self.enterContext(patch("win32gui.GetClassName", return_value="Editor"))
        self.enterContext(patch("agent.native_power.desktop_ready", return_value=True))
        self.enterContext(patch("agent.native_power.idle_seconds", return_value=1))
        focus = self.enterContext(patch("win32gui.SetForegroundWindow"))
        click = self.enterContext(patch("win32api.mouse_event"))
        with self.assertRaisesRegex(RuntimeError, "其他应用已在前台"):
            native.launch_native_profile(self.profile, lambda: None, shared_desktop=True)
        focus.assert_not_called()
        click.assert_not_called()

    def test_shared_launcher_stops_early_if_session_locks_during_replay(self):
        self.enterContext(patch.object(native, "_matching_windows", return_value=[11]))
        self.enterContext(patch.object(native, "_physical_pixels", nullcontext))
        self.enterContext(patch("agent.native_power.desktop_ready", side_effect=[True, False]))
        click = self.enterContext(patch.object(native, "_click_if_matches"))
        with self.assertRaisesRegex(RuntimeError, "桌面已锁定"):
            native.launch_native_profile(self.profile, lambda: None, shared_desktop=True)
        click.assert_not_called()

    def test_higher_integrity_window_is_rejected_before_moving_mouse(self) -> None:
        self.enterContext(patch.object(native, "_matching_windows", return_value=[42]))
        self.enterContext(patch.object(native, "_active_window", return_value=True))
        self.enterContext(patch("win32process.GetWindowThreadProcessId", return_value=(123, 456)))
        self.enterContext(patch.object(native, "_integrity_level", side_effect=[0x3000, 0x2000]))
        move = self.enterContext(patch("win32api.SetCursorPos"))
        with self.assertRaisesRegex(PermissionError, "以管理员身份运行"):
            native._click_if_matches(self.step, lambda: None)
        move.assert_not_called()

    def test_shortcut_keeps_executable_arguments_and_working_directory_without_shell_execute(self) -> None:
        import pythoncom
        from win32com.shell import shell
        link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER,
                                          shell.IID_IShellLink)
        launcher_link = self.root / "三角洲行动.lnk"
        work = self.root / "local game"
        work.mkdir()
        link.SetPath(str(self.exe))
        link.SetWorkingDirectory(str(work))
        link.SetArguments('--title "local client"')
        link.QueryInterface(pythoncom.IID_IPersistFile).Save(str(launcher_link), 0)
        with patch.object(native.subprocess, "Popen") as start, patch.object(native.os, "startfile") as shell_open:
            native._start_launcher(launcher_link)
        self.assertEqual(start.call_args.kwargs, {"executable": str(self.exe), "cwd": work})
        self.assertTrue(start.call_args.args[0].endswith(' --title "local client"'))
        shell_open.assert_not_called()

        link_data = link.QueryInterface(shell.IID_IShellLinkDataList)
        link_data.SetFlags(link_data.GetFlags() | 0x2000)
        link.QueryInterface(pythoncom.IID_IPersistFile).Save(str(launcher_link), 0)
        with patch.object(shell, "IsUserAnAdmin", return_value=False), patch.object(native.subprocess, "Popen") as start:
            with self.assertRaisesRegex(PermissionError, "以管理员身份运行"):
                native._start_launcher(launcher_link)
            start.assert_not_called()

    def test_exe_elevation_error_is_actionable_and_does_not_retry(self) -> None:
        import ctypes
        with patch.object(native.subprocess, "Popen", side_effect=ctypes.WinError(740)) as start:
            with self.assertRaisesRegex(PermissionError, "start_gui.bat"):
                native._start_launcher(self.exe)
            self.assertEqual(start.call_count, 1)

    def test_replay_stops_at_missing_control_and_waits_for_game_after_last_click(self) -> None:
        self.enterContext(patch.object(native, "_matching_windows", return_value=[1]))
        self.enterContext(patch.object(native, "_physical_pixels", nullcontext))
        self.enterContext(patch.object(native.time, "sleep"))
        click = self.enterContext(patch.object(native, "_click_if_matches", return_value=False))
        with patch.object(native.time, "monotonic", side_effect=[0, 1, 41]), self.assertRaisesRegex(RuntimeError, "1 步"):
            native.launch_native_profile(self.profile, lambda: None)
        self.assertEqual(click.call_count, 1)
        click.return_value = True
        self.assertEqual(native.launch_native_profile(self.profile, Mock(side_effect=[None, None, 99])), 99)

    def test_cold_login_start_and_game_library_start_replay_their_complete_suffix(self) -> None:
        library = replace(self.step, window_class="Library")
        change_user = replace(self.step, window_class="Switch")
        picker = replace(self.step, login_entry=True, window_class="LoginPicker")
        row = replace(self.step, account_row=True, window_class="AccountRow", image=button("QQ uid").resize(native.ACCOUNT_ROW_SIZE))
        start_game = replace(self.step, window_class="StartGame")
        steps = (library, change_user, picker, row, start_game)
        native.save_native_profile(1, self.profile.uid, self.exe, steps, self.root)
        profile = native.load_native_profile(1, self.root)
        self.assertTrue(profile.steps[2].login_entry)
        self.enterContext(patch.object(native, "_physical_pixels", nullcontext))
        self.enterContext(patch.object(native.time, "sleep"))
        launch = self.enterContext(patch.object(native, "_start_launcher"))
        for first in (0, 2):
            with self.subTest(first=first):
                expected = list(steps[first:])
                visible = expected[0].window_class
                clicks = []
                def click_visible(step, game_window):
                    if step.window_class != expected[len(clicks)].window_class:
                        return False
                    clicks.append(step.window_class)
                    return True
                with (patch.object(native, "_matching_windows", side_effect=lambda s: [1] if s.window_class == visible else []),
                      patch.object(native, "_click_if_matches", side_effect=click_visible)):
                    hwnd = native.launch_native_profile(profile, lambda: 99 if len(clicks) == len(expected) else None)
                self.assertEqual(hwnd, 99)
                self.assertEqual(clicks, [step.window_class for step in expected])
                launch.assert_not_called()

    def test_checkpoint_cannot_skip_account_selection_or_retry_from_middle(self) -> None:
        row = replace(self.step, account_row=True, login_entry=True, window_class="AccountRow")
        unsafe = replace(self.profile, steps=(row, replace(self.step, login_entry=True)))
        with self.assertRaisesRegex(ValueError, "一个登录页起点"):
            native.launch_native_profile(unsafe, lambda: None)
        unsafe = replace(self.profile, steps=(replace(row, login_entry=False), replace(self.step, login_entry=True)))
        with self.assertRaisesRegex(ValueError, "必须包含"):
            native.launch_native_profile(unsafe, lambda: None)

        first = replace(self.step, window_class="Library")
        second = replace(self.step, window_class="Switch")
        profile = replace(self.profile, steps=(first, second, row))
        self.enterContext(patch.object(native, "_matching_windows", return_value=[1]))
        self.enterContext(patch.object(native, "_physical_pixels", nullcontext))
        self.enterContext(patch.object(native.time, "sleep"))
        clock = self.enterContext(patch.object(native.time, "monotonic", side_effect=[0, 1, 2, 3, 50]))
        click = self.enterContext(patch.object(native, "_click_if_matches", side_effect=lambda step, _: step != second))
        with self.assertRaisesRegex(RuntimeError, "第 2 步未匹配"):
            native.launch_native_profile(profile, lambda: None)
        self.assertEqual([c.args[0] for c in click.call_args_list], [first, second])
        clock.side_effect = [0, 1, 41]
        click.reset_mock()
        click.side_effect = None
        click.return_value = False
        with self.assertRaisesRegex(RuntimeError, "1 或 3 步未匹配"):
            native.launch_native_profile(profile, lambda: None)
        self.assertEqual([c.args[0] for c in click.call_args_list], [first, row])


if __name__ == "__main__":
    unittest.main()
