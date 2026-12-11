"""Public Windows launch entries for the mainland WeGame edition of Delta Force."""
from __future__ import annotations

import json
import os
import re
import subprocess
import winreg
from pathlib import Path


GAME_ID = "2001918"
GAME_URI = f"wegame://StartFor={GAME_ID}"
_UNINSTALL = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\三角洲行动"


def _registry_text(hive: int, key: str, name: str, view: int = 0) -> str:
    try:
        with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as entry:
            value, kind = winreg.QueryValueEx(entry, name)
    except OSError:
        return ""
    if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or not isinstance(value, str):
        return ""
    return os.path.expandvars(value).strip()


def _exe_in_command(command: str) -> Path | None:
    # Registry uninstall strings also occur unquoted on installations with spaces.
    match = re.match(r'^(?:"([^"]+\.exe)"|([^"]+?\.exe))(?=\s|$)', command, re.I)
    return Path(match[1] or match[2]) if match else None


def resolve_wegame_launcher(path: str | Path | None = None) -> Path:
    """Resolve the WeGame desktop client without executing arbitrary link/registry arguments."""
    if path is None:
        command = _registry_text(winreg.HKEY_CLASSES_ROOT, r"wegame\shell\open\command", "")
        exe = _exe_in_command(command)
        if exe is None:
            raise ValueError("未找到 WeGame 注册的启动入口，请选择本机的 WeGame.exe 或其快捷方式")
    else:
        exe = Path(path)
        if exe.suffix.lower() == ".lnk":
            import pywintypes
            from agent.native_launcher import _shortcut_command

            if not exe.is_absolute() or not exe.is_file():
                raise ValueError("WeGame 快捷方式不存在")
            try:
                exe, _, _ = _shortcut_command(exe)
            except pywintypes.com_error as exc:
                raise ValueError("无法读取 WeGame 快捷方式，请直接选择 WeGame.exe") from exc
    if not exe.is_absolute() or exe.name.lower() != "wegame.exe" or not exe.is_file():
        raise ValueError("直启模式需要本机已安装的 WeGame.exe 或指向它的快捷方式")
    return exe.resolve()


def launch_wegame_game(path: str | Path | None = None, *, background: bool) -> None:
    """Ask WeGame to launch this title once; callers must verify the actual game and UID."""
    from agent.native_launcher import ADMIN_GUIDANCE

    exe = resolve_wegame_launcher(path)
    startup = None
    if background:
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 4  # SW_SHOWNOACTIVATE
    try:
        subprocess.Popen([str(exe), GAME_URI], cwd=exe.parent, startupinfo=startup)
    except OSError as exc:
        if getattr(exc, "winerror", None) in (5, 740, 1223):
            raise PermissionError("Windows 拒绝启动 WeGame。" + ADMIN_GUIDANCE) from exc
        raise OSError(f"WeGame 未能接收游戏启动请求：{exc}") from exc


def discover_game_launchers() -> list[Path]:
    """List game-specific launchers that still exist in registered installations."""
    found: list[Path] = []
    for hive, view in ((winreg.HKEY_CURRENT_USER, 0), (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY),
                       (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY)):
        install = _registry_text(hive, _UNINSTALL, "InstallLocation", view)
        uninstall = _exe_in_command(_registry_text(hive, _UNINSTALL, "UninstallString", view))
        for root in (Path(install), uninstall.parent if uninstall else Path()):
            exe = root / "WeGameLauncher" / "launcher.exe"
            if not root.is_absolute() or not exe.is_file() or exe in found:
                continue
            marker = root / "rail_files" / "rail_game_identify.json"
            try:
                if marker.stat().st_size > 65536:
                    continue
                identity = json.loads(marker.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if isinstance(identity, dict) and str(identity.get("game_id")) == GAME_ID:
                found.append(exe)

    location = Path(_registry_text(winreg.HKEY_CURRENT_USER, r"Software\Rail\DeltaForceLauncher", "InstallPath"))
    if location.is_absolute():
        for exe in (location, location / "delta_force_launcher.exe", location / "launcher" / "delta_force_launcher.exe"):
            if exe.name.lower() == "delta_force_launcher.exe" and exe.is_file():
                found.append(exe)
                break
    return found
