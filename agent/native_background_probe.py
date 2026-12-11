"""Exercise only the native game's background capture and menu navigation."""
from __future__ import annotations

import argparse
import tempfile
import time
from pathlib import Path

import numpy as np
import pywintypes
import win32api
import win32ts
from maa.controller import MaaWin32InputMethodEnum, MaaWin32ScreencapMethodEnum, Win32Controller
from maa.define import LoggingLevelEnum
from maa.pipeline import JOCR
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit

from agent.native_background_controller import NativeBackgroundController
from agent.native_client import NativeClient, exclusive_native_rotation, game_window


_RESOURCE_DIR = Path(__file__).resolve().parents[1] / "resource"
_OVERVIEW = "技术中心"
_CRAFT_TAB = "升级制造"
_BASE_TAB = "特勤处"
_READY_ROOM = "备战界面"
_LABELS = (
    (_OVERVIEW, "BlackSiteCraftPageReady"),
    (_CRAFT_TAB, "BlackSiteClickUpgradeCraftTab"),
    (_BASE_TAB, "BlackSiteClickTopTab"),
)
_READY_HINTS = (("表情", "ReadyRoomEmoteHint"), ("开始游戏", "ReadyRoomStartTextOCR"))


def _locate(tasker, image, label, roi):
    # OCR only the project navigation ROI. Never pass a full game frame to OCR.
    x, y, w, h = roi
    cropped = np.ascontiguousarray(image[y:y + h, x:x + w])
    params = JOCR(expected=[f"^{label}$"], threshold=0.82)
    detail = tasker.post_recognition("OCR", params, cropped).get(wait=True)
    if not detail or not detail.nodes:
        return None
    result = detail.nodes[0].recognition
    if not result or not result.hit or not result.box:
        return None
    box = result.box
    if not (0 <= box.x < box.x + box.w <= w and 0 <= box.y < box.y + box.h <= h):
        return None
    return x + box.x + box.w // 2, y + box.y + box.h // 2


def _wait_for_page(read_page, accepted):
    # Two consecutive captures must agree before sending another input.
    last = None
    for index in range(8):
        if index:
            time.sleep(0.35)
        label, point = read_page()
        if label in accepted and last and label == last[0]:
            if point is None or max(abs(a - b) for a, b in zip(point, last[1])) <= 4:
                return label, point
        last = (label, point)
    return None, None


def _check_navigation(read_page, controller, read_only):
    if not _wait_for_page(read_page, {_OVERVIEW})[0]:
        raise RuntimeError("后台未识别到制造总览。请进入特勤处的升级制造总览，使用 16:9 窗口再试。")
    if read_only:
        return "后台截图已识别制造总览。本次只读诊断未验证后台键鼠输入。"
    if not controller.post_click_key(27).wait().succeeded:
        raise RuntimeError("后台已识别制造总览，但发送返回键失败。")
    label, point = _wait_for_page(read_page, {_BASE_TAB, _CRAFT_TAB, _READY_ROOM})
    if label == _READY_ROOM:
        # The existing ReadyRoomPressTab opens navigation. Both of its OCR
        # anchors must match here. Never click the start-game button.
        if not controller.post_click_key(9).wait().succeeded:
            raise RuntimeError("在备战界面发送导航键失败，请手动返回制造总览。")
        label, point = _wait_for_page(read_page, {_BASE_TAB, _CRAFT_TAB})
    if not label:
        raise RuntimeError("后台已识别制造总览。返回后未识别到导航标签，后台键鼠往返未经验证；请检查游戏当前页面。")
    while label in {_BASE_TAB, _CRAFT_TAB}:
        if not controller.post_click(*point).wait().succeeded:
            raise RuntimeError("未能向后台游戏发送导航点击，请手动返回制造总览。")
        # Some versions land directly on the overview from 特勤处.
        expected = {_CRAFT_TAB, _OVERVIEW} if label == _BASE_TAB else {_OVERVIEW}
        label, point = _wait_for_page(read_page, expected)
    if label != _OVERVIEW:
        raise RuntimeError("已发送导航点击，但后台画面未证实返回制造总览。请检查游戏当前页面。")
    return "后台已识别制造总览，观察到返回键切换页面，并在点击导航标签后重新识别到制造总览。"


def probe_native_background(*, read_only: bool = False, mode_select: bool = False) -> str:
    """Run in a dedicated process because MaaFramework log options are global."""
    with exclusive_native_rotation(), tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch:
        Toolkit.init_option(scratch, {"logging": False})
        Tasker.set_log_dir("")
        Tasker.set_stdout_level(LoggingLevelEnum.Off)
        Tasker.set_debug_mode(False)
        Tasker.set_save_draw(False)
        Tasker.set_save_on_error(False)
        hwnd = game_window()
        if not hwnd:
            page = "烽火地带模式选择页" if mode_select else "特勤处制造总览"
            raise RuntimeError(f"请先打开本地游戏，进入{page}，再将其他程序切到前台。")
        game = NativeClient(hwnd)
        try:
            if win32ts.ProcessIdToSessionId(game.pid) != win32ts.ProcessIdToSessionId(win32api.GetCurrentProcessId()):
                raise RuntimeError("本地游戏与诊断程序必须在同一个 Windows 会话中。")
            game.require_background()
            if mode_select:
                controller = Win32Controller(hwnd, MaaWin32ScreencapMethodEnum.PrintWindow,
                                             MaaWin32InputMethodEnum.PostMessage, MaaWin32InputMethodEnum.PostMessage)
            else:
                controller = NativeBackgroundController(game)
            if not controller.set_screenshot_target_short_side(720) or not controller.post_connection().wait().succeeded:
                game.require_background()
                raise RuntimeError("无法连接本地后台窗口。")
            resource = Resource()
            if not resource.post_bundle(_RESOURCE_DIR).wait().succeeded:
                raise RuntimeError("加载特勤处 OCR 资源失败。")
            tasker = Tasker()
            if not tasker.bind(resource, controller):
                raise RuntimeError("绑定后台识别器失败。")
            if mode_select:
                from agent.native_mode_probe import check_mode_select
                return check_mode_select(game, resource, tasker, controller, read_only)
            regions = {}
            for label, name in _LABELS + _READY_HINTS:
                node = resource.get_node_object(name)
                if not node or not isinstance(node.recognition.param, JOCR):
                    raise RuntimeError("缺少特勤处导航识别资源。")
                regions[label] = node.recognition.param.roi

            def read_page():
                capture = controller.post_screencap().wait()
                game.require_background()
                if not capture.succeeded:
                    raise RuntimeError("未能获取后台画面。")
                frame = capture.get()
                if frame is None or frame.shape[:2] != (720, 1280):
                    raise RuntimeError("诊断需要 16:9 游戏客户区，请调整窗口后重试。")
                for label, _ in _LABELS:
                    point = _locate(tasker, frame, label, regions[label])
                    if point is not None:
                        game.require_background()
                        return label, point
                if all(_locate(tasker, frame, label, regions[label]) for label, _ in _READY_HINTS):
                    game.require_background()
                    return _READY_ROOM, None
                return None, None

            result = _check_navigation(read_page, controller, read_only)
            game.require_background()
            return result
        finally:
            game.release()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="从其他程序前台验证已打开的本地游戏窗口。")
    parser.add_argument("--read-only", action="store_true", help="仅验证后台截图和当前页面识别")
    parser.add_argument("--mode-select", action="store_true", help="在烽火地带模式选择页检测普通 Maa PostMessage，观察到确认页或备战页即结束")
    args = parser.parse_args(argv)
    try:
        print(probe_native_background(read_only=args.read_only, mode_select=args.mode_select))
    except (RuntimeError, OSError, pywintypes.error) as exc:
        print(f"本地后台诊断未通过。{exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
