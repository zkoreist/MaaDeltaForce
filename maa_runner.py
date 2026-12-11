from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import json
import re
import signal
import subprocess
import sys
import time
import urllib.request
from contextlib import ExitStack
from functools import partial
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
from maa.controller import (
    CustomController,
    MaaWin32InputMethodEnum,
    MaaWin32ScreencapMethodEnum,
    Win32Controller,
)
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit

from agent.accounts import (
    AccountPaths, AccountRunExit, DEFAULT_ACCOUNT_SLOT, MAX_ACCOUNT_SLOTS, MAX_REBIND_RETRIES,
    REBIND_RETRY_DELAY, ROTATION_PLAN_PREFIX,
)
from agent.runner_stop import gui_stop_check
from agent.actions import NATIVE_ENTRY_OVERRIDE, ROTATION_LOGIN_OVERRIDE, BlackSiteCraftOrchestrator, BlackSiteFetchProfitsAction
from cdp_controller import CdpCloudController
from launch_cloud_shell import cloud_shell_window_title


PROJECT_ROOT = Path(__file__).resolve().parent
RESOURCE_DIR = PROJECT_ROOT / "resource"

AUTO_LAUNCH_TASKS = {
    "CloudStartEntry",
    "EnterBlackSiteEntry",
    "BlackSiteAutoCraftEntry",
    "BlackSiteCraftLoopEntry",
    "BlackSiteProfitCraftEntry",
    "BlackSiteProfitLoopEntry",
}
SINGLE_CRAFT_TASKS = {"BlackSiteAutoCraftEntry", "BlackSiteProfitCraftEntry"}
LOOP_CRAFT_TASKS = {"BlackSiteCraftLoopEntry", "BlackSiteProfitLoopEntry"}
CLOUD_SHELL_CLASS = "MaaEnd.CloudShell"
CLOUD_SHELL_CLASS_REGEX = rf"^{re.escape(CLOUD_SHELL_CLASS)}$"


class WindowNotFoundError(RuntimeError):
    pass


class StaticImageController(CustomController):
    """离线测试用控制器：用本地静态截图验证 MaaFramework Pipeline 与 PP-OCRv6。"""

    def __init__(self, image_path: Path) -> None:
        super().__init__()
        if not image_path.is_file():
            raise FileNotFoundError(f"无法读取测试图片: {image_path}")
        with Image.open(image_path) as pil_img:
            rgb = np.asarray(pil_img.convert("RGB"), dtype=np.uint8)
        self._img = np.ascontiguousarray(rgb[:, :, ::-1])

    def connect(self) -> bool:
        return True

    def request_uuid(self) -> str:
        return "static-image-test"

    def screencap(self) -> np.ndarray:
        return self._img.copy()

    def click(self, x: int, y: int) -> bool:
        print(f"[StaticImageController] click({x}, {y})")
        return True

    def touch_down(self, contact: int, x: int, y: int, pressure: int) -> bool:
        print(f"[StaticImageController] touch_down({contact}, {x}, {y})")
        return True

    def touch_move(self, contact: int, x: int, y: int, pressure: int) -> bool:
        return True

    def touch_up(self, contact: int) -> bool:
        return True

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int) -> bool:
        print(f"[StaticImageController] swipe({x1},{y1} -> {x2},{y2}, {duration}ms)")
        return True

    def key_down(self, keycode: int) -> bool:
        print(f"[StaticImageController] key_down({keycode})")
        return True

    def key_up(self, keycode: int) -> bool:
        return True

    def click_key(self, keycode: int) -> bool:
        print(f"[StaticImageController] click_key({keycode})")
        return True

    def input_text(self, text: str) -> bool:
        print(f"[StaticImageController] input_text({text!r})")
        return True

    def scroll(self, dx: int, dy: int) -> bool:
        print(f"[StaticImageController] scroll({dx}, {dy})")
        return True

    def start_app(self, intent: str) -> bool:
        return True

    def stop_app(self, intent: str) -> bool:
        return True


def find_target_hwnd(class_regex: str, window_regex: str) -> tuple[int, str, str]:
    cls_pat = re.compile(class_regex)
    win_pat = re.compile(window_regex)
    windows = Toolkit.find_desktop_windows()
    for w in windows:
        if cls_pat.search(w.class_name) and win_pat.search(w.window_name):
            return w.hwnd, w.class_name, w.window_name
    if "UnrealWindow" in class_regex:
        hint = "请先启动《三角洲行动》本地客户端后再重试。"
    else:
        hint = "请先在 GUI 中点击「启动云游戏外壳」，或运行 scripts/launch_start_cloud.bat。"
    raise WindowNotFoundError(
        f"未找到目标窗口 (class_regex={class_regex!r}, window_regex={window_regex!r})。\n{hint}"
    )


def cloud_shell_window_regex(env_name: str, account_slot: int = DEFAULT_ACCOUNT_SLOT) -> str:
    return rf"^{re.escape(cloud_shell_window_title(env_name, account_slot))}$"


def _account_cloud_window(account_slot: int, *, exclusive: bool) -> tuple[int, str, str] | None:
    title = cloud_shell_window_title("prod", account_slot)
    windows = [w for w in Toolkit.find_desktop_windows() if w.class_name == CLOUD_SHELL_CLASS]
    matching = [w for w in windows if w.window_name == title]
    if len(matching) > 1:
        raise RuntimeError(f"账号槽位 {account_slot} 有多个外壳窗口，无法确认要操作的窗口")
    if exclusive:
        other_titles = {
            cloud_shell_window_title("prod", slot)
            for slot in range(1, MAX_ACCOUNT_SLOTS + 1)
            if slot != account_slot
        }
        if any(w.window_name in other_titles for w in windows):
            raise RuntimeError("另一个账号的云游戏外壳仍在打开，请先退出该账号的云游戏并关闭外壳")
    if matching:
        window = matching[0]
        return int(window.hwnd), window.class_name, window.window_name
    return None


def _is_hwnd_alive(hwnd: int) -> bool:
    return bool(hwnd and ctypes.windll.user32.IsWindow(wintypes.HWND(int(hwnd))))


def close_cloud_shell_windows(
    env_name: str, timeout_sec: float = 5.0, *, account_slot: int = DEFAULT_ACCOUNT_SLOT
) -> int:
    """仅关闭当前环境对应的 DeltaForce CloudShell 外壳窗口（绝不误杀其他 MaaEnd/异环境窗口）。"""
    cls_pat = re.compile(CLOUD_SHELL_CLASS_REGEX)
    win_pat = re.compile(cloud_shell_window_regex(env_name, account_slot))
    matched_hwnds: list[int] = []
    for w in Toolkit.find_desktop_windows():
        if cls_pat.search(w.class_name) and win_pat.search(w.window_name):
            matched_hwnds.append(int(w.hwnd))

    if not matched_hwnds:
        return 0

    user32 = ctypes.windll.user32
    wm_close = 0x0010
    pids: set[int] = set()
    for hwnd in matched_hwnds:
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        if pid.value:
            pids.add(int(pid.value))
        user32.PostMessageW(wintypes.HWND(hwnd), wm_close, 0, 0)

    deadline = time.time() + max(1.0, float(timeout_sec))
    while time.time() < deadline:
        if not any(_is_hwnd_alive(h) for h in matched_hwnds):
            return len(matched_hwnds)
        time.sleep(0.2)

    # 若窗口未能通过 WM_CLOSE 及时退出，仅按对应 PID 精确结束进程
    still_alive = [h for h in matched_hwnds if _is_hwnd_alive(h)]
    if still_alive and pids:
        kernel32 = ctypes.windll.kernel32
        process_terminate = 0x0001
        for pid_val in pids:
            handle = kernel32.OpenProcess(process_terminate, False, int(pid_val))
            if handle:
                try:
                    kernel32.TerminateProcess(handle, 0)
                finally:
                    kernel32.CloseHandle(handle)
        time.sleep(0.5)

    return len(matched_hwnds)


def _finish_account_task(
    account_slot: int,
    hwnd: int,
    orchestrator: BlackSiteCraftOrchestrator,
    *,
    close_only: bool,
) -> AccountRunExit:
    status = orchestrator.last_cycle_status
    if not orchestrator.last_exit_confirmed:
        print(f"[Runner] 账号槽位 {account_slot} 未确认退出 START 云游戏，已暂停账号轮换。")
        return AccountRunExit.UNSAFE_TO_SWITCH

    window = _account_cloud_window(account_slot, exclusive=False)
    if window is not None and window[0] != hwnd:
        raise RuntimeError(f"账号槽位 {account_slot} 的云游戏外壳已更换，无法确认新窗口状态")
    if window is not None:
        ctypes.windll.user32.PostMessageW(wintypes.HWND(hwnd), 0x0010, 0, 0)  # WM_CLOSE
        deadline = time.monotonic() + 5.0
        while _is_hwnd_alive(hwnd) and time.monotonic() < deadline:
            time.sleep(0.2)
    if _is_hwnd_alive(hwnd) or _account_cloud_window(account_slot, exclusive=False) is not None:
        raise RuntimeError(f"无法确认账号槽位 {account_slot} 的云游戏外壳已关闭")
    return AccountRunExit.FINISHED if close_only else status


def _cdp_page_ready(port: int) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        raw = opener.open(f"http://127.0.0.1:{port}/json/list", timeout=1.5).read().decode("utf-8")
        targets = json.loads(raw)
        return any(t.get("type") == "page" and t.get("webSocketDebuggerUrl") for t in targets)
    except Exception:
        return False


def _launch_cloud_shell_process(
    env_name: str, debug_port: int | None = None, *, account_slot: int = DEFAULT_ACCOUNT_SLOT
) -> None:
    cmd = [
        sys.executable,
        "-X",
        "utf8",
        str(PROJECT_ROOT / "launch_cloud_shell.py"),
        "--env",
        env_name,
    ]
    if account_slot != DEFAULT_ACCOUNT_SLOT:
        cmd.extend(["--account-slot", str(account_slot)])
    if debug_port is not None:
        cmd.extend(["--debug-port", str(debug_port)])
    subprocess.Popen(
        cmd,
        cwd=str(PROJECT_ROOT),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _check_cloud_shell_black_border(controller: Any) -> None:
    """检测高 DPI 缩放错位导致的右下大面积黑边（画面缩在左上 2/3），命中时立即提示用户处理。"""
    try:
        img = controller.post_screencap().wait().get()
        if img is None or getattr(img, "ndim", 0) != 3:
            return
        h, w = img.shape[:2]
        if h < 200 or w < 300:
            return
        tl_mean = float(img[: int(h * 0.55), : int(w * 0.55)].mean())
        right_mean = float(img[:, int(w * 0.78) :].mean())
        bottom_mean = float(img[int(h * 0.78) :, :].mean())
        if tl_mean > 15.0 and right_mean < 3.0 and bottom_mean < 3.0:
            print(
                f"[Runner] ⚠️ 检测到云游戏画面右下角存在大面积纯黑边（分辨率 {w}x{h}，"
                "疑似 Windows 高 DPI 缩放错位导致识别区域偏移）。请关闭并重新打开云游戏外壳；"
                "若仍出现，请右键 cloud-shell\\maaend-cloud.exe → 属性 → 兼容性 → 更改高 DPI 设置 → 勾选「替代高 DPI 缩放行为：应用程序」。"
            )
    except Exception:
        pass


def _connect_controller_with_checks(args: argparse.Namespace, *, native_hwnd: int | None = None,
                                    background_client=None) -> tuple[Any, int]:
    ctrl_obj, hwnd = create_controller(args, native_hwnd=native_hwnd, background_client=background_client)
    if not ctrl_obj.post_connection().wait().succeeded:
        if background_client is not None:
            background_client.require_background()
        raise RuntimeError("控制器连接失败")
    ctrl_mode = args.controller or ("cdp" if args.env == "dev" else "cloud")
    if ctrl_mode == "cloud" and not args.test_image:
        _check_cloud_shell_black_border(ctrl_obj)
    return ctrl_obj, hwnd


def create_controller(args: argparse.Namespace, *, native_hwnd: int | None = None, background_client=None) -> tuple[Any, int]:
    if getattr(args, "native_background", False):
        from agent.native_background_controller import NativeBackgroundController

        if args.controller != "native" or background_client is None:
            raise RuntimeError("本地后台控制器需要先绑定本轮启动且已核验进程的游戏窗口")
        ctrl = NativeBackgroundController(background_client)
        if not ctrl.set_screenshot_target_short_side(720):
            raise RuntimeError("本地后台控制器无法启用 720p 识别坐标")
        print("[Runner] 使用本地后台窗口截图与定向键鼠消息")
        return ctrl, background_client.hwnd
    if args.test_image:
        ctrl = StaticImageController(Path(args.test_image).resolve())
        ctrl.set_screenshot_target_short_side(720)
        return ctrl, 0

    ctrl_mode = args.controller or ("cdp" if args.env == "dev" else "cloud")
    hwnd = 0
    should_auto_launch = (
        args.task in AUTO_LAUNCH_TASKS
        and not args.dry_run
        and not getattr(args, "no_auto_launch", False)
    )

    if ctrl_mode == "cdp":
        if not _cdp_page_ready(args.cdp_port) and should_auto_launch:
            print(f"[Runner][{args.env.upper()}] 未检测到 CDP 云游戏外壳 (127.0.0.1:{args.cdp_port})，正在自动启动 (1280x720)...")
            _launch_cloud_shell_process(args.env, debug_port=args.cdp_port)
            deadline = time.time() + 25.0
            while time.time() < deadline:
                if _cdp_page_ready(args.cdp_port):
                    break
                time.sleep(0.5)
            time.sleep(3.0)
        print(f"[Runner][{args.env.upper()}] 使用 CDP 控制器连接 127.0.0.1:{args.cdp_port}")
        ctrl = CdpCloudController(host="127.0.0.1", port=args.cdp_port)
    elif ctrl_mode == "cloud":
        strict = args.finish_and_close or args.close_existing_shell
        win_regex = cloud_shell_window_regex(args.env, args.account_slot)

        def find_cloud_window() -> tuple[int, str, str]:
            if strict:
                window = _account_cloud_window(args.account_slot, exclusive=args.finish_and_close)
                if window is None:
                    raise WindowNotFoundError(f"未找到账号槽位 {args.account_slot} 的云游戏外壳窗口")
                return window
            return find_target_hwnd(CLOUD_SHELL_CLASS_REGEX, win_regex)

        try:
            hwnd, cls, title = find_cloud_window()
        except WindowNotFoundError:
            if not should_auto_launch:
                raise
            print(f"[Runner][{args.env.upper()}] 未检测到云游戏外壳窗口，正在自动启动 (1280x720)...")
            _launch_cloud_shell_process(args.env, account_slot=args.account_slot)
            deadline = time.time() + 25.0
            while time.time() < deadline:
                try:
                    hwnd, cls, title = find_cloud_window()
                    break
                except WindowNotFoundError:
                    time.sleep(0.5)
            if not hwnd:
                raise RuntimeError("自动启动云游戏外壳超时，请检查 cloud-shell/maaend-cloud.exe 是否正常运行。")
            print(f"[Runner][{args.env.upper()}] 云游戏外壳已启动，等待页面加载...")
            time.sleep(3.0)
        print(f"[Runner][{args.env.upper()}] 已匹配云游戏外壳窗口: HWND={hwnd}, class={cls!r}, title={title!r}")
        ctrl = Win32Controller(
            hWnd=hwnd,
            screencap_method=MaaWin32ScreencapMethodEnum.PrintWindow,
            mouse_method=MaaWin32InputMethodEnum.PostMessage,
            keyboard_method=MaaWin32InputMethodEnum.PostMessage,
        )
    else:
        hwnd = native_hwnd or find_target_hwnd(r"^UnrealWindow$", r"三角洲行动")[0]
        print(f"[Runner][{args.env.upper()}] 已匹配本地游戏窗口: HWND={hwnd}")
        ctrl = Win32Controller(
            hWnd=hwnd,
            screencap_method=MaaWin32ScreencapMethodEnum.DXGI_DesktopDup_Window,
            mouse_method=MaaWin32InputMethodEnum.Seize,
            keyboard_method=MaaWin32InputMethodEnum.Seize,
        )

    ctrl.set_screenshot_target_short_side(720)
    return ctrl, hwnd


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="DeltaForceMaa (MaaFramework) 命令行运行器（支持 prod / dev 隔离）")
    parser.add_argument(
        "--env",
        choices=["prod", "dev"],
        default="prod",
        help="运行环境：prod=生产(Win32后台 + debug/prod), dev=开发(默认CDP 9229 + debug/dev + save_draw)",
    )
    parser.add_argument(
        "--controller",
        choices=["cloud", "cdp", "native"],
        default=None,
        help="控制器类型（留空则 prod 默认 cloud，dev 默认 cdp）",
    )
    parser.add_argument(
        "--account-slot", type=int, choices=range(1, MAX_ACCOUNT_SLOTS + 1), default=DEFAULT_ACCOUNT_SLOT,
        help="生产环境 QQ 账号槽位（默认: 1）",
    )
    shell_mode = parser.add_mutually_exclusive_group()
    shell_mode.add_argument("--finish-and-close", action="store_true", help="轮换任务完成后退出对应的本地游戏或云游戏外壳")
    shell_mode.add_argument("--close-existing-shell", action="store_true", help="确认已打开外壳的云游戏已退出后关闭外壳")
    parser.add_argument(
        "--rotation-loop-step", type=int, choices=range(3), metavar="NAV_RETRIES",
        help="多账号循环专用：沿用该账号的连续导航重试次数，回报下一次唤醒时间",
    )
    parser.add_argument("--rotation-peer-due-at", type=float, help="其他轮换账号的最早唤醒时间戳")
    parser.add_argument("--native-sleep-between-visits", action="store_true",
                        help="本地空闲收菜：每轮完成后退出游戏，将下次到期时间交给桌面调度器")
    parser.add_argument("--native-background", action="store_true",
                        help="本地后台收菜：在已解锁桌面使用游戏窗口后台截图与定向输入")
    parser.add_argument("--native-foreground-entry", action="store_true",
                        help="本地后台轮换时，允许在桌面空闲时临时使用前台进入制造总览")
    parser.add_argument("--cdp-port", type=int, default=9229, help="CDP 调试端口 (默认: 9229)")
    parser.add_argument(
        "--task",
        default="BlackSiteAutoCraftEntry",
        help=(
            "要执行的 Pipeline 入口节点 (默认: BlackSiteAutoCraftEntry；"
            "可选 CloudStartEntry / EnterBlackSiteEntry / BlackSiteFetchProfitsEntry / "
            "BlackSiteProfitCraftEntry / BlackSiteProfitLoopEntry / BlackSiteCraftLoopEntry)"
        ),
    )
    parser.add_argument("--profit", action="store_true", help="开启联机每小时最高利润方案（自动拉取 moligod 实时行情）")
    parser.add_argument("--level", default="all", help="联机收益折算的制造台等级: all / 1 / 2 / 3 (默认: all)")
    parser.add_argument("--sync-user-config", action="store_true", help="配合 BlackSiteFetchProfitsEntry 将 Top1 同步写入 user_config.yaml")
    parser.add_argument("--dry-run", action="store_true", help="仅识别状态，不执行点击与制造")
    parser.add_argument("--loop", action="store_true", help="持续循环挂机模式（含后台保活）")
    parser.add_argument("--keepalive", type=int, default=180, help="云游戏保活间隔秒数 (默认: 180)")
    parser.add_argument("--no-auto-exit", action="store_true", help="循环等待期间不自动退出云游戏（保持在线保活）")
    parser.add_argument("--no-auto-launch", action="store_true", help="未检测到云游戏外壳时不自动拉起浏览器")
    parser.add_argument("--save-draw", action="store_true", help="强制开启 MaaFramework 识别可视化调试图")
    parser.add_argument("--no-save-draw", action="store_true", help="强制关闭识别可视化调试图")
    parser.add_argument("--test-image", default="", help="使用本地静态截图离线验证 Pipeline 与 OCR")
    args = parser.parse_args()
    strict = args.finish_and_close or args.close_existing_shell
    if args.rotation_loop_step is not None and not args.finish_and_close:
        parser.error("--rotation-loop-step 需要 --finish-and-close")
    if args.rotation_peer_due_at is not None and args.rotation_loop_step is None:
        parser.error("--rotation-peer-due-at 需要 --rotation-loop-step")
    prod_cloud = args.env == "prod" and args.controller in (None, "cloud")
    native_rotation = args.env == "prod" and args.controller == "native" and args.finish_and_close
    if args.native_background and not native_rotation:
        parser.error("--native-background 仅用于 prod native 的 --finish-and-close")
    if args.native_foreground_entry and not args.native_background:
        parser.error("--native-foreground-entry 需要 --native-background")
    if args.native_sleep_between_visits and not (native_rotation and args.rotation_loop_step is not None):
        parser.error("--native-sleep-between-visits 仅用于 prod native 的 --finish-and-close 和 --rotation-loop-step")
    if (args.account_slot != DEFAULT_ACCOUNT_SLOT or strict) and not (prod_cloud or native_rotation):
        parser.error("额外账号须使用 prod 云游戏，或使用 prod native 的 --finish-and-close 本地账号轮换")
    if strict and (
        args.task not in SINGLE_CRAFT_TASKS or args.loop or args.dry_run or args.test_image or args.no_auto_exit
    ):
        parser.error("账号轮换需要可确认退出的实机单次收菜任务")
    if args.close_existing_shell:
        args.no_auto_launch = True

    try:
        return _run_task(args)
    except Exception as exc:
        if not strict:
            raise
        print(f"[Runner] 账号槽位 {args.account_slot} 无法完成安全检查，已暂停账号轮换：{exc}")
        return AccountRunExit.UNSAFE_TO_SWITCH


def _run_task(args: argparse.Namespace) -> int:
    with ExitStack() as resources:
        return _run_task_with_resources(args, resources)


def _run_task_with_resources(args: argparse.Namespace, resources: ExitStack) -> int:
    account = AccountPaths(args.account_slot)
    strict = args.finish_and_close or args.close_existing_shell
    gui_stop = gui_stop_check() if args.native_foreground_entry else None
    signalled = False

    def should_stop() -> bool:
        return signalled or (gui_stop is not None and gui_stop())

    def _on_stop_signal(_signum: int, _frame: Any) -> None:
        nonlocal signalled
        signalled = True

    for sig_name in ("SIGINT", "SIGTERM"):
        sig_obj = getattr(signal, sig_name, None)
        if sig_obj is not None:
            try:
                signal.signal(sig_obj, _on_stop_signal)
            except (OSError, ValueError):
                pass

    log_dir = PROJECT_ROOT / "debug" / args.env
    log_dir.mkdir(parents=True, exist_ok=True)

    try:
        Toolkit.init_option(str(PROJECT_ROOT))
    except (FileNotFoundError, OSError) as exc:
        toolkit_dll = PROJECT_ROOT / "runtime" / "Lib" / "site-packages" / "maa" / "bin" / "MaaToolkit.dll"
        if (PROJECT_ROOT / "runtime").is_dir() and not toolkit_dll.is_file():
            print(
                "[Runner] ❌ 缺失核心组件 MaaToolkit.dll，可能已被杀毒软件（Windows Defender / 360 / 火绒等）误隔离。"
                "请将本程序目录加入杀软信任区后重新解压或安装。"
            )
        else:
            print(
                f"[Runner] ❌ 加载底层核心组件失败（{exc}）：通常为系统缺少或版本过旧的 "
                "Microsoft Visual C++ 2015-2022 (x64) 运行库所致，"
                "请安装 https://aka.ms/vs/17/release/vc_redist.x64.exe 后重启软件重试。"
            )
        return AccountRunExit.UNSAFE_TO_SWITCH if strict else 1
    if args.close_existing_shell and _account_cloud_window(account.slot, exclusive=False) is None:
        return AccountRunExit.FINISHED
    if not args.close_existing_shell:
        account.ensure_user_config()
    Tasker.set_log_dir(str(log_dir))
    save_draw = (args.env == "dev" or args.save_draw) and not args.no_save_draw
    if strict and args.controller == "native":
        save_draw = False
    Tasker.set_save_draw(save_draw)
    # 轮换中的登录和验证页面可能显示二维码，避免进入自动诊断截图。
    Tasker.set_save_on_error(not strict)

    orchestrator = BlackSiteCraftOrchestrator(account)
    native_client = None
    visit_guard = None
    resource = Resource()
    resource.register_custom_action("BlackSiteFetchProfitsAction", BlackSiteFetchProfitsAction(account))
    resource.register_custom_action("BlackSiteCraftOrchestrator", orchestrator)

    print(f"[Runner][{args.env.upper()}] 日志目录: {log_dir} | save_draw={save_draw}")
    print(f"[Runner][{args.env.upper()}] 加载资源包: {RESOURCE_DIR}")
    if not resource.post_bundle(str(RESOURCE_DIR)).wait().succeeded:
        raise RuntimeError(f"加载资源包失败: {RESOURCE_DIR}")
    print(f"[Runner][{args.env.upper()}] 资源加载完成，已加载节点数: {len(resource.node_list)}")

    if strict and args.controller == "native":
        from agent.native_client import NativeClient, exclusive_native_rotation, game_process_running, game_window, require_stopped_game
        from agent.native_launcher import launch_native_profile, load_native_profile

        resources.enter_context(exclusive_native_rotation())
        profile = load_native_profile(account.slot, root=PROJECT_ROOT)
        if args.native_background or args.native_sleep_between_visits:
            from agent.native_power import desktop_ready, keep_awake_for_visit, visit_can_start

            if game_process_running():
                print("[Runner] 本会话已有游戏进程，将在游戏退出后重新检查")
                return AccountRunExit.DESKTOP_UNAVAILABLE
            if args.native_background and not desktop_ready():
                print("[Runner] 桌面已锁定或断开，解锁后可进行本地后台收菜")
                return AccountRunExit.DESKTOP_UNAVAILABLE
            if not args.native_background and not visit_can_start():
                print("[Runner] 桌面尚未空闲或已锁定，将在桌面可用时重新检查")
                return AccountRunExit.DESKTOP_UNAVAILABLE
            if args.native_sleep_between_visits:
                resources.enter_context(keep_awake_for_visit())
            if args.native_background:
                from agent.native_focus import LaunchFocus

                launch_focus = LaunchFocus()
                def checked_game_window():
                    if should_stop():
                        raise RuntimeError("已请求停止本轮启动")
                    return game_window()

                if args.native_foreground_entry and any(s.wegame_avatar for s in profile.steps):
                    from agent.native_foreground_entry import ForegroundEntryBusy
                    from agent.wegame_menu_worker import replay_menu_isolated

                    try:
                        hwnd = launch_native_profile(
                            profile, checked_game_window, background=True, focus=launch_focus,
                            menu_fallback=partial(replay_menu_isolated, profile.launcher, should_stop))
                    except ForegroundEntryBusy:
                        require_stopped_game()
                        print("[Runner] WeGame 切号需要前台协助，将在桌面空闲后重新检查", flush=True)
                        return AccountRunExit.DESKTOP_UNAVAILABLE
                else:
                    hwnd = launch_native_profile(profile, checked_game_window if args.native_foreground_entry else game_window,
                                                 background=True, focus=launch_focus)
            else:
                hwnd = launch_native_profile(profile, game_window, shared_desktop=True)
        else:
            require_stopped_game()
            hwnd = launch_native_profile(profile, game_window)
        native_client = NativeClient(hwnd)
        resources.callback(native_client.release)
        orchestrator.native_uid = profile.uid
        if args.native_background:
            native_client.wait_for_background(launch_focus)
            native_client.fit_background_window(resource, cancelled=should_stop)
            visit_guard = native_client.require_background
        elif args.native_sleep_between_visits:
            native_client.wait_for_foreground()
            visit_guard = native_client.require_foreground
        if visit_guard:
            orchestrator.before_native_input = visit_guard

    if args.native_foreground_entry:
        from agent.native_foreground_entry import ForegroundEntryBusy, enter_native_craft_overview
        from agent.native_power import can_borrow_foreground

        waiting_for_entry = False
        attempted_background = set()
        attempted_foreground = set()
        while not should_stop():
            try:
                enter_native_craft_overview(native_client, resource, cancelled=should_stop,
                                            attempted_background=attempted_background,
                                            attempted_foreground=attempted_foreground)
                break
            except ForegroundEntryBusy:
                if not waiting_for_entry:
                    print("[Runner] 需要前台进场，等待当前桌面空闲。游戏和账号槽位已保留。", flush=True)
                    waiting_for_entry = True
                # A load screen or the user may take the game to the overview
                # before the desktop is idle. Recheck it periodically without input.
                check_page_at = time.monotonic() + 30
                while not should_stop():
                    time.sleep(2)
                    native_client.check_window()
                    if can_borrow_foreground() or (time.monotonic() >= check_page_at and desktop_ready()):
                        break
        if should_stop():
            return AccountRunExit.UNSAFE_TO_SWITCH

    def _connect_and_bind(tasker_obj: Tasker, *, max_attempts: int = 1) -> tuple[Any, int]:
        last_exc: Exception | None = None
        for attempt in range(1, max(1, int(max_attempts)) + 1):
            try:
                if args.native_background:
                    native_client.require_background()
                    ctrl_obj, hwnd = _connect_controller_with_checks(args, background_client=native_client)
                elif native_client is None:
                    ctrl_obj, hwnd = _connect_controller_with_checks(args)
                else:
                    native_client.check_window()
                    ctrl_obj, hwnd = _connect_controller_with_checks(args, native_hwnd=native_client.hwnd)
                if not tasker_obj.bind(resource, ctrl_obj):
                    raise RuntimeError("Tasker 绑定 Resource/Controller 失败")
                return ctrl_obj, hwnd
            except Exception as exc:
                last_exc = exc
                if attempt >= max_attempts or should_stop():
                    raise
                print(
                    f"[Runner][{args.env.upper()}] ⚠️ 重连外壳失败（第 {attempt}/{max_attempts} 次）: {exc}，5 秒后重试..."
                )
                close_cloud_shell_windows(args.env, account_slot=account.slot)
                for _ in range(5):
                    if should_stop():
                        raise
                    time.sleep(1)
        raise last_exc or RuntimeError("控制器连接失败")

    tasker = Tasker()
    controller, hwnd = _connect_and_bind(tasker)

    ctrl_mode = args.controller or ("cdp" if args.env == "dev" else "cloud")
    is_craft_task = args.task in SINGLE_CRAFT_TASKS or args.task in LOOP_CRAFT_TASKS
    use_profit = bool(args.profit or args.task in ("BlackSiteProfitCraftEntry", "BlackSiteProfitLoopEntry"))
    is_loop = args.loop or args.task in LOOP_CRAFT_TASKS
    runner_managed_cloud_loop = (
        is_craft_task
        and is_loop
        and not args.dry_run
        and not args.test_image
        and ctrl_mode in ("cloud", "cdp")
    )

    def _build_override(cycle_idx: int) -> dict[str, Any]:
        override: dict[str, Any] = dict(NATIVE_ENTRY_OVERRIDE) if ctrl_mode == "native" else {}
        if args.task == "BlackSiteFetchProfitsEntry":
            override[args.task] = {
                "custom_action_param": {
                    "level": args.level,
                    "top_n": 5,
                    "min_hourly_profit": 0,
                    "sync_user_config": bool(args.sync_user_config),
                }
            }
        elif is_craft_task:
            cap_param: dict[str, Any] = {
                "dry_run": bool(args.dry_run or bool(args.test_image)),
                "loop": is_loop and not args.dry_run and not args.test_image,
                "use_profit_plan": use_profit,
                "refresh_profit": use_profit,
                "profit_level": args.level,
                "profit_top_n": 5,
                "profit_min_hourly": 0,
                "keepalive_interval": int(args.keepalive),
                "cycle_idx": int(cycle_idx),
                "runner_handles_shell_sleep": runner_managed_cloud_loop,
            }
            if args.no_auto_exit or (ctrl_mode == "native" and native_client is None):
                cap_param["auto_exit_cloud_on_wait"] = False
            if strict:
                cap_param["finish_and_close"] = args.finish_and_close
                cap_param["close_existing_shell"] = args.close_existing_shell
                if args.rotation_loop_step is not None:
                    cap_param["rotation_nav_retries"] = args.rotation_loop_step
                    cap_param["rotation_peer_due_at"] = args.rotation_peer_due_at
                if native_client is not None:
                    cap_param["native_rotation"] = True
                    if args.native_background:
                        cap_param["native_background"] = True
                    if args.native_sleep_between_visits:
                        cap_param["native_sleep_between_visits"] = True
                else:
                    override.update(ROTATION_LOGIN_OVERRIDE)
            override[args.task] = {"custom_action_param": cap_param}
        return override

    cycle_idx = 0
    consecutive_rebinds = 0

    while not should_stop():
        pipeline_override = _build_override(cycle_idx)
        orchestrator.last_sleep_request = None
        if native_client is not None:
            native_client.check_window()
            if visit_guard:
                visit_guard()
        elif strict:
            window = _account_cloud_window(account.slot, exclusive=args.finish_and_close)
            if window is None or window[0] != hwnd:
                raise RuntimeError("绑定的云游戏外壳已关闭或更换")
        print(f"[Runner][{args.env.upper()}] 开始执行任务: {args.task} (override={pipeline_override})")
        job = tasker.post_task(args.task, pipeline_override)
        if strict:
            while not should_stop():
                status = job.status
                if status.done:
                    break
                if visit_guard:
                    try:
                        visit_guard()
                    except RuntimeError:
                        tasker.post_stop().wait()
                        raise
                if not status.pending and not status.running:
                    raise RuntimeError("MaaFramework 未成功提交任务")
                time.sleep(0.2)
            if should_stop():
                tasker.post_stop().wait()
                return AccountRunExit.UNSAFE_TO_SWITCH
            if native_client is not None:
                if orchestrator.last_cycle_status == AccountRunExit.UNSAFE_TO_SWITCH:
                    return AccountRunExit.UNSAFE_TO_SWITCH
                if not native_client.exited(0):
                    native_client.check_session_before_exit(tasker)
                if should_stop():
                    return AccountRunExit.UNSAFE_TO_SWITCH
                if args.native_background:
                    native_client.require_background()
                    native_client.finish(tasker, background=True)
                elif args.native_sleep_between_visits:
                    native_client.finish(tasker, shared_desktop=True)
                else:
                    native_client.finish(tasker)
                result = orchestrator.last_cycle_status
                if not job.succeeded and result in (AccountRunExit.FINISHED, AccountRunExit.PARTIAL):
                    result = AccountRunExit.FAILED
            else:
                result = _finish_account_task(account.slot, hwnd, orchestrator, close_only=args.close_existing_shell)
            if result in (AccountRunExit.FINISHED, AccountRunExit.PARTIAL) and orchestrator.last_sleep_request:
                print(ROTATION_PLAN_PREFIX + json.dumps(orchestrator.last_sleep_request), flush=True)
            return result

        detail = job.wait().get()
        req = orchestrator.last_sleep_request if runner_managed_cloud_loop else None
        if not req:
            print(
                f"[Runner][{args.env.upper()}] 任务结束: succeeded={job.succeeded}, "
                f"task_id={getattr(detail, 'task_id', None)}"
            )
            return 0 if job.succeeded else 1

        action = req.get("action")
        cycle_idx = int(req.get("cycle_idx", cycle_idx))

        if action == "close_shell_and_sleep":
            consecutive_rebinds = 0
            sleep_sec = max(1, int(req.get("sleep_sec", 60)))
            lead_sec = int(req.get("wake_lead", 150))
            closed = close_cloud_shell_windows(args.env, account_slot=account.slot)
            wake_at = datetime.now() + timedelta(seconds=sleep_sec)
            h, rem = divmod(sleep_sec, 3600)
            m, s = divmod(rem, 60)
            if closed > 0:
                print(
                    f"[MaaCraft] 已退出云游戏并关闭外壳省时长，休眠 {h}:{m:02d}:{s:02d} "
                    f"（预计 {wake_at.strftime('%H:%M:%S')} 提前 {lead_sec}s 自动唤醒外壳并收菜）"
                )
            else:
                print(
                    f"[MaaCraft] 已退出云游戏省时长，休眠 {h}:{m:02d}:{s:02d} "
                    f"（预计 {wake_at.strftime('%H:%M:%S')} 提前 {lead_sec}s 自动唤醒外壳并收菜）"
                )
            for _ in range(sleep_sec):
                if should_stop():
                    print("[Runner] 休眠期间收到停止信号，退出循环")
                    return 0
                time.sleep(1)

            if should_stop():
                return 0
            print(f"[Runner][{args.env.upper()}] 休眠结束，正在自动唤醒云游戏外壳并重连...")
            controller, hwnd = _connect_and_bind(tasker, max_attempts=3)
            continue

        if action == "close_shell_and_stop":
            reason = str(req.get("reason") or "触发账号安全验证")
            close_cloud_shell_windows(args.env, account_slot=account.slot)
            print(
                f"[Runner][{args.env.upper()}] 因触发账号安全验证（{reason}）已关闭云游戏外壳并中止任务，"
                "请手动打开云游戏扫码解锁后再重新启动。"
            )
            return 1

        if action == "rebind_shell_and_retry":
            consecutive_rebinds += 1
            reason = str(req.get("reason") or "云游戏窗口已关闭或无法截图")
            if consecutive_rebinds > MAX_REBIND_RETRIES:
                print(
                    f"[Runner][{args.env.upper()}] ❌ 连续 {MAX_REBIND_RETRIES} 次重连云游戏外壳均失败（{reason}），中止任务"
                )
                return 1
            print(
                f"[Runner][{args.env.upper()}] 检测到云游戏外壳失联（{reason}），"
                f"正在自动重新拉起外壳并重连（第 {consecutive_rebinds}/{MAX_REBIND_RETRIES} 次）..."
            )
            # 先尝试清理可能残留的无响应旧外壳，再重新拉起干净实例
            close_cloud_shell_windows(args.env, account_slot=account.slot)
            for _ in range(REBIND_RETRY_DELAY):
                if should_stop():
                    return 0
                time.sleep(1)
            controller, hwnd = _connect_and_bind(tasker, max_attempts=2)
            continue

        print(
            f"[Runner][{args.env.upper()}] 任务结束: succeeded={job.succeeded}, "
            f"task_id={getattr(detail, 'task_id', None)}"
        )
        return 0 if job.succeeded else 1

    return AccountRunExit.UNSAFE_TO_SWITCH if strict else 0


if __name__ == "__main__":
    sys.exit(main())
