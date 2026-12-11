"""Replay calibrated, visible controls in the local Windows game launcher."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
from PIL import Image
from PySide6.QtCore import QLockFile

from agent.accounts import AccountPaths, MAX_ACCOUNT_SLOTS, PROJECT_ROOT
from agent.native_background import bitmap_rgb, capture_background_client, physical_pixels as _physical_pixels


PATCH_SIZE = (96, 40)
ACCOUNT_ROW_SIZE = (128, 24)
MAX_STEPS = 24
STEP_TIMEOUT = 40
GAME_START_TIMEOUT = 150
DIRECT_START_GRACE = 45
ADMIN_GUIDANCE = ("请先退出 MaaDeltaForce，再右键本项目的 start_gui.bat（便携版为 DeltaForceMaa.exe），"
                  "选择“以管理员身份运行”并确认 Windows 提示，然后重新开始轮换。")


@dataclass(frozen=True)
class LauncherStep:
    exe: Path
    window_class: str
    client_size: tuple[int, int]
    point: tuple[int, int]
    image: Image.Image
    account_row: bool = False
    login_entry: bool = False
    direct_after: bool = False
    wegame_avatar: bool = False


@dataclass(frozen=True)
class NativeProfile:
    uid: str
    launcher: Path
    steps: tuple[LauncherStep, ...]
    wegame_direct: bool = False


class _GameStarting(Exception):
    """An already requested game started while checking a library fallback control."""


class _LauncherWindowChanged(Exception):
    """Recheck the recorded entry when a login dialog appears or a modal blocks input."""


def native_profile_dir(slot: int, root: Path = PROJECT_ROOT) -> Path:
    account = AccountPaths(slot, root)
    return account.project_root / "config" / "accounts" / "native" / str(account.slot)


def _launcher_path(launcher: str | Path) -> Path:
    path = Path(launcher)
    if not path.is_absolute() or path.suffix.lower() not in {".exe", ".lnk"} or not path.is_file():
        raise ValueError("请选择本机已安装的启动器 .exe 或其 .lnk 快捷方式")
    return path.resolve()


def _validate_profile(uid: str, launcher: str | Path, steps: Sequence[LauncherStep],
                      *, wegame_direct: bool = False) -> NativeProfile:
    if not re.fullmatch(r"[0-9]{5,24}", uid):
        raise ValueError("请填写游戏中显示的完整数字 UID（5–24 位）")
    if not 1 <= len(steps) <= MAX_STEPS:
        raise ValueError(f"请录制 1–{MAX_STEPS} 个启动器操作")
    launcher = _launcher_path(launcher)
    if type(wegame_direct) is not bool:
        raise ValueError("无效的 WeGame 直启设置")
    if wegame_direct:
        from agent.wegame_entry import resolve_wegame_launcher
        resolve_wegame_launcher(launcher)
        login = _direct_login_index(steps)
        if (steps[login].account_row or not any(s.account_row for s in steps[:login])
                or any(s.account_row or s.login_entry for s in steps[login + 1:])):
            raise ValueError("WeGame 直启需要依次录制目标 QQ 账号行和登录按钮")
    elif any(s.direct_after for s in steps):
        raise ValueError("普通启动模式不能设置直启点")
    _entry_points(steps)
    for index, step in enumerate(steps):
        if not step.exe.is_absolute() or step.exe.suffix.lower() != ".exe" or not step.window_class:
            raise ValueError("启动器步骤缺少窗口所属程序或窗口类名")
        w, h = step.client_size
        x, y = step.point
        size = ACCOUNT_ROW_SIZE if step.account_row else PATCH_SIZE
        if w < size[0] or h < size[1] or not (0 <= x < w and 0 <= y < h):
            raise ValueError("启动器步骤指向的坐标超出窗口范围")
        if step.image.size != size or not _distinctive(step.image):
            raise ValueError("按钮截图缺少可辨识的内容，请指向可见文字或图标重新录制")
        if type(step.wegame_avatar) is not bool:
            raise ValueError("WeGame 头像标记无效")
        if step.wegame_avatar and (
            step.account_row or step.login_entry or step.direct_after
            or launcher.name.lower() != "wegame.exe" or not _wegame_webhelper(step.exe)
            or launcher.parent != step.exe.parent.parent
            or not any(s.login_entry for s in steps[index+2:])
            or any(s.login_entry or s.wegame_avatar for s in steps[:index])
        ):
            raise ValueError("WeGame 头像必须是同一游戏库内打开切换用户菜单的步骤")
    return NativeProfile(uid, launcher, tuple(steps), wegame_direct)


def _entry_points(steps: Sequence[LauncherStep]) -> tuple[int, ...]:
    checkpoints = [index for index, step in enumerate(steps) if step.login_entry]
    if not checkpoints:
        return (0,)
    if len(checkpoints) > 1:
        raise ValueError("每个账号只能标记一个登录页起点")
    index = checkpoints[0]
    if not any(step.account_row for step in steps[index:]):
        raise ValueError("登录页起点或其后必须包含明确标记的账号列表项")
    return (0, index) if index else (0,)


def _direct_login_index(steps: Sequence[LauncherStep]) -> int:
    marked = [i for i, step in enumerate(steps) if step.direct_after]
    if len(marked) > 1:
        raise ValueError("每个账号只能设置一个直启点")
    return marked[0] if marked else len(steps) - 1


def _distinctive(image: Image.Image) -> bool:
    # 空白、纯色或只有零星像素的背景不能作为账号按钮的识别依据。
    gray = np.asarray(image.convert("L"))
    return int(np.percentile(gray, 98)) - int(np.percentile(gray, 2)) >= 28


@contextmanager
def _profile_lock(folder: Path):
    lock = QLockFile(str(folder / "profile.lock"))
    if not lock.tryLock(3000):
        raise OSError("启动器配置正被占用，请稍后再试")
    try:
        yield
    finally:
        lock.unlock()


def _atomic_write(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        tmp_path = Path(temp.name)
    try:
        tmp_path.write_bytes(data)
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def save_native_profile(slot: int, uid: str, launcher: str | Path, steps: Sequence[LauncherStep],
                        root: Path = PROJECT_ROOT, *, wegame_direct: bool = False,
                        new_only: bool = False) -> NativeProfile:
    profile = _validate_profile(uid.strip(), launcher, steps, wegame_direct=wegame_direct)
    folder = native_profile_dir(slot, root)
    folder.mkdir(parents=True, exist_ok=True)
    with _profile_lock(folder):
        if new_only and (folder / "profile.json").exists():
            raise FileExistsError(f"账号 {slot} 已有本地绑定")
        rows = []
        used = set()
        for step in profile.steps:
            buf = io.BytesIO()
            step.image.convert("RGB").save(buf, format="PNG")
            data = buf.getvalue()
            name = hashlib.sha256(data).hexdigest() + ".png"
            _atomic_write(folder / name, data)
            used.add(name)
            rows.append({"exe": str(step.exe), "window_class": step.window_class, "client_size": step.client_size,
                         "point": step.point, "image": name, "account_row": step.account_row,
                         "login_entry": step.login_entry})
            if step.direct_after:
                rows[-1]["direct_after"] = True
            if step.wegame_avatar:
                rows[-1]["wegame_avatar"] = True
        # Older runners interpret the last recorded step as a game launch.
        payload = {"version": 2 if wegame_direct else 1, "uid": profile.uid,
                   "launcher": str(profile.launcher), "steps": rows}
        if wegame_direct:
            payload["wegame_direct"] = True
        _atomic_write(folder / "profile.json", json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
        for path in folder.glob("*.png"):
            if re.fullmatch(r"[0-9a-f]{64}\.png", path.name) and path.name not in used:
                path.unlink(missing_ok=True)
    return profile


def _pair(value: object) -> tuple[int, int]:
    if not isinstance(value, list) or len(value) != 2 or any(type(v) is not int for v in value):
        raise ValueError("无效的启动器窗口坐标")
    return value[0], value[1]


def load_native_profile(slot: int, root: Path = PROJECT_ROOT) -> NativeProfile:
    folder = native_profile_dir(slot, root)
    path = folder / "profile.json"
    if not path.is_file():
        raise FileNotFoundError(f"账号 {slot} 尚未保存本地启动器配置")
    with _profile_lock(folder):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            version = data["version"]
            if (type(version) is not int or version not in (1, 2)
                    or not isinstance(data["steps"], list) or not 1 <= len(data["steps"]) <= MAX_STEPS):
                raise ValueError("启动器配置版本或步骤数量无效")
            direct = data.get("wegame_direct", False)
            if type(direct) is not bool or direct != (version == 2):
                raise ValueError("启动器配置版本与直启选项不匹配")
            steps = []
            for row in data["steps"]:
                name = row["image"]
                account_row = row.get("account_row", False)
                login_entry = row.get("login_entry", False)
                direct_after = row.get("direct_after", False)
                avatar = row.get("wegame_avatar", False)
                if any(type(flag) is not bool for flag in (account_row, login_entry, direct_after, avatar)):
                    raise ValueError("账号行或登录页起点标记无效")
                size = ACCOUNT_ROW_SIZE if account_row else PATCH_SIZE
                if not re.fullmatch(r"[0-9a-f]{64}\.png", name):
                    raise ValueError("无效的按钮图片路径")
                with Image.open(folder / name) as source:
                    if source.format != "PNG" or source.size != size:
                        raise ValueError("无效的启动器按钮截图")
                    image = source.convert("RGB")
                steps.append(LauncherStep(Path(row["exe"]), row["window_class"], _pair(row["client_size"]),
                                          _pair(row["point"]), image, account_row, login_entry, direct_after, avatar))
            return _validate_profile(data["uid"], data["launcher"], steps, wegame_direct=direct)
        except (AttributeError, KeyError, TypeError, OSError, ValueError) as exc:
            raise ValueError(f"账号 {slot} 的本地启动器配置无法使用：{exc}") from exc


def validate_native_profiles(count: int, root: Path = PROJECT_ROOT) -> dict[int, NativeProfile]:
    if type(count) is not int or not 1 <= count <= MAX_ACCOUNT_SLOTS:
        raise ValueError("本地账号数量应为 1–5")
    profiles = {slot: load_native_profile(slot, root) for slot in range(1, count + 1)}
    if len({p.uid for p in profiles.values()}) != len(profiles):
        raise ValueError("已启用的本地账号不能绑定相同游戏 UID")
    return profiles


def _window_exe(hwnd: int) -> Path:
    import win32api
    import win32process

    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    handle = win32api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    try:
        return Path(win32process.GetModuleFileNameEx(handle, 0)).resolve()
    finally:
        handle.Close()


def _integrity_level(pid: int) -> int:
    import win32api
    import win32con
    import win32security

    handle = win32api.OpenProcess(0x1000, False, pid)
    try:
        token = win32security.OpenProcessToken(handle, win32con.TOKEN_QUERY)
        try:
            sid, _ = win32security.GetTokenInformation(token, win32security.TokenIntegrityLevel)
            return sid.GetSubAuthority(sid.GetSubAuthorityCount() - 1)
        finally:
            token.Close()
    finally:
        handle.Close()


def _ensure_input_allowed(hwnd: int) -> None:
    import pywintypes
    import win32process

    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    try:
        if _integrity_level(pid) > _integrity_level(os.getpid()):
            raise PermissionError("启动器窗口的权限高于当前控制台，Windows 会阻止点击。" + ADMIN_GUIDANCE)
    except pywintypes.error as exc:
        if exc.winerror == 5:
            raise PermissionError("Windows 拒绝查询启动器窗口的权限。" + ADMIN_GUIDANCE) from exc
        raise


def _wegame_webhelper(exe: Path) -> bool:
    return exe.name.lower() == "browser.exe" and exe.parent.name.lower() in {"qbblink", "qbblinktrial"}


def _launcher_window(exe: Path, launcher: Path) -> bool:
    name, parent = exe.name.lower(), exe.parent.name.lower()
    target = _shortcut_command(launcher)[0] if launcher.suffix.lower() == ".lnk" else launcher
    if exe == target.resolve():
        return True
    if _wegame_webhelper(exe):
        # Both the standalone Tencent launcher and WeGame host native controls
        # in their own qbblink WebHelper. They are separate installations.
        return (target.name.lower() in {"wegame.exe", "delta_force_launcher.exe"}
                and target.resolve().parent == exe.parent.parent)
    return (name == "wegame.exe" or (name == "launcher.exe" and parent == "wegamelauncher")
            or (name == "client.exe" and parent == "tcls"))


def _patch_origin(point: tuple[int, int], client: tuple[int, int], size: tuple[int, int]) -> tuple[int, int]:
    return tuple(max(0, min(value - length // 2, extent - length))
                 for value, extent, length in zip(point, client, size))


def _grab_rect(x: int, y: int, w: int, h: int) -> Image.Image:
    import win32con
    import win32gui

    # BitBlt only the requested launcher control, including on negative-coordinate monitors.
    desktop = win32gui.GetDC(0)
    mem = win32gui.CreateCompatibleDC(desktop)
    bitmap = win32gui.CreateCompatibleBitmap(desktop, w, h)
    try:
        old = win32gui.SelectObject(mem, bitmap)
        try:
            win32gui.BitBlt(mem, 0, 0, w, h, desktop, x, y, win32con.SRCCOPY)
        finally:
            win32gui.SelectObject(mem, old)
        return bitmap_rgb(mem, bitmap, w, h)
    finally:
        win32gui.DeleteObject(bitmap)
        win32gui.DeleteDC(mem)
        win32gui.ReleaseDC(0, desktop)


def _root_at(point: tuple[int, int]) -> int:
    import win32gui
    hwnd = win32gui.WindowFromPoint(point)
    return win32gui.GetAncestor(hwnd, 2) if hwnd else 0


def _active_window(hwnd: int) -> bool:
    import win32con
    import win32gui
    # Account pickers can be owned popup windows that never take keyboard focus.
    foreground = win32gui.GetForegroundWindow()
    while hwnd:
        if hwnd == foreground:
            return True
        hwnd = win32gui.GetWindow(hwnd, win32con.GW_OWNER)
    return False


def _uncovered(hwnd: int, x: int, y: int, w: int, h: int) -> bool:
    return all(_root_at((px, py)) == hwnd for px in (x, x + w - 1) for py in (y, y + h - 1))


def capture_launcher_step(launcher: str | Path, *, account_row: bool = False, login_entry: bool = False) -> LauncherStep:
    import pywintypes
    import win32gui

    path = _launcher_path(launcher)
    size = ACCOUNT_ROW_SIZE if account_row else PATCH_SIZE
    try:
        with _physical_pixels():
            pos = win32gui.GetCursorPos()
            hwnd = _root_at(pos)
            if not hwnd or not _active_window(hwnd):
                raise ValueError("请将前台启动器置顶，再指向它的按钮")
            exe = _window_exe(hwnd)
            if not _launcher_window(exe, path):
                raise ValueError("光标下的窗口不属于所选启动器或支持的腾讯启动器")
            _ensure_input_allowed(hwnd)
            point = win32gui.ScreenToClient(hwnd, pos)
            w, h = win32gui.GetClientRect(hwnd)[2:]
            if w < size[0] or h < size[1] or not (0 <= point[0] < w and 0 <= point[1] < h):
                raise ValueError("请指向启动器客户区内的按钮")
            x, y = win32gui.ClientToScreen(hwnd, _patch_origin(point, (w, h), size))
            if not _uncovered(hwnd, x, y, *size):
                raise ValueError("启动器按钮被其他窗口遮挡")
            image = _grab_rect(x, y, *size)
            if not _distinctive(image):
                raise ValueError("此处缺少可辨识内容，请指向按钮文字或图标")
            return LauncherStep(exe, win32gui.GetClassName(hwnd), (w, h), point, image, account_row, login_entry)
    except pywintypes.error as exc:
        raise OSError(f"无法读取启动器窗口：{exc}") from exc


def _matching_windows(step: LauncherStep) -> list[int]:
    import pywintypes
    import win32gui

    matches = []
    def visit(hwnd, _):
        try:
            if win32gui.IsWindowVisible(hwnd) and win32gui.GetClassName(hwnd) == step.window_class:
                if _window_exe(hwnd) == step.exe:
                    matches.append(hwnd)
        except (OSError, pywintypes.error):
            pass  # Windows may disappear or belong to a different integrity level.
        return True
    win32gui.EnumWindows(visit, None)
    return matches


def _same_control(template: Image.Image, actual: Image.Image) -> bool:
    target = np.asarray(template, dtype=np.int16)
    current = np.asarray(actual.resize(template.size, Image.Resampling.BILINEAR), dtype=np.int16)
    error = np.max(np.abs(target - current), axis=2)
    # A single different digit in an account row should outweigh its mostly identical background.
    tile_error = error.reshape(template.height // 4, 4, template.width // 4, 4).mean(axis=(1, 3))
    # Compare foreground details separately: a similar blank background is not account evidence.
    background = np.median(target.reshape(-1, 3), axis=0)
    details = np.max(np.abs(target - background), axis=2) >= 28
    return bool(details.any() and tile_error.max() <= 28 and error.mean() <= 6 and error[details].mean() <= 12
                and (error[details] > 35).mean() <= 0.09)


def _step_matches(step: LauncherStep, actual: Image.Image) -> bool:
    if _same_control(step.image, actual):
        return True
    if (not step.login_entry or step.account_row or step.exe.name.lower() != "wegame.exe"
            or step.window_class != "TWINCONTROL" or step.image.size != PATCH_SIZE):
        return False
    from agent.wegame_binding_controls import same_login_arrow

    return same_login_arrow(step, actual)


def _row_offsets(template: Image.Image, column: Image.Image) -> list[int]:
    """Find candidate row tops from text edges, independent of a uniform hover highlight."""
    ref = np.diff(np.asarray(template.convert("L"), dtype=np.float32), axis=1)
    band = np.diff(np.asarray(column.convert("L"), dtype=np.float32), axis=1)
    count = len(band) - len(ref) + 1
    if count <= 0 or ref.shape[1] != band.shape[1]:
        return []
    norm = float(np.linalg.norm(ref))
    if not norm:
        return []
    numerator = np.zeros(count, dtype=np.float32)
    for row, detail in enumerate(ref):
        numerator += np.einsum("ij,j->i", band[row:row + count], detail)
    energy = np.r_[0., np.cumsum(np.sum(band * band, axis=1), dtype=np.float64)]
    denominator = norm * np.sqrt(np.maximum(energy[len(ref):] - energy[:-len(ref)], 1))
    score = numerator / denominator
    # Adjacent matching offsets describe one anti-aliased glyph row.
    indices = np.flatnonzero(score >= 0.84)
    groups = np.split(indices, np.flatnonzero(np.diff(indices) > 3) + 1)
    return [int(group[np.argmax(score[group])]) for group in groups if group.size]


def _replay_avatar(hwnd: int, step: LauncherStep, frame: Image.Image) -> tuple[int, int] | None:
    import win32gui
    from agent.wegame_binding_controls import Page, avatar_point

    if (not step.wegame_avatar or not _wegame_webhelper(step.exe) or _matching_windows(step) != [hwnd]
            or win32gui.GetWindowText(hwnd) != "WeGame" or not _library_ready(hwnd)):
        return None
    return avatar_point(Page(hwnd, (), frame, []))


def _hover_matches(hwnd: int, point: tuple[int, int], size: tuple[int, int], step: LauncherStep) -> bool:
    import win32api
    import win32gui

    if not _active_window(hwnd):
        return False
    client = win32gui.GetClientRect(hwnd)[2:]
    target = win32gui.ClientToScreen(hwnd, point)
    x, y = win32gui.ClientToScreen(hwnd, _patch_origin(point, client, size))
    if _root_at(target) != hwnd or not _uncovered(hwnd, x, y, *size):
        return False
    if win32gui.GetCursorPos() != target:
        win32api.SetCursorPos(target)
        time.sleep(0.15)
    if step.wegame_avatar:
        return _replay_avatar(hwnd, step, capture_background_client(hwnd)) == point
    return _step_matches(step, _grab_rect(x, y, *size))


def _click_if_matches(step: LauncherStep, game_window: Callable[[], int | None],
                      *, can_activate: Callable[[], bool] | None = None) -> bool:
    import pywintypes
    import win32api
    import win32con
    import win32gui

    windows = _matching_windows(step)
    if not windows:
        return False
    active = [window for window in windows if _active_window(window)]
    if len(active) > 1:
        return False
    if active:
        hwnd = active[0]
    else:
        if len(windows) != 1:
            return False
        hwnd = windows[0]
    _ensure_input_allowed(hwnd)
    if not active:
        if can_activate is not None and not can_activate():
            return False
        try:
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            win32gui.SetForegroundWindow(hwnd)
        except pywintypes.error:
            return False
    if not _active_window(hwnd):
        return False
    w, h = win32gui.GetClientRect(hwnd)[2:]
    sx, sy = w / step.client_size[0], h / step.client_size[1]
    if not (0.5 <= sx <= 2.5 and 0.5 <= sy <= 2.5):
        return False
    point = (min(w - 1, round(step.point[0] * sx)), min(h - 1, round(step.point[1] * sy)))
    if step.wegame_avatar:
        point = _replay_avatar(hwnd, step, capture_background_client(hwnd))
        if point is None:
            return False
    size = (round(step.image.width * sx), round(step.image.height * sy))
    if step.account_row:
        # Recent-login rows may move after each switch. Inspect just the calibrated
        # text column in memory. A candidate must also match the RGB crop on hover.
        cx = _patch_origin(point, (w, h), size)[0]
        x, y = win32gui.ClientToScreen(hwnd, (cx, 0))
        column = _grab_rect(x, y, size[0], h).resize((step.image.width, step.client_size[1]), Image.Resampling.BILINEAR)
        top = _patch_origin(step.point, step.client_size, step.image.size)[1]
        offsets = _row_offsets(step.image, column)
        if len(offsets) > 12:
            raise RuntimeError("账号行图片匹配项太多，请重新录制能区分账号的文字")
        matching = []
        for offset in offsets:
            candidate = point[0], round((offset + step.point[1] - top) * sy)
            if not (0 <= candidate[1] < h):
                continue
            if _hover_matches(hwnd, candidate, size, step):
                matching.append(candidate)
            if len(matching) > 1:
                raise RuntimeError("启动器中有多个匹配的账号行，请重新录制唯一的账号文字")
        if not matching:
            return False
        point = matching[0]
    screen_point = win32gui.ClientToScreen(hwnd, point)
    if not _hover_matches(hwnd, point, size, step):
        return False
    if game_window():
        raise RuntimeError("启动器操作完成前已出现游戏窗口，请先核对当前账号")
    if (not _active_window(hwnd) or win32gui.GetCursorPos() != screen_point
            or win32gui.ClientToScreen(hwnd, point) != screen_point or _root_at(screen_point) != hwnd):
        return False
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0)
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0)
    return True


def _shortcut_command(path: Path) -> tuple[Path, str, Path]:
    import pythoncom
    from win32com.shell import shell

    link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER,
                                      shell.IID_IShellLink)
    link.QueryInterface(pythoncom.IID_IPersistFile).Load(str(path))
    flags = link.QueryInterface(shell.IID_IShellLinkDataList).GetFlags()
    if flags & 0x2000 and not shell.IsUserAnAdmin():  # SLDF_RUNAS_USER
        raise PermissionError("该快捷方式设置了以管理员身份运行。" + ADMIN_GUIDANCE)
    target, _ = link.GetPath(shell.SLGP_RAWPATH)
    exe = Path(os.path.expandvars(target))
    if not exe.is_absolute() or exe.suffix.lower() != ".exe" or not exe.is_file():
        raise ValueError("快捷方式未指向现有的本地 .exe，请直接选择官方启动器程序")
    workdir = os.path.expandvars(link.GetWorkingDirectory())
    return exe, link.GetArguments(), Path(workdir) if workdir else exe.parent


def _start_launcher(path: Path, *, background: bool = False) -> None:
    import pywintypes

    options = {}
    if background:
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 4  # SW_SHOWNOACTIVATE
        options["startupinfo"] = startup
    try:
        if path.suffix.lower() == ".lnk":
            # ShellExecute on a link can open a UAC prompt. CreateProcess reports
            # an elevation requirement instead. Keep the link's argument quoting.
            exe, arguments, workdir = _shortcut_command(path)
            command = subprocess.list2cmdline([str(exe)])
            if arguments:
                command += " " + arguments
            subprocess.Popen(command, executable=str(exe), cwd=workdir, **options)
        else:
            subprocess.Popen([str(path)], cwd=path.parent, **options)
    except (OSError, pywintypes.com_error) as exc:
        code = getattr(exc, "winerror", None)
        if isinstance(exc, pywintypes.com_error) and exc.hresult & 0xffff0000 == 0x80070000:
            code = exc.hresult & 0xffff
        if code in (740, 1223):
            raise PermissionError("Windows 要求提升启动器权限或管理员授权被取消。" + ADMIN_GUIDANCE) from exc
        if code == 5:
            raise PermissionError("Windows 拒绝启动，请检查启动器路径和访问权限。若它需要管理员权限，" + ADMIN_GUIDANCE) from exc
        if isinstance(exc, pywintypes.com_error):
            raise ValueError("无法读取快捷方式，请直接选择官方启动器程序") from exc
        raise


def _library_ready(hwnd: int) -> bool:
    import pywintypes
    import win32con
    import win32gui

    try:
        return (win32gui.IsWindowVisible(hwnd) and win32gui.IsWindowEnabled(hwnd)
                and win32gui.GetWindow(hwnd, win32con.GW_ENABLEDPOPUP) in (0, hwnd))
    except pywintypes.error:
        return False


def _wegame_library_window(wegame: Path, login_step: LauncherStep,
                           library_step: LauncherStep | None = None) -> int | None:
    """Find the unique usable library for this installation after the login dialog leaves."""
    import pywintypes
    import win32gui

    if _matching_windows(login_step):
        return None
    matches = []

    def visit(hwnd, _):
        try:
            if win32gui.GetWindowText(hwnd) == "WeGame" and _library_ready(hwnd):
                cls = win32gui.GetClassName(hwnd)
                exe = _window_exe(hwnd)
                calibrated = library_step is not None and (exe, cls) == (library_step.exe, library_step.window_class)
                if (cls == "CefTopWindow" or calibrated) and _wegame_webhelper(exe) and _launcher_window(exe, wegame):
                    matches.append(hwnd)
        except (OSError, pywintypes.error):
            pass  # Login, splash and library windows can disappear during enumeration.
        return True

    win32gui.EnumWindows(visit, None)
    return matches[0] if len(matches) == 1 else None


def _recorded_library_window(wegame: Path, login_step: LauncherStep, step: LauncherStep) -> int | None:
    # Nonstandard titles can hand off to the saved control only. They cannot
    # authorize a protocol request, which needs the known main window above.
    import pywintypes
    import win32gui

    if step.exe != wegame and not (_wegame_webhelper(step.exe) and _launcher_window(step.exe, wegame)):
        return None
    if _matching_windows(login_step):
        return None
    matches = _matching_windows(step)
    if len(matches) != 1 or not _library_ready(matches[0]):
        return None
    try:
        if _wegame_webhelper(step.exe) and win32gui.GetWindowText(matches[0]) == "WeGame":
            return None  # A standard library is checked for ambiguity by _wegame_library_window.
    except pywintypes.error:
        return None
    return matches[0]


def _wait_for_game(game_window: Callable[[], int | None], timeout: int = GAME_START_TIMEOUT) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        hwnd = game_window()
        if hwnd:
            return hwnd
        time.sleep(0.5)
    raise RuntimeError("等待本地游戏窗口超时，请检查启动器是否需要登录或更新")


def _check_launch_ownership(game_window: Callable[[], int | None], *, requested: bool) -> None:
    from agent.native_client import game_process_running

    if game_window() or game_process_running():
        if requested:
            raise _GameStarting
        raise RuntimeError("本轮尚未请求启动游戏，已出现游戏进程，已保留现场并暂停轮换")


def _direct_or_library(profile: NativeProfile, login: int, game_window: Callable[[], int | None],
                       background: bool, focus) -> tuple[int | None, bool]:
    """Return the game HWND and whether WeGame received this visit's launch request."""
    from agent.native_client import game_process_running
    from agent.wegame_entry import launch_wegame_game, resolve_wegame_launcher

    wegame = resolve_wegame_launcher(profile.launcher)
    fallback = login + 1 < len(profile.steps)
    library_step = profile.steps[login + 1] if fallback else None
    deadline = time.monotonic() + STEP_TIMEOUT
    previous_library = None
    previous_recorded = None
    print("[本地启动] 已选中本槽 QQ 并点击登录，正在等待 WeGame 游戏库", flush=True)
    while time.monotonic() < deadline:
        _check_launch_ownership(game_window, requested=False)
        library = _wegame_library_window(wegame, profile.steps[login], library_step)
        if library and library == previous_library:
            break
        previous_library = library
        if not library and library_step is not None:
            # A different library layout can replay the saved control immediately.
            # The replay controller still checks its template and window before each click.
            recorded = _recorded_library_window(wegame, profile.steps[login], library_step)
            if recorded and recorded == previous_recorded:
                print("[本地启动] 登录窗口已退出，使用已录制的游戏库入口核对按钮", flush=True)
                return None, False
            previous_recorded = recorded
        else:
            previous_recorded = None
        time.sleep(0.35)
    else:
        raise RuntimeError("未确认 QQ 登录完成及 WeGame 游戏库就绪，已停止直启")
    if focus is not None:
        focus.check_target(library, launcher=True)
        focus.before_transition(library)
    _check_launch_ownership(game_window, requested=False)
    if _wegame_library_window(wegame, profile.steps[login], library_step) != library:
        raise RuntimeError("启动前 WeGame 游戏库或登录窗口已变化，已暂停本轮")
    try:
        launch_wegame_game(wegame, background=background)
    except OSError:
        if not fallback:
            raise
        print("[本地启动] WeGame 启动请求未发出，继续已录制的游戏库步骤", flush=True)
        return None, False
    print("[本地启动] 已向 WeGame 请求启动三角洲行动，正在检查客户端", flush=True)
    if not fallback:
        return _wait_for_game(game_window), True
    deadline = time.monotonic() + DIRECT_START_GRACE
    while time.monotonic() < deadline:
        hwnd = game_window()
        if hwnd:
            return hwnd, True
        if game_process_running():
            return _wait_for_game(game_window), True
        time.sleep(0.5)
    print("[本地启动] 尚未检测到游戏进程，继续已录制的游戏库步骤", flush=True)
    return None, True


def launch_native_profile(profile: NativeProfile, game_window: Callable[[], int | None], *,
                          shared_desktop: bool = False, background: bool = False, focus=None,
                          menu_fallback: Callable[[LauncherStep, LauncherStep, int], int] | None = None) -> int:
    """Launch through the calibrated UI. The caller must verify the in-game UID before crafting."""
    import pywintypes

    def checked_game_window() -> int | None:
        if focus is not None:
            focus.observe_previous_window()
        if shared_desktop or background:
            from agent.native_power import desktop_ready
            if not desktop_ready():
                raise RuntimeError("桌面已锁定或会话已断开，已停止操作启动器。请检查游戏状态，然后重新开始循环")
        return game_window()

    launcher_exes = {step.exe for step in profile.steps}

    def can_activate() -> bool:
        from agent.native_power import DESKTOP_IDLE_SECONDS, idle_seconds
        import win32gui

        foreground = win32gui.GetForegroundWindow()
        if not foreground:
            return False  # 窗口正在交接
        if _window_exe(foreground) in launcher_exes:
            return True
        idle = idle_seconds()
        if index == 0 and idle is not None and idle >= DESKTOP_IDLE_SECONDS:
            return True  # 只允许从空闲桌面首次进入已保存的启动器
        if win32gui.GetClassName(foreground) in ("Progman", "WorkerW", "Shell_TrayWnd"):
            return False
        raise RuntimeError("其他应用已在前台，已停止操作启动器。请检查游戏状态，然后重新开始循环")

    click_if_matches = partial(_click_if_matches, can_activate=can_activate) if shared_desktop else _click_if_matches
    _check_launch_ownership(checked_game_window, requested=False)
    if any(not _launcher_window(step.exe, profile.launcher) for step in profile.steps):
        raise ValueError("配置包含其他应用的窗口，请重新录制启动器")
    starts = _entry_points(profile.steps)
    direct_login = _direct_login_index(profile.steps) if profile.wegame_direct else None
    library_step = profile.steps[0]
    login_entry = profile.steps[starts[1]] if len(starts) == 2 else None
    wegame_login = (login_entry is not None and login_entry.exe.name.lower() == "wegame.exe"
                    and login_entry.window_class == "TWINCONTROL" and _wegame_webhelper(library_step.exe)
                    and _launcher_window(library_step.exe, login_entry.exe))

    def login_dialog_open():
        import win32gui

        for hwnd in _matching_windows(login_entry):
            try:
                if win32gui.GetWindowText(hwnd) == "WeGame":
                    return True
            except pywintypes.error:
                continue
        return False

    def entry_candidates():
        return (starts[1],) if wegame_login and login_dialog_open() else starts

    replay = None
    if background:
        from agent.native_launcher_replay import BackgroundLauncherReplay
        replay = BackgroundLauncherReplay(focus, menu_fallback=menu_fallback)
    account_selected = False
    request_sent = False
    recorded_library_phase = False

    def check_before_click() -> None:
        _check_launch_ownership(checked_game_window, requested=request_sent)
        if direct_login is not None and index > direct_login and _matching_windows(profile.steps[direct_login]):
            raise RuntimeError("游戏库后备启动期间 WeGame 登录窗口重新出现，已暂停本轮")

    def check_wegame_click(candidate: int) -> None:
        check_before_click()
        if candidate == 0 and login_dialog_open():
            raise _LauncherWindowChanged  # Quick login appeared while the switch-account button was matching.
        step = profile.steps[candidate]
        if recorded_library_phase and _wegame_webhelper(step.exe) and _matching_windows(login_entry):
            raise _LauncherWindowChanged  # The cached library can remain visible behind quick login.
        matches = _matching_windows(step)
        if len(matches) != 1 or not _library_ready(matches[0]):
            raise _LauncherWindowChanged

    with _physical_pixels():
        initial = {hwnd for i in entry_candidates() for hwnd in _matching_windows(profile.steps[i])}
        if not initial:
            if background:
                if focus is not None:
                    focus.before_transition()
                _start_launcher(profile.launcher, background=True)
            else:
                _start_launcher(profile.launcher)
        elif background and len(initial) == 1:
            import win32con
            import win32gui
            hwnd = next(iter(initial))
            if win32gui.IsIconic(hwnd):
                if focus is not None:
                    focus.before_transition()
                win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
        index = 0
        while index < len(profile.steps):
            deadline = time.monotonic() + STEP_TIMEOUT
            while time.monotonic() < deadline:
                candidates = entry_candidates() if index == 0 else (index,)
                try:
                    check_before_click()
                except _GameStarting:
                    return _wait_for_game(checked_game_window)
                clicked = None
                for i in candidates:
                    try:
                        check_input = check_before_click
                        if wegame_login:
                            check_input = partial(check_wegame_click, i)
                            check_input()
                        if replay is not None:
                            next_step = profile.steps[i + 1] if i + 1 < len(profile.steps) else None
                            matched = replay.click(profile.steps[i], next_step, check_input)
                            if (not matched and menu_fallback is not None and wegame_login and i > 0
                                    and profile.steps[i - 1].wegame_avatar and not login_dialog_open()):
                                matched = replay.try_avatar_switch(profile.steps[i], next_step, check_input)
                        else:
                            matched = click_if_matches(profile.steps[i], check_input)
                        if matched:
                            clicked = i
                            break
                    except _GameStarting:
                        return _wait_for_game(checked_game_window)
                    except _LauncherWindowChanged:
                        continue
                    except pywintypes.error as exc:
                        if background:
                            raise RuntimeError(f"后台启动器第 {i + 1} 步读取窗口或投递消息失败，已暂停轮换") from exc
                        continue
                if clicked is not None:
                    step = profile.steps[clicked]
                    account_selected |= step.account_row
                    if (wegame_login and direct_login is None and account_selected and not step.account_row
                            and (step.exe, step.window_class) == (login_entry.exe, login_entry.window_class)):
                        recorded_library_phase = True
                    if clicked == direct_login:
                        if not account_selected:
                            raise RuntimeError("本轮未核对目标 QQ 的账号行，已停止直启")
                        hwnd, request_sent = _direct_or_library(profile, clicked, checked_game_window, background, focus)
                        if hwnd:
                            return hwnd
                    index = clicked + 1
                    break
                time.sleep(0.35)
            else:
                indices = entry_candidates() if index == 0 else (index,)
                labels = " 或 ".join(str(i + 1) for i in indices)
                if background:
                    raise RuntimeError(f"后台启动器第 {labels} 步未确认画面变化或按钮未匹配，已暂停轮换")
                raise RuntimeError(f"启动器第 {labels} 步未匹配，请检查登录状态、遮挡和已校准的按钮")
            time.sleep(0.35)
        return _wait_for_game(checked_game_window)
