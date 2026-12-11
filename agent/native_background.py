"""Read a Win32 window's own client pixels without activating or restoring it."""
from __future__ import annotations

import ctypes
import struct
import threading
from concurrent.futures import Future
from contextlib import contextmanager
from ctypes import wintypes

from PIL import Image


_CAPTURE_TIMEOUT = 4.0
_capture_slot = threading.Lock()


@contextmanager
def physical_pixels():
    set_context = ctypes.WinDLL("user32", use_last_error=True).SetThreadDpiAwarenessContext
    set_context.argtypes = [ctypes.c_void_p]
    set_context.restype = ctypes.c_void_p
    previous = set_context(-4)  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
    if not previous:
        raise OSError("无法读取物理屏幕坐标")
    try:
        yield
    finally:
        set_context(previous)


def bitmap_rgb(dc: int, bitmap: int, width: int, height: int) -> Image.Image:
    header = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
    pixels = ctypes.create_string_buffer(width * height * 4)
    get_bits = ctypes.WinDLL("gdi32", use_last_error=True).GetDIBits
    get_bits.argtypes = [wintypes.HDC, wintypes.HBITMAP, ctypes.c_uint, ctypes.c_uint,
                         ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
    if get_bits(int(dc), int(bitmap), 0, height, pixels, header, 0) != height:
        raise OSError("无法读取窗口图像")
    return Image.frombytes("RGB", (width, height), pixels.raw, "raw", "BGRX")


def _print_background_client(hwnd: int) -> Image.Image:
    """PrintWindow with PW_CLIENTONLY | PW_RENDERFULLCONTENT, in client pixels."""
    import win32gui

    if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
        raise RuntimeError("后台窗口已隐藏或最小化，请手动还原窗口后重试")
    width, height = win32gui.GetClientRect(hwnd)[2:]
    if not (0 < width <= 16384 and 0 < height <= 16384 and width * height <= 32_000_000):
        raise RuntimeError("窗口客户区尺寸无效")
    target_dc = win32gui.GetDC(hwnd)
    try:
        memory = win32gui.CreateCompatibleDC(target_dc)
        try:
            bitmap = win32gui.CreateCompatibleBitmap(target_dc, width, height)
            try:
                old = win32gui.SelectObject(memory, bitmap)
                try:
                    draw = ctypes.WinDLL("user32", use_last_error=True).PrintWindow
                    draw.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
                    draw.restype = wintypes.BOOL
                    if not draw(hwnd, memory, 3):
                        raise OSError("窗口没有提供后台画面")
                finally:
                    win32gui.SelectObject(memory, old)
                return bitmap_rgb(memory, bitmap, width, height)
            finally:
                win32gui.DeleteObject(bitmap)
        finally:
            win32gui.DeleteDC(memory)
    finally:
        win32gui.ReleaseDC(hwnd, target_dc)


def capture_background_client(hwnd: int) -> Image.Image:
    """Bound a synchronous PrintWindow call, including when the target stops pumping messages."""
    import win32gui
    import win32process

    owner = win32process.GetWindowThreadProcessId(hwnd)
    if not all(owner):
        raise RuntimeError("无法确认后台截图的窗口进程")
    result: Future[Image.Image] = Future()

    def capture():
        try:
            try:
                # DPI awareness is thread-local. Check the HWND's owning thread
                # and PID on both sides of the potentially blocking window call.
                with physical_pixels():
                    if win32process.GetWindowThreadProcessId(hwnd) != owner:
                        raise RuntimeError("后台截图前目标窗口已更换")
                    image = _print_background_client(hwnd)
                    if (win32process.GetWindowThreadProcessId(hwnd) != owner
                            or not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd)
                            or win32gui.GetClientRect(hwnd)[2:] != image.size):
                        raise RuntimeError("后台截图期间目标窗口已更换、隐藏或改变尺寸")
            finally:
                _capture_slot.release()
        except Exception as exc:
            result.set_exception(exc)
        else:
            result.set_result(image)

    if not _capture_slot.acquire(blocking=False):
        raise RuntimeError("上一次后台截图仍未返回，已停止重复请求")
    try:
        # A hung target must not retain the runner/probe process on exit.
        threading.Thread(target=capture, name="MaaWindowCapture", daemon=True).start()
    except BaseException:
        _capture_slot.release()
        raise
    try:
        return result.result(timeout=_CAPTURE_TIMEOUT)
    except TimeoutError as exc:
        raise RuntimeError("后台窗口截图超时，已停止本轮操作") from exc
