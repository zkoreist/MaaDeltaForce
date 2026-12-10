"""Bind a native rotation to one game window and wait for its process to exit."""

from __future__ import annotations

import ctypes
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path

import win32api
import win32con
import win32event
import win32gui
import win32process
import win32ts
from maa.toolkit import Toolkit


_GAME_EXES = {"deltaforceclient-win64-shipping.exe", "deltaforceclient.exe"}


def require_stopped_game() -> None:
    session = win32ts.ProcessIdToSessionId(win32api.GetCurrentProcessId())
    processes = win32ts.WTSEnumerateProcesses(win32ts.WTS_CURRENT_SERVER_HANDLE, 1, 0)
    if any(sid == session and name.lower() in _GAME_EXES for sid, _, name, _ in processes if name):
        raise RuntimeError("本会话已有三角洲客户端进程（可能正在启动或退出中），请待游戏完全退出后再开始轮换")


@contextmanager
def exclusive_native_rotation():
    # 多份控制台或 CLI 共用同一前台桌面，必须串行完成选账号、收菜和退出。
    mutex = win32event.CreateMutex(None, False, r"Local\MaaDeltaForce.NativeRotation")
    try:
        status = win32event.WaitForSingleObject(mutex, 0)
        if status not in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED):
            raise RuntimeError("已有本地账号轮换正在操作启动器")
        try:
            yield
        finally:
            win32event.ReleaseMutex(mutex)
    finally:
        mutex.Close()


def game_window() -> int | None:
    matches = [int(window.hwnd) for window in Toolkit.find_desktop_windows()
               if window.class_name == "UnrealWindow" and "三角洲行动" in window.window_name]
    if len(matches) > 1:
        raise RuntimeError("发现多个本地游戏窗口，请关闭后再开始轮换")
    return matches[0] if matches else None


class NativeClient:
    def __init__(self, hwnd: int) -> None:
        if game_window() != hwnd:
            raise RuntimeError("启动后的本地游戏窗口已更换")
        self.hwnd = hwnd
        self.pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        self.process = win32api.OpenProcess(win32con.SYNCHRONIZE | 0x1000, False, self.pid)
        try:
            name = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(name))
            if not ctypes.windll.kernel32.QueryFullProcessImageNameW(
                wintypes.HANDLE(int(self.process)), 0, name, ctypes.byref(size)
            ):
                raise OSError("无法核对本地游戏进程")
            if Path(name.value).name.lower() not in _GAME_EXES:
                raise RuntimeError("窗口进程与国服三角洲客户端不符")
        except BaseException:
            self.release()
            raise

    def release(self) -> None:
        self.process.Close()

    def check_window(self) -> None:
        if (self.exited(0) or game_window() != self.hwnd or
                win32process.GetWindowThreadProcessId(self.hwnd)[1] != self.pid):
            raise RuntimeError("本地游戏窗口或进程已更换，轮换暂停")

    def exited(self, timeout_ms: int) -> bool:
        return win32event.WaitForSingleObject(self.process, timeout_ms) == win32event.WAIT_OBJECT_0

    def finish(self, tasker) -> None:
        if not self.exited(0):
            self.check_window()
            win32gui.PostMessage(self.hwnd, win32con.WM_CLOSE, 0, 0)
            if not self.exited(3500) and game_window() == self.hwnd:
                self.check_window()
                tasker.post_task("NativeConfirmClientExit").wait()
        if not self.exited(30000) or game_window() is not None:
            raise RuntimeError("未确认本地游戏进程已退出，已暂停换号；请检查游戏退出提示")
