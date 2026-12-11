"""One page transition with MaaFramework's Win32 PostMessage controller."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import time

import win32con
import win32gui
from maa.pipeline import JAnd, JRecognition

from agent.native_background import physical_pixels
from agent.native_client import fits_720p_canvas
from agent.native_launcher import _ensure_input_allowed


_MODE = "ModeSelectEnterHazard"
_CONFIRM = "ModeSelectConfirmEnterHazard"
_READY = "备战页"
_DESTINATIONS = {_CONFIRM: "确认页", _READY: "备战页"}


@contextmanager
def _watch_foreground(click_sent=None):
    """Observe foreground changes in this CLI process, including a switch away and back."""
    foreground = win32gui.GetForegroundWindow()
    changed = False
    callback_type = ctypes.WINFUNCTYPE(None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
                                      wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD)

    @callback_type
    def event(_hook, _event, hwnd, _object, _child, _thread, _time):
        nonlocal changed
        if hwnd != foreground:
            changed = True

    api = ctypes.WinDLL("user32", use_last_error=True)
    api.SetWinEventHook.argtypes = (wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, callback_type,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.DWORD)
    api.SetWinEventHook.restype = wintypes.HANDLE
    api.UnhookWinEvent.argtypes = (wintypes.HANDLE,)
    # OUTOFCONTEXT keeps the callback in this process and queues events to this thread.
    hook = api.SetWinEventHook(win32con.EVENT_SYSTEM_FOREGROUND, win32con.EVENT_SYSTEM_FOREGROUND,
                              None, event, 0, 0, 0)
    if not hook:
        raise ctypes.WinError(ctypes.get_last_error())

    def check():
        win32gui.PumpWaitingMessages()
        if changed or not foreground or win32gui.GetForegroundWindow() != foreground:
            if click_sent is None:
                raise RuntimeError("前台窗口已发生切换，停止进场导航")
            stage = "已向「前往游玩」发送一次点击" if click_sent() else "尚未发送点击"
            raise RuntimeError(f"{stage}，检测期间前台窗口发生变化，无法确认纯后台输入。")

    try:
        check()
        yield check
        check()
    finally:
        api.UnhookWinEvent(hook)


def _window_size(game):
    game.require_background()
    game.check_window()
    hwnd = game.hwnd
    if (not win32gui.IsWindowEnabled(hwnd)
            or win32gui.GetWindow(hwnd, win32con.GW_ENABLEDPOPUP) not in (0, hwnd)):
        raise RuntimeError("游戏存在弹窗或主窗口被禁用。")
    owned = []

    def inspect(other, _):
        if (other != hwnd and win32gui.IsWindowVisible(other)
                and win32gui.GetAncestor(other, win32con.GA_ROOTOWNER) == hwnd):
            owned.append(other)
        return True

    win32gui.EnumWindows(inspect, None)
    if owned:
        raise RuntimeError("游戏有可见的附属窗口，已停止诊断。")
    with physical_pixels():
        size = win32gui.GetClientRect(hwnd)[2:]
    if not fits_720p_canvas(*size):
        raise RuntimeError("模式页诊断需要 16:9 游戏客户区。")
    return size


def _mode_page(tasker, recognizers, frame):
    # Recognize navigation controls without running their actions.
    for name, recognition in recognizers:
        detail = tasker.post_recognition(recognition.type, recognition.param, frame).get(wait=True)
        if not detail or not detail.nodes:
            continue
        result = detail.nodes[0].recognition
        if result and result.hit and result.box:
            box = result.box
            if 0 <= box.x < box.x + box.w <= 1280 and 0 <= box.y < box.y + box.h <= 720:
                return name, (box.x + box.w // 2, box.y + box.h // 2)
    return None, None


def _mode_recognizers(resource):
    recognizers = []
    for name in (_CONFIRM, _MODE):  # Modal takes priority over the page behind it.
        node = resource.get_node_object(name)
        if not node or node.recognition.type != "And":
            raise RuntimeError(f"缺少模式页组合识别节点 {name}")
        recognizers.append((name, node.recognition))
    # The upstream TAB shortcut accepts either hint. A diagnostic success
    # requires both independent ready-room OCR targets in the same frame.
    ready = JRecognition("And", JAnd(all_of=["ReadyRoomEmoteHint", "ReadyRoomStartTextOCR"]))
    recognizers.insert(1, (_READY, ready))
    return recognizers


def check_mode_select(game, resource, tasker, controller, read_only):
    recognizers = _mode_recognizers(resource)
    initial_size = _window_size(game)
    sent = False
    with _watch_foreground(lambda: sent) as check_foreground:
        def check():
            check_foreground()
            try:
                size = _window_size(game)
            finally:
                # A focus change can also trip the background window guard.
                check_foreground()
            if size != initial_size:
                raise RuntimeError("诊断期间游戏客户区尺寸发生变化。")

        def stable_page(expected, timeout):
            previous = None
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                check()
                capture = controller.post_screencap().wait()
                if not capture.succeeded:
                    raise RuntimeError("Maa PrintWindow 截图失败。")
                frame = capture.get()
                if frame is None or frame.shape[:2] != (720, 1280):
                    raise RuntimeError("Maa PrintWindow 未返回 1280×720 后台画面。")
                page, point = _mode_page(tasker, recognizers, frame)
                check()
                if _MODE in expected and page in _DESTINATIONS:
                    raise RuntimeError(f"已处于{_DESTINATIONS[page]}，请从模式选择页开始检测。")
                if (page in expected and previous and page == previous[0]
                        and max(abs(a - b) for a, b in zip(point, previous[1])) <= 4):
                    return page, point
                previous = (page, point) if page in expected else None
                time.sleep(0.35)
            return None, None

        _, point = stable_page({_MODE}, 10)
        if point is None:
            raise RuntimeError("未连续识别到烽火地带模式页的四个标志。")
        if read_only:
            return "Maa PrintWindow 已连续识别模式页四个标志。只读检测完成。"
        _ensure_input_allowed(game.hwnd)
        check()
        if not controller.post_click(*point).wait().succeeded:
            raise RuntimeError("Maa PostMessage 向「前往游玩」发送一次点击失败。")
        sent = True
        check()
        page, _ = stable_page(_DESTINATIONS, 25)
        if page is None:
            raise RuntimeError("Maa PostMessage 已点击一次「前往游玩」，未观察到稳定的确认页或备战页。")
        return f"普通 Maa PostMessage 已触发页面切换，连续两帧识别到{_DESTINATIONS[page]}，检测已结束。"
