from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw
import win32con

from agent import native_focus, native_launcher as launcher, native_launcher_replay as replay
from agent.accounts import AccountRunExit, RotationSchedule


class StandaloneRotationTests(unittest.TestCase):
    window = 55
    office = 99
    size = (320, 280)
    login_point = (162, 232)
    launch_point = (226, 225)

    def row_point(self, index):
        return (103, 36 + 34 * index)

    def screen(self, page):
        background = {"picker": "#252525", "login": "#515151", "library": "#31314c"}
        frame = Image.new("RGB", self.size, background[page])
        draw = ImageDraw.Draw(frame)
        if page == "picker":
            for index, slot in enumerate(self.order):
                x, y = self.row_point(index)
                draw.text((x - 47, y - 8), f"QQ {slot * 1234567:09}", fill="white")
        else:
            (x, y), label = (self.login_point, "Quick login") if page == "login" else (self.launch_point, "Launch game")
            draw.text((x - 37, y - 8), label, fill="white")
        return frame

    def calibration(self, page, point):
        row = page == "picker"
        w, h = launcher.ACCOUNT_ROW_SIZE if row else launcher.PATCH_SIZE
        x, y = point
        image = self.screen(page).crop((x - w // 2, y - h // 2, x + w // 2, y + h // 2))
        return launcher.LauncherStep(self.exe, "GameLauncher", self.size, point, image, account_row=row)

    def handle_message(self, hwnd, msg, flags, pos):
        self.assertEqual(hwnd, self.window)
        if msg != win32con.WM_LBUTTONUP:
            return
        point = pos & 65535, pos >> 16
        if self.page == "picker":
            points = [self.row_point(i) for i in range(len(self.order))]
            self.selected = self.order[points.index(point)]
            self.page = "login"
            self.events.append(("selected", self.selected))
        elif self.page == "login":
            self.assertEqual(point, self.login_point)
            self.page = "library"
            self.events.append(("login", self.selected))
        else:
            self.assertEqual(point, self.launch_point)
            self.game = 1000 + self.selected
            self.events.append(("launch", self.selected))

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.exe = self.root / "delta_force_launcher.exe"
        self.exe.touch()
        self.order = [1, 2, 3, 4, 5]
        for slot in self.order:
            steps = [
                self.calibration("picker", self.row_point(slot - 1)),
                self.calibration("login", self.login_point),
                self.calibration("library", self.launch_point),
            ]
            launcher.save_native_profile(slot, str(510000 + slot), self.exe, steps, self.root)

        self.opened = False

        def open_launcher(command, **kwargs):
            self.assertEqual(command, [str(self.exe)])
            self.opened = True

        self.process = self.enterContext(patch("agent.native_client.game_process_running", return_value=False))
        self.popen = self.enterContext(patch.object(launcher.subprocess, "Popen", side_effect=open_launcher))
        clock = Mock()
        clock.monotonic.side_effect = iter(range(10000)).__next__
        self.enterContext(patch.object(launcher, "time", clock))
        self.enterContext(patch.object(replay, "time", clock))
        self.enterContext(patch.object(launcher, "_physical_pixels", nullcontext))
        self.enterContext(patch.object(launcher, "_window_exe", return_value=self.exe))
        self.enterContext(patch.object(launcher, "_integrity_level", return_value=8192))
        self.enterContext(patch.object(replay, "capture_background_client", side_effect=lambda _: self.screen(self.page)))
        self.enterContext(patch("win32gui.EnumWindows", side_effect=lambda f, p: f(self.window, p) if self.opened else None))
        self.enterContext(patch("win32gui.GetClassName", return_value="GameLauncher"))
        self.enterContext(patch("win32gui.IsWindow", return_value=True))
        self.enterContext(patch("win32gui.IsWindowVisible", return_value=True))
        self.enterContext(patch("win32gui.IsIconic", return_value=False))
        self.enterContext(patch("win32gui.GetForegroundWindow", return_value=self.office))
        self.enterContext(patch("win32process.GetWindowThreadProcessId", side_effect=lambda hwnd: (1, hwnd)))
        self.enterContext(patch("win32gui.ClientToScreen", side_effect=lambda hwnd, p: p))
        self.enterContext(patch("win32gui.ScreenToClient", side_effect=lambda hwnd, p: p))
        self.enterContext(patch("win32gui.ChildWindowFromPointEx", side_effect=lambda hwnd, p, flags: hwnd))
        self.post = self.enterContext(patch("win32gui.PostMessage", side_effect=self.handle_message))
        self.enterContext(patch("win32api.GetLastInputInfo", return_value=1))
        for module in (native_focus, replay):
            self.enterContext(patch.object(module, "desktop_ready", return_value=True))
        self.enterContext(patch("agent.native_power.desktop_ready", return_value=True))
        for name in ("win32gui.SetForegroundWindow", "win32api.SetCursorPos", "win32api.mouse_event", "win32gui.ShowWindow"):
            self.enterContext(patch(name, side_effect=AssertionError("unexpected foreground input")))

    def launch_slot(self, slot):
        profile = launcher.load_native_profile(slot, self.root)
        self.assertFalse(profile.wegame_direct)
        self.assertEqual(profile.uid, str(510000 + slot))
        # The previous game has exited and recent-QQ order changed.
        self.order = self.order[1:] + self.order[:1]
        self.page, self.game, self.selected, self.events = "picker", None, None, []
        return launcher.launch_native_profile(
            profile, lambda: self.game, background=True, focus=native_focus.LaunchFocus()
        )

    def test_five_saved_standalone_accounts_then_first_again(self):
        self.assertEqual(len(launcher.validate_native_profiles(5, self.root)), 5)
        schedule = RotationSchedule(5)
        slots = []
        for visit in range(6):
            slot, due = schedule.next_account()
            slots.append(slot)
            hwnd = self.launch_slot(slot)
            self.assertEqual(self.events, [("selected", slot), ("login", slot), ("launch", slot)])
            self.assertEqual(hwnd, 1000 + slot)
            schedule.record_result(slot, AccountRunExit.FINISHED, due, 1000 + 10 * visit)
        self.assertEqual(slots, [1, 2, 3, 4, 5, 1])
        self.popen.assert_called_once()

    def test_independently_starting_game_without_window_blocks_final_click(self):
        def post(hwnd, message, flags, pos):
            if self.page == "library" and message == win32con.WM_MOUSEMOVE:
                self.process.return_value = True  # Another launch starts during button recognition.
            if self.process.return_value:
                self.assertNotIn(message, (win32con.WM_LBUTTONDOWN, win32con.WM_LBUTTONUP))
            self.handle_message(hwnd, message, flags, pos)

        self.post.side_effect = post
        with self.assertRaisesRegex(RuntimeError, "尚未请求启动游戏"):
            self.launch_slot(3)
        self.assertIsNone(self.game)
        self.assertEqual(self.events, [("selected", 3), ("login", 3)])
