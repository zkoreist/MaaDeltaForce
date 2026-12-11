"""Temporarily use the original PC controller to reach the crafting overview."""
from __future__ import annotations

import time

import win32api
import win32con
import win32gui
from maa.controller import MaaWin32InputMethodEnum, MaaWin32ScreencapMethodEnum, Win32Controller
from maa.tasker import Tasker

from agent.native_background import physical_pixels
from agent.native_background_controller import NativeBackgroundController
from agent.native_client import NativeClient
from agent.native_focus import _window_identity
from agent.native_launcher import GAME_START_TIMEOUT
from agent.native_mode_probe import _CONFIRM, _MODE, _READY, _mode_page, _mode_recognizers, _watch_foreground
from agent.native_power import can_borrow_foreground, desktop_ready


_DISPLACED = "NativeSessionDisplaced"
_OVERVIEW = "BlackSiteCraftPageReady"
_UPGRADE = "BlackSiteClickUpgradeCraftTab"
_BASE = "BlackSiteClickTopTab"
_INTRO = "NativeHazardIntroContinue"
_PAGES = (_INTRO, _MODE, _CONFIRM, _READY, _BASE, _UPGRADE, _OVERVIEW)
_ACTIONS = {_INTRO: "继续烽火地带介绍", _MODE: "前往游玩", _CONFIRM: "进入游戏", _READY: "打开备战导航",
            _BASE: "进入特勤处", _UPGRADE: "打开升级制造"}


class ForegroundEntryBusy(RuntimeError):
    """An already launched visit may wait and try again after the desktop is idle."""


def _recognizers(resource):
    mode = dict(_mode_recognizers(resource))
    order = (_DISPLACED, _INTRO, _OVERVIEW, _CONFIRM, _UPGRADE, _BASE, _MODE, _READY)
    return [(name, mode[name] if name in mode else resource.get_node_object(name).recognition)
            for name in order]


def _connect(game, resource, *, foreground, menu=False):
    if menu:
        controller = NativeBackgroundController(game)
    else:
        capture = (MaaWin32ScreencapMethodEnum.DXGI_DesktopDup_Window if foreground
                   else MaaWin32ScreencapMethodEnum.PrintWindow)
        method = MaaWin32InputMethodEnum.Seize if foreground else 0
        controller = Win32Controller(game.hwnd, capture, method, method)
    if not controller.set_screenshot_target_short_side(720) or not controller.post_connection().wait().succeeded:
        raise RuntimeError("无法连接本地进场控制器")
    if foreground:
        # Recognition jobs can call post_inactive on their bound controller.
        # Analyze the DXGI frame with the existing read-only tasker.
        return None, controller
    tasker = Tasker()
    if not tasker.bind(resource, controller):
        raise RuntimeError("无法绑定进场识别资源")
    return tasker, controller


def _page(tasker, controller, recognizers, check, *, loading=False):
    check()
    job = controller.post_screencap().wait()
    image = job.get() if job.succeeded else None
    if image is None and loading:
        check()
        return None, None
    if image is None or image.shape[:2] != (720, 1280):
        raise RuntimeError("进场未得到 1280×720 游戏截图")
    if loading and not image.any():
        check()
        return None, None
    page, point = _mode_page(tasker, recognizers, image)
    check()
    if page == _DISPLACED:
        raise RuntimeError("游戏提示账号在其他设备登录并被强制下线，已保留窗口并暂停轮换")
    return page, point


def _stable(first, second):
    name, point = first
    other, next_point = second
    return bool(name and name == other and point and next_point
                and max(abs(x - y) for x, y in zip(point, next_point)) <= 4)


def _wait_page(read, *, timeout, source=None, allow_unchanged=False):
    """Wait in the background for two matching frames from a forward page."""
    started = time.monotonic()
    previous = (None, None)
    while time.monotonic() - started < timeout:
        current = read()
        if _stable(previous, current):
            page = current[0]
            if source is None or _PAGES.index(page) > _PAGES.index(source):
                return current
            if page != source:
                raise RuntimeError("进场显示了其他页面，已暂停导航")
            if allow_unchanged and time.monotonic() - started >= 8:
                return current
        previous = current
        time.sleep(0.3)
    if source is None:
        raise RuntimeError("等待游戏启动时未识别到已知进场页面，已保留游戏")
    raise RuntimeError("未能在后台确认下一导航页面，已保留游戏并暂停轮换")


def _send(controller, page, point):
    job = controller.post_click_key(win32con.VK_TAB) if page == _READY else controller.post_click(*point)
    if not job.wait().succeeded:
        raise RuntimeError("进场导航输入未成功")


def _try_background(game, tasker, controller, recognizers, observed, attempted, background_check):
    page = observed[0]
    with _watch_foreground() as watch:
        def check():
            watch()
            background_check()
            active = _window_identity(win32gui.GetForegroundWindow())
            if not active or active[2] == game.pid:
                raise RuntimeError("游戏已在前台，停止后台导航输入")

        # The read-only and input controllers must agree on the target. The game
        # may already have finished loading while the input controller connected.
        current = _page(tasker, controller, recognizers, check)
        if not _stable(observed, current):
            return False
        check()
        attempted.add(page)
        _send(controller, page, current[1])
        check()
        return True


def _restore_office(game, office):
    if win32gui.GetForegroundWindow() != game.hwnd:
        raise RuntimeError("前台窗口已切换，已停止进场")
    if (_window_identity(office[0]) != office or win32gui.IsIconic(office[0])
            or not win32gui.IsWindowVisible(office[0])):
        raise RuntimeError("进场前的办公窗口已关闭或发生变化")
    win32gui.SetForegroundWindow(office[0])
    if _window_identity(win32gui.GetForegroundWindow()) != office:
        raise RuntimeError("Windows 未将焦点交还进场前的办公窗口")


def _foreground_step(game, resource, tasker, recognizers, observed, verify_window, attempted, *,
                     idle_gate=None, read_page=None, action_label=None):
    can_borrow = idle_gate or can_borrow_foreground
    if not can_borrow():
        raise ForegroundEntryBusy("已保留当前账号，等待桌面空闲后执行进场操作")
    office = _window_identity(win32gui.GetForegroundWindow())
    if not office or office[2] == game.pid:
        raise RuntimeError("无法确认进场完成后应交还的办公窗口")
    last_input = win32api.GetLastInputInfo()
    verify_window()
    if _window_identity(win32gui.GetForegroundWindow()) != office or not can_borrow():
        raise ForegroundEntryBusy("办公窗口或空闲状态变化，暂缓前台进场")
    was_topmost = win32gui.GetWindowLong(game.hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST
    if win32api.GetLastInputInfo() != last_input or _window_identity(win32gui.GetForegroundWindow()) != office:
        raise ForegroundEntryBusy("检测到桌面活动，暂缓前台进场")
    started = time.monotonic()
    win32gui.SetForegroundWindow(game.hwnd)
    if win32gui.GetForegroundWindow() != game.hwnd:
        raise RuntimeError("Windows 未将本轮游戏切到前台")
    restore = True
    sent = False
    try:
        with _watch_foreground() as watch:
            def check():
                watch()
                verify_window()
                if win32gui.GetForegroundWindow() != game.hwnd:
                    raise RuntimeError("用户已切走游戏，停止进场导航")

            try:
                check()
                _, controller = _connect(game, resource, foreground=True)
                # A stable background pair and a fresh DXGI frame must agree.
                # A late change to a loading screen or dialog is never clicked.
                current = (read_page(controller, check) if read_page is not None
                           else _page(tasker, controller, recognizers, check, loading=True))
                if _stable(observed, current):
                    check()
                    if win32api.GetLastInputInfo() != last_input:
                        raise RuntimeError("前台复核期间发生用户输入，已停止导航")
                    attempted.add(current[0])
                    _send(controller, current[0], current[1])
                    sent = True
                    check()
            finally:
                try:
                    watch()
                except RuntimeError:
                    restore = False
                    raise
    finally:
        if (not was_topmost and win32gui.IsWindow(game.hwnd)
                and win32gui.GetWindowLong(game.hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST):
            game.check_window()
            flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE
            win32gui.SetWindowPos(game.hwnd, win32con.HWND_NOTOPMOST, 0, 0, 0, 0, flags)
        if restore:
            if not desktop_ready():
                raise RuntimeError("桌面已锁定或断开，已暂停进场")
            _restore_office(game, office)
            label = (action_label or _ACTIONS[observed[0]]) if sent else "重新检查进场页面（未操作）"
            print(f"[Runner] {label}，已交还办公窗口，前台用时 {time.monotonic() - started:.2f} 秒", flush=True)
    game.require_background()
    return sent


def enter_native_craft_overview(game: NativeClient, resource, *, cancelled=lambda: False,
                               attempted_background: set[str] | None = None,
                               attempted_foreground: set[str] | None = None) -> None:
    """Caller explicitly authorized this visit's foreground entry and owns the rotation lock."""
    size = game._managed_client_size
    if game._launch_focus is None or size is None:
        raise RuntimeError("前台进场只接受本轮启动并完成尺寸核验的后台客户端")
    with physical_pixels():
        def verify_window():
            if cancelled():
                raise RuntimeError("已请求停止本轮进场")
            game.check_window()
            if (not desktop_ready() or win32gui.IsIconic(game.hwnd) or not win32gui.IsWindowVisible(game.hwnd)
                    or not win32gui.IsWindowEnabled(game.hwnd) or win32gui.GetClientRect(game.hwnd)[2:] != size
                    or win32gui.GetWindow(game.hwnd, win32con.GW_ENABLEDPOPUP) not in (0, game.hwnd)):
                raise RuntimeError("游戏窗口、尺寸或桌面状态已变化，已停止进场")

        def background_check():
            game.require_background()
            verify_window()

        background_check()
        recognizers = _recognizers(resource)
        tasker, controller = _connect(game, resource, foreground=False)

        def read():
            return _page(tasker, controller, recognizers, background_check, loading=True)

        attempted = attempted_background if attempted_background is not None else set()
        sent_front = attempted_foreground if attempted_foreground is not None else set()
        recaptured = set()
        observed = _wait_page(read, timeout=GAME_START_TIMEOUT)
        menu = None
        while observed[0] != _OVERVIEW:
            source = observed[0]
            later = _PAGES[_PAGES.index(source) + 1:]
            if source in sent_front or any(page in attempted or page in sent_front for page in later):
                raise RuntimeError("本轮已经处理过该导航阶段，已停止重复操作")
            if source not in attempted:
                if menu is None:
                    menu = _connect(game, resource, foreground=False, menu=True)
                if not _try_background(game, *menu, recognizers, observed, attempted, background_check):
                    # Reclassify in the background. No click was issued. One
                    # fresh pair may present a moved target or a later page.
                    fresh = _wait_page(read, timeout=25)
                    if _PAGES.index(fresh[0]) < _PAGES.index(source):
                        raise RuntimeError("进场页面已倒退，已暂停导航")
                    if fresh[0] == source and not _try_background(
                        game, *menu, recognizers, fresh, attempted, background_check
                    ):
                        raise RuntimeError("不同截图未能确认同一导航目标，已暂停进场")
                    observed = fresh
                    if observed[0] != source:
                        continue
                observed = _wait_page(read, timeout=45, source=source, allow_unchanged=True)
                if observed[0] != source:
                    continue
            if not _foreground_step(game, resource, tasker, recognizers, observed, verify_window, sent_front):
                # No input was sent. Let a transient black frame or moved
                # control settle in the background before rechecking it once.
                observed = _wait_page(read, timeout=25)
                if _PAGES.index(observed[0]) < _PAGES.index(source):
                    raise RuntimeError("进场页面已倒退，已暂停导航")
                if observed[0] == source:
                    if source in recaptured:
                        raise RuntimeError("前后台截图重复不符，已停止操作")
                    recaptured.add(source)
                continue
            # Focus has already been returned. Wait for the modal, lobby, or
            # menu without borrowing the desktop or re-sending this action.
            observed = _wait_page(read, timeout=45, source=source)
        background_check()
