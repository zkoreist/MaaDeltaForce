"""Read the character watermark of a newly launched account and close that client."""
from __future__ import annotations

import re
import time
from functools import partial

import numpy as np
import win32api
import win32con
import win32gui
from maa.controller import MaaWin32InputMethodEnum, MaaWin32ScreencapMethodEnum, Win32Controller
from maa.tasker import Tasker
from PIL import Image

from agent.actions import read_native_watermark
from agent.native_background import physical_pixels
from agent.native_client import NativeClient, fits_720p_canvas
from agent.native_focus import LaunchFocus
from agent.native_foreground_entry import ForegroundEntryBusy, _INTRO, _connect, _foreground_step, _stable
from agent.native_mode_probe import _CONFIRM, _MODE, _mode_page, _watch_foreground
from agent.native_power import can_borrow_foreground, desktop_ready


_ENTRY = (_INTRO, _CONFIRM, _MODE, "ModeSelectFocusHazardCard", "ModeSelectSwitchToPermanentTab")
_LABELS = dict(zip(_ENTRY, ("继续烽火地带介绍", "进入游戏", "前往游玩", "选择烽火地带", "切换常驻模式")))


def _recognize(tasker, resource, name, image):
    node = resource.get_node_object(name).recognition
    detail = tasker.post_recognition(node.type, node.param, image).get(wait=True)
    if not detail or not detail.nodes or not detail.nodes[0].recognition:
        raise RuntimeError("未取得角色界面识别结果，保留游戏")
    return detail.nodes[0].recognition


def _check_prompts(recognize, frame):
    if recognize("BlackSiteDetectSecurityVerify", frame).hit:
        raise RuntimeError("游戏提示安全验证，已暂停账号绑定")
    if recognize("NativeSessionDisplaced", frame).hit:
        raise RuntimeError("账号在其他设备登录，已暂停账号绑定")


def _observe(tasker, resource, frame, entry_nodes):
    recognize = partial(_recognize, tasker, resource)
    _check_prompts(recognize, frame)
    uid = read_native_watermark(frame, lambda crop: recognize("NativeAccountWatermark", crop))
    if uid and not 5 <= len(uid) <= 24:
        uid = None
    name, point = (None, None) if uid else _mode_page(tasker, entry_nodes, frame)
    if point:
        offset = resource.get_node_object(name).action.param.target_offset
        if offset:
            point = point[0] + offset[0], point[1] + offset[1]
        if not (0 <= point[0] < 1280 and 0 <= point[1] < 720):
            raise RuntimeError("模式按钮位置超出游戏窗口，已停止绑定")
    return uid, (name, point)


def _discover(read, navigate, expected_uid, timeout=150):
    previous_uid, previous_page = None, (None, None)
    attempted = set()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        uid, page = read()
        if uid:
            if (expected_uid and uid != expected_uid) or (previous_uid and uid != previous_uid):
                raise RuntimeError("游戏角色与当前账号绑定不一致或水印发生变化，已保留游戏")
            if uid == previous_uid:
                return uid
        elif page[0] not in attempted and _stable(previous_page, page) and navigate(page):
            attempted.add(page[0])
        previous_uid, previous_page = uid, page
        time.sleep(0.4)
    raise RuntimeError("未能连续两次读取角色 CN-UID。若游戏停在模式页，请检查启动后的游戏窗口")


def _render_marker(tasker, resource, frame, nodes):
    """Only classify the unmodified startup window. Never return its coordinates."""
    height, width = frame.shape[:2]
    if not width or not height or not frame.any():
        return None
    views = [frame]
    # Some 4:3 windows letterbox 16:9 content, others fill the client area.
    letterbox_height = round(width * 9 / 16)
    if 0 < letterbox_height < height:
        top = (height - letterbox_height) // 2
        views.append(frame[top:top + letterbox_height])
    recognize = partial(_recognize, tasker, resource)
    for view in views:
        if view.shape[:2] != (720, 1280):
            view = np.asarray(Image.fromarray(view).resize((1280, 720), Image.Resampling.BILINEAR))
        _check_prompts(recognize, view)
        # Startup readiness needs the watermark label in its HUD region. Digits
        # on this stretched image never participate in the actual role check.
        band = Image.fromarray(view[:45, :640])
        for sample in (band, band.resize((1280, 90), Image.Resampling.BICUBIC)):
            watermark = recognize("NativeAccountWatermark", np.asarray(sample))
            if watermark.hit and any(re.match(r"^CN[\s-]*UID\s*[:：=]?\s*[0-9]{5}", item.text.strip(), re.I)
                                     for item in watermark.filtered_results):
                return "watermark"
        page, _ = _mode_page(tasker, nodes, view)
        if page:
            return page
        if recognize("ReadyRoomEmoteHint", view).hit and recognize("ReadyRoomStartTextOCR", view).hit:
            return "ready_room"
    return None


def wait_for_native_render(game, resource, check):
    """A newly created UnrealWindow may still be applying the user's saved resolution."""
    check()
    observer = Win32Controller(game.hwnd, MaaWin32ScreencapMethodEnum.PrintWindow, 0, 0)
    tasker = Tasker()
    if (not observer.set_screenshot_target_short_side(720) or not observer.post_connection().wait().succeeded
            or not tasker.bind(resource, observer)):
        raise RuntimeError("无法只读检查游戏启动画面")
    nodes = [(name, resource.get_node_object(name).recognition) for name in _ENTRY]
    previous = None
    deadline = time.monotonic() + 150
    # Tested clients restored their 4:3 setting 33 s after launch, even after a
    # successful resize. Delay the first resize of a young non-widescreen client.
    resize_after = time.monotonic() + max(0, 45 - game.process_age())
    print("[Runner] 等待本轮游戏显示角色水印或模式入口", flush=True)
    while time.monotonic() < deadline:
        check()
        size = win32gui.GetClientRect(game.hwnd)[2:]
        shot = observer.post_screencap().wait()
        frame = shot.get() if shot.succeeded else None
        marker = _render_marker(tasker, resource, frame, nodes) if frame is not None else None
        check()
        if win32gui.GetClientRect(game.hwnd)[2:] != size:
            previous = None
        elif (marker and previous == (marker, size)
              and (fits_720p_canvas(*size) or time.monotonic() >= resize_after)):
            return
        else:
            previous = (marker, size)
        time.sleep(.5)
    raise RuntimeError("等待本轮游戏的角色水印或模式入口超时，已保留游戏窗口")


def discover_and_close(hwnd: int, resource, *, cancelled=lambda: False, expected_uid: str | None = None,
                       focus: LaunchFocus | None = None) -> str:
    """Caller owns the rotation lock and obtained hwnd by launching this visit from a stopped game."""
    game = NativeClient(hwnd)
    try:
        with physical_pixels():
            return _read_visit(game, resource, cancelled, expected_uid, focus)
    finally:
        game.release()


def _read_visit(game, resource, cancelled, expected_uid, focus):
    def check():
        if cancelled():
            raise RuntimeError("已取消账号绑定")
        game.check_window()
        if (not desktop_ready() or win32gui.IsIconic(game.hwnd) or not win32gui.IsWindowVisible(game.hwnd)
                or not win32gui.IsWindowEnabled(game.hwnd)
                or win32gui.GetWindow(game.hwnd, win32con.GW_ENABLEDPOPUP) not in (0, game.hwnd)):
            raise RuntimeError("游戏窗口、弹窗或桌面状态已变化，已停止绑定")

    check()
    if focus:
        focus.check_target(game.hwnd)
    wait_for_native_render(game, resource, check)
    size = game.fit_visit_window(check)
    startup_deadline = time.monotonic() + 90
    last_fit = time.monotonic()
    size_locked = False

    def check_size():
        check()
        if win32gui.GetClientRect(game.hwnd)[2:] != size:
            raise RuntimeError("游戏尺寸发生变化，已停止绑定")
    # Tasks on this controller can only deliver messages to the bound HWND. In
    # particular NativeConfirmClientExit must not seize focus from an office app.
    target = Win32Controller(game.hwnd, MaaWin32ScreencapMethodEnum.PrintWindow,
                             MaaWin32InputMethodEnum.PostMessage, MaaWin32InputMethodEnum.PostMessage)
    if not target.set_screenshot_target_short_side(720) or not target.post_connection().wait().succeeded:
        raise RuntimeError("未能连接本轮游戏窗口")
    tasker = Tasker()
    if not tasker.bind(resource, target):
        raise RuntimeError("未能绑定角色识别资源")
    nodes = [(name, resource.get_node_object(name).recognition) for name in _ENTRY]
    foreground_controller = None
    background_sent = {}
    loans = {}
    front_sent = set()

    def refit_if_changed():
        nonlocal size, last_fit
        check()
        if win32gui.GetClientRect(game.hwnd)[2:] == size:
            return False
        if size_locked or time.monotonic() >= startup_deadline:
            raise RuntimeError("游戏尺寸发生变化，已停止绑定")
        wait_for_native_render(game, resource, check)
        size = game.fit_visit_window(check, startup_retry=True)
        last_fit = time.monotonic()
        return True

    def observe(controller):
        nonlocal size_locked
        if refit_if_changed():
            return None, (None, None)
        capture = controller.post_screencap().wait()
        frame = capture.get() if capture.succeeded else None
        if refit_if_changed() or frame is None:
            return None, (None, None)
        if frame.shape[:2] != (720, 1280):
            if not size_locked and time.monotonic() - last_fit < 5:
                return None, (None, None)  # Maa may still return a pre-resize frame.
            raise RuntimeError("游戏截图比例与已核对的客户区不符，已停止绑定")
        observed = _observe(tasker, resource, frame, nodes) if frame.any() else (None, (None, None))
        if refit_if_changed():
            return None, (None, None)
        if observed[0]:
            size_locked = True
        return observed

    def foreground_page(controller, watch):
        watch()
        _, fresh = observe(controller)
        watch()
        if fresh[1]:
            x, y = fresh[1]
            screen = win32gui.ClientToScreen(game.hwnd, (x * size[0] // 1280, y * size[1] // 720))
            if win32gui.GetAncestor(win32gui.WindowFromPoint(screen), win32con.GA_ROOT) != game.hwnd:
                raise RuntimeError("模式按钮被遮挡，已停止绑定")
        return fresh

    def navigate(page):
        nonlocal foreground_controller, size_locked
        name = page[0]
        if win32gui.GetForegroundWindow() != game.hwnd:
            if name not in background_sent:
                with _watch_foreground() as watch:
                    _, fresh = observe(target)
                    if not _stable(page, fresh):
                        return False
                    game.require_background()
                    watch()
                    check_size()
                    size_locked = True
                    if not target.post_click(*fresh[1]).wait().succeeded:
                        raise RuntimeError("未能向游戏模式按钮发送后台点击")
                    background_sent[name] = time.monotonic()
                return False  # Observe the resulting page before considering a focus loan.
            if time.monotonic() - background_sent[name] < 8 or not can_borrow_foreground(5):
                return False
            if loans.get(name, 0) >= 2:
                raise RuntimeError("前后台连续无法确认同一模式按钮，已保留游戏")
            try:
                sent = _foreground_step(game, resource, tasker, nodes, page, check_size, front_sent,
                                        idle_gate=lambda: can_borrow_foreground(5), read_page=foreground_page,
                                        action_label=_LABELS[name])
            except ForegroundEntryBusy:
                return False
            loans[name] = loans.get(name, 0) + 1
            return sent
        with _watch_foreground() as watch:
            tick = win32api.GetLastInputInfo()
            if foreground_controller is None:
                _, foreground_controller = _connect(game, resource, foreground=True)
            fresh = foreground_page(foreground_controller, watch)
            if not _stable(page, fresh):
                return False
            x, y = fresh[1]
            check()
            watch()
            if win32gui.GetForegroundWindow() != game.hwnd or win32api.GetLastInputInfo() != tick:
                raise RuntimeError("用户正在操作桌面，已停止进场")
            topmost = win32gui.GetWindowLong(game.hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST
            try:
                check_size()
                size_locked = True
                if not foreground_controller.post_click(x, y).wait().succeeded:
                    raise RuntimeError("进入游戏模式的点击未成功")
            finally:
                if (not topmost and win32gui.IsWindow(game.hwnd)
                        and win32gui.GetWindowLong(game.hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST):
                    game.check_window()
                    flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE
                    win32gui.SetWindowPos(game.hwnd, win32con.HWND_NOTOPMOST, 0, 0, 0, 0, flags)
            return True

    # A watermark collected from a foreground capture might belong to an
    # overlapping window. Accept UID only from the bound window's own pixels.
    uid = _discover(lambda: observe(target), navigate, expected_uid)
    check()
    game.check_session_before_exit(tasker)
    if observe(target)[0] != uid:
        raise RuntimeError("退出前角色水印无法确认，已保留游戏")
    check()
    background = win32gui.GetForegroundWindow() != game.hwnd
    if focus:
        focus.before_verified_exit(game.hwnd)
    game.finish(tasker, shared_desktop=not background, background=background, cancelled=cancelled)
    if focus:
        focus.after_exit()
    return uid
