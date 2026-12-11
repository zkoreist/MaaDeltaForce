"""Bind a native rotation to one game window and wait for its process to exit."""

from __future__ import annotations

import ctypes
import time
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path

import pywintypes
import win32api
import win32con
import win32event
import win32gui
import win32process
import win32ts
from maa.toolkit import Toolkit


_GAME_EXES = {"deltaforceclient-win64-shipping.exe", "deltaforceclient.exe"}


def game_process_running() -> bool:
    try:
        session = win32ts.ProcessIdToSessionId(win32api.GetCurrentProcessId())
        processes = win32ts.WTSEnumerateProcesses(win32ts.WTS_CURRENT_SERVER_HANDLE, 1, 0)
    except pywintypes.error as exc:
        raise OSError("无法读取本会话的游戏进程") from exc
    return any(sid == session and name.lower() in _GAME_EXES for sid, _, name, _ in processes if name)


def require_stopped_game() -> None:
    if game_process_running():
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
        self._foreground_lost = False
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

    def _owns_foreground(self) -> bool:
        foreground = win32gui.GetForegroundWindow()
        try:
            return bool(foreground and win32process.GetWindowThreadProcessId(foreground)[1] == self.pid)
        except pywintypes.error:
            return False

    def wait_for_foreground(self) -> None:
        from agent.native_power import desktop_ready

        # 启动时 UnrealWindow 可能先于前台交接出现。只等待游戏自行激活。
        deadline = time.monotonic() + 12
        while desktop_ready() and not self._owns_foreground() and time.monotonic() < deadline:
            time.sleep(0.2)
        self.require_foreground()

    def require_foreground(self) -> None:
        from agent.native_power import desktop_ready

        if self._foreground_lost or not desktop_ready() or not self._owns_foreground():
            # 锁定中断，只能由用户重新启动；不能因焦点随后返回而继续上一次点击。
            self._foreground_lost = True
            raise RuntimeError("已停止本轮输入：桌面已锁定或游戏不在前台。请检查并退出游戏，然后重新开始循环")

    def finish(self, tasker, *, shared_desktop: bool = False) -> None:
        if not self.exited(0):
            self.check_window()
            if shared_desktop:
                self.require_foreground()
            win32gui.PostMessage(self.hwnd, win32con.WM_CLOSE, 0, 0)
            if not self.exited(3500) and game_window() == self.hwnd:
                self.check_window()
                if shared_desktop:
                    self.require_foreground()
                    confirmation = tasker.post_task("NativeConfirmClientExit")
                    try:
                        while not self.exited(0):
                            status = confirmation.status
                            if status.done:
                                break
                            if not status.pending and not status.running:
                                raise RuntimeError("无法提交本地游戏退出确认，已暂停轮换")
                            self.require_foreground()
                            time.sleep(0.1)
                    except RuntimeError:
                        tasker.post_stop().wait()
                        raise
                else:
                    tasker.post_task("NativeConfirmClientExit").wait()
        if not self.exited(30000) or game_window() is not None:
            raise RuntimeError("未确认本地游戏进程已退出，已暂停换号；请检查游戏退出提示")
