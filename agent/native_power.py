"""Windows power and desktop checks for unattended local crafting."""

import ctypes
import math
from contextlib import contextmanager
from ctypes import wintypes
from uuid import UUID

import pywintypes
import win32api
import win32con
import win32service
import win32ts


DESKTOP_IDLE_SECONDS = 300
_FILETIME_UNIX_EPOCH = 116444736000000000
_ERROR_NOT_SUPPORTED = 50
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 1
_ES_DISPLAY_REQUIRED = 2
_SLEEP_SUBGROUP = UUID("238c9fa8-0aad-41ed-83f4-97be242c8f20").bytes_le
_ALLOW_WAKE_TIMERS = UUID("bd3b718a-0680-4d9d-8ab2-e1d2b4ac806d").bytes_le


def _bind(dll, name, result, *args):
    fn = getattr(dll, name)
    fn.argtypes = args
    fn.restype = result
    return fn


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
_power = ctypes.WinDLL("powrprof")
_create_timer = _bind(_kernel, "CreateWaitableTimerW", wintypes.HANDLE, ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
_set_timer = _bind(_kernel, "SetWaitableTimer", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(ctypes.c_longlong),
                   wintypes.LONG, ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL)
_cancel_timer = _bind(_kernel, "CancelWaitableTimer", wintypes.BOOL, wintypes.HANDLE)
_close_handle = _bind(_kernel, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
_set_execution_state = _bind(_kernel, "SetThreadExecutionState", wintypes.DWORD, wintypes.DWORD)
_query_session = _bind(_wts, "WTSQuerySessionInformationW", wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD,
                       ctypes.c_int, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD))
_free_session = _bind(_wts, "WTSFreeMemory", None, ctypes.c_void_p)
_query_power = _bind(_power, "CallNtPowerInformation", wintypes.LONG, ctypes.c_int,
                     ctypes.c_void_p, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG)
_query_notification = _bind(ctypes.WinDLL("shell32"), "SHQueryUserNotificationState", wintypes.LONG,
                            ctypes.POINTER(ctypes.c_int))
_active_scheme = _bind(_power, "PowerGetActiveScheme", wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p))
_free_scheme = _bind(_kernel, "LocalFree", ctypes.c_void_p, ctypes.c_void_p)
_policy_args = (wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD))
_read_ac = _bind(_power, "PowerReadACValueIndex", wintypes.DWORD, *_policy_args)
_read_dc = _bind(_power, "PowerReadDCValueIndex", wintypes.DWORD, *_policy_args)


def _wake_policy_allows_timer() -> bool | None:
    try:
        source = win32api.GetSystemPowerStatus()["ACLineStatus"]
    except pywintypes.error:
        return None
    if source not in (0, 1):
        return None
    scheme = ctypes.c_void_p()
    if _active_scheme(None, ctypes.byref(scheme)) != 0:
        return None
    try:
        value = wintypes.DWORD()
        read = _read_ac if source == 1 else _read_dc
        if read(None, scheme, _SLEEP_SUBGROUP, _ALLOW_WAKE_TIMERS, ctypes.byref(value)) != 0:
            return None
        return {0: False, 1: True, 2: False}.get(value.value)
    finally:
        _free_scheme(scheme)


class NativeWakeTimer:
    """One-shot resume request owned by the caller until close or process exit."""

    def __init__(self, absolute_epoch: float):
        if not math.isfinite(absolute_epoch):
            raise ValueError("唤醒时间无效")
        seconds, fraction = divmod(absolute_epoch, 1)
        ticks = _FILETIME_UNIX_EPOCH + int(seconds) * 10_000_000 + round(fraction * 10_000_000)
        if not 0 < ticks < 2**63:
            raise ValueError("唤醒时间超过 Windows 支持范围")
        if _wake_policy_allows_timer() is False:
            raise OSError("当前电源计划禁用普通唤醒定时器，或仅允许系统重要定时器")
        due = ctypes.c_longlong(ticks)
        self._handle = _create_timer(None, True, None)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            # A successful call can report ERROR_NOT_SUPPORTED for the resume request.
            ctypes.set_last_error(0)
            ok = _set_timer(self._handle, ctypes.byref(due), 0, None, None, True)
            error = ctypes.get_last_error()
            if not ok or error == _ERROR_NOT_SUPPORTED:
                raise ctypes.WinError(error)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._handle is not None:
            # Closing the final handle also destroys this unnamed, private timer.
            _cancel_timer(self._handle)
            _close_handle(self._handle)
            self._handle = None


class _SessionLevel1Prefix(ctypes.Structure):
    _fields_ = [("id", wintypes.ULONG), ("state", ctypes.c_int), ("flags", wintypes.LONG)]


class _SessionData(ctypes.Union):
    # WTSINFOEX_LEVEL1_W also contains LARGE_INTEGER members after its prefix.
    _fields_ = [("level1", _SessionLevel1Prefix), ("_alignment", ctypes.c_longlong)]


class _SessionInfoPrefix(ctypes.Structure):
    _fields_ = [("level", wintypes.DWORD), ("data", _SessionData)]


def _session_unlocked() -> bool:
    buffer = ctypes.c_void_p()
    size = wintypes.DWORD()
    # WTSSessionInfoEx (25) supplies both connection state and the actual lock flag.
    if not _query_session(None, win32ts.WTS_CURRENT_SESSION, 25, ctypes.byref(buffer), ctypes.byref(size)):
        return False
    try:
        if not buffer.value or size.value < ctypes.sizeof(_SessionInfoPrefix):
            return False
        info = _SessionInfoPrefix.from_address(buffer.value)
        session = info.data.level1
        return info.level == 1 and session.state == win32ts.WTSActive and session.flags == 1
    finally:
        _free_session(buffer)


def desktop_ready() -> bool:
    """True only for this active, unlocked session's normal input desktop."""
    if not _session_unlocked():
        return False
    try:
        desktop = win32service.OpenInputDesktop(0, False, win32con.DESKTOP_READOBJECTS)
        try:
            return win32service.GetUserObjectInformation(desktop, win32service.UOI_NAME).casefold() == "default"
        finally:
            desktop.CloseDesktop()
    except pywintypes.error:
        return False


def idle_seconds() -> float | None:
    """Input idle time in this active session. None means no reliable observation."""
    try:
        state = win32ts.WTSQuerySessionInformation(win32ts.WTS_CURRENT_SERVER_HANDLE, win32ts.WTS_CURRENT_SESSION,
                                                  win32ts.WTSConnectState)
        if state != win32ts.WTSActive:
            return None
        last_input = win32api.GetLastInputInfo()
        elapsed = (win32api.GetTickCount() - last_input) & 0xffffffff
        # An injected or inconsistent timestamp just ahead of now looks almost 2^32 ms old.
        return elapsed / 1000 if elapsed < 2**31 else None
    except pywintypes.error:
        return None


def _shell_busy() -> bool:
    state = ctypes.c_int()
    if _query_notification(ctypes.byref(state)) != 0:
        return True
    # NOT_PRESENT (e.g. blank display), ACCEPTS_NOTIFICATIONS, QUIET_TIME.
    # The independent session/desktop check handles a locked or disconnected user.
    return state.value not in (1, 5, 6)


def display_in_use() -> bool:
    """Check system display requests and the shell's full-screen/presentation state."""
    flags = wintypes.ULONG()
    # SystemExecutionState (16) aggregates the active execution requests.
    return (_query_power(16, None, 0, ctypes.byref(flags), ctypes.sizeof(flags)) != 0
            or bool(flags.value & _ES_DISPLAY_REQUIRED) or _shell_busy())


def can_borrow_foreground(min_idle_seconds: float | None = None) -> bool:
    """The already-running game can itself hold a display power request."""
    if not desktop_ready():
        return False
    idle = idle_seconds()
    threshold = DESKTOP_IDLE_SECONDS if min_idle_seconds is None else min_idle_seconds
    return idle is not None and idle >= threshold and not _shell_busy()


def visit_can_start() -> bool:
    if not desktop_ready():
        return False
    idle = idle_seconds()
    return idle is not None and idle >= DESKTOP_IDLE_SECONDS and not display_in_use()


@contextmanager
def keep_awake_for_visit():
    """Scoped to the runner thread. Windows power policy applies again on exit."""
    previous = _set_execution_state(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED | _ES_DISPLAY_REQUIRED)
    if not previous:
        raise OSError("Windows 未接受本轮收菜的保持唤醒请求")
    try:
        yield
    finally:
        if not _set_execution_state(previous | _ES_CONTINUOUS):
            raise OSError("Windows 未能恢复收菜前的线程电源状态")
