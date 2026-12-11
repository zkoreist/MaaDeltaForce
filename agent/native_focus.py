"""Preserve the user's previous window when a launch activates its own UI."""
from __future__ import annotations

import time
from threading import RLock

import pywintypes
import win32api
import win32con
import win32gui
import win32process

from agent.native_power import desktop_ready, idle_seconds


def _window_identity(hwnd: int):
    if hwnd and win32gui.IsWindow(hwnd):
        try:
            tid, pid = win32process.GetWindowThreadProcessId(hwnd)
            if tid and pid:
                return hwnd, tid, pid
        except pywintypes.error:
            pass
    return None


class LaunchFocus:
    """Grant one focus handoff per real launch/click, never on an arbitrary foreground change."""

    def __init__(self, *, allow_idle_launcher=False):
        self._previous = None
        self._last_input = None
        self._pending = False
        self._idle_target = None
        self._launcher_windows = set()
        self._lock = RLock()
        # A binding replay may start immediately after quitting to WeGame. Only
        # its original foreground window can establish a no-office handoff.
        self._initial_foreground = _window_identity(win32gui.GetForegroundWindow()) if allow_idle_launcher else None
        self._initial_input = win32api.GetLastInputInfo() if self._initial_foreground else None
        self._started_in_launcher = False

    def before_transition(self, source_hwnd: int | None = None) -> None:
        """Call immediately before starting the configured program or clicking its matched control."""
        with self._lock:
            current = _window_identity(win32gui.GetForegroundWindow())
            source = _window_identity(source_hwnd) if source_hwnd else None
            if not current:
                raise RuntimeError("启动前无法确认当前前台窗口")
            if current == self._idle_target:
                self._check_input()
            elif source and source[2] == current[2]:
                raise RuntimeError("点击前启动器已切到前台，暂停本轮")
            else:
                self._idle_target = None
                self._previous = current
                self._last_input = win32api.GetLastInputInfo()
            self._pending = True

    def observe_previous_window(self) -> None:
        """Typing in the same office window while the game loads is normal."""
        with self._lock:
            if self._pending and self._previous and _window_identity(win32gui.GetForegroundWindow()) == self._previous:
                self._last_input = win32api.GetLastInputInfo()

    def after_menu_switch(self, returned_tick: int) -> None:
        """Accept only input already accounted for by the completed foreground loan."""
        with self._lock:
            if not self._pending or win32api.GetLastInputInfo() != returned_tick:
                raise RuntimeError("WeGame 切号归还前台时检测到新的输入，已暂停本轮")
            self._last_input = returned_tick

    def _check_input(self):
        if self._last_input is None or win32api.GetLastInputInfo() != self._last_input:
            raise RuntimeError("启动器或游戏切到前台时检测到用户输入，已暂停本轮")

    def _adopt_initial_launcher(self, current):
        self._last_input = self._initial_input
        self._check_input()
        idle = idle_seconds()
        if idle is None:
            raise RuntimeError("无法确认桌面输入状态，已暂停本轮")
        if idle < 2:
            time.sleep(2 - idle)
        self._check_input()
        if not desktop_ready() or _window_identity(win32gui.GetForegroundWindow()) != current:
            raise RuntimeError("等待已打开的启动器空闲时桌面发生变化，已暂停本轮")
        self._idle_target = current
        self._started_in_launcher = True

    def _foreground_after_restore(self):
        # Windows may briefly report a null HWND while transferring activation
        # to another input queue. Observe only; never request focus again.
        hwnd = win32gui.GetForegroundWindow()
        for _ in range(10):
            if hwnd:
                break
            time.sleep(0.05)
            if not desktop_ready():
                raise RuntimeError("Windows 会话已锁定或断开")
            self._check_input()
            hwnd = win32gui.GetForegroundWindow()
        return _window_identity(hwnd)

    def check_target(self, hwnd: int, *, launcher: bool = False) -> None:
        """The caller must already have verified this HWND belongs to the bound target."""
        with self._lock:
            if not desktop_ready():
                raise RuntimeError("Windows 会话已锁定或断开")
            current = _window_identity(win32gui.GetForegroundWindow())
            target = _window_identity(hwnd)
            if not current or not target:
                raise RuntimeError("无法确认启动窗口或当前前台窗口")
            if launcher:
                self._launcher_windows.add(target)
            if current == self._idle_target:
                self._check_input()
            else:
                self._idle_target = None
            if current[2] != target[2]:
                return
            if current != target:
                # Some verified QQ selector popups accept messages while their
                # owner retains keyboard focus. Never click the owner through
                # an active popup, or an unrelated window in the same process.
                if (launcher and self._initial_foreground and current == self._idle_target
                        and current in self._launcher_windows
                        and win32gui.GetAncestor(hwnd, win32con.GA_ROOTOWNER) == current[0]):
                    return
                raise RuntimeError("目标进程的其他窗口已切到前台，已暂停本轮")
            if current == self._idle_target:
                return
            if not self._pending:
                if launcher and current == self._initial_foreground and self._last_input is None:
                    self._adopt_initial_launcher(current)
                    return
                raise RuntimeError("操作期间目标窗口切到前台，已暂停本轮")
            self._check_input()
            self._pending = False
            previous = self._previous
            if self._started_in_launcher and previous is None:
                # No office window preceded this visit. A verified successor
                # can keep the focus Windows gave it after our matched click.
                self._idle_target = current
                return
            if (not previous or previous[2] == target[2] or _window_identity(previous[0]) != previous
                    or not win32gui.IsWindowVisible(previous[0]) or win32gui.IsIconic(previous[0])):
                raise RuntimeError("启动前的办公窗口不可用，已暂停本轮")
            # Recheck immediately before the single restore attempt. Never raise
            # the game or override a switch to a different foreground application.
            self._check_input()
            if _window_identity(win32gui.GetForegroundWindow()) != current:
                return
            try:
                win32gui.SetForegroundWindow(previous[0])
            except pywintypes.error:
                pass  # Windows may legitimately refuse a focus request.
            actual = self._foreground_after_restore()
            if actual == current:
                # Give an active typist time to resume before permitting any
                # targeted action with the game still in front of their work.
                idle = idle_seconds()
                if idle is None:
                    raise RuntimeError("无法确认桌面输入状态，已暂停本轮")
                if idle < 2.0:
                    time.sleep(2.0 - idle)
                    if not desktop_ready():
                        raise RuntimeError("Windows 会话已锁定或断开")
                    actual = self._foreground_after_restore()
                    if not actual or (actual != current and actual[2] == target[2]):
                        raise RuntimeError("等待焦点交还时目标窗口已变化，已暂停本轮")
                    if actual != current:
                        return
                self._check_input()
                # Only this exact auto-activated window may temporarily remain
                # foreground. All actions still use HWND messages, and every
                # subsequent guard checks for the first physical user input.
                self._idle_target = current
            elif not actual or (actual[2] == target[2] and actual != previous):
                raise RuntimeError("启动后无法确认焦点交还结果，已暂停本轮")

    def finish_startup(self) -> None:
        with self._lock:
            self._pending = False

    def before_verified_exit(self, hwnd: int) -> None:
        """Begin a UID-verified close, keeping the last actual office as the return target."""
        with self._lock:
            target = _window_identity(hwnd)
            current = _window_identity(win32gui.GetForegroundWindow())
            if not target or not current or not desktop_ready():
                raise RuntimeError("退出游戏前无法确认前台窗口或桌面状态")
            if current != target and current not in self._launcher_windows:
                self.before_transition(hwnd)
                return
            # Physical input (including a foreground entry click) makes an
            # earlier office snapshot uncertain. Only restore an untouched one.
            self._idle_target = None
            self._pending = self._previous is not None and self._last_input == win32api.GetLastInputInfo()

    def after_exit(self) -> None:
        """The client can return focus to the library when its process ends."""
        with self._lock:
            current = _window_identity(win32gui.GetForegroundWindow())
            if self._pending and current and current in self._launcher_windows:
                self.check_target(current[0])
            self._pending = False
