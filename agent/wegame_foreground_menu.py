"""Briefly expose the installed WeGame library for a verified account-menu click."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import time
from uuid import uuid4

import pywintypes
import win32api
import win32con
import win32gui

from agent import native_launcher as launcher
from agent.native_client import require_stopped_game
from agent.native_focus import _window_identity
from agent.native_foreground_entry import ForegroundEntryBusy
from agent.native_power import can_borrow_foreground, desktop_ready
from agent.wegame_entry import resolve_wegame_launcher


class _RawDevice(ctypes.Structure):
    _fields_ = [("page", wintypes.USHORT), ("usage", wintypes.USHORT),
                ("flags", wintypes.DWORD), ("window", wintypes.HWND)]


class _RawHeader(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("size", wintypes.DWORD),
                ("device", wintypes.HANDLE), ("param", wintypes.WPARAM)]


@contextmanager
def _watch_devices():
    # GetLastInputInfo includes our own cursor movement and click. Listen for
    # device-backed input during those calls. Read only its header, never a
    # key, mouse position or payload. The worker owns these subscriptions.
    api = ctypes.WinDLL("user32", use_last_error=True)
    raw_size = ctypes.sizeof(_RawDevice)
    count = wintypes.UINT()
    if api.GetRegisteredRawInputDevices(None, ctypes.byref(count), raw_size) != 0 or count.value:
        raise RuntimeError("无法独立核对前台操作期间的用户输入")
    taken = False

    def on_input(hwnd, message, wparam, lparam):
        nonlocal taken
        if message == 0x00FF:  # WM_INPUT
            header = _RawHeader()
            size = wintypes.UINT(ctypes.sizeof(header))
            read = api.GetRawInputData(wintypes.HANDLE(lparam), 0x10000005,  # RID_HEADER
                                       ctypes.byref(header), ctypes.byref(size), ctypes.sizeof(header))
            if read != ctypes.sizeof(header) or header.device:
                taken = True
        return win32gui.DefWindowProc(hwnd, message, wparam, lparam)

    wc = win32gui.WNDCLASS()
    wc.hInstance = win32api.GetModuleHandle(None)
    wc.lpszClassName = "MaaWeGameInput" + uuid4().hex
    wc.lpfnWndProc = {0x00FF: on_input}
    atom = win32gui.RegisterClass(wc)
    hwnd = None
    registered = False
    try:
        hwnd = win32gui.CreateWindowEx(0, atom, "", 0, 0, 0, 0, 0, -3, 0, wc.hInstance, None)
        modes = (_RawDevice*2)(*(_RawDevice(1, usage, 0x100, hwnd) for usage in (2, 6)))  # INPUTSINK
        registered = bool(api.RegisterRawInputDevices(modes, len(modes), raw_size))
        if not registered:
            raise RuntimeError("无法监测前台操作期间的用户接管")

        def interrupted():
            win32gui.PumpWaitingMessages()
            return taken

        yield interrupted
    finally:
        if registered:
            remove = (_RawDevice*2)(*(_RawDevice(1, usage, 1, None) for usage in (2, 6)))
            api.RegisterRawInputDevices(remove, len(remove), raw_size)
        if hwnd:
            win32gui.DestroyWindow(hwnd)
        win32gui.UnregisterClass(wc.lpszClassName, wc.hInstance)


class _BorrowedMenu:
    def __init__(self, hwnd, verify, interrupted):
        self.hwnd = hwnd
        self.identity = _window_identity(hwnd)
        self.verify = verify
        self.interrupted = interrupted
        self.tick = win32api.GetLastInputInfo()
        self.returned_input_tick = None
        self.until = time.monotonic() + 10
        self.sent = []

    def check(self):
        self.verify()
        require_stopped_game()
        if self.interrupted() or self.tick != win32api.GetLastInputInfo():
            raise RuntimeError("用户已接管桌面，已停止 WeGame 菜单操作")
        self._check_window()

    def _check_window(self):
        if (not desktop_ready() or time.monotonic() >= self.until or not self.identity
                or self.identity != _window_identity(win32gui.GetForegroundWindow())
                or not launcher._library_ready(self.hwnd)):
            raise RuntimeError("WeGame 前台菜单窗口或借用时间已变化")

    def hover(self, point):
        """Expose the hover state at a just-recognized client point."""
        self.check()
        width, height = win32gui.GetClientRect(self.hwnd)[2:]
        x, y = point
        if not (0 <= x < width and 0 <= y < height):
            raise RuntimeError("已识别的菜单项不在 WeGame 客户区内")
        target = win32gui.ClientToScreen(self.hwnd, point)
        if launcher._root_at(target) != self.hwnd:
            raise RuntimeError("WeGame 菜单项被遮挡，已停止悬停")
        if win32gui.GetCursorPos() != target:
            win32api.SetCursorPos(target)
        time.sleep(.15)
        if self.interrupted() or win32gui.GetCursorPos() != target:
            raise RuntimeError("悬停时光标发生变化或用户已接管桌面")
        self.tick = win32api.GetLastInputInfo()
        self.check()
        if win32gui.ClientToScreen(self.hwnd, point) != target or launcher._root_at(target) != self.hwnd:
            raise RuntimeError("悬停后 WeGame 菜单项的位置或遮挡状态已变化")
        return True

    def click(self, step):
        self.check()
        if (step.account_row or step.login_entry or step.direct_after or len(self.sent) >= 2
                or (self.sent and (not self.sent[0].wegame_avatar or step.wegame_avatar))
                or launcher._matching_windows(step) != [self.hwnd] or step.exe != launcher._window_exe(self.hwnd)):
            raise RuntimeError("超出本轮已核对的 WeGame 菜单步骤")

        def before_button_down():
            # The normal click path has now moved the pointer to the matched
            # control. Check hardware takeover independently of its timestamp.
            self.verify()
            require_stopped_game()
            if self.interrupted():
                raise RuntimeError("用户已接管桌面，已停止 WeGame 菜单点击")
            self._check_window()
            return None

        sent = launcher._click_if_matches(step, before_button_down, can_activate=lambda: False)
        if self.interrupted():
            raise RuntimeError("用户已接管桌面，已停止 WeGame 菜单操作")
        self.tick = win32api.GetLastInputInfo()
        if sent:
            self.sent.append(step)
        return sent


def _restore_menu_focus(menu, previous, cursor, installed):
    def untouched():
        return desktop_ready() and not menu.interrupted() and menu.tick == win32api.GetLastInputInfo()

    if not untouched():
        return
    current = _window_identity(win32gui.GetForegroundWindow())
    # A successful switch can replace the library by its own QQ login HWND.
    login = bool(current and menu.sent and not menu.sent[-1].wegame_avatar
                 and win32gui.GetClassName(current[0]) == "TWINCONTROL"
                 and win32gui.GetWindowText(current[0]) == "WeGame"
                 and launcher._window_exe(current[0]) == installed)
    if not current or (current not in (menu.identity, previous) and not login):
        return
    expected = current
    if previous != menu.identity and current != previous:
        if (_window_identity(previous[0]) != previous or not win32gui.IsWindowVisible(previous[0])
                or win32gui.IsIconic(previous[0])):
            raise RuntimeError("原办公窗口已变化，无法归还前台")
        if not untouched() or _window_identity(win32gui.GetForegroundWindow()) != current:
            return
        request_error = None
        try:
            win32gui.SetForegroundWindow(previous[0])
        except pywintypes.error as exc:
            request_error = exc
        # Windows can continue reporting the launcher or briefly return no
        # foreground window while the two input queues transfer activation.
        # Request focus only once. A different app takes precedence.
        for attempt in range(11):
            if not untouched():
                return
            actual = _window_identity(win32gui.GetForegroundWindow())
            if actual == previous:
                break
            if actual and actual != current:
                raise RuntimeError("归还时其他窗口已取得前台，无法确认办公窗口已恢复")
            if attempt < 10:
                time.sleep(.05)
        else:
            if request_error:
                raise RuntimeError("Windows 未接受本次办公窗口归还请求") from request_error
            raise RuntimeError("无法确认办公窗口已恢复")
        expected = previous
    if not untouched() or _window_identity(win32gui.GetForegroundWindow()) != expected:
        return
    moved = win32gui.GetCursorPos() != cursor
    if moved:
        win32api.SetCursorPos(cursor)
    returned = win32api.GetLastInputInfo()
    if ((moved or returned == menu.tick) and desktop_ready() and not menu.interrupted()
            and _window_identity(win32gui.GetForegroundWindow()) == expected
            and win32gui.GetCursorPos() == cursor and win32api.GetLastInputInfo() == returned):
        return returned


@contextmanager
def borrow_library_menu(hwnd, check, *, min_idle_seconds=5):
    """Yield a short, user-interruptible click lease for an explicitly requested setup."""
    check()
    require_stopped_game()
    installed = resolve_wegame_launcher()
    exe = launcher._window_exe(hwnd)
    if (not launcher._wegame_webhelper(exe) or exe.parent.parent != installed.parent
            or win32gui.GetWindowText(hwnd) != "WeGame" or not launcher._library_ready(hwnd)
            or not can_borrow_foreground(min_idle_seconds)):
        raise ForegroundEntryBusy(f"需要桌面连续空闲 {min_idle_seconds} 秒，才能打开 WeGame 切号菜单")
    with _watch_devices() as interrupted:
        previous = _window_identity(win32gui.GetForegroundWindow())
        cursor = win32gui.GetCursorPos()
        menu = _BorrowedMenu(hwnd, check, interrupted)
        if not previous or not menu.identity or not can_borrow_foreground(min_idle_seconds) or interrupted():
            raise ForegroundEntryBusy("桌面或 WeGame 窗口已变化，暂缓菜单操作")
        work_error = None
        try:
            if previous != menu.identity:
                win32gui.SetForegroundWindow(hwnd)
            menu.check()
            yield menu
        except Exception as exc:
            work_error = exc
            raise
        finally:
            try:
                menu.returned_input_tick = _restore_menu_focus(menu, previous, cursor, installed)
            except Exception as restore_error:
                if work_error is None:
                    raise
                raise RuntimeError(f"{work_error}。归还前台时也遇到问题：{restore_error}") from work_error
