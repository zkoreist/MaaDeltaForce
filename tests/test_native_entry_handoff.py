from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image
from maa.resource import Resource
from maa.tasker import Tasker
import win32con

from agent import native_foreground_entry as entry
from maa_runner import RESOURCE_DIR, StaticImageController
from tests.test_native_maa import _make_synthetic_frame


class HandoffRecognitionTests(unittest.TestCase):
    """Drive the real OCR nodes with pages that change only after their corresponding input."""

    def test_mode_click_hands_back_desktop_before_loading_and_lobby_navigation(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        labels = {
            "mode": [(92, 20, "常驻", 21), (255, 19, "战役", 21),
                     (55, 118, "烽火地带", 32), (100, 629, "前往游玩", 29)],
            "loading": [],
            "lobby": [(1221, 635, "表情", 19), (610, 641, "开始游戏", 21)],
            "menu": [(485, 25, "特勤处", 28)],
            "overview": [(116, 161, "技术中心", 23)],
        }
        frames = {}
        for name, text in labels.items():
            path = _make_synthetic_frame(folder / f"{name}.png", text)
            with Image.open(path) as image:
                frames[name] = np.ascontiguousarray(np.asarray(image)[:, :, ::-1])

        resource = Resource()
        self.assertTrue(resource.post_bundle(RESOURCE_DIR).wait().succeeded)
        fixture = StaticImageController(folder / "mode.png")
        self.assertTrue(fixture.post_connection().wait().succeeded)
        tasker = Tasker()
        self.assertTrue(tasker.bind(resource, fixture))

        game = Mock(hwnd=10, pid=10, _managed_client_size=(1280, 720))
        office = 20
        front = office
        gui = self.enterContext(patch.object(entry, "win32gui"))
        gui.IsWindow.return_value = gui.IsWindowEnabled.return_value = gui.IsWindowVisible.return_value = True
        gui.IsIconic.return_value = False
        gui.GetWindowLong.return_value = gui.GetWindow.return_value = 0
        gui.GetClientRect.return_value = (0, 0, 1280, 720)
        gui.GetForegroundWindow.side_effect = lambda: front
        def activate(hwnd):
            nonlocal front
            front = hwnd
        gui.SetForegroundWindow.side_effect = activate
        self.enterContext(patch.object(entry, "_window_identity", side_effect=lambda hwnd: (hwnd, hwnd, hwnd)))
        self.enterContext(patch.object(entry, "_watch_foreground", return_value=nullcontext(lambda: None)))
        self.enterContext(patch.object(entry, "physical_pixels", nullcontext))
        self.enterContext(patch.object(entry, "desktop_ready", return_value=True))
        self.enterContext(patch.object(entry, "can_borrow_foreground", return_value=True))
        self.enterContext(patch("win32api.GetLastInputInfo", return_value=1))
        clock = self.enterContext(patch.object(entry, "time"))
        elapsed = 0
        def sleep(seconds):
            nonlocal elapsed
            elapsed += max(seconds, 1)
        clock.monotonic.side_effect = lambda: elapsed
        clock.sleep.side_effect = sleep

        page = "mode"
        actions = []
        def capture():
            nonlocal page
            frame = frames[page]
            if page == "loading":
                self.assertEqual(front, office, "Loading should be observed after returning the desktop")
                page = "lobby"
            job = Mock()
            job.wait.return_value = job
            job.succeeded = True
            job.get.return_value = frame
            return job

        def click(x, y):
            nonlocal page
            actions.append((page, front, "click"))
            if page == "mode":
                self.assertTrue(90 <= x <= 235 and 622 <= y <= 674, (x, y))
                if front == game.hwnd:
                    page = "loading"
            elif page == "menu":
                self.assertEqual(front, office)
                self.assertTrue(480 <= x <= 585 and 20 <= y <= 65, (x, y))
                page = "overview"
            else:
                self.fail(f"Unexpected click on {page}")
            return Mock()

        def key(code):
            nonlocal page
            actions.append((page, front, "key"))
            self.assertEqual((page, front, code), ("lobby", office, win32con.VK_TAB))
            page = "menu"
            return Mock()

        def connect(_game, _resource, *, foreground, menu=False):
            controller = Mock()
            controller.post_screencap.side_effect = capture
            def deliver(action, *args):
                self.assertTrue(foreground or menu, "The read-only controller must never send input")
                self.assertEqual(foreground, front == game.hwnd)
                return action(*args)
            controller.post_click.side_effect = lambda *args: deliver(click, *args)
            controller.post_click_key.side_effect = lambda *args: deliver(key, *args)
            return tasker, controller

        with patch.object(entry, "_connect", side_effect=connect):
            entry.enter_native_craft_overview(game, resource, attempted_background=set())

        self.assertEqual(page, "overview")
        self.assertEqual(actions, [("mode", office, "click"), ("mode", game.hwnd, "click"),
                                   ("lobby", office, "key"), ("menu", office, "click")])
        self.assertEqual([c.args for c in gui.SetForegroundWindow.call_args_list], [(game.hwnd,), (office,)])
