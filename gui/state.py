from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.request
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QThread, QTimer, Signal
from PySide6.QtGui import QImage
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedSeq
from yaml import YAMLError

from agent.accounts import (
    AccountPaths, AccountRunExit, DEFAULT_ACCOUNT_SLOT, MAX_ACCOUNT_SLOTS, ROTATION_PLAN_PREFIX, RotationSchedule,
)
from agent.runner_stop import GUI_STOP_PIPE, STOP_COMMAND
from agent.craft_service import (
    DEPARTMENTS,
    DEPARTMENT_LABELS,
    PROJECT_ROOT,
    load_static_config,
    load_user_config,
)
from agent.profit_service import (
    add_persisted_exclude,
    fetch_best_hourly_plan,
    load_cached_profit_plan,
    load_persisted_excludes,
    sync_plan_to_user_config,
)
from agent.updater import UpdateInfo, check_for_updates, get_current_version
from gui.log_formatter import LogEntry, format_log_entry
from launch_cloud_shell import (
    WEBVIEW2_DOWNLOAD_URL,
    cloud_shell_window_title,
    detect_dead_local_system_proxy,
    is_webview2_installed,
)

if TYPE_CHECKING:
    from agent.native_power import NativeWakeTimer


GUI_SETTINGS_PATH = PROJECT_ROOT / "config" / "gui_settings.json"
RELEASE_MODE_PATH = PROJECT_ROOT / "config" / "release_mode.json"
GUI_SESSION_LOG_PATH = PROJECT_ROOT / "debug" / "gui_session.log"
_GUI_SESSION_ROTATE_BYTES = 2 * 1024 * 1024
_GUI_SESSION_KEEP_BYTES = 1024 * 1024
_RE_LOG_SPAM_SIG = re.compile(r"^\[\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+\]\[[A-Z]{3}\]\[Px\d+\]\[Tx\d+\]")


def load_release_info() -> tuple[bool, str]:
    """检测是否为正式发布包（存在 config/release_mode.json 且 release=true）。"""
    if not RELEASE_MODE_PATH.is_file():
        return False, "dev"
    try:
        data = json.loads(RELEASE_MODE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("release"):
            return True, str(data.get("version") or "1.0.0")
    except Exception:
        pass
    return False, "dev"

PREVIEW_REFRESH_PRESETS: tuple[tuple[int, str], ...] = (
    (333, "每 1/3 秒（实时）"),
    (1000, "每秒 1 次"),
    (5000, "每 5 秒 1 次"),
    (10000, "每 10 秒 1 次"),
)
_PREVIEW_PRESET_MS_SET = {ms for ms, _ in PREVIEW_REFRESH_PRESETS}


def normalize_preview_interval_ms(gui_settings: dict[str, Any]) -> int:
    """将配置中的预览间隔规范到合法预设毫秒值（兼容旧版秒级 preview_refresh_interval）。"""
    raw_ms = gui_settings.get("preview_refresh_interval_ms")
    if isinstance(raw_ms, (int, float)) and int(raw_ms) in _PREVIEW_PRESET_MS_SET:
        return int(raw_ms)
    raw_sec = gui_settings.get("preview_refresh_interval")
    if isinstance(raw_sec, (int, float)) and raw_sec > 0:
        ms_val = int(round(float(raw_sec) * 1000))
        # 映射到最接近的预设项
        return min((ms for ms, _ in PREVIEW_REFRESH_PRESETS), key=lambda p: abs(p - ms_val))
    return 5000


DEFAULT_GUI_SETTINGS: dict[str, Any] = {
    "env": "prod",
    "controller": "auto",
    "cdp_port": 9229,
    "plan_mode": "profit",
    "profit_level": "all",
    "save_draw": False,
    "theme": "dark",
    "accent_color": "#00C896",
    "close_action": "ask",  # ask | tray | exit
    "preview_auto_refresh": False,
    "preview_refresh_interval_ms": 5000,
    "auto_check_update": True,
    "update_mirror_mode": "auto",  # auto | direct | custom
    "update_mirror_url": "",
    "onboarding_completed": False,
    "qq_account_count": 1,
    "qq_account_slot": DEFAULT_ACCOUNT_SLOT,
    "native_account_count": 1,
    "native_account_slot": DEFAULT_ACCOUNT_SLOT,
    "native_sleep_between_visits": False,
    "native_background": False,
    "native_foreground_entry": False,
}

ACCOUNT_RUN_LABELS = {
    AccountRunExit.FINISHED: "完成",
    AccountRunExit.PARTIAL: "部分完成（查看日志）",
    AccountRunExit.NEEDS_LOGIN: "待重新登录",
    AccountRunExit.NEEDS_SECURITY_VERIFICATION: "待安全验证",
    AccountRunExit.FAILED: "任务失败",
    AccountRunExit.UNSAFE_TO_SWITCH: "换号已暂停（查看日志）",
    AccountRunExit.DESKTOP_UNAVAILABLE: "等待桌面可用",
}


@dataclass(frozen=True)
class RunnerTask:
    slot: int
    name: str
    label: str
    dry_run: bool = False
    close_shell: bool = False
    rotation: bool = False


@dataclass
class BenchState:
    dep: str
    status: str = "unknown"  # unknown | crafting | idle | completed | stash_full
    remaining_sec: int = 0
    finish_ts: float = 0.0
    item_name: str = ""
    note: str = ""


class CloudShellLaunchWorker(QThread):
    """异步启动云游戏外壳并校验窗口是否真正拉起，避免进程闪退/缺 WebView2 时误报“已启动”。"""

    succeeded = Signal(int, str)  # hwnd, warning_msg
    failed = Signal(str)

    def __init__(self, env_name: str, account: AccountPaths, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.env_name = env_name
        self.account = account

    def run(self) -> None:
        if not is_webview2_installed():
            self.failed.emit(
                "未检测到 Microsoft Edge WebView2 Runtime，云游戏外壳无法启动。"
                f"请先下载安装：{WEBVIEW2_DOWNLOAD_URL}"
            )
            return

        dead_proxy = detect_dead_local_system_proxy()
        warn_msg = (
            f"检测到本机残留失效系统代理 ({dead_proxy})，已自动为云游戏外壳绕过失效代理防白屏"
            if dead_proxy
            else ""
        )

        # 若目标窗口已存在，直接复用并置前
        existing_hwnd = _find_preview_hwnd(self.env_name, "cloud", self.account.slot)
        if existing_hwnd:
            try:
                user32 = ctypes.windll.user32
                if user32.IsIconic(existing_hwnd):
                    user32.ShowWindow(existing_hwnd, 9)  # SW_RESTORE
                user32.SetForegroundWindow(existing_hwnd)
            except Exception:
                pass
            self.succeeded.emit(existing_hwnd, warn_msg)
            return

        cmd = [_resolve_python_exe(), "-X", "utf8", str(PROJECT_ROOT / "launch_cloud_shell.py"), "--env", self.env_name]
        if self.account.slot != DEFAULT_ACCOUNT_SLOT:
            cmd.extend(["--account-slot", str(self.account.slot)])
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(PROJECT_ROOT),
                env=_utf8_subprocess_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            self.failed.emit(f"无法启动外壳进程: {exc}")
            return

        deadline = time.time() + 10.0
        while time.time() < deadline:
            hwnd = _find_preview_hwnd(self.env_name, "cloud", self.account.slot)
            if hwnd:
                self.succeeded.emit(hwnd, warn_msg)
                return
            rc = proc.poll()
            if rc is not None and rc != 0:
                out_raw = b""
                try:
                    if proc.stdout:
                        out_raw = proc.stdout.read() or b""
                except Exception:
                    pass
                detail = _decode_bytes_line(out_raw).strip()
                self.failed.emit(detail or f"云游戏外壳异常退出 (exit={rc})，请检查是否被杀毒软件拦截或缺少 WebView2 Runtime。")
                return
            time.sleep(0.25)

        self.failed.emit(
            "已执行启动命令但 10 秒内未检测到云游戏外壳窗口，请检查 cloud-shell/maaend-cloud.exe "
            "是否被杀毒软件拦截，或确认已安装 Microsoft Edge WebView2 Runtime。"
        )


class ProfitFetchWorker(QThread):
    finished_plan = Signal(dict)
    failed = Signal(str)

    def __init__(self, account: AccountPaths, level: str, top_n: int, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.level = level
        self.top_n = top_n
        self.account = account

    def run(self) -> None:
        try:
            plan = fetch_best_hourly_plan(
                level=self.level,
                top_n=self.top_n,
                save_path=self.account.profit_plan,
                exclude_path=self.account.profit_exclude,
            )
            self.finished_plan.emit(plan)
        except Exception as exc:
            self.failed.emit(str(exc))


def _resolve_python_exe() -> str:
    """即使 GUI 通过 pythonw.exe 启动，子进程也优先使用带标准输出管道的 python.exe。"""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        cand = exe.with_name("python.exe")
        if cand.is_file():
            return str(cand)
    return str(exe)


def _decode_bytes_line(raw: bytes) -> str:
    """优先按 UTF-8 解码，若遇到 Windows 原生 GBK/GB18030 输出则自动回退。"""
    raw = raw.rstrip(b"\r\n")
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", errors="replace")


def _utf8_subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    return env


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


def _find_preview_hwnd(env_name: str, controller: str, slot: int = DEFAULT_ACCOUNT_SLOT) -> int:
    """使用 Win32 EnumWindows 极速定位当前目标云游戏/本地客户端窗口句柄。"""
    user32 = ctypes.windll.user32
    if controller == "native":
        cls_pat = re.compile(r"^UnrealWindow$")
        title_pat = re.compile(r"三角洲行动")
    else:
        cls_pat = re.compile(r"^MaaEnd\.CloudShell$")
        title = cloud_shell_window_title(env_name, slot)
        title_pat = re.compile(f"^{re.escape(title)}$")

    found = 0
    enum_proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd: int, _lparam: int) -> bool:
        nonlocal found
        if not user32.IsWindowVisible(hwnd):
            return True
        cls_buf = ctypes.create_unicode_buffer(256)
        title_buf = ctypes.create_unicode_buffer(512)
        user32.GetClassNameW(hwnd, cls_buf, 256)
        user32.GetWindowTextW(hwnd, title_buf, 512)
        if cls_pat.search(cls_buf.value) and title_pat.search(title_buf.value):
            found = int(hwnd)
            return False
        return True

    user32.EnumWindows(enum_proc_t(_cb), 0)
    return found


def _capture_hwnd_to_qimage(hwnd: int) -> QImage | None:
    """使用 Win32 PrintWindow(PW_RENDERFULLCONTENT) 毫秒级后台内存抓帧（零子进程、零写盘、无 GDI 泄漏）。"""
    if not hwnd:
        return None
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    if user32.IsIconic(hwnd):
        return None

    rect = wintypes.RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    w = int(rect.right - rect.left)
    h = int(rect.bottom - rect.top)
    if w < 64 or h < 64:
        return None

    hwnd_dc = user32.GetDC(hwnd)
    if not hwnd_dc:
        return None
    mem_dc = 0
    bmp = 0
    old_obj = 0
    try:
        mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
        if not mem_dc:
            return None
        bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
        if not bmp:
            return None
        old_obj = gdi32.SelectObject(mem_dc, bmp)

        # PW_CLIENTONLY (1) | PW_RENDERFULLCONTENT (2) = 3；兼容 WebView2 硬件合成内容
        ok = user32.PrintWindow(hwnd, mem_dc, 3)
        if not ok:
            ok = user32.PrintWindow(hwnd, mem_dc, 2)
        if not ok:
            return None

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # 顶向下扫描，避免图像倒置
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB

        buf = ctypes.create_string_buffer(w * h * 4)
        lines = gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bmi), 0)
        if lines != h:
            return None

        # .copy() 深拷贝脱离临时 buffer 生命周期，确保跨线程安全传递到主线程 UI
        img = QImage(buf.raw, w, h, w * 4, QImage.Format.Format_RGB32).copy()
        return img if not img.isNull() else None
    finally:
        if old_obj and mem_dc:
            gdi32.SelectObject(mem_dc, old_obj)
        if bmp:
            gdi32.DeleteObject(bmp)
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        if hwnd_dc:
            user32.ReleaseDC(hwnd, hwnd_dc)


class FastPreviewWorker(QThread):
    """用于自动实时预览的进程内极速内存抓帧线程（支持 3 FPS / 333ms 实时更新且零磁盘写入）。"""

    frame_ready = Signal(object)  # QImage
    failed = Signal(str)

    def __init__(self, env_name: str, controller: str, account: AccountPaths, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.env_name = env_name
        self.controller = controller
        self.account = account

    def run(self) -> None:
        try:
            if self.controller == "native-background":
                from agent.native_background import capture_background_client
                from agent.native_client import NativeClient, game_window
                from agent.native_power import desktop_ready

                hwnd = game_window()
                if not hwnd or not desktop_ready():
                    self.failed.emit("等待已解锁的桌面和本地游戏窗口")
                    return
                client = NativeClient(hwnd)
                try:
                    frame = capture_background_client(hwnd)
                    client.check_window()
                    if not desktop_ready():
                        self.failed.emit("Windows 会话已锁定")
                        return
                    self.frame_ready.emit(QImage(frame.tobytes(), *frame.size, frame.width * 3,
                                                 QImage.Format.Format_RGB888).copy())
                finally:
                    client.release()
                return
            hwnd = _find_preview_hwnd(self.env_name, self.controller, self.account.slot)
            if not hwnd:
                self.failed.emit("未检测到目标窗口")
                return
            img = _capture_hwnd_to_qimage(hwnd)
            if img is None:
                self.failed.emit("后台抓帧失败")
                return
            self.frame_ready.emit(img)
        except Exception as exc:
            self.failed.emit(str(exc))


class CaptureWorker(QThread):
    captured = Signal(str)
    failed = Signal(str)

    def __init__(self, env_name: str, controller: str, cdp_port: int, account: AccountPaths, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.env_name = env_name
        self.controller = controller
        self.cdp_port = cdp_port
        self.account = account

    def run(self) -> None:
        try:
            cmd = [
                _resolve_python_exe(),
                "-X",
                "utf8",
                str(PROJECT_ROOT / "capture_screen.py"),
                "gui_snap",
                "--env",
                self.env_name,
                "--no-ocr",
            ]
            if self.controller != "auto":
                cmd.extend(["--controller", self.controller])
            if self.cdp_port:
                cmd.extend(["--cdp-port", str(self.cdp_port)])
            if self.account.slot != DEFAULT_ACCOUNT_SLOT:
                cmd.extend(["--account-slot", str(self.account.slot)])
            proc = subprocess.run(
                cmd,
                cwd=str(PROJECT_ROOT),
                env=_utf8_subprocess_env(),
                capture_output=True,
                timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode != 0:
                raw_err = proc.stderr or proc.stdout or b""
                lines = [_decode_bytes_line(l) for l in raw_err.splitlines() if l.strip()]
                self.failed.emit(lines[-1] if lines else f"截图失败 (exit={proc.returncode})")
                return
            latest = self._latest_path()
            if latest.is_file():
                self.captured.emit(str(latest))
            else:
                self.failed.emit("未生成最新截图文件")
        except Exception as exc:
            self.failed.emit(str(exc))

    def _latest_path(self) -> Path:
        capture_dir = self.account.captures_dir
        return (capture_dir / "dev" if self.env_name == "dev" else capture_dir) / "latest.png"


class WebhookTestWorker(QThread):
    done = Signal(bool, str)

    def __init__(self, webhook_url: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.webhook_url = webhook_url.strip()

    def run(self) -> None:
        if not self.webhook_url:
            self.done.emit(False, "请先填写 Webhook 地址")
            return
        try:
            msg = f"[DeltaForceMaa 测试通知] 满仓告警 Webhook 连通正常 ({datetime.now().strftime('%H:%M:%S')})"
            body = json.dumps(
                {
                    "msg_type": "text",
                    "msgtype": "text",
                    "title": "三角洲特勤处测试通知",
                    "content": {"text": msg},
                    "text": {"content": msg},
                },
                ensure_ascii=False,
            ).encode("utf-8")
            req = urllib.request.Request(
                self.webhook_url,
                data=body,
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8):
                pass
            self.done.emit(True, "测试通知发送成功")
        except Exception as exc:
            self.done.emit(False, f"发送失败: {exc}")


class UpdateCheckWorker(QThread):
    found_info = Signal(object, bool)  # UpdateInfo, manual
    failed = Signal(str, bool)  # error, manual

    def __init__(
        self,
        manual: bool = False,
        mirror_mode: str = "auto",
        custom_mirror: str = "",
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.manual = manual
        self.mirror_mode = mirror_mode
        self.custom_mirror = custom_mirror

    def run(self) -> None:
        try:
            info = check_for_updates(
                mirror_mode=self.mirror_mode,
                custom_mirror=self.custom_mirror,
            )
            self.found_info.emit(info, self.manual)
        except Exception as exc:
            self.failed.emit(str(exc), self.manual)


class AppState(QObject):
    """全局业务状态与进程编排中心。"""

    log_received = Signal(str)
    log_entry_received = Signal(object)  # LogEntry
    task_state_changed = Signal(bool, str)  # running, task_label
    benches_updated = Signal()
    profit_plan_updated = Signal(dict)
    excludes_updated = Signal(dict)
    stash_alert_updated = Signal(dict)
    screenshot_updated = Signal(str)
    screenshot_image_updated = Signal(object)  # QImage (实时内存预览帧，零写盘)
    settings_updated = Signal(dict)
    account_about_to_change = Signal()
    account_changed = Signal(int)
    queue_updated = Signal()
    rotation_summary_changed = Signal(str)
    toast_requested = Signal(str, str, str)  # level(info|success|warning|error), title, content
    update_check_finished = Signal(object, bool)  # UpdateInfo, manual
    update_check_failed = Signal(str, bool)  # err, manual

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.is_release_mode, self.app_version = load_release_info()
        self.current_version: str = get_current_version()
        self.latest_update_info: UpdateInfo | None = None
        self._update_checking: bool = False
        self.static_cfg = load_static_config()
        self.gui_settings = self._load_gui_settings()
        self.profit_plan: dict[str, Any] = load_cached_profit_plan(self.account.profit_plan) or {}
        self.excludes: dict[str, dict[str, Any]] = load_persisted_excludes(self.account.profit_exclude)
        self.stash_alert: dict[str, Any] = self._load_stash_alert()
        self.benches: dict[str, BenchState] = {dep: BenchState(dep=dep) for dep in DEPARTMENTS}

        self._runner_proc: QProcess | None = None
        self._runner_task: RunnerTask | None = None
        self._launch_probe_error = ""
        self._pending_tasks: deque[RunnerTask] = deque()
        self._after_tasks: Callable[[], None] | None = None
        self._batch_results: dict[int, AccountRunExit] | None = None
        self._rotation_schedule: RotationSchedule | None = None
        self._rotation_task_name = ""
        self._rotation_slots: tuple[int, ...] = ()
        self._rotation_next_run_at: float | None = None
        self._rotation_wake_at: float | None = None
        self._native_idle_loop = False
        self._background_rotation = False
        self._native_wake_timer: NativeWakeTimer | None = None
        self._native_wake_warning = False
        self._rotation_nav_retries: dict[int, int] = {}
        self._stop_requested = False
        self._shell_launching = False
        self.rotation_summary = ""
        self._current_task_label: str = ""
        self._stdout_buf: bytes = b""
        self._last_capture_mtime: float = 0.0
        self._last_alert_mtime: float = 0.0
        self._last_bench_mtime: float = 0.0
        self._capture_in_flight: bool = False
        self._cloud_sleeping_until: str = ""
        self._window_visible: bool = True
        self._workers: list[QThread] = []
        self._raw_log_history: list[str] = []
        self._last_log_spam_sig: str = ""
        self._log_spam_repeat_count: int = 0
        self._append_session_log_file(f"\n--- GUI 会话启动 ({datetime.now().strftime('%Y-%m-%d %H:%M:%S')}) ---")

        self._load_bench_state()
        self.log_received.connect(self._on_raw_log_received)

        # 1 秒心跳：驱动制造倒计时递减 + 监听截图/满仓告警文件更新
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(1000)
        self._tick_timer.timeout.connect(self._on_second_tick)
        self._tick_timer.start()

        # 实时画面预览自动刷新定时器（可选，最小化到托盘时自动暂停）
        self._preview_timer = QTimer(self)
        self._preview_timer.timeout.connect(self._on_preview_timer_tick)
        self._sync_preview_timer()

        self._poll_files(force=True)

    # ---------- 设置与配置读写 ----------

    @staticmethod
    def _qq_slots_supported(settings: dict[str, Any]) -> bool:
        return settings.get("env") == "prod" and settings.get("controller") in ("auto", "cloud", "native")

    @staticmethod
    def _qq_count(settings: dict[str, Any]) -> int:
        count = settings.get("native_account_count" if settings.get("controller") == "native" else "qq_account_count")
        return count if type(count) is int and 1 <= count <= MAX_ACCOUNT_SLOTS else 1

    @classmethod
    def _selected_slot(cls, settings: dict[str, Any]) -> int:
        slot = settings.get("native_account_slot" if settings.get("controller") == "native" else "qq_account_slot")
        if cls._qq_slots_supported(settings) and type(slot) is int and 1 <= slot <= cls._qq_count(settings):
            return slot
        return DEFAULT_ACCOUNT_SLOT

    @property
    def qq_slots_supported(self) -> bool:
        return self._qq_slots_supported(self.gui_settings)

    @property
    def native_accounts(self) -> bool:
        return self.qq_slots_supported and self.gui_settings.get("controller") == "native"

    @property
    def native_background(self) -> bool:
        return self.native_accounts and self.gui_settings.get("native_background") is True

    @property
    def qq_account_count(self) -> int:
        return self._qq_count(self.gui_settings)

    @property
    def rotation_running(self) -> bool:
        return self._batch_results is not None

    @property
    def account_slot(self) -> int:
        return self._selected_slot(self.gui_settings)

    @property
    def account(self) -> AccountPaths:
        return AccountPaths(self.account_slot)

    def set_qq_account_count(self, count: int) -> None:
        if (not self.is_running and self.qq_slots_supported and type(count) is int
                and DEFAULT_ACCOUNT_SLOT <= count <= MAX_ACCOUNT_SLOTS):
            if count > self.qq_account_count and not self._prepare_account_configs(count):
                return
            self.save_gui_settings({
                ("native_account_count" if self.native_accounts else "qq_account_count"): count,
                ("native_account_slot" if self.native_accounts else "qq_account_slot"): min(self.account_slot, count),
            })

    def _prepare_account_configs(self, count: int) -> bool:
        # 首轮开始前建立独立队列，避免其他账号复制到账号 1 扣减后的配方。
        for slot in range(DEFAULT_ACCOUNT_SLOT + 1, count + 1):
            try:
                AccountPaths(slot).ensure_user_config()
            except OSError as exc:
                self.toast_requested.emit("error", f"无法初始化账号 {slot} 的配置", str(exc))
                self.settings_updated.emit(dict(self.gui_settings))
                return False
        return True

    def select_qq_account(self, slot: int) -> None:
        if not self.is_running and self.qq_slots_supported and 1 <= slot <= self.qq_account_count:
            try:
                AccountPaths(slot).ensure_user_config()
            except OSError as exc:
                self.toast_requested.emit("error", "无法读取账号配置", str(exc))
                self.settings_updated.emit(dict(self.gui_settings))
                return
            key = "native_account_slot" if self.native_accounts else "qq_account_slot"
            self.save_gui_settings({key: slot})

    def _load_gui_settings(self) -> dict[str, Any]:
        merged = dict(DEFAULT_GUI_SETTINGS)
        if GUI_SETTINGS_PATH.is_file():
            try:
                data = json.loads(GUI_SETTINGS_PATH.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    merged.update(data)
            except Exception:
                pass
        if self.is_release_mode:
            merged["env"] = "prod"
            merged["save_draw"] = False
            if merged.get("controller") == "cdp":
                merged["controller"] = "auto"
        return merged

    def save_gui_settings(self, updates: dict[str, Any]) -> None:
        settings = {**self.gui_settings, **updates}
        if self.is_release_mode:
            settings["env"] = "prod"
            settings["save_draw"] = False
            if settings.get("controller") == "cdp":
                settings["controller"] = "auto"
        new_slot = self._selected_slot(settings)
        account_changed = new_slot != self.account_slot
        if account_changed:
            self.account_about_to_change.emit()
        self.gui_settings = settings
        GUI_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        GUI_SETTINGS_PATH.write_text(
            json.dumps(self.gui_settings, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        if account_changed:
            self.benches = {dep: BenchState(dep=dep) for dep in DEPARTMENTS}
            self._last_capture_mtime = 0.0
            self._last_alert_mtime = 0.0
            self._last_bench_mtime = 0.0
            self.screenshot_updated.emit("")
            self._refresh_account_snapshot()
            self.account_changed.emit(new_slot)
        else:
            self._poll_files(force=True)
        self._sync_preview_timer()
        self.settings_updated.emit(dict(self.gui_settings))

    def get_user_config(self) -> dict[str, Any]:
        return load_user_config(self.account.ensure_user_config())

    def save_user_config_fields(self, updates: dict[str, Any]) -> None:
        path = self.account.ensure_user_config()
        ryaml = YAML()
        ryaml.indent(mapping=2, sequence=4, offset=2)
        ryaml.preserve_quotes = True
        ryaml.width = 120
        with path.open("r", encoding="utf-8") as f:
            ucfg = ryaml.load(f) or {}
        for k, v in updates.items():
            ucfg[k] = v
        with path.open("w", encoding="utf-8") as f:
            ryaml.dump(ucfg, f)

    def save_department_queue(self, dep: str, entries: list[tuple[str, int]]) -> None:
        if self.is_running:
            self.toast_requested.emit("warning", "任务正在运行", "任务结束后再保存制造队列")
            return
        path = self.account.ensure_user_config()
        ryaml = YAML()
        ryaml.indent(mapping=2, sequence=4, offset=2)
        ryaml.preserve_quotes = True
        ryaml.width = 120
        with path.open("r", encoding="utf-8") as f:
            ucfg = ryaml.load(f) or {}
        if not entries:
            ucfg[dep] = None
        else:
            seq = CommentedSeq()
            for name, qty in entries:
                row = CommentedSeq([str(name), int(qty)])
                row.fa.set_flow_style()
                seq.append(row)
            ucfg[dep] = seq
        with path.open("w", encoding="utf-8") as f:
            ryaml.dump(ucfg, f)
        self.toast_requested.emit("success", "队列已保存", f"账号 {self.account_slot} 的{DEPARTMENT_LABELS[dep]}队列已更新")

    # ---------- 收益与排除管理 ----------

    def refresh_profit_plan(self, level: str | None = None, top_n: int = 15) -> None:
        lvl = level or str(self.gui_settings.get("profit_level", "all"))
        account = self.account
        worker = ProfitFetchWorker(account, level=lvl, top_n=top_n, parent=self)
        self._track_worker(worker)

        def on_ok(plan: dict[str, Any]) -> None:
            if self.account_slot != account.slot:
                return
            self.profit_plan = plan
            self.excludes = load_persisted_excludes(account.profit_exclude)
            self.profit_plan_updated.emit(plan)
            self.excludes_updated.emit(self.excludes)
            self.benches_updated.emit()
            self.toast_requested.emit(
                "success",
                "行情已更新",
                f"已获取最新 moligod 特勤处收益快照 ({plan.get('generated_at_text', '--')})",
            )

        def on_err(err: str) -> None:
            if self.account_slot == account.slot:
                self.toast_requested.emit("error", "拉取收益失败", err)

        worker.finished_plan.connect(on_ok)
        worker.failed.connect(on_err)
        worker.start()

    def sync_top1_to_queue(self) -> None:
        if self.is_running:
            self.toast_requested.emit("warning", "任务正在运行", "任务结束后再同步制造队列")
            return
        if not self.profit_plan:
            self.toast_requested.emit("warning", "暂无行情数据", "请先点击刷新行情")
            return
        try:
            sync_plan_to_user_config(self.profit_plan, path=self.account.ensure_user_config())
            self.queue_updated.emit()
            self.toast_requested.emit("success", "已同步到静态队列", f"已更新账号 {self.account_slot} 的制造队列")
        except Exception as exc:
            self.toast_requested.emit("error", "同步失败", str(exc))

    def add_exclude_item(self, item_name: str, dep: str = "", reason: str = "手动排除") -> None:
        path = self.account.profit_exclude
        add_persisted_exclude(item_name, dep=dep, reason=reason, path=path)
        self.excludes = load_persisted_excludes(path)
        self.excludes_updated.emit(self.excludes)
        self.toast_requested.emit("info", "已加入排除列表", f"后续联机利润规划将自动跳过 {item_name}")

    def remove_exclude_item(self, item_name: str) -> None:
        path = self.account.profit_exclude
        items = load_persisted_excludes(path)
        if item_name in items:
            del items[item_name]
            payload = {
                "description": "自动记录的存在制造门槛/未解锁/人工排除的特勤处物品，联机获取收益方案时自动跳过。",
                "items": items,
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            self.excludes = items
            self.excludes_updated.emit(self.excludes)
            self.toast_requested.emit("success", "已移出排除列表", f"已恢复 {item_name}，可重新刷新行情生效")

    # ---------- 满仓告警 ----------

    def _load_stash_alert(self) -> dict[str, Any]:
        path = self.account.stash_alert
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def clear_stash_alert(self) -> None:
        self.account.stash_alert.unlink(missing_ok=True)
        self.stash_alert = {}
        self._last_alert_mtime = 0.0
        for b in self.benches.values():
            if b.status == "stash_full":
                b.status = "completed"
        self.stash_alert_updated.emit({})
        self.benches_updated.emit()
        self.toast_requested.emit("success", "已清除满仓告警", "清理仓库后可点击单次收菜继续领取")

    # ---------- 云游戏外壳与截图 ----------

    def launch_cloud_shell(self, env_name: str | None = None) -> None:
        if self.is_running or self.gui_settings.get("controller") == "native":
            return
        env = "prod" if self.is_release_mode else (env_name or str(self.gui_settings.get("env", "prod")))
        slot = self.account_slot if env == "prod" else DEFAULT_ACCOUNT_SLOT
        if env == "prod" and self.qq_slots_supported:
            close_tasks = self._close_other_profiles(slot)
            if close_tasks:
                self._start_tasks(close_tasks, after_tasks=lambda: self._launch_shell_worker(env, slot))
                return
        self._launch_shell_worker(env, slot)

    def _launch_shell_worker(self, env: str, slot: int) -> None:
        tag = "" if self.is_release_mode else f" ({env.upper()})"
        label = f"打开账号 {slot} 的云游戏" if self.qq_slots_supported else f"启动云游戏外壳{tag}"
        self._current_task_label = label
        self._shell_launching = True
        self.task_state_changed.emit(True, label)
        self.log_received.emit(f"[GUI] 正在{label}...")
        worker = CloudShellLaunchWorker(env, AccountPaths(slot), parent=self)
        self._track_worker(worker)

        def on_ok(_hwnd: int, warn_msg: str) -> None:
            if warn_msg:
                self.log_received.emit(f"[GUI] ⚠️ {warn_msg}")
            self.log_received.emit(f"[GUI] 已{label}")
            self.toast_requested.emit(
                "success",
                f"已{label}",
                warn_msg or "如出现登录页，请在云游戏窗口扫码登录",
            )

        def on_err(err: str) -> None:
            self.log_received.emit(f"[GUI] ❌ 启动云游戏外壳失败: {err}")
            self.toast_requested.emit("error", "启动云游戏外壳失败", err)

        worker.succeeded.connect(on_ok)
        worker.failed.connect(on_err)
        worker.finished.connect(self._on_shell_worker_finished)
        worker.start()

    def _on_shell_worker_finished(self) -> None:
        self._shell_launching = False
        self._current_task_label = ""
        self.task_state_changed.emit(False, "")

    def set_window_visible(self, visible: bool) -> None:
        self._window_visible = bool(visible)
        self._sync_preview_timer()

    def _sync_preview_timer(self) -> None:
        enabled = bool(self.gui_settings.get("preview_auto_refresh", False))
        interval_ms = normalize_preview_interval_ms(self.gui_settings)
        self._preview_timer.setInterval(interval_ms)
        if enabled and self._window_visible:
            if not self._preview_timer.isActive():
                self._preview_timer.start()
        else:
            if self._preview_timer.isActive():
                self._preview_timer.stop()

    def _on_preview_timer_tick(self) -> None:
        if not self._window_visible or self._capture_in_flight:
            return
        self.capture_preview_frame()

    def capture_preview_frame(self) -> None:
        """极速内存抓帧，专为自动刷新预览设计（支持 1/3 秒实时刷新，不写盘、不启子进程）。"""
        if self.native_accounts and self.rotation_running and (
            self._runner_task is None or self._runner_task.slot != self.account_slot
        ):
            return
        if self._capture_in_flight:
            return
        self._capture_in_flight = True
        env = str(self.gui_settings.get("env", "prod"))
        ctrl = str(self.gui_settings.get("controller", "auto"))
        account = self.account
        worker = FastPreviewWorker(env, "native-background" if self.native_background else ctrl, account, parent=self)
        self._track_worker(worker)

        def on_frame(img: QImage) -> None:
            self._capture_in_flight = False
            if self.account_slot == account.slot:
                self.screenshot_image_updated.emit(img)

        def on_err(_err: str) -> None:
            self._capture_in_flight = False

        worker.frame_ready.connect(on_frame)
        worker.failed.connect(on_err)
        worker.start()

    def capture_now(self, *, silent: bool = False) -> None:
        if self.native_background:
            self.capture_preview_frame()
            return
        if self.native_accounts and self.rotation_running and (
            self._runner_task is None or self._runner_task.slot != self.account_slot
        ):
            if not silent:
                self.toast_requested.emit("info", "当前账号未运行", "等待该账号的本地客户端启动后再截图")
            return
        if self._capture_in_flight:
            return
        self._capture_in_flight = True
        env = str(self.gui_settings.get("env", "prod"))
        ctrl = str(self.gui_settings.get("controller", "auto"))
        port = int(self.gui_settings.get("cdp_port", 9229))
        account = self.account
        worker = CaptureWorker(env, ctrl, port, account, parent=self)
        self._track_worker(worker)

        def on_ok(path: str) -> None:
            self._capture_in_flight = False
            if self.account_slot != account.slot:
                return
            self.screenshot_updated.emit(path)
            if not silent:
                self.log_received.emit(f"[GUI] 已刷新实时截图: {path}")

        def on_err(err: str) -> None:
            self._capture_in_flight = False
            if not silent and self.account_slot == account.slot:
                if self.is_running and self._cloud_sleeping_until and "未找到目标窗口" in err:
                    msg = f"当前处于省时长休眠中，云游戏外壳已自动关闭，将在 {self._cloud_sleeping_until} 自动唤醒"
                    self.toast_requested.emit("info", "云游戏省时长休眠中", msg)
                    self.log_received.emit(f"[GUI] {msg}")
                    return
                self.toast_requested.emit("warning", "截图失败", err)
                self.log_received.emit(f"[GUI] ⚠️ 截图失败: {err}")

        worker.captured.connect(on_ok)
        worker.failed.connect(on_err)
        worker.start()

    def test_webhook(self, url: str) -> None:
        worker = WebhookTestWorker(url, parent=self)
        self._track_worker(worker)

        def on_done(ok: bool, msg: str) -> None:
            self.toast_requested.emit("success" if ok else "error", "Webhook 测试", msg)

        worker.done.connect(on_done)
        worker.start()

    # ---------- MaaFramework 任务进程控制 ----------

    @property
    def is_running(self) -> bool:
        return self._runner_proc is not None or self._shell_launching or self.rotation_running

    @property
    def can_stop_task(self) -> bool:
        return (self._runner_proc is not None or self.rotation_running) and not self._stop_requested

    @property
    def foreground_entry_running(self) -> bool:
        return (self._runner_proc is not None
                and self._runner_proc.processEnvironment().value(GUI_STOP_PIPE) == "1")

    def start_maa_task(self, task_name: str, task_label: str, *, dry_run: bool = False) -> None:
        if self.is_running:
            self.toast_requested.emit("warning", "任务正在运行", f"当前正在执行：{self._current_task_label}，请先停止")
            return

        slot = self.account_slot
        prep = []
        if self.native_accounts and not dry_run and task_name in (
            "BlackSiteProfitLoopEntry", "BlackSiteCraftLoopEntry", "BlackSiteProfitCraftEntry", "BlackSiteAutoCraftEntry"
        ):
            from agent.native_launcher import native_profile_dir
            bound = (native_profile_dir(slot, PROJECT_ROOT) / "profile.json").is_file()
            if self.qq_account_count > 1 or bound or self.native_background or (
                task_name.endswith("LoopEntry") and self.gui_settings.get("native_sleep_between_visits") is True
            ):
                is_profit = task_name in ("BlackSiteProfitLoopEntry", "BlackSiteProfitCraftEntry")
                entry = "BlackSiteProfitCraftEntry" if is_profit else "BlackSiteAutoCraftEntry"
                self.start_qq_rotation(entry, loop=task_name.endswith("LoopEntry"), only_slot=slot)
                return
        if self.native_background:
            self.toast_requested.emit("info", "本地后台收菜", "请使用已绑定账号的收菜或轮换按钮")
            return
        if self.native_accounts and self.qq_account_count > 1:
            self.toast_requested.emit("info", "本地多账号模式", "请使用收菜或轮换按钮，从启动器进入并核对当前账号")
            return
        if self.qq_slots_supported and not self.native_accounts and not dry_run and task_name != "ExitCloudGameEntry":
            prep = self._close_other_profiles(slot)
        if self.qq_slots_supported and self.qq_account_count > 1:
            task_label = f"账号 {slot} · {task_label}"
        self._start_tasks([*prep, RunnerTask(slot, task_name, task_label, dry_run=dry_run)])

    def start_native_background_probe(self) -> None:
        if self.native_accounts and not self.is_running:
            self._start_tasks([RunnerTask(self.account_slot, "NativeBackgroundProbe", "检测后台画面与页面切换")])

    def start_wegame_auto_bind(self) -> None:
        if self.native_accounts and not self.is_running:
            label = f"自动绑定 WeGame 的 {self.qq_account_count} 个 QQ"
            self._set_rotation_summary(label)
            self._start_tasks([RunnerTask(self.account_slot, "WeGameAutoBind", label)])

    def start_native_launch_probe(self) -> None:
        if not self.native_accounts or self.is_running:
            return
        from agent.native_launcher import native_profile_dir

        slot = self.account_slot
        if not (native_profile_dir(slot, PROJECT_ROOT) / "profile.json").is_file():
            hint = "WeGame 请点「自动绑定已登录的 QQ」。其他启动器请点「绑定当前本地账号」。"
            self._set_rotation_summary(f"账号 {slot} · {hint}")
            self.toast_requested.emit("info", f"账号 {slot} 尚未绑定", hint)
            return
        self._launch_probe_error = ""
        self._set_rotation_summary(f"账号 {slot} · 正在测试启动")
        self._start_tasks([RunnerTask(slot, "NativeLaunchProbe", f"账号 {slot} · 测试启动")])

    def start_qq_rotation(self, task_name: str, *, loop: bool = False, only_slot: int | None = None) -> None:
        if self.is_running or not self.qq_slots_supported or (not self.native_accounts and self.qq_account_count < 2):
            return
        if task_name not in ("BlackSiteProfitCraftEntry", "BlackSiteAutoCraftEntry"):
            raise ValueError("QQ 轮换需要单次收菜任务")
        if not self._prepare_account_configs(self.qq_account_count):
            return
        if self.native_accounts:
            from agent.native_launcher import load_native_profile, validate_native_profiles
            try:
                if only_slot is None:
                    validate_native_profiles(self.qq_account_count, root=PROJECT_ROOT)
                else:
                    load_native_profile(only_slot, root=PROJECT_ROOT)
            except (OSError, ValueError, RuntimeError) as exc:
                self.toast_requested.emit("warning", "请先绑定本地账号", str(exc))
                return
        tasks = [] if self.native_accounts else self._close_other_profiles(DEFAULT_ACCOUNT_SLOT)
        self._rotation_task_name = task_name
        self._rotation_slots = tuple(range(1, self.qq_account_count + 1)) if only_slot is None else (only_slot,)
        self._batch_results = {}
        self._background_rotation = self.native_background
        if loop:
            self._rotation_schedule = RotationSchedule(self.qq_account_count, only_slot=only_slot)
            self._native_idle_loop = self.native_accounts and self.gui_settings.get("native_sleep_between_visits") is True
        else:
            tasks.extend(self._rotation_task(slot) for slot in self._rotation_slots)
        self._set_rotation_summary("正在循环轮换收菜…" if loop else "正在轮换收菜…")
        self._start_tasks(tasks)

    def _rotation_task(self, slot: int) -> RunnerTask:
        mode = "循环轮换收菜" if self._rotation_schedule is not None else "轮换收菜"
        return RunnerTask(slot, self._rotation_task_name, f"{mode} · 账号 {slot}/{self.qq_account_count}", rotation=True)

    def _close_other_profiles(self, slot: int) -> list[RunnerTask]:
        return [
            RunnerTask(other, "", f"退出账号 {other} 的云游戏", close_shell=True)
            for other in range(DEFAULT_ACCOUNT_SLOT, MAX_ACCOUNT_SLOTS + 1)
            if other != slot and _find_preview_hwnd("prod", "cloud", other)
        ]

    def _start_tasks(self, tasks: list[RunnerTask], *, after_tasks: Callable[[], None] | None = None) -> None:
        self._pending_tasks.extend(tasks)
        self._after_tasks = after_tasks
        self._stop_requested = False
        self._advance_tasks()

    def _advance_tasks(self) -> None:
        if self._pending_tasks:
            self._start_runner(self._pending_tasks.popleft())
        elif self._rotation_schedule is not None:
            self._advance_rotation_loop(time.time())
        elif self._after_tasks is not None:
            launch = self._after_tasks
            self._after_tasks = None
            launch()
        else:
            self._finish_tasks()

    def _advance_rotation_loop(self, now: float) -> None:
        schedule = self._rotation_schedule
        if schedule is None or self._runner_proc is not None or self._stop_requested:
            return
        upcoming = schedule.next_account()
        if upcoming is None:
            self._finish_tasks(interrupted=True)
            return
        slot, due_at = upcoming
        if due_at <= now:
            if (self._native_idle_loop or self._background_rotation) and not self._desktop_available_for_visit(slot, now):
                return
            self._cancel_native_wake()
            self._rotation_wake_at = None
            self._set_rotation_summary(self._rotation_results_text() or "正在循环轮换收菜…")
            self._start_runner(self._rotation_task(slot))
            return

        wake_time = datetime.fromtimestamp(due_at).strftime("%m-%d %H:%M:%S")
        if self._native_idle_loop:
            self._wait_for_desktop(slot, due_at, f"下次收菜 {wake_time}", wake=True)
            return
        self._rotation_wake_at = due_at
        label = f"等待账号 {slot} · {wake_time}"
        if self._current_task_label != label:
            self._current_task_label = label
            summary = self._rotation_results_text()
            self._set_rotation_summary(f"下次收菜：账号 {slot}，{wake_time}\n{summary}")
            self.log_received.emit(f"[GUI] 循环轮换等待中，预计 {wake_time} 再次处理账号 {slot}")
            self.task_state_changed.emit(True, label)

    def _desktop_available_for_visit(self, slot: int, now: float) -> bool:
        from agent import native_power
        from agent.native_client import game_process_running

        if not native_power.desktop_ready():
            self._wait_for_desktop(slot, now + 3, "等待 Windows 会话解锁或恢复连接")
            return False
        if not self._background_rotation:
            idle = native_power.idle_seconds()
            if idle is None:
                self._wait_for_desktop(slot, now + 10, "等待 Windows 提供桌面空闲状态")
                return False
            if idle < native_power.DESKTOP_IDLE_SECONDS:
                retry_at = now + max(1, native_power.DESKTOP_IDLE_SECONDS - idle)
                self._wait_for_desktop(slot, retry_at, "等待键鼠空闲 5 分钟", wake=True)
                return False
            if native_power.display_in_use():
                self._wait_for_desktop(slot, now + 10, "等待全屏、演示或显示占用结束")
                return False
        try:
            if game_process_running():
                self._wait_for_desktop(slot, now + 15, "等待已打开的本地游戏退出")
                return False
        except OSError:
            self._wait_for_desktop(slot, now + 15, "等待 Windows 提供游戏进程状态")
            return False
        return True

    def _cancel_native_wake(self) -> None:
        if self._native_wake_timer is not None:
            self._native_wake_timer.close()
            self._native_wake_timer = None

    def _wait_for_desktop(self, slot: int, retry_at: float, reason: str, *, wake: bool = False) -> None:
        if not wake or retry_at != self._rotation_wake_at:
            self._cancel_native_wake()
            if wake:
                from agent.native_power import NativeWakeTimer
                try:
                    self._native_wake_timer = NativeWakeTimer(retry_at)
                    self._native_wake_warning = False
                except OSError as exc:
                    if not self._native_wake_warning:
                        self.log_received.emit(f"[GUI] Windows 无法设置唤醒定时器：{exc}")
                        self.toast_requested.emit("warning", "定时唤醒不可用", "电脑保持运行或下次手动唤醒后会继续收菜")
                    self._native_wake_warning = True
        self._rotation_wake_at = retry_at
        label = f"账号 {slot} · {reason}"
        if wake:
            label += " · 已请求定时唤醒" if self._native_wake_timer is not None else " · 等待电脑自行唤醒"
        if label != self._current_task_label:
            self._current_task_label = label
            self._set_rotation_summary("\n".join(filter(None, (label, self._rotation_results_text()))))
            self.log_received.emit(f"[GUI] {label}")
            self.task_state_changed.emit(True, label)

    def _start_runner(self, task: RunnerTask) -> None:
        self._rotation_next_run_at = None
        args = ["-X", "utf8", "-u", str(PROJECT_ROOT / "maa_runner.py"), "--account-slot", str(task.slot)]
        if task.name == "NativeBackgroundProbe":
            args = ["-X", "utf8", "-u", "-m", "agent.native_background_probe"]
        elif task.name == "WeGameAutoBind":
            args = ["-X", "utf8", "-u", "-m", "agent.wegame_auto_bind", "--count", str(self.qq_account_count)]
        elif task.name == "NativeLaunchProbe":
            args = ["-X", "utf8", "-u", "-m", "agent.native_launch_probe", "--account-slot", str(task.slot)]
            if self.native_background:
                args.append("--background")
        elif task.close_shell:
            args.append("--close-existing-shell")
        else:
            try:
                ucfg = load_user_config(AccountPaths(task.slot).ensure_user_config())
                if not isinstance(ucfg, dict):
                    raise ValueError("制造配置必须是 YAML 键值表")
                keepalive = int(ucfg.get("cloud_keepalive_interval") or 180)
            except (OSError, TypeError, ValueError, OverflowError, YAMLError) as exc:
                self.log_received.emit(f"[GUI] 无法读取账号 {task.slot} 的配置：{exc}")
                self._handle_task_result(task, AccountRunExit.UNSAFE_TO_SWITCH, crashed=True)
                return
            env_name = "prod" if task.rotation else str(self.gui_settings.get("env", "prod"))
            ctrl = str(self.gui_settings.get("controller", "auto"))
            if task.rotation and ctrl == "auto":
                ctrl = "cloud"
            args.extend([
                "--env", env_name,
                "--task", task.name,
                "--level", str(self.gui_settings.get("profit_level", "all")),
                "--keepalive", str(keepalive),
                "--cdp-port", str(self.gui_settings.get("cdp_port", 9229)),
                "--save-draw" if self.gui_settings.get("save_draw") else "--no-save-draw",
            ])
            if ctrl != "auto":
                args.extend(["--controller", ctrl])
            if task.dry_run:
                args.append("--dry-run")
            if task.rotation:
                args.append("--finish-and-close")
                if self._background_rotation:
                    args.append("--native-background")
                    if self.gui_settings.get("native_foreground_entry") is True:
                        args.append("--native-foreground-entry")
                if self._rotation_schedule is not None:
                    args.extend(["--rotation-loop-step", str(self._rotation_nav_retries.get(task.slot, 0))])
                    if self._native_idle_loop:
                        args.append("--native-sleep-between-visits")
                    peer_due = self._rotation_schedule.next_other_due(task.slot)
                    if peer_due is not None:
                        args.extend(["--rotation-peer-due-at", str(peer_due)])
        proc = QProcess(self)
        proc.setWorkingDirectory(str(PROJECT_ROOT))
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)

        qenv = QProcessEnvironment.systemEnvironment()
        qenv.insert("PYTHONUTF8", "1")
        qenv.insert("PYTHONIOENCODING", "utf-8")
        qenv.insert("PYTHONUNBUFFERED", "1")
        if "--native-foreground-entry" in args or task.name in ("NativeLaunchProbe", "WeGameAutoBind"):
            qenv.insert(GUI_STOP_PIPE, "1")
        else:
            qenv.remove(GUI_STOP_PIPE)
        proc.setProcessEnvironment(qenv)

        proc.readyReadStandardOutput.connect(self._on_proc_output)
        proc.finished.connect(self._on_proc_finished)
        proc.errorOccurred.connect(self._on_proc_error)

        self._runner_proc = proc
        self._runner_task = task
        self._current_task_label = task.label
        self._stdout_buf = b""

        self.log_received.emit(f"═══ 启动任务 [{task.label}] ═══")
        self.task_state_changed.emit(True, task.label)
        proc.start(_resolve_python_exe(), args)

    def stop_maa_task(self) -> None:
        proc = self._runner_proc
        if not self.can_stop_task:
            return
        if proc is None:
            self._finish_tasks(stopped=True)
            return
        self._stop_requested = True
        self._pending_tasks.clear()
        self.task_state_changed.emit(True, "正在停止任务")
        self.log_received.emit("[GUI] 正在停止当前任务...")
        if self.foreground_entry_running:
            proc.write(STOP_COMMAND)
            proc.closeWriteChannel()
            # Give OCR and the foreground owner's finally block time to yield.
            QTimer.singleShot(15000, lambda: self._force_kill_if_still_running(proc))
            return
        proc.terminate()
        QTimer.singleShot(2500, lambda: self._force_kill_if_still_running(proc))

    def _force_kill_if_still_running(self, proc: QProcess) -> None:
        if self._runner_proc is proc and proc.state() != QProcess.ProcessState.NotRunning:
            proc.kill()

    def _on_proc_output(self) -> None:
        if self._runner_proc is None:
            return
        self._stdout_buf += bytes(self._runner_proc.readAllStandardOutput())
        while b"\n" in self._stdout_buf:
            raw_line, self._stdout_buf = self._stdout_buf.split(b"\n", 1)
            clean = _decode_bytes_line(raw_line)
            if clean:
                self._handle_runner_log(clean)

    def _handle_runner_log(self, line: str) -> None:
        task = self._runner_task
        if task and task.name == "WeGameAutoBind" and line.startswith("[自动绑定] "):
            self._set_rotation_summary(line.removeprefix("[自动绑定] ").strip())
        if task and task.name == "NativeLaunchProbe":
            prefix = f"[启动测试] 账号 {task.slot} 启动失败："
            if line.startswith(prefix):
                self._launch_probe_error = line[len(prefix):].strip()
        if self._rotation_schedule is not None and task and task.rotation and line.startswith(ROTATION_PLAN_PREFIX):
            try:
                plan = json.loads(line[len(ROTATION_PLAN_PREFIX):])
                due_at = float(plan["next_run_at"])
                datetime.fromtimestamp(due_at)  # 验证为本机可显示的有限时间戳。
                retries = plan["nav_retries"]
                if due_at <= 0 or type(retries) is not int or retries not in range(3):
                    raise ValueError
                self._rotation_next_run_at = due_at
                self._rotation_nav_retries[task.slot] = retries
            except (KeyError, OSError, OverflowError, TypeError, ValueError):
                self.log_received.emit("[GUI] 子进程返回了无效的轮换唤醒计划")
            return
        self.log_received.emit(line)
        if task and task.slot == self.account_slot and not task.close_shell:
            self._parse_log_line(line)

    def _on_proc_finished(self, exit_code: int, exit_status: QProcess.ExitStatus) -> None:
        proc = self._runner_proc
        task = self._runner_task
        if proc is None or task is None:
            return
        self._on_proc_output()
        if self._stdout_buf.strip():
            clean = _decode_bytes_line(self._stdout_buf)
            if clean:
                self._handle_runner_log(clean)
        self._stdout_buf = b""

        self._runner_proc = None
        self._runner_task = None
        proc.deleteLater()
        self._cloud_sleeping_until = ""
        self.log_received.emit(f"═══ 任务结束 [{task.label}] (exit={exit_code}) ═══")
        try:
            if task.slot == self.account_slot and not task.close_shell:
                self._refresh_account_snapshot()
                if not task.dry_run and task.name in (
                    "BlackSiteProfitCraftEntry", "BlackSiteAutoCraftEntry", "BlackSiteProfitLoopEntry", "BlackSiteCraftLoopEntry"
                ):
                    self.queue_updated.emit()
        except (OSError, ValueError, TypeError, OverflowError) as exc:
            self.log_received.emit(f"[GUI] 无法刷新账号 {task.slot} 的状态：{exc}")
        finally:
            self._handle_task_result(task, exit_code, crashed=exit_status != QProcess.ExitStatus.NormalExit)

    def _refresh_account_snapshot(self) -> None:
        self.profit_plan = load_cached_profit_plan(self.account.profit_plan) or {}
        self.profit_plan_updated.emit(self.profit_plan)
        self.excludes = load_persisted_excludes(self.account.profit_exclude)
        self.excludes_updated.emit(self.excludes)
        if self.account.bench_state.is_file():
            self._load_bench_state()
        else:
            for b in self.benches.values():
                if b.status == "claiming":
                    b.status = "completed"
                elif b.status == "starting":
                    b.status = "idle"
        self.benches_updated.emit()
        self._poll_files(force=True)

    def _handle_task_result(self, task: RunnerTask, exit_code: int, *, crashed: bool) -> None:
        # The user may press Stop just after the binding worker saved the
        # profiles, before Qt delivers its final line and finished signal.
        binding_saved = (task.name == "WeGameAutoBind" and not crashed and exit_code == 0
                         and self.rotation_summary.startswith("已完成 "))
        if self._stop_requested and not binding_saved:
            if task.name == "NativeLaunchProbe":
                self._set_rotation_summary(f"账号 {task.slot} · 已停止启动测试")
            elif task.name == "WeGameAutoBind":
                self._set_rotation_summary("已停止自动绑定")
            self._finish_tasks(stopped=True)
            return
        if task.name == "WeGameAutoBind":
            success = not crashed and exit_code == 0
            result = self.rotation_summary
            if success and not result.startswith("已完成"):
                result = "自动绑定已完成"
            elif not success and not result.startswith("失败"):
                result = "自动绑定中断，请查看运行日志。"
            self._set_rotation_summary(result)
            self._finish_tasks()
            self.toast_requested.emit("success" if success else "warning", task.label, result)
            return
        if task.name == "NativeLaunchProbe":
            success = not crashed and exit_code == 0
            result = "游戏窗口已打开" if success else f"启动失败。{self._launch_probe_error or '测试进程意外退出，请查看运行日志。'}"
            self._set_rotation_summary(f"账号 {task.slot} · {result}")
            self._finish_tasks()
            self.toast_requested.emit("success" if success else "warning", task.label, result)
            return
        if task.close_shell and not crashed and exit_code == AccountRunExit.FINISHED:
            self._advance_tasks()
            return
        if task.rotation or task.close_shell:
            result = AccountRunExit.UNSAFE_TO_SWITCH
            if task.rotation and not crashed:
                try:
                    result = AccountRunExit(exit_code)
                except ValueError:
                    pass
            schedule = self._rotation_schedule
            if result == AccountRunExit.DESKTOP_UNAVAILABLE:
                if schedule is not None and (self._native_idle_loop or self._background_rotation):
                    self._wait_for_desktop(task.slot, time.time() + 3, "桌面状态已改变，等待重新检查")
                    return
                result = AccountRunExit.UNSAFE_TO_SWITCH
            if (schedule is not None and self._rotation_next_run_at is None
                    and result in (AccountRunExit.FINISHED, AccountRunExit.PARTIAL)):
                self.log_received.emit(f"[GUI] 账号 {task.slot} 已退出游戏，但未收到下一次唤醒时间")
                result = AccountRunExit.FAILED
            reason = ACCOUNT_RUN_LABELS[result]
            self.log_received.emit(f"[GUI] 账号 {task.slot}：{reason}")
            if self._batch_results is not None:
                self._batch_results[task.slot] = result
            if result != AccountRunExit.UNSAFE_TO_SWITCH:
                if schedule is not None:
                    scheduled = schedule.record_result(task.slot, result, time.time(), self._rotation_next_run_at)
                    if result == AccountRunExit.FAILED and not scheduled:
                        self.log_received.emit(f"[GUI] 账号 {task.slot} 已达到连续重试上限，本次循环暂停该账号")
                self._advance_tasks()
            else:
                batch = self._batch_results is not None
                self._finish_tasks(interrupted=True)
                if not batch:
                    self.toast_requested.emit("warning", "账号切换已暂停", f"请先关闭账号 {task.slot} 的云游戏")
            return
        self._finish_tasks()
        if not crashed and exit_code == 0:
            self.toast_requested.emit("success", "任务执行完成", f"{task.label} 已完成")
        else:
            self.toast_requested.emit("warning", "任务已中止或失败", f"{task.label} 退出码 {exit_code}")

    def _set_rotation_summary(self, summary: str) -> None:
        self.rotation_summary = summary
        self.rotation_summary_changed.emit(summary)

    def _rotation_results_text(self) -> str:
        return " · ".join(
            f"账号 {slot} {ACCOUNT_RUN_LABELS[result]}" for slot, result in (self._batch_results or {}).items()
        )

    def _finish_tasks(self, *, stopped: bool = False, interrupted: bool = False) -> None:
        self._cancel_native_wake()
        self._native_idle_loop = False
        self._background_rotation = False
        self._native_wake_warning = False
        self._pending_tasks.clear()
        self._after_tasks = None
        self._rotation_schedule = None
        self._rotation_task_name = ""
        slots = self._rotation_slots
        self._rotation_slots = ()
        self._rotation_next_run_at = None
        self._rotation_wake_at = None
        self._rotation_nav_retries.clear()
        self._stop_requested = False
        self._current_task_label = ""
        results = self._batch_results
        summary = self._rotation_results_text()
        self._batch_results = None
        self.task_state_changed.emit(False, "")
        if results is not None:
            title = "轮换结束"
            if interrupted:
                title = "轮换已暂停"
            elif stopped:
                title = "轮换已停止"
            if stopped or interrupted:
                pending = [str(slot) for slot in slots if slot not in results]
                if pending:
                    summary = " · ".join(filter(None, (summary, f"未运行账号 {'、'.join(pending)}")))
                self._set_rotation_summary(f"{title} · {summary}" if summary else title)
            else:
                self._set_rotation_summary(summary or title)
            all_finished = bool(results) and all(result == AccountRunExit.FINISHED for result in results.values())
            level = "success" if all_finished and not stopped else "warning"
            self.toast_requested.emit(level, title, summary or title)
        elif stopped:
            self.toast_requested.emit("info", "任务已停止", "已取消后续任务")

    def _on_proc_error(self, err: QProcess.ProcessError) -> None:
        if err == QProcess.ProcessError.FailedToStart:
            self.log_received.emit("[GUI] ❌ 无法启动 maa_runner.py 进程")
            self.toast_requested.emit("error", "启动失败", "无法启动 Python 子进程，请检查环境")
            self._on_proc_finished(-1, QProcess.ExitStatus.CrashExit)

    # ---------- 解析 MaaCraft 实时日志更新 4 制造台卡片 ----------

    _RE_BENCH_LINE = re.compile(r"-\s+\S+\((tech|work|medical|armor)\s*\):\s*(.+)")
    _RE_TIME = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})")
    _RE_CRAFT_START = re.compile(r"开始制造\s+(.+)$")
    _RE_CLOUD_SLEEP_WAKE = re.compile(r"已退出云游戏(?:并关闭外壳)?省时长.*?预计\s+(\d{2}:\d{2}:\d{2})")
    _RE_CLAIM_START = re.compile(r"收取\s+(\S+)\s+完成物品")
    _RE_CLAIM_OK = re.compile(r"(\S+)\s+领取成功")
    _RE_ENTER_CRAFT = re.compile(r"进入\s+(\S+)\s+尝试第\s*\d+\s*候选:\s*(.+?)\s*\(")
    _LABEL_TO_DEP = {label: dep for dep, label in DEPARTMENT_LABELS.items()}

    def _load_bench_state(self) -> None:
        path = self.account.bench_state
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self._last_bench_mtime = path.stat().st_mtime
        except Exception:
            return
        raw_benches = data.get("benches") if isinstance(data, dict) else None
        if not isinstance(raw_benches, dict):
            return
        now = time.time()
        running = self._runner_task is not None and self._runner_task.slot == self.account_slot
        for dep in DEPARTMENTS:
            item = raw_benches.get(dep)
            if not isinstance(item, dict):
                continue
            b = self.benches[dep]
            status = str(item.get("status") or "unknown")
            try:
                finish_ts = float(item.get("finish_ts") or 0.0)
            except (ValueError, TypeError, OverflowError):
                continue
            if not math.isfinite(finish_ts):
                continue
            note = str(item.get("note") or "")
            if running and (
                (b.status == "starting" and status == "idle")
                or (b.status == "claiming" and status == "completed")
            ):
                continue
            if status == "crafting" and finish_ts > 0:
                rem = int(round(finish_ts - now))
                if rem > 0:
                    b.status = "crafting"
                    b.finish_ts = finish_ts
                    b.remaining_sec = rem
                    b.note = note or "制造中"
                else:
                    b.status = "completed"
                    b.finish_ts = 0.0
                    b.remaining_sec = 0
                    b.note = "预计已完工，待领取"
            else:
                b.status = status
                b.finish_ts = 0.0
                b.remaining_sec = 0
                b.note = note

    def _save_bench_state(self) -> None:
        try:
            benches_payload: dict[str, dict[str, Any]] = {}
            for dep, b in self.benches.items():
                persisted_status = b.status
                if persisted_status == "claiming":
                    persisted_status = "completed"
                elif persisted_status == "starting":
                    persisted_status = "idle"
                benches_payload[dep] = {
                    "status": persisted_status,
                    "finish_ts": round(b.finish_ts, 3) if persisted_status == "crafting" else 0.0,
                    "note": b.note,
                }
            payload = {
                "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "benches": benches_payload,
            }
            path = self.account.bench_state
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, path)
            self._last_bench_mtime = path.stat().st_mtime
        except Exception:
            pass

    def _parse_log_line(self, line: str) -> None:
        sm = self._RE_CLOUD_SLEEP_WAKE.search(line)
        if sm:
            self._cloud_sleeping_until = sm.group(1)
            return
        if (
            "休眠结束，正在自动唤醒云游戏外壳" in line
            or "已匹配云游戏外壳窗口" in line
            or "云游戏外壳已启动" in line
        ):
            self._cloud_sleeping_until = ""

        m = self._RE_BENCH_LINE.search(line)
        if m:
            dep = m.group(1)
            rest = m.group(2)
            b = self.benches[dep]
            if "仓库满" in rest:
                b.status = "stash_full"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = "仓库空间不足，等待人工清仓"
            elif "空闲中" in rest:
                b.status = "idle"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = "当前空闲"
            elif "已完成" in rest:
                b.status = "completed"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = "已完成，待领取"
            else:
                tm = self._RE_TIME.search(rest)
                if tm:
                    h, mm, ss = int(tm.group(1)), int(tm.group(2)), int(tm.group(3))
                    secs = h * 3600 + mm * 60 + ss
                    b.status = "crafting"
                    b.remaining_sec = secs
                    b.finish_ts = time.time() + secs
                    b.note = "制造中"
            self._save_bench_state()
            self.benches_updated.emit()
            return

        if "特勤处满仓告警" in line:
            for dep in DEPARTMENTS:
                if f"({dep})" in line:
                    self.benches[dep].status = "stash_full"
                    self.benches[dep].remaining_sec = 0
                    self.benches[dep].finish_ts = 0.0
                    self.benches[dep].note = "仓库空间不足"
                    self._save_bench_state()
                    self.benches_updated.emit()
                    return

        cm = self._RE_CLAIM_START.search(line)
        if cm:
            dep = self._LABEL_TO_DEP.get(cm.group(1))
            if dep:
                b = self.benches[dep]
                b.status = "claiming"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = "正在领取产物..."
                self.benches_updated.emit()
            return

        co = self._RE_CLAIM_OK.search(line)
        if co:
            dep = self._LABEL_TO_DEP.get(co.group(1))
            if dep:
                b = self.benches[dep]
                b.status = "idle"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = "已领取，准备制造"
                self._save_bench_state()
                self.benches_updated.emit()
            return

        em = self._RE_ENTER_CRAFT.search(line)
        if em:
            dep = self._LABEL_TO_DEP.get(em.group(1))
            if dep:
                b = self.benches[dep]
                b.status = "starting"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = f"开造中: {em.group(2).strip()}"
                self.benches_updated.emit()
            return

    # ---------- 定时器与文件监听 ----------

    def _on_second_tick(self) -> None:
        now = time.time()
        if self._rotation_wake_at is not None and now >= self._rotation_wake_at:
            self._advance_rotation_loop(now)
        changed = False
        completed_now = False
        for b in self.benches.values():
            if b.status == "crafting" and b.finish_ts > 0:
                rem = max(0, int(round(b.finish_ts - now)))
                if rem != b.remaining_sec:
                    b.remaining_sec = rem
                    changed = True
                if rem == 0:
                    b.status = "completed"
                    b.finish_ts = 0.0
                    b.note = "预计已完工，待领取"
                    changed = True
                    completed_now = True
        if completed_now:
            self._save_bench_state()
        if changed:
            self.benches_updated.emit()
        self._poll_files(force=False)

    def _latest_capture_path(self) -> Path:
        prod_p = self.account.captures_dir / "latest.png"
        if self.is_release_mode:
            return prod_p
        env = str(self.gui_settings.get("env", "prod"))
        dev_p = PROJECT_ROOT / "captures" / "dev" / "latest.png"
        if env == "dev" and dev_p.is_file():
            return dev_p
        if prod_p.is_file():
            return prod_p
        return dev_p if self.account_slot == DEFAULT_ACCOUNT_SLOT and dev_p.is_file() else prod_p

    def _poll_files(self, *, force: bool) -> None:
        # 1. 最新截图
        cap = self._latest_capture_path()
        if cap.is_file():
            mtime = cap.stat().st_mtime
            if force or mtime != self._last_capture_mtime:
                self._last_capture_mtime = mtime
                self.screenshot_updated.emit(str(cap))

        # 2. 外部更新的制造台倒计时持久化文件
        bench_path = self.account.bench_state
        if bench_path.is_file():
            mtime = bench_path.stat().st_mtime
            if not force and mtime != self._last_bench_mtime:
                self._load_bench_state()
                self.benches_updated.emit()

        # 3. 满仓告警文件
        alert_path = self.account.stash_alert
        if alert_path.is_file():
            mtime = alert_path.stat().st_mtime
            if force or mtime != self._last_alert_mtime:
                self._last_alert_mtime = mtime
                self.stash_alert = self._load_stash_alert()
                blocked = self.stash_alert.get("blocked_departments") or {}
                for dep in blocked:
                    if dep in self.benches:
                        self.benches[dep].status = "stash_full"
                        self.benches[dep].note = str(blocked[dep].get("reason") or "仓库空间不足")
                self.stash_alert_updated.emit(self.stash_alert)
                self.benches_updated.emit()
        elif self._last_alert_mtime != 0.0 or (force and self.stash_alert):
            self._last_alert_mtime = 0.0
            self.stash_alert = {}
            self.stash_alert_updated.emit({})

    def _append_session_log_file(self, line: str) -> None:
        """将 GUI 原始运行日志持久化到 debug/gui_session.log（超 2 MB 自动截留最近 1 MB），避免重启后反馈无 GUI 日志。"""
        try:
            GUI_SESSION_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            if GUI_SESSION_LOG_PATH.is_file() and GUI_SESSION_LOG_PATH.stat().st_size > _GUI_SESSION_ROTATE_BYTES:
                raw = GUI_SESSION_LOG_PATH.read_bytes()[-_GUI_SESSION_KEEP_BYTES:]
                nl = raw.find(b"\n")
                if nl >= 0:
                    raw = raw[nl + 1 :]
                GUI_SESSION_LOG_PATH.write_bytes(raw)
            with GUI_SESSION_LOG_PATH.open("a", encoding="utf-8", errors="replace") as f:
                f.write(line + "\n")
        except Exception:
            pass

    def _flush_log_spam_summary(self) -> None:
        if self._log_spam_repeat_count > 0:
            ts = datetime.now().strftime("%H:%M:%S")
            note = f"[{ts}] ... [上述底层错误连续刷屏重复 {self._log_spam_repeat_count} 次，已自动折叠] ..."
            self._raw_log_history.append(note)
            self._append_session_log_file(note)
            self._log_spam_repeat_count = 0

    def _on_raw_log_received(self, raw_line: str) -> None:
        entry = format_log_entry(raw_line)
        formatted = f"[{entry.timestamp}] {entry.raw_text}"

        # 对高频底层截屏报错等刷屏行做折叠，避免几千条重复错误把前序有效业务日志顶出缓存
        spam_sig = ""
        if any(k in entry.raw_text for k in ("PrintWindowScreencap", "Win32ControlUnitMgr::screencap", "handle_screencap")):
            spam_sig = _RE_LOG_SPAM_SIG.sub("", entry.raw_text).strip()

        if spam_sig and spam_sig == self._last_log_spam_sig:
            self._log_spam_repeat_count += 1
        else:
            self._flush_log_spam_summary()
            self._last_log_spam_sig = spam_sig
            self._raw_log_history.append(formatted)
            self._append_session_log_file(formatted)
            if len(self._raw_log_history) > 8000:
                self._raw_log_history = self._raw_log_history[-6000:]

        self.log_entry_received.emit(entry)

    def get_raw_log_history(self) -> list[str]:
        self._flush_log_spam_summary()
        return list(self._raw_log_history)

    def check_for_updates(self, *, manual: bool = False) -> None:
        """异步检查 GitHub 最新版本。"""
        if self._update_checking:
            if manual:
                self.toast_requested.emit("info", "检查更新", "正在检查最新版本，请稍候...")
            return
        self._update_checking = True
        worker = UpdateCheckWorker(
            manual=manual,
            mirror_mode=str(self.gui_settings.get("update_mirror_mode", "auto")),
            custom_mirror=str(self.gui_settings.get("update_mirror_url", "")),
            parent=self,
        )

        def _on_ok(info: UpdateInfo, is_manual: bool) -> None:
            self._update_checking = False
            self.latest_update_info = info
            self.update_check_finished.emit(info, is_manual)

        def _on_err(err: str, is_manual: bool) -> None:
            self._update_checking = False
            self.update_check_failed.emit(err, is_manual)

        worker.found_info.connect(_on_ok)
        worker.failed.connect(_on_err)
        self._track_worker(worker)
        worker.start()

    def _track_worker(self, worker: QThread) -> None:
        self._workers.append(worker)
        worker.finished.connect(lambda: self._workers.remove(worker) if worker in self._workers else None)
