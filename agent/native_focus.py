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
        self._transition_source = None
        self._switched_menu = False
        self._login_rebound = None
        self._idle_target = None
        self._launcher_windows = set()
        self._lock = RLock()
        # A binding replay may start immediately after quitting to WeGame. Only
        # its original foreground window can establish a no-office handoff.
        initial = win32gui.GetForegroundWindow() if allow_idle_launcher else None
        self._initially_empty = allow_idle_launcher and not initial
        self._initial_foreground = _window_identity(initial)
        self._initial_hidden = (self._initial_foreground if self._initial_foreground
                                and not win32gui.IsWindowVisible(initial) else None)
        self._initial_input = win32api.GetLastInputInfo() if allow_idle_launcher else None
        self._started_in_launcher = False

    def before_transition(self, source_hwnd: int | None = None) -> None:
        """Call immediately before starting the configured program or clicking its matched control."""
        with self._lock:
            self._switched_menu = False
            self._login_rebound = None
            current = _window_identity(win32gui.GetForegroundWindow())
            source = _window_identity(source_hwnd) if source_hwnd else None
            if not current:
                raise RuntimeError("启动前无法确认当前前台窗口")
            if self._initial_hidden == current and not win32gui.IsWindowVisible(current[0]):
                raise RuntimeError("启动前活动窗口仍隐藏，等待核实可用的启动器")
            if current == self._idle_target:
                self._check_input()
            elif self._started_in_launcher and any(item[2] == current[2] for item in self._launcher_windows):
                # A matched launcher click can leave another already verified
                # window (or its same-process owned popup) in the foreground
                # while we operate a separate background login/library process.
                if not self._pending or self._previous is not None:
                    raise RuntimeError("点击前启动器前台窗口发生变化，已暂停本轮")
                self._check_input()
                if current not in self._launcher_windows:
                    owner = _window_identity(win32gui.GetAncestor(current[0], win32con.GA_ROOTOWNER))
                    if owner not in self._launcher_windows or owner[2] != current[2]:
                        raise RuntimeError("点击前启动器前台窗口身份未确认，已暂停本轮")
                if source and source[2] == current[2] and source != current:
                    if (source not in self._launcher_windows or current not in self._launcher_windows
                            or win32gui.GetAncestor(source[0], win32con.GA_ROOTOWNER) != current[0]):
                        raise RuntimeError("点击前启动器的其他窗口已切到前台，已暂停本轮")
                self._idle_target = current
            elif source and source[2] == current[2]:
                raise RuntimeError("点击前启动器已切到前台，暂停本轮")
            else:
                self._idle_target = None
                self._previous = current
                self._last_input = win32api.GetLastInputInfo()
            self._pending = True
            self._transition_source = source

    def observe_previous_window(self) -> None:
        """Typing in the same office window while the game loads is normal."""
        with self._lock:
            if self._pending and self._previous and _window_identity(win32gui.GetForegroundWindow()) == self._previous:
                self._last_input = win32api.GetLastInputInfo()

    def after_menu_switch(self, returned_tick: int | None = None) -> None:
        """Mark the confirmed switch; only a completed foreground loan can account for new input."""
        with self._lock:
            if not self._pending or (returned_tick is not None and win32api.GetLastInputInfo() != returned_tick):
                raise RuntimeError("WeGame 切号归还前台时检测到新的输入，已暂停本轮")
            if returned_tick is not None:
                self._last_input = returned_tick
            self._switched_menu = True

    def _check_input(self):
        if self._last_input is None or win32api.GetLastInputInfo() != self._last_input:
            raise RuntimeError("启动器或游戏切到前台时检测到用户输入，已暂停本轮")

    def _wait_for_idle_launcher(self, hidden=None):
        self._check_input()
        idle = idle_seconds()
        if idle is None:
            raise RuntimeError("无法确认桌面输入状态，已暂停本轮")
        if hidden is not None:
            # An HWND Windows reports after game exit can be a hidden helper.
            # It must remain that exact hidden HWND throughout the idle check.
            remaining = max(0.5, 2 - idle)
            while True:
                if (_window_identity(win32gui.GetForegroundWindow()) != hidden
                        or win32gui.IsWindowVisible(hidden[0])):
                    raise RuntimeError("初始隐藏窗口或活动桌面已变化，已暂停本轮")
                self._check_input()
                if not desktop_ready():
                    raise RuntimeError("Windows 会话已锁定或断开")
                if remaining <= 0:
                    break
                interval = min(0.05, remaining)
                time.sleep(interval)
                remaining -= interval
        elif idle < 2:
            time.sleep(2 - idle)
        self._check_input()
        if not desktop_ready():
            raise RuntimeError("Windows 会话已锁定或断开")

    def _adopt_initial_launcher(self, current):
        self._last_input = self._initial_input
        self._wait_for_idle_launcher()
        if _window_identity(win32gui.GetForegroundWindow()) != current:
            raise RuntimeError("等待已打开的启动器空闲时桌面发生变化，已暂停本轮")
        self._idle_target = current
        self._started_in_launcher = True

    def _activate_without_office(self, target, hidden=None):
        # Only explicit binding verification, with no office to restore. The
        # caller matched this HWND. Recheck it after waiting and just before
        # the single normal Windows activation request.
        self._wait_for_idle_launcher(hidden)
        hwnd = target[0]
        if (_window_identity(hwnd) != target or not win32gui.IsWindowVisible(hwnd)
                or win32gui.IsIconic(hwnd)):
            raise RuntimeError("空闲启动器窗口已变化，已暂停本轮")
        foreground = win32gui.GetForegroundWindow()
        if hidden is not None and (_window_identity(foreground) != hidden or win32gui.IsWindowVisible(hidden[0])):
            raise RuntimeError("初始隐藏窗口或活动桌面已变化，已暂停本轮")
        if not foreground or hidden is not None:
            self._check_input()
            try:
                win32gui.SetForegroundWindow(hwnd)
            except pywintypes.error:
                pass
            current = self._settled_foreground(win32gui.GetForegroundWindow())
        else:
            current = _window_identity(foreground)
        self._check_input()
        if (not desktop_ready() or current != target or not win32gui.IsWindowVisible(hwnd)
                or win32gui.IsIconic(hwnd)):
            raise RuntimeError("无法确认空闲启动器已取得前台，已暂停本轮")
        self._idle_target = current
        self._started_in_launcher = True
        if target != self._transition_source:
            self._pending = False

    def _settled_foreground(self, hwnd):
        # Windows may briefly report a null HWND while transferring activation
        # to another input queue. Observe only; never request focus again.
        for _ in range(10):
            if hwnd:
                break
            time.sleep(0.05)
            if not desktop_ready():
                raise RuntimeError("Windows 会话已锁定或断开")
            self._check_input()
            hwnd = win32gui.GetForegroundWindow()
        return _window_identity(hwnd)

    def _consume_login_rebound(self, launcher, target, current):
        if self._login_rebound is None:
            return False
        login, office, tick, deadline = self._login_rebound
        if (not launcher or target != login or self._previous != office or time.monotonic() >= deadline
                or win32api.GetLastInputInfo() != tick
                or (current not in (login, office) and win32gui.IsWindowVisible(current[0]))):
            self._login_rebound = None
            return False
        if current != login:
            return False
        self._login_rebound = None
        return (win32gui.IsWindowVisible(login[0]) and not win32gui.IsIconic(login[0])
                and win32gui.GetClassName(login[0]) == "TWINCONTROL" and win32gui.GetWindowText(login[0]) == "WeGame")

    def check_target(self, hwnd: int, *, launcher: bool = False) -> None:
        """The caller must already have verified this HWND belongs to the bound target."""
        with self._lock:
            if not desktop_ready():
                raise RuntimeError("Windows 会话已锁定或断开")
            target = _window_identity(hwnd)
            foreground = win32gui.GetForegroundWindow()
            initial_empty = self._initially_empty and self._last_input is None
            if (target and launcher and self._initial_hidden is not None and self._last_input is None
                    and self._previous is None):
                self._last_input = self._initial_input
                self._activate_without_office(target, self._initial_hidden)
                self._launcher_windows.add(target)
                return
            if target and not foreground and (self._pending or (launcher and initial_empty)):
                if initial_empty:
                    self._last_input = self._initial_input
                current = self._settled_foreground(foreground)
                if _window_identity(hwnd) != target:
                    raise RuntimeError("等待前台交接时目标窗口已变化，已暂停本轮")
                if launcher and (initial_empty or (self._started_in_launcher and self._previous is None)):
                    if current is None:
                        self._activate_without_office(target)
                        self._launcher_windows.add(target)
                        return
                    if initial_empty and current == target:
                        self._adopt_initial_launcher(target)
                    elif initial_empty:
                        raise RuntimeError("等待已打开的启动器空闲时桌面发生变化，已暂停本轮")
            else:
                current = _window_identity(foreground)
            if not target or not current:
                raise RuntimeError("无法确认启动窗口或当前前台窗口")
            if launcher:
                self._launcher_windows.add(target)
            rebound = self._consume_login_rebound(launcher, target, current)
            if current == self._idle_target:
                self._check_input()
            elif (not self._started_in_launcher or self._previous is not None or not self._transition_source
                  or (current not in self._launcher_windows and win32gui.IsWindowVisible(current[0]))):
                self._idle_target = None
            else:
                # The matched click may already have transferred focus to QQ.
                # A brief launcher/helper activation cannot grant any new target.
                self._check_input()
            if current[2] != target[2]:
                return
            if current != target:
                # Some verified QQ selector popups accept messages while their
                # owner retains keyboard focus. Never click the owner through
                # an active popup, or an unrelated window in the same process.
                if (launcher and self._started_in_launcher and current == self._idle_target
                        and current in self._launcher_windows
                        and win32gui.GetAncestor(hwnd, win32con.GA_ROOTOWNER) == current[0]):
                    return
                raise RuntimeError("目标进程的其他窗口已切到前台，已暂停本轮")
            if current == self._idle_target:
                return
            if not self._pending and not rebound:
                if launcher and self._last_input is None and (current == self._initial_foreground or initial_empty):
                    self._adopt_initial_launcher(current)
                    return
                raise RuntimeError("操作期间目标窗口切到前台，已暂停本轮")
            self._check_input()
            previous = self._previous
            if self._started_in_launcher and previous is None:
                # No office window preceded this visit. A verified successor
                # can keep the focus Windows gave it after our matched click.
                self._idle_target = current
                if target != self._transition_source:
                    self._pending = False
                return
            switched_menu = self._switched_menu
            self._switched_menu = False
            self._pending = False
            if (not previous or previous[2] == target[2] or _window_identity(previous[0]) != previous
                    or not win32gui.IsWindowVisible(previous[0]) or win32gui.IsIconic(previous[0])):
                raise RuntimeError("启动前的办公窗口不可用，已暂停本轮")
            # Recheck immediately before the single restore attempt. Never raise
            # the game or override a switch to a different foreground application.
            self._check_input()
            if _window_identity(win32gui.GetForegroundWindow()) != current:
                if rebound:
                    raise RuntimeError("QQ 登录窗口再次激活后前台已变化，已暂停本轮")
                return
            try:
                win32gui.SetForegroundWindow(previous[0])
            except pywintypes.error:
                pass  # Windows may legitimately refuse a focus request.
            actual = self._settled_foreground(win32gui.GetForegroundWindow())
            if rebound:
                self._check_input()
                if actual != previous or not win32gui.IsWindowVisible(previous[0]) or win32gui.IsIconic(previous[0]):
                    raise RuntimeError("QQ 登录窗口再次激活后未能归还原办公窗口，已暂停本轮")
                return
            if (actual == previous and switched_menu and launcher and target != self._transition_source
                    and win32gui.GetClassName(hwnd) == "TWINCONTROL" and win32gui.GetWindowText(hwnd) == "WeGame"):
                # WeGame can activate the same quick-login dialog twice while
                # opening it. The second activation gets one short-lived return
                # to the exact office that already received the first handoff.
                self._login_rebound = (target, previous, self._last_input, time.monotonic() + 2)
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
                    actual = self._settled_foreground(win32gui.GetForegroundWindow())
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
            self._transition_source = None
            self._switched_menu = False
            self._login_rebound = None

    def before_verified_exit(self, hwnd: int) -> None:
        """Begin a UID-verified close, keeping the last actual office as the return target."""
        with self._lock:
            self._login_rebound = None
            self._switched_menu = False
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
