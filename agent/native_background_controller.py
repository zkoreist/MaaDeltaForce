"""Maa controller for one verified, non-minimized game window."""
from __future__ import annotations

import time

import numpy as np
import win32api
import win32con
import win32gui
from maa.controller import CustomController

from agent.native_background import capture_background_client, physical_pixels
from agent.native_client import NativeClient, fits_720p_canvas

_WM_MOUSEHWHEEL = 0x020e  # Not exported by pywin32.


def _pack_words(low: int, high: int) -> int:
    return (low & 0xffff) | ((high & 0xffff) << 16)


class NativeBackgroundController(CustomController):
    """Use only client pixels and HWND messages. Never activate or restore a window."""

    def __init__(self, client: NativeClient) -> None:
        super().__init__()
        self.client = client
        self._point: tuple[int, int] | None = None
        self._pressed = False
        self._frame_size: tuple[int, int] | None = None

    def _fail(self, exc: Exception) -> bool:
        # C callbacks must return a failure. Keep the reason for the runner, which
        # checks the same guard even if a pipeline node ignores an action failure.
        if not self.client.background_error:
            self.client.background_error = str(exc)
        return False

    def connect(self) -> bool:
        try:
            self.client.require_background()
            return True
        except Exception as exc:
            return self._fail(exc)

    def request_uuid(self) -> str:
        return f"native-background-{self.client.pid}-{self.client.hwnd}"

    def screencap(self) -> np.ndarray:
        try:
            # Brief black frames are common at startup and between game screens.
            # Limit the wait so a client that never renders in the background
            # reports a capture problem before the UID or navigation timeout.
            deadline = time.monotonic() + 15
            while True:
                self.client.require_background()
                image = capture_background_client(self.client.hwnd)
                self.client.require_background()
                if not fits_720p_canvas(image.width, image.height):
                    raise RuntimeError("后台收菜需要 16:9 的游戏客户区")
                if image.getbbox() is not None:
                    self._frame_size = image.size
                    return np.ascontiguousarray(np.asarray(image)[:, :, ::-1])
                self._frame_size = None
                if time.monotonic() >= deadline:
                    raise RuntimeError("游戏窗口持续返回全黑后台画面，请检查窗口位置和游戏显示模式")
                time.sleep(0.4)
        except Exception as exc:
            self._fail(exc)
            return np.empty((0, 0, 3), dtype=np.uint8)

    def _mouse(self, message: int, flags: int, point: tuple[int, int] | None, *, wheel: bool = False) -> bool:
        try:
            self.client.require_background()
            with physical_pixels():
                hwnd = self.client.hwnd
                _, _, width, height = win32gui.GetClientRect(hwnd)
                if self._frame_size != (width, height):
                    raise RuntimeError("窗口大小与最近的截图不符")
                if point is None or not (0 <= point[0] < width and 0 <= point[1] < height):
                    raise RuntimeError("目标位置不在游戏客户区内")
                position = win32gui.ClientToScreen(hwnd, point) if wheel else point
                win32gui.PostMessage(hwnd, message, flags, _pack_words(*position))
                self._point = point
            return True
        except Exception as exc:
            return self._fail(exc)

    def touch_move(self, contact: int, x: int, y: int, pressure: int) -> bool:
        flags = win32con.MK_LBUTTON if self._pressed else 0
        return contact == 0 and self._mouse(win32con.WM_MOUSEMOVE, flags, (x, y))

    def touch_down(self, contact: int, x: int, y: int, pressure: int) -> bool:
        if not self.touch_move(contact, x, y, pressure):
            return False
        self._pressed = self._mouse(win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, (x, y))
        return self._pressed

    def touch_up(self, contact: int) -> bool:
        if contact != 0 or not self._pressed:
            return False
        self._pressed = False
        return self._mouse(win32con.WM_LBUTTONUP, 0, self._point)

    def click(self, x: int, y: int) -> bool:
        return self.touch_down(0, x, y, 1) and self.touch_up(0)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int) -> bool:
        # Maa normally uses touch_down/move/up to interpolate a swipe.
        if not self.touch_down(0, x1, y1, 1):
            return False
        time.sleep(max(0, duration) / 1000)
        return self.touch_move(0, x2, y2, 1) and self.touch_up(0)

    def scroll(self, dx: int, dy: int) -> bool:
        for message, delta in ((win32con.WM_MOUSEWHEEL, dy), (_WM_MOUSEHWHEEL, dx)):
            if delta and not self._mouse(message, _pack_words(0, delta), self._point, wheel=True):
                return False
        return True

    def _key(self, keycode: int, *, released: bool) -> bool:
        try:
            self.client.require_background()
            scan = win32api.MapVirtualKey(keycode, 0)
            flags = (scan << 16) | 1
            if released:
                flags |= 0xc0000000
            win32gui.PostMessage(self.client.hwnd, win32con.WM_KEYUP if released else win32con.WM_KEYDOWN,
                                 keycode, flags)
            return True
        except Exception as exc:
            return self._fail(exc)

    def key_down(self, keycode: int) -> bool:
        return self._key(keycode, released=False)

    def key_up(self, keycode: int) -> bool:
        return self._key(keycode, released=True)

    def click_key(self, keycode: int) -> bool:
        return self.key_down(keycode) and self.key_up(keycode)

    # Account login and process management belong to the launcher and NativeClient.
    def input_text(self, text: str) -> bool:
        return False

    def start_app(self, intent: str) -> bool:
        return False

    def stop_app(self, intent: str) -> bool:
        return False
