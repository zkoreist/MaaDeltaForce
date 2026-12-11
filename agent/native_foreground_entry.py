"""Temporarily use the original PC controller to reach the crafting overview."""
from __future__ import annotations

import time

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
_PAGES = (_MODE, _CONFIRM, _READY, _BASE, _UPGRADE, _OVERVIEW)
_BACKGROUND_MENU = {_BASE: {_UPGRADE, _OVERVIEW}, _UPGRADE: {_OVERVIEW}}


class ForegroundEntryBusy(RuntimeError):
    """An already launched visit may wait and try again after the desktop is idle."""


def _recognizers(resource):
    mode = dict(_mode_recognizers(resource))
    order = (_DISPLACED, _OVERVIEW, _CONFIRM, _UPGRADE, _BASE, _MODE, _READY)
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


def _background_menu(game, resource, recognizers, page, attempted, background_check):
    if page in attempted:
        return False
    tasker, controller = _connect(game, resource, foreground=False, menu=True)
    with _watch_foreground() as watch:
        def check():
            watch()
            background_check()
            active = _window_identity(win32gui.GetForegroundWindow())
            if not active or active[2] == game.pid:
                raise RuntimeError("游戏已在前台，停止后台菜单输入")

        previous = (None, None)
        deadline = time.monotonic() + 10
        unchanged = False
        while time.monotonic() < deadline:
            current = _page(tasker, controller, recognizers, check)
            stable = _stable(previous, current)
            previous = current
            name, point = current
            unchanged = stable and name == page
            if stable:
                if name != page and name not in _BACKGROUND_MENU[page]:
                    raise RuntimeError("后台菜单显示了其他页面，已暂停进场")
                if name == _OVERVIEW:
                    return True
                if name not in attempted:
                    check()
                    attempted.add(name)
                    if not controller.post_click(*point).wait().succeeded:
                        raise RuntimeError("向后台菜单发送导航输入失败")
                    check()
                    page = name
                    deadline = time.monotonic() + 10
                    previous = (None, None)
                    unchanged = False
            time.sleep(0.3)
        if not unchanged:
            raise RuntimeError("后台点击后无法确认当前页面，已暂停进场")
        return False


def _navigate(read, controller, check):
    deadline = time.monotonic() + 90
    progress_deadline = time.monotonic() + 25
    last_step = -1
    previous = (None, None)
    while time.monotonic() < min(deadline, progress_deadline):
        current = read()
        page, point = current
        if _stable(previous, current) and _PAGES.index(page) > last_step:
            check()
            if page == _OVERVIEW:
                return
            job = controller.post_click_key(win32con.VK_TAB) if page == _READY else controller.post_click(*point)
            if not job.wait().succeeded:
                raise RuntimeError("前台进场导航输入未成功")
            check()
            last_step = _PAGES.index(page)
            progress_deadline = time.monotonic() + 25
        previous = current
        time.sleep(0.3)
    raise RuntimeError("前台进场未识别到下一导航页面，已保留游戏并暂停轮换")


def _restore_office(game, office):
    if win32gui.GetForegroundWindow() != game.hwnd:
        raise RuntimeError("前台窗口已切换，已停止进场")
    if (_window_identity(office[0]) != office or win32gui.IsIconic(office[0])
            or not win32gui.IsWindowVisible(office[0])):
        raise RuntimeError("进场前的办公窗口已关闭或发生变化")
    win32gui.SetForegroundWindow(office[0])
    if _window_identity(win32gui.GetForegroundWindow()) != office:
        raise RuntimeError("Windows 未将焦点交还进场前的办公窗口")


def enter_native_craft_overview(game: NativeClient, resource, *, cancelled=lambda: False,
                               attempted_background: set[str] | None = None) -> None:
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
        deadline = time.monotonic() + GAME_START_TIMEOUT
        previous = (None, None)
        while time.monotonic() < deadline:
            current = _page(tasker, controller, recognizers, background_check, loading=True)
            if _stable(previous, current):
                if current[0] == _OVERVIEW:
                    return
                if current[0] in _BACKGROUND_MENU:
                    attempted = attempted_background if attempted_background is not None else set()
                    if _background_menu(game, resource, recognizers, current[0], attempted, background_check):
                        return
                break
            if current[0] in (_MODE, _CONFIRM, _READY) and not can_borrow_foreground():
                raise ForegroundEntryBusy("已保留当前账号，等待桌面空闲后短暂进入制造总览")
            previous = current
            time.sleep(0.3)
        else:
            raise RuntimeError("等待游戏启动时未识别到已知进场页面，已保留游戏")
        if not can_borrow_foreground():
            raise ForegroundEntryBusy("已保留当前账号，等待桌面空闲后短暂进入制造总览")

        office = _window_identity(win32gui.GetForegroundWindow())
        if not office or office[2] == game.pid:
            raise RuntimeError("无法确认进场完成后应交还的办公窗口")
        verify_window()
        if _window_identity(win32gui.GetForegroundWindow()) != office or not can_borrow_foreground():
            raise ForegroundEntryBusy("办公窗口或空闲状态变化，暂缓前台进场")
        was_topmost = win32gui.GetWindowLong(game.hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST
        win32gui.SetForegroundWindow(game.hwnd)
        if win32gui.GetForegroundWindow() != game.hwnd:
            raise RuntimeError("Windows 未将本轮游戏切到前台")
        restore = True
        try:
            with _watch_foreground() as watch:
                def check():
                    watch()
                    verify_window()
                    if win32gui.GetForegroundWindow() != game.hwnd:
                        raise RuntimeError("用户已切走游戏，停止进场导航")

                try:
                    tasker, controller = _connect(game, resource, foreground=True)
                    _navigate(lambda: _page(tasker, controller, recognizers, check), controller, check)
                finally:
                    try:
                        watch()
                    except RuntimeError:
                        restore = False
                        raise
        finally:
            # Seize can set HWND_TOPMOST. Removing only our topmost flag with
            # NOACTIVATE also preserves the foreground chosen by an intervening user.
            if (not was_topmost and win32gui.IsWindow(game.hwnd)
                    and win32gui.GetWindowLong(game.hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST):
                game.check_window()
                flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE
                win32gui.SetWindowPos(game.hwnd, win32con.HWND_NOTOPMOST, 0, 0, 0, 0, flags)
            if restore and win32gui.GetForegroundWindow() == game.hwnd:
                if not desktop_ready():
                    raise RuntimeError("桌面已锁定或断开，已暂停进场")
                _restore_office(game, office)
        game.require_background()
