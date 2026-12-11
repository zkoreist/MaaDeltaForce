"""Strict background replay for an already-open local launcher."""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import NamedTuple

import numpy as np
import win32api
import win32con
import win32gui
import win32process
from PIL import Image

from agent import native_launcher as launcher
from agent.native_background import capture_background_client
from agent.native_focus import LaunchFocus
from agent.native_power import desktop_ready
from agent.wegame_start_probe import heading_matches, read_login_proof, read_start_proof


class _LibraryLaunch(NamedTuple):
    login: launcher.LauncherStep
    start: launcher.LauncherStep
    owner: tuple[int, int]
    tile_point: tuple[int, int]


class _PopupSelection(NamedTuple):
    row: launcher.LauncherStep
    login: launcher.LauncherStep
    root: int
    owner: tuple[int, int]
    strip: Image.Image
    point: tuple[int, int]


class _AvatarMenu(NamedTuple):
    avatar: launcher.LauncherStep
    switch: launcher.LauncherStep
    hwnd: int
    owner: tuple[int, int]
    sent_at: float


def _target_at(hwnd: int, point: tuple[int, int]) -> tuple[int, int]:
    """Hit-test the calibrated window's own children, even when another app covers it."""
    target = hwnd
    screen = win32gui.ClientToScreen(hwnd, point)
    while True:
        x, y = win32gui.ScreenToClient(target, screen)
        child = win32gui.ChildWindowFromPointEx(target, (x, y), 7)  # skip invisible, disabled, transparent
        if not child or child == target:
            break
        target = child
    if win32process.GetWindowThreadProcessId(hwnd)[1] != win32process.GetWindowThreadProcessId(target)[1]:
        parent_exe, child_exe = launcher._window_exe(hwnd), launcher._window_exe(target)
        # WeGame can host a game-library control in a second WebHelper process.
        if not launcher._wegame_webhelper(child_exe) or not launcher._launcher_window(child_exe, parent_exe):
            raise RuntimeError("后台控件属于其他程序，已停止发送输入")
        launcher._ensure_input_allowed(target)
    return target, win32api.MAKELONG(x, y)


def _guard(hwnd: int, step: launcher.LauncherStep, focus: LaunchFocus | None) -> None:
    if not desktop_ready():
        raise RuntimeError("本地桌面已锁定或断开，后台启动器已停止")
    if launcher._matching_windows(step) != [hwnd] or win32gui.IsIconic(hwnd):
        raise RuntimeError("后台启动器窗口已变化或最小化")
    if focus is not None:
        focus.check_target(hwnd, launcher=True)
        return
    foreground = win32gui.GetForegroundWindow()
    if not foreground:
        raise RuntimeError("无法确认当前办公窗口，后台轮换已暂停")
    if (win32process.GetWindowThreadProcessId(foreground)[1] == win32process.GetWindowThreadProcessId(hwnd)[1]
            or launcher._active_window(hwnd)):
        raise RuntimeError("启动器已在前台，请先切回办公窗口，再重新开始后台轮换")


def _changed(old: Image.Image, new: Image.Image, box: tuple[int, int, int, int]) -> bool:
    if new.size != old.size:
        return False
    old_patch, new_patch = old.crop(box), new.crop(box)
    a = np.asarray(old_patch, dtype=np.int16)
    b = np.asarray(new_patch, dtype=np.int16)
    # The recorded control can change its hover colour without navigating.
    return (np.max(np.abs(a - b), axis=2) > 24).mean() > 0.02 and not launcher._row_offsets(old_patch, new_patch)


class BackgroundLauncherReplay:
    def __init__(self, focus: LaunchFocus | None = None, *, menu_fallback=None):
        self.focus = focus
        self.menu_fallback = menu_fallback
        self.before: dict[int, Image.Image] | None = None
        self.last_hwnd = 0
        self.last_box = (0, 0, 0, 0)
        self.account_selected = False
        self.library_login: launcher.LauncherStep | None = None
        self.selected_login: launcher.LauncherStep | None = None
        self.library_launch: _LibraryLaunch | None = None
        self.sent_library_start = False
        self.popup_selection: _PopupSelection | None = None
        self.avatar_menu: _AvatarMenu | None = None

    def try_avatar_switch(self, step, next_step, check_input) -> bool:
        menu = self.avatar_menu
        if (menu is None or menu.switch is not step or next_step is None or self.account_selected
                or time.monotonic() - menu.sent_at < 8):
            return False
        hwnd = menu.hwnd
        _guard(hwnd, menu.avatar, self.focus)
        if (win32process.GetWindowThreadProcessId(hwnd) != menu.owner
                or launcher._matching_windows(step) != [hwnd] or not launcher._library_ready(hwnd)):
            raise RuntimeError("WeGame 头像菜单的窗口已变化，已暂停轮换")
        # Preserve the existing visual-transition requirement for any remaining
        # confirmation step. A new QQ login HWND can proceed normally.
        others = launcher._matching_windows(next_step)
        if len(others) > 1:
            raise RuntimeError("切号后存在多个匹配窗口，已暂停轮换")
        before = {h: capture_background_client(h) for h in {hwnd, *others}}
        check_input()
        if self.focus:
            self.focus.before_transition(hwnd)
        self.avatar_menu = None
        tick = self.menu_fallback(menu.avatar, step, hwnd)
        if type(tick) is not int:
            raise RuntimeError("未确认 WeGame 切号菜单已归还前台，已暂停轮换")
        if self.focus:
            self.focus.after_menu_switch(tick)
        self.before = before
        self.last_hwnd = 0  # Only changes at the next recorded control can advance.
        return True

    def _advanced(self, hwnd: int, frame: Image.Image, box: tuple[int, int, int, int]) -> bool:
        if self.before is None or hwnd not in self.before:
            return True  # first step or newly appeared window
        old = self.before[hwnd]
        return _changed(old, frame, box) or (
            hwnd == self.last_hwnd and _changed(old, frame, self.last_box)
        )

    def click(self, step: launcher.LauncherStep, next_step: launcher.LauncherStep | None,
              game_window: Callable[[], int | None]) -> bool:
        if self.sent_library_start:
            return False
        windows = launcher._matching_windows(step)
        if not windows:
            return False
        if len(windows) != 1:
            raise RuntimeError("存在多个与校准匹配的启动器窗口，无法确定后台目标")
        hwnd = windows[0]
        _guard(hwnd, step, self.focus)
        launcher._ensure_input_allowed(hwnd)
        # A library behind the QQ dialog can look identical before and after
        # login. Other recorded WebHelper dialogs still use visual transitions.
        login = self.library_login
        if login is not None and win32gui.GetWindowText(hwnd) != "WeGame":
            login = None
        pending = self.library_launch
        if (next_step is not None or pending is None or pending.start is not step or self.last_hwnd != hwnd):
            pending = None

        def same_library():
            return (pending is not None and win32process.GetWindowThreadProcessId(hwnd) == pending.owner
                    and launcher._wegame_library_window(pending.login.exe, pending.login, step) == hwnd)

        selection = self.popup_selection
        def popup_closed():
            return (selection is not None and selection.login is step and selection.root == hwnd
                    and win32process.GetWindowThreadProcessId(hwnd) == selection.owner
                    and not launcher._matching_windows(selection.row) and win32gui.IsWindowEnabled(hwnd))

        def advanced(frame, box):
            if login is not None:
                return launcher._wegame_library_window(login.exe, login, step) == hwnd
            return self._advanced(hwnd, frame, box)

        frame = capture_background_client(hwnd)
        w, h = frame.size
        sx, sy = w / step.client_size[0], h / step.client_size[1]
        if not (0.5 <= sx <= 2.5 and 0.5 <= sy <= 2.5):
            return False
        x = min(w - 1, round(step.point[0] * sx))
        ys = [min(h - 1, round(step.point[1] * sy))]
        if step.wegame_avatar:
            avatar = launcher._replay_avatar(hwnd, step, frame)
            if avatar is None:
                return False
            x, y = avatar
            ys = [y]
        size = round(step.image.width * sx), round(step.image.height * sy)
        left, _ = launcher._patch_origin((x, 0), frame.size, size)
        if step.account_row:
            column = frame.crop((left, 0, left + size[0], h)).resize(
                (step.image.width, step.client_size[1]), Image.Resampling.BILINEAR)
            offsets = launcher._row_offsets(step.image, column)
            if len(offsets) > 12:
                raise RuntimeError("后台账号行识别结果过多，请重新录制唯一文字")
            _, top = launcher._patch_origin(step.point, step.client_size, step.image.size)
            ys = [round((offset + step.point[1] - top) * sy) for offset in offsets]

        candidates = []
        for y in ys:
            if not 0 <= y < h:
                continue
            _, top = launcher._patch_origin((x, y), frame.size, size)
            box = left, top, left + size[0], top + size[1]
            patch = frame.crop(box).resize(step.image.size, Image.Resampling.BILINEAR)
            if step.wegame_avatar or launcher._step_matches(step, patch) or launcher._row_offsets(step.image, patch):
                candidates.append((y, box))
        if not candidates:
            return False
        # Re-selecting the tile of an already open game leaves both patches
        # unchanged. Only the immediate final start after this login may use
        # independently recognised library controls in place of a transition.
        needs_proof = not any(advanced(frame, box) for _, box in candidates)
        if needs_proof and not (same_library() or popup_closed()):
            return False
        def matches_control(current, point, box):
            if current.size != (w, h):
                return False
            if step.wegame_avatar:
                return launcher._replay_avatar(hwnd, step, current) == point
            return launcher._step_matches(step, current.crop(box))

        matches = []
        for y, box in candidates:
            # Calibration can include a hover highlight. Ask only the matched
            # child control to hover and verify its own printed pixels again.
            _guard(hwnd, step, self.focus)
            target, pos = _target_at(hwnd, (x, y))
            win32gui.PostMessage(target, win32con.WM_MOUSEMOVE, 0, pos)
            time.sleep(0.15)
            if matches_control(capture_background_client(hwnd), (x, y), box):
                matches.append(((x, y), box))
            if len(matches) > 1:
                raise RuntimeError("后台启动器中有多个匹配的账号行")
        if not matches:
            return False
        point, box = matches[0]
        _guard(hwnd, step, self.focus)
        target, pos = _target_at(hwnd, point)
        win32gui.PostMessage(target, win32con.WM_MOUSEMOVE, 0, pos)
        time.sleep(0.15)
        proof = None
        if needs_proof:
            if same_library():
                proof = read_start_proof(pending.login.exe, hwnd, pending.tile_point, point)
            elif popup_closed():
                proof = read_login_proof(step.exe, hwnd, selection.strip, selection.point, point)
            else:
                return False
        frame = capture_background_client(hwnd)
        if not matches_control(frame, point, box):
            return False
        confirmed = heading_matches(frame, proof) if needs_proof else advanced(frame, box)
        if not confirmed:
            return False
        # Capture the next step's window before the click. A stale screen with
        # both buttons already visible is insufficient evidence to advance.
        before = {hwnd: frame}
        popup_selection = None
        if next_step is not None:
            others = launcher._matching_windows(next_step)
            if len(others) > 1:
                raise RuntimeError("后台启动器的下一步存在多个匹配窗口")
            for other in others:
                if other != hwnd:
                    before[other] = capture_background_client(other)
                    if (step.account_row and not next_step.account_row and next_step.window_class == "TWINCONTROL"
                            and step.exe == next_step.exe and step.exe.name.lower() == "wegame.exe"
                            and win32gui.GetAncestor(hwnd, win32con.GA_ROOTOWNER) == other
                            and win32gui.GetWindowText(other) == "WeGame"):
                        top = max(0, point[1]-size[1])
                        strip = frame.crop((0, top, frame.width, min(frame.height, point[1]+size[1]+1)))
                        popup_selection = _PopupSelection(step, next_step, other,
                            win32process.GetWindowThreadProcessId(other), strip, (point[0], point[1]-top))
        _guard(hwnd, step, self.focus)
        if _target_at(hwnd, point) != (target, pos) or (needs_proof and not (same_library() or popup_closed())):
            return False
        if popup_selection and win32gui.GetAncestor(hwnd, win32con.GA_ROOTOWNER) != popup_selection.root:
            return False
        if self.focus:
            self.focus.before_transition(hwnd)
        if game_window():
            raise RuntimeError("后台启动器操作结束前已出现游戏窗口")
        win32gui.PostMessage(target, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, pos)
        win32gui.PostMessage(target, win32con.WM_LBUTTONUP, 0, pos)
        if (self.focus and self.avatar_menu is not None and self.avatar_menu.switch is step
                and self.avatar_menu.hwnd == hwnd and self.avatar_menu.owner == win32process.GetWindowThreadProcessId(hwnd)):
            self.focus.after_menu_switch()
        self.before, self.last_hwnd, self.last_box = before, hwnd, box
        self.avatar_menu = None
        if (self.menu_fallback is not None and step.wegame_avatar and next_step is not None and not next_step.login_entry
                and not next_step.account_row and not next_step.direct_after and not next_step.wegame_avatar
                and (next_step.exe, next_step.window_class) == (step.exe, step.window_class)):
            self.avatar_menu = _AvatarMenu(step, next_step, hwnd, win32process.GetWindowThreadProcessId(hwnd),
                                          time.monotonic())
        self.popup_selection = popup_selection
        self.account_selected |= step.account_row
        self.library_login = None
        self.library_launch = None
        self.sent_library_start = pending is not None
        if (login is not None and login is self.selected_login and next_step is not None and not step.account_row
                and not next_step.account_row and not next_step.login_entry
                and (step.exe, step.window_class) == (next_step.exe, next_step.window_class)
                and point[0] < w * .30 and next_step.point[0] >= next_step.client_size[0] * .30):
            self.library_launch = _LibraryLaunch(login, next_step, win32process.GetWindowThreadProcessId(hwnd), point)
        if (self.account_selected and not step.account_row and step.exe.name.lower() == "wegame.exe"
                and (step.direct_after or step.window_class == "TWINCONTROL") and next_step is not None
                and launcher._wegame_webhelper(next_step.exe) and launcher._launcher_window(next_step.exe, step.exe)):
            self.library_login = step
        if step.account_row and next_step and next_step.exe.name.lower() == "wegame.exe" and (
                step.exe == next_step.exe or
                (launcher._wegame_webhelper(step.exe) and launcher._launcher_window(step.exe, next_step.exe))):
            self.selected_login = next_step
        elif self.library_login is not self.selected_login:
            self.selected_login = None
        return True
