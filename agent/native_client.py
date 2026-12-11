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
from agent.native_background import physical_pixels
from agent.native_focus import LaunchFocus


_GAME_EXES = {"deltaforceclient-win64-shipping.exe", "deltaforceclient.exe"}


def fits_720p_canvas(width: int, height: int) -> bool:
    return height > 0 and round(width * 720 / height) == 1280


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
        self.background_error = ""
        self._launch_focus: LaunchFocus | None = None
        self._resize_requests = 0
        self._managed_client_size: tuple[int, int] | None = None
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

    def process_age(self) -> float:
        created = win32process.GetProcessTimes(self.process)["CreationTime"]
        return max(0., time.time() - created.timestamp())

    def _foreground_pid(self) -> int | None:
        foreground = win32gui.GetForegroundWindow()
        try:
            return win32process.GetWindowThreadProcessId(foreground)[1] if foreground else None
        except pywintypes.error:
            return None

    def _owns_foreground(self) -> bool:
        return self._foreground_pid() == self.pid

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

    def _background_window_error(self, *, allow_hidden: bool = False) -> str:
        from agent.native_power import desktop_ready

        if not desktop_ready():
            return "桌面已锁定或无法访问"
        try:
            if (self.exited(0) or not win32gui.IsWindow(self.hwnd)
                    or win32process.GetWindowThreadProcessId(self.hwnd)[1] != self.pid):
                return "绑定的游戏窗口或进程已更换"
            if win32gui.IsIconic(self.hwnd) or (not allow_hidden and not win32gui.IsWindowVisible(self.hwnd)):
                return "游戏窗口已隐藏或最小化"
        except pywintypes.error:
            return "无法核对绑定的游戏窗口"
        return ""

    def wait_for_background(self, focus: LaunchFocus | None = None) -> None:
        """Wait out the transient gap while Windows assigns the new foreground."""
        self._launch_focus = focus
        deadline = time.monotonic() + 12
        waiting_pids = (None,) if focus is not None else (None, self.pid)
        while self._foreground_pid() in waiting_pids and time.monotonic() < deadline:
            error = self._background_window_error()
            if error:
                self.background_error = error
                break
            time.sleep(0.2)
        self.require_background()
        if focus:
            focus.finish_startup()

    def require_background(self, *, allow_hidden: bool = False) -> None:
        """Require an unlocked desktop and another foreground process for the whole visit."""
        if not self.background_error:
            error = self._background_window_error(allow_hidden=allow_hidden)
            if not error and self._launch_focus is not None:
                try:
                    self._launch_focus.check_target(self.hwnd)
                except (RuntimeError, pywintypes.error) as exc:
                    error = str(exc)
            elif not error:
                foreground_pid = self._foreground_pid()
                if foreground_pid is None:
                    error = "无法确认当前前台应用"
                elif foreground_pid == self.pid:
                    error = "游戏已转到前台，请切回其他应用并保持游戏窗口已还原"
            if not error and self._managed_client_size and not allow_hidden:
                try:
                    with physical_pixels():
                        if not fits_720p_canvas(*win32gui.GetClientRect(self.hwnd)[2:]):
                            error = "游戏客户区尺寸已改变，请检查游戏显示模式后重试"
                except (OSError, pywintypes.error):
                    error = "无法核对游戏客户区尺寸"
            if error:
                self.background_error = error
        if self.background_error:
            raise RuntimeError(f"本轮后台输入已停止：{self.background_error}。请检查游戏后重试")

    def fit_background_window(self, resource=None, *, cancelled=lambda: False) -> None:
        """Fit only this visit's launched client, without moving/resuming/activating it."""
        if self._launch_focus is None:
            raise RuntimeError("只有本轮启动的后台游戏窗口可以调整尺寸")
        def check():
            if cancelled():
                raise RuntimeError("已停止等待本轮游戏启动")
            self.check_window()
            self.require_background()
        if resource is not None:
            from agent.native_binding_uid import wait_for_native_render
            with physical_pixels():
                wait_for_native_render(self, resource, check)
        self.fit_visit_window(check)

    def fit_visit_window(self, guard, *, startup_retry: bool = False) -> tuple[int, int]:
        """Fit the launched HWND before input, allowing the renderer to apply its startup mode."""
        from agent.native_launcher import _ensure_input_allowed

        with physical_pixels():
            self.check_window()
            guard()
            _ensure_input_allowed(self.hwnd)
            size = win32gui.GetClientRect(self.hwnd)[2:]
            if self._managed_client_size is not None:
                if size == self._managed_client_size:
                    return size
                if not startup_retry:
                    raise RuntimeError("游戏客户区尺寸已改变，已停止调整")
                self._managed_client_size = None

            # Unreal can briefly accept a requested size and then restore its saved
            # display mode. Reissue only after seeing the previous target attained.
            target = None
            pending = False
            origin = None
            stable_since = None
            previous = None
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                self.check_window()
                guard()
                now = time.monotonic()
                width, height = win32gui.GetClientRect(self.hwnd)[2:]
                window = win32gui.GetWindowRect(self.hwnd)
                if origin is not None and window[:2] != origin:
                    raise RuntimeError("调整尺寸期间游戏窗口已移动，已停止调整")
                if pending and (width, height) == target:
                    pending = False
                if not pending and fits_720p_canvas(width, height):
                    if previous != (width, height):
                        stable_since = now
                    if stable_since is not None and now - stable_since >= 3:
                        self._managed_client_size = (width, height)
                        if self._resize_requests:
                            print(f"[Runner] 本轮游戏客户区已调整为 {width}×{height}", flush=True)
                        return self._managed_client_size
                elif not pending:
                    scale = min(width // 16, height // 9)
                    if scale < 1 or self._resize_requests >= 2:
                        break
                    target = (16 * scale, 9 * scale)
                    left, top, right, bottom = window
                    outer_w = right - left - width + target[0]
                    outer_h = bottom - top - height + target[1]
                    if outer_w < target[0] or outer_h < target[1]:
                        raise RuntimeError("无法确认游戏窗口边框尺寸，已停止调整")
                    flags = (win32con.SWP_NOMOVE | win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE
                             | win32con.SWP_NOOWNERZORDER | win32con.SWP_ASYNCWINDOWPOS)
                    self.check_window()
                    guard()
                    self._resize_requests += 1
                    try:
                        win32gui.SetWindowPos(self.hwnd, 0, 0, 0, outer_w, outer_h, flags)
                    except pywintypes.error as exc:
                        raise RuntimeError("Windows 未能调整游戏窗口，请检查启动权限和游戏显示模式") from exc
                    pending = True
                    origin = (left, top)
                    request_deadline = now + 4
                elif now >= request_deadline:
                    break
                previous = (width, height)
                time.sleep(0.15)
        self.background_error = "游戏未在原位保持 16:9 客户区，请使用可调整尺寸的窗口模式"
        raise RuntimeError(self.background_error)

    def _wait_background_exit(self, timeout_ms: int) -> bool:
        from agent.native_power import desktop_ready

        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            if self.exited(100):
                return True
            if self._launch_focus:
                self._launch_focus.observe_previous_window()
            # A closing client can hide or destroy its window before its process
            # exits. Wait without sending input while the window is gone.
            if win32gui.IsWindow(self.hwnd):
                self.require_background(allow_hidden=True)
            elif not desktop_ready() or self._foreground_pid() in (None, self.pid) or game_window() is not None:
                raise RuntimeError("等待游戏退出时桌面已锁定或窗口已更换，轮换暂停")
        return self.exited(0)

    def check_session_before_exit(self, tasker) -> None:
        self.check_window()
        job = tasker.post_task("NativeCheckBeforeExit").wait()
        detail = job.get() if job.succeeded else None
        nodes = detail.nodes if detail else []
        if nodes and nodes[-1].name == "NativeSessionDisplaced":
            raise RuntimeError("游戏提示账号在其他设备登录并被强制下线，已保留游戏窗口并暂停轮换")
        if not nodes or nodes[-1].name != "NativeWaitForGame":
            raise RuntimeError("未完成退出前的游戏会话检查，已保留游戏窗口并暂停轮换")

    def finish(self, tasker, *, shared_desktop: bool = False, background: bool = False, cancelled=None) -> None:
        guard = None
        if background:
            guard = self.require_background
        elif shared_desktop:
            guard = self.require_foreground
        if cancelled is not None:
            window_guard = guard

            def guard():
                if cancelled():
                    raise RuntimeError("已取消游戏退出操作")
                if window_guard:
                    window_guard()

        wait_for_exit = self._wait_background_exit if background else self.exited
        if not self.exited(0):
            self.check_window()
            if guard:
                guard()
            if background and self._launch_focus:
                self._launch_focus.before_transition(self.hwnd)
            win32gui.PostMessage(self.hwnd, win32con.WM_CLOSE, 0, 0)
            if (not wait_for_exit(3500) and game_window() == self.hwnd
                    and (not background or win32gui.IsWindowVisible(self.hwnd))):
                self.check_window()
                if guard:
                    guard()
                    confirmation = tasker.post_task("NativeConfirmClientExit")
                    try:
                        while not self.exited(0):
                            status = confirmation.status
                            if status.done:
                                break
                            if not status.pending and not status.running:
                                raise RuntimeError("无法提交本地游戏退出确认，已暂停轮换")
                            guard()
                            time.sleep(0.1)
                    except RuntimeError:
                        tasker.post_stop().wait()
                        raise
                else:
                    tasker.post_task("NativeConfirmClientExit").wait()
        if not wait_for_exit(30000) or game_window() is not None:
            raise RuntimeError("未确认本地游戏进程已退出，已暂停换号；请检查游戏退出提示")
        if background and self._launch_focus:
            self._launch_focus.after_exit()
