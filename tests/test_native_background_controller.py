from __future__ import annotations

from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import win32api
import win32con
import win32gui
from PIL import Image
from maa.tasker import Tasker
from maa.toolkit import Toolkit

from agent.native_background_controller import NativeBackgroundController


class NativeBackgroundControllerTests(TestCase):
    def test_persistent_black_frame_latches_before_any_input(self):
        client = Mock(hwnd=42, pid=123, background_error="")
        controller = NativeBackgroundController(client)
        with (patch("agent.native_background_controller.capture_background_client", return_value=Image.new("RGB", (32, 18))),
              patch("agent.native_background_controller.time.monotonic", side_effect=[0, 16]),
              patch("win32gui.PostMessage") as post):
            self.assertFalse(controller.screencap().size)
            self.assertIn("全黑", client.background_error)
            self.assertIsNone(controller._frame_size)
            post.assert_not_called()

    def test_maa_captures_target_and_delivers_only_targeted_input(self):
        # A bottom-of-z-order WS_EX_NOACTIVATE window models a client that reacts to
        # window messages. Its color changes only after it receives the click.
        ready = Queue()
        key_up = Event()
        messages = []

        def window_thread():
            def wndproc(hwnd, msg, wp, lp):
                if msg in (win32con.WM_PAINT, win32con.WM_PRINT, win32con.WM_PRINTCLIENT):
                    dc, paint = win32gui.BeginPaint(hwnd) if msg == win32con.WM_PAINT else (wp, None)
                    brush = win32gui.CreateSolidBrush(
                        win32api.RGB(210, 70, 40) if win32con.WM_LBUTTONUP in messages else win32api.RGB(10, 40, 80))
                    try:
                        win32gui.FillRect(dc, win32gui.GetClientRect(hwnd), brush)
                    finally:
                        win32gui.DeleteObject(brush)
                        if paint is not None:
                            win32gui.EndPaint(hwnd, paint)
                    return 0
                if msg in (win32con.WM_MOUSEMOVE, win32con.WM_LBUTTONDOWN, win32con.WM_LBUTTONUP,
                           win32con.WM_MOUSEWHEEL, win32con.WM_KEYDOWN, win32con.WM_KEYUP, win32con.WM_ACTIVATE):
                    messages.append(msg)
                    if msg == win32con.WM_LBUTTONUP:
                        win32gui.InvalidateRect(hwnd, None, False)
                        win32gui.UpdateWindow(hwnd)
                    if msg == win32con.WM_KEYUP:
                        key_up.set()
                    return 0
                if msg == win32con.WM_DESTROY:
                    win32gui.PostQuitMessage(0)
                    return 0
                return win32gui.DefWindowProc(hwnd, msg, wp, lp)

            cls = win32gui.WNDCLASS()
            cls.hInstance = win32api.GetModuleHandle(None)
            cls.lpszClassName = "MaaBackgroundTest" + uuid4().hex
            cls.lpfnWndProc = wndproc
            try:
                atom = win32gui.RegisterClass(cls)
                hwnd = win32gui.CreateWindowEx(win32con.WS_EX_NOACTIVATE | win32con.WS_EX_TOOLWINDOW,
                                               atom, "MaaBackgroundTest", win32con.WS_POPUP,
                                               0, 0, 320, 180, 0, 0, cls.hInstance, None)
                win32gui.SetWindowPos(hwnd, win32con.HWND_BOTTOM, 0, 0, 320, 180,
                                      win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW)
                win32gui.UpdateWindow(hwnd)
            except Exception as exc:
                ready.put(exc)
                return
            ready.put(hwnd)
            win32gui.PumpMessages()
            win32gui.UnregisterClass(cls.lpszClassName, cls.hInstance)

        tmp = self.enterContext(TemporaryDirectory(ignore_cleanup_errors=True))
        Toolkit.init_option(tmp)
        Tasker.set_log_dir(tmp)
        thread = Thread(target=window_thread, daemon=True)
        thread.start()
        hwnd = ready.get(timeout=5)
        if isinstance(hwnd, Exception):
            raise hwnd
        self.addCleanup(thread.join, 5)
        self.addCleanup(win32gui.PostMessage, hwnd, win32con.WM_CLOSE, 0, 0)
        client = Mock(hwnd=hwnd, pid=win32api.GetCurrentProcessId(), background_error="")
        controller = NativeBackgroundController(client)
        controller.set_screenshot_target_short_side(180)
        messages.clear()
        with (patch("win32api.SetCursorPos", side_effect=AssertionError("touched cursor")),
              patch("win32gui.SetForegroundWindow", side_effect=AssertionError("touched foreground"))):
            self.assertTrue(controller.post_connection().wait().succeeded)
            self.assertTrue(controller.post_screencap().wait().succeeded)
            self.assertEqual(controller.cached_image[12, 12].tolist(), [80, 40, 10])
            self.assertTrue(controller.post_click(30, 45).wait().succeeded, client.background_error)
            self.assertTrue(controller.post_scroll(0, -120).wait().succeeded, client.background_error)
            self.assertTrue(controller.post_click_key(win32con.VK_ESCAPE).wait().succeeded, client.background_error)
            self.assertTrue(key_up.wait(3))
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                self.assertTrue(controller.post_screencap().wait().succeeded, client.background_error)
                if controller.cached_image[12, 12].tolist() == [40, 70, 210]:
                    break
                time.sleep(0.05)
            self.assertEqual(controller.cached_image[12, 12].tolist(), [40, 70, 210])
        self.assertNotIn(win32con.WM_ACTIVATE, messages)
        for message in (win32con.WM_MOUSEMOVE, win32con.WM_LBUTTONDOWN, win32con.WM_LBUTTONUP,
                        win32con.WM_MOUSEWHEEL, win32con.WM_KEYDOWN, win32con.WM_KEYUP):
            self.assertIn(message, messages)
