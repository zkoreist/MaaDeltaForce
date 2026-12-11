import threading
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from PIL import Image

from agent import native_background as background


class BackgroundCaptureTests(unittest.TestCase):
    def setUp(self):
        self.image = Image.new("RGB", (320, 180))
        self.owner = self.enterContext(patch("win32process.GetWindowThreadProcessId", return_value=(12, 34)))
        self.enterContext(patch("win32gui.IsWindowVisible", return_value=True))
        self.enterContext(patch("win32gui.IsIconic", return_value=False))
        self.enterContext(patch("win32gui.GetClientRect", return_value=(0, 0, *self.image.size)))

    def test_unresponsive_target_cannot_spawn_a_second_capture(self):
        allow_return = threading.Event()
        started = threading.Event()

        def blocked(hwnd):
            started.set()
            allow_return.wait(3)
            return self.image

        with (patch.object(background, "_CAPTURE_TIMEOUT", 0.1),
              patch.object(background, "_print_background_client", side_effect=blocked) as draw):
            try:
                with self.assertRaisesRegex(RuntimeError, "超时"):
                    background.capture_background_client(56)
                self.assertTrue(started.wait(1))
                with self.assertRaisesRegex(RuntimeError, "仍未返回"):
                    background.capture_background_client(56)
                self.assertEqual(draw.call_count, 1)
            finally:
                allow_return.set()
                self.assertTrue(background._capture_slot.acquire(timeout=2))
                background._capture_slot.release()
            self.assertIs(background.capture_background_client(56), self.image)

    def test_capture_uses_worker_dpi_and_rejects_changed_owner(self):
        caller = threading.get_ident()
        dpi_thread = []

        @contextmanager
        def dpi():
            dpi_thread.append(threading.get_ident())
            yield

        def draw(hwnd):
            self.assertEqual(dpi_thread, [threading.get_ident()])
            self.assertNotEqual(dpi_thread, [caller])
            return self.image

        self.owner.side_effect = [(12, 34), (12, 34), (15, 67)]
        with (patch.object(background, "physical_pixels", dpi),
              patch.object(background, "_print_background_client", side_effect=draw),
              self.assertRaisesRegex(RuntimeError, "期间目标窗口已更换")):
            background.capture_background_client(56)
