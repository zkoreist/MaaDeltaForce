"""Learn reusable launcher steps from a visible WeGame session, without reading account storage."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

import numpy as np
import pywintypes
import win32con
import win32gui
import win32process
from maa.controller import MaaWin32ScreencapMethodEnum, Win32Controller
from maa.pipeline import JOCR
from maa.tasker import Tasker
from PIL import Image

from agent import native_launcher as launcher
from agent.native_background import capture_background_client, physical_pixels
from agent.native_client import game_process_running, game_window
from agent.native_launcher_replay import _target_at
from agent.native_power import desktop_ready
from agent.wegame_entry import resolve_wegame_launcher


_QQ = re.compile(r"[1-9][0-9]{4,11}")
_SWITCH = {"切换账号", "切换帐号", "切换账户"}
_MENU = {"账号菜单", "账户菜单", "主菜单", "我的账号", "我的帐号", "账号管理"}
_SECURITY = ("请完成安全验证", "请扫码验证", "请使用手机确认", "请完成验证", "请输入验证码", "短信验证码")


@dataclass(frozen=True)
class Word:
    text: str
    x: int
    y: int
    w: int
    h: int
    score: float

    @property
    def point(self):
        return self.x + self.w // 2, self.y + self.h // 2


@dataclass
class Page:
    hwnd: int
    owner: tuple
    image: Image.Image
    words: list[Word]

    def one(self, labels, where=lambda _: True):
        hits = [word for word in self.words if word.score >= .84 and word.text in labels and where(word)]
        if len(hits) > 1:
            raise RuntimeError("同一区域出现多个同名控件，无法确定绑定目标")
        return hits[0] if hits else None


def _components(mask):
    """Connected ink components in a small, bounded icon/scrollbar search region."""
    remaining = set(zip(*np.nonzero(mask)))
    while remaining:
        pixel = remaining.pop()
        points = [pixel]
        for y, x in points:
            for yy in (y-1, y, y+1):
                for xx in (x-1, x, x+1):
                    if (yy, xx) in remaining:
                        remaining.remove((yy, xx))
                        points.append((yy, xx))
        ys, xs = np.asarray(points).T
        yield xs, ys


def _icon(source, bounds, kind):
    # Match the strokes themselves. Never click an estimated offset from the QQ number.
    image = source.crop(bounds).convert("L")
    gray = np.asarray(image, dtype=np.int16)
    if not gray.size:
        return None
    near_bg = np.median(gray)
    ink = np.abs(gray - near_bg) > 40
    bars, hits = [], []
    for xs, ys in _components(ink):
        left, top, right, bottom = xs.min(), ys.min(), xs.max(), ys.max()
        w, h = right-left+1, bottom-top+1
        if kind == "menu":
            if 8 <= w <= 36 and 1 <= h <= 4 and w >= 4*h and len(xs) >= w*h*.8:
                bars.append((left, top, w, h))
        elif 6 <= w <= 30 and 3 <= h <= 16 and 1.25 <= w/h <= 3.5:
            thirds = max(1, w//3)
            ly = ys[xs < left+thirds].mean()
            ry = ys[xs > right-thirds].mean()
            cy = ys[(xs >= left+thirds) & (xs <= right-thirds)].mean()
            notch = cy-max(ly, ry) if kind == "dropdown" else min(ly, ry)-cy
            if notch > h*.22 and abs(ly-ry) < h*.35:
                hits.append(((left+right)//2, (top+bottom)//2))
    if kind == "menu":
        for x, y, w, h in bars:
            aligned = sorted((yy for xx, yy, ww, hh in bars if abs(x-xx) <= 1 and abs(w-ww) <= 2
                              and abs(h-hh) <= 1 and y < yy <= y+1.4*w))
            if (len(aligned) == 2 and h+1 <= aligned[0]-y <= .65*w
                    and abs(aligned[1]-aligned[0]-(aligned[0]-y)) <= 1):
                hits.append((x+w//2, aligned[0]+h//2))
    if len(hits) == 1:
        return int(bounds[0]+hits[0][0]), int(bounds[1]+hits[0][1])
    return None


def _login_form(page):
    button = page.one({"快捷安全登录"})
    if not button:
        return None
    bx, by = button.point
    w, h = page.image.size
    # The saved QQ combobox is immediately above its quick-login button in both known layouts.
    rows = [r for r in page.words if _QQ.fullmatch(r.text) and r.score >= .90
            and abs(r.point[0]-bx) < min(w*.11, 1.9*button.w) and .025*h < by-r.point[1] < .19*h]
    return (button, rows[0]) if len(rows) == 1 else None


def _arrow(page, row, direction):
    w, h = page.image.size
    x, y = row.point
    return _icon(page.image, (row.x+row.w, max(0, y-row.h), min(w, x+row.w*2),
                        min(h, y+row.h+1)), direction)


def same_login_arrow(step, current):
    """Ignore a previous QQ's digits only to the left of a verified combobox arrow."""
    template = step.image
    current = current.resize(template.size, Image.Resampling.BILINEAR)
    left, top = launcher._patch_origin(step.point, step.client_size, template.size)
    x, y = step.point[0]-left, step.point[1]-top
    if not (18 <= x < template.width-18 and 10 <= y < template.height-10):
        return False
    bounds = (x-17, y-10, x+18, y+11)
    for image in (template, current):
        point = _icon(image, bounds, "dropdown")
        if not point or max(abs(point[0]-x), abs(point[1]-y)) > 2:
            return False
    # _same_control also checks individual 4x4 tiles. Keep the arrow centre,
    # combobox border and right-hand surroundings, aligned to the tile size.
    fixed = (4*((x-10)//4), 0, template.width, template.height)
    return launcher._same_control(template.crop(fixed), current.crop(fixed))


def _dropdown(page):
    form = _login_form(page)
    if form:
        return _arrow(page, form[1], "dropdown")
    return None


def _account_rows(page, bounds):
    left, top, right, bottom = bounds
    rows, other = [], []
    for item in page.words:
        x, y = item.point
        if not (left <= x < right and top <= y < bottom):
            continue
        text = item.text
        if re.search(r"[*＊•·●]{2,}|更多账号|更多帐号|展开更多", text):
            raise RuntimeError("列表中有隐藏或未展开的账号，无法核对完整 QQ")
        if _QQ.fullmatch(text):
            if item.score < .90 or item.y < top or item.y+item.h > bottom:
                raise RuntimeError("账号文字识别不完整，请检查 WeGame 快捷登录列表")
            rows.append(item)
        elif re.search(r"[0-9]{3,}", text):
            raise RuntimeError("账号行格式不明确，请检查 WeGame 快捷登录列表")
        elif text and not any(part in text for part in ("登录", "帐号管理", "账号管理", "添加账号", "添加帐号",
                                                        "管理账号", "其他账号", "其它账号", "使用其他", "忘记密码")):
            other.append(item)
    rows.sort(key=lambda item: item.y)
    if len(rows) != len({r.text for r in rows}) or any(a.y+a.h > b.y for a,b in zip(rows, rows[1:])):
        raise RuntimeError("账号列表中存在重复或重叠的号码")
    if any(not any(abs(word.point[1]-row.point[1]) <= max(row.h,word.h) for row in rows) for word in other):
        raise RuntimeError("快捷登录列表含未显示完整号码的项目，无法核对全部账号")
    return {r.text: r for r in rows}


def _scroll_thumb(page, bounds, rows):
    """A narrow vertical thumb along a rendered list can be present without WS_VSCROLL."""
    if not rows:
        return False
    last = list(rows.values())[-1]
    left, top, right, bottom = bounds
    bottom = min(bottom, last.y + 3*last.h)
    left = max(left, right - 2*last.h)
    if right-left < 4 or bottom-top < 2*last.h:
        return False
    gray = np.asarray(page.image.crop((left, top, right, bottom)).convert("L"), dtype=np.int16)
    # A thumb differs from the rail both horizontally and at one or both ends.
    baseline = np.median(gray, axis=0)
    for xs, ys in _components(np.abs(gray-baseline) > 20):
        w, h = np.ptp(xs)+1, np.ptp(ys)+1
        if 2 <= w <= max(8, last.h*.6) and h >= max(last.h, 3*w) and len(xs) > .80*w*h:
            return True
    return False


def game_heading(page):
    return page.one({"三角洲行动"}, lambda r: r.point[0] >= page.image.width*.30 and r.y < page.image.height*.6)


def game_start_point(page):
    heading = game_heading(page)
    start = page.one({"启动游戏", "开始游戏", "启动"}, lambda r: r.point[0] >= page.image.width*.30)
    return start.point if heading and start else None


def _confirm_switch(page):
    asks = ("是否切换账号", "确定切换账号", "确认切换账号", "是否切换帐号")
    if not any(w.score >= .85 and any(s in w.text for s in asks) for w in page.words):
        return None
    button = page.one({"确认", "确定", "切换账号"})
    return button.point if button else None


class BindingControls:
    def __init__(self, launcher_path, cancelled, *, resource):
        self.launcher = resolve_wegame_launcher(launcher_path)
        self.cancelled = cancelled
        self.resource = resource
        self._ocr_source = None
        self._tasker = None
        self._opener = None

    def _check(self, *, after_start=False):
        if self.cancelled():
            raise RuntimeError("已停止自动绑定")
        if not desktop_ready():
            raise RuntimeError("桌面已锁定或断开，自动绑定已停止")
        if not after_start and game_process_running():
            raise RuntimeError("已有游戏正在运行，自动绑定已停止")

    def _screens(self):
        login, library = [], []
        def visit(hwnd, _):
            try:
                if win32gui.GetWindowText(hwnd) != "WeGame" or not win32gui.IsWindowVisible(hwnd):
                    return True
                exe = launcher._window_exe(hwnd)
                cls = win32gui.GetClassName(hwnd)
                if exe == self.launcher and cls == "TWINCONTROL":
                    login.append(hwnd)
                elif launcher._wegame_webhelper(exe) and exe.parent.parent == self.launcher.parent:
                    library.append(hwnd)
            except (OSError, pywintypes.error):
                pass
            return True
        win32gui.EnumWindows(visit, None)
        if len(login) > 1 or len(library) > 1:
            raise RuntimeError("WeGame 有多个候选主窗口，请关闭重复窗口")
        return (login or [None])[0], (library or [None])[0]

    def _popup(self, hwnd):
        owned = []
        def visit(other, _):
            if (other != hwnd and win32gui.IsWindowVisible(other)
                    and win32gui.GetAncestor(other, win32con.GA_ROOTOWNER) == hwnd):
                exe = launcher._window_exe(other)
                if not self._allowed(exe):
                    raise RuntimeError("登录器存在来自其他程序的窗口")
                owned.append(other)
            return True
        win32gui.EnumWindows(visit, None)
        if len(owned) > 1:
            raise RuntimeError("WeGame 出现多个弹窗，无法核对当前控件")
        return owned[0] if owned else hwnd

    def _allowed(self, exe):
        return exe == self.launcher or (launcher._wegame_webhelper(exe) and exe.parent.parent == self.launcher.parent)

    def _page(self, hwnd, *, restore=True):
        self._check()
        if not self._allowed(launcher._window_exe(hwnd)):
            raise RuntimeError("WeGame 控件所属窗口已变化或不可用")
        owner = win32process.GetWindowThreadProcessId(hwnd)
        if win32gui.IsIconic(hwnd):
            if not restore:
                raise RuntimeError("只读核对期间 WeGame 已最小化")
            win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
            time.sleep(.25)
        image = capture_background_client(hwnd)
        if (hwnd, owner) != self._ocr_source:
            ctrl = Win32Controller(hwnd, MaaWin32ScreencapMethodEnum.PrintWindow, 0, 0)
            tasker = Tasker()
            if not ctrl.post_connection().wait().succeeded or not tasker.bind(self.resource, ctrl):
                raise RuntimeError("无法连接 WeGame 文字识别")
            self._tasker, self._controller, self._ocr_source = tasker, ctrl, (hwnd, owner)
        return Page(hwnd, owner, image, self._words(image))

    def _words(self, image):
        frame = np.ascontiguousarray(np.asarray(image)[:, :, ::-1])
        detail = self._tasker.post_recognition("OCR", JOCR(expected=[".+"], threshold=.60), frame).get(wait=True)
        words = []
        if detail and detail.nodes and detail.nodes[0].recognition:
            for result in detail.nodes[0].recognition.all_results:
                x, y, w, h = result.box
                text = result.text.strip()
                if any(marker in text for marker in _SECURITY):
                    raise RuntimeError("WeGame 要求人工安全验证，自动绑定已暂停")
                if 0 <= x < x+w <= image.width and 0 <= y < y+h <= image.height:
                    words.append(Word(text, x, y, w, h, result.score))
        return words

    def _wait(self, read, message, *, timeout=25, after_start=False):
        deadline = time.monotonic()+timeout
        while time.monotonic() < deadline:
            self._check(after_start=after_start)
            result = read()
            if result:
                return result
            time.sleep(.25)
        raise RuntimeError(message)

    def _click(self, hwnd, locate, message, *, row=False, login_start=False):
        def observe():
            p = self._page(hwnd)
            point = locate(p)
            return (p, point) if point else None
        first, point = self._wait(observe, message)
        def target():
            self._check()
            if (not self._allowed(launcher._window_exe(hwnd)) or not launcher._library_ready(hwnd)
                    or win32process.GetWindowThreadProcessId(hwnd) != first.owner):
                raise RuntimeError("点击前 WeGame 窗口发生变化")
            launcher._ensure_input_allowed(hwnd)
            return _target_at(hwnd, point)
        destination, position = target()
        win32gui.PostMessage(destination, win32con.WM_MOUSEMOVE, 0, position)
        time.sleep(.22)
        second = self._page(hwnd)
        found = locate(second)
        if (second.owner != first.owner or second.image.size != first.image.size or not found
                or max(abs(a-b) for a,b in zip(found, point)) > 3):
            raise RuntimeError("WeGame 控件在两帧间发生变化，已停止点击")
        size = launcher.ACCOUNT_ROW_SIZE if row else launcher.PATCH_SIZE
        x, y = launcher._patch_origin(point, second.image.size, size)
        patch = second.image.crop((x, y, x+size[0], y+size[1]))
        if not launcher._distinctive(patch):
            raise RuntimeError("按钮附近未得到可重复识别的控件图像")
        step = launcher.LauncherStep(launcher._window_exe(hwnd), win32gui.GetClassName(hwnd),
                                     second.image.size, point, patch, account_row=row, login_entry=login_start)
        if launcher._matching_windows(step) != [hwnd] or target() != (destination, position):
            raise RuntimeError("点击前 WeGame 目标不再唯一")
        win32gui.PostMessage(destination, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, position)
        win32gui.PostMessage(destination, win32con.WM_LBUTTONUP, 0, position)
        return step

    @staticmethod
    def _library_action(page):
        switch = page.one(_SWITCH)
        if switch:
            return "switch", switch.point
        menu = page.one(_MENU, lambda w: w.y < page.image.height*.24)
        if menu:
            return "menu", menu.point
        icon = _icon(page.image, (page.image.width//2, 0, page.image.width, min(72, page.image.height//6)), "menu")
        return ("menu", icon) if icon else None

    def _list(self):
        hwnd, arrow, form_row, _, _ = self._opener
        if self._screens()[0] != hwnd:
            raise RuntimeError("QQ 登录页已变化")
        popup = self._popup(hwnd)
        page = self._page(popup)
        if popup == hwnd:
            bounds = (max(0, form_row.x - form_row.h*3), form_row.y+form_row.h+1,
                      min(arrow[0]+form_row.h*2,page.image.width), page.image.height)
        else:
            bounds = (0, 0, page.image.width, page.image.height)
        style = win32gui.GetWindowLong(popup, win32con.GWL_STYLE)
        if style & win32con.WS_VSCROLL:
            raise RuntimeError("账号列表可滚动，无法一次核对全部账号")
        rows = _account_rows(page, bounds)
        if _scroll_thumb(page, bounds, rows):
            raise RuntimeError("账号列表有可见滚动条，无法一次核对全部账号")
        return page, rows, bounds

    def _fold_existing_list(self, login):
        # A previous discovery may have stopped while the saved-account list
        # was expanded. Never press Esc on a generic login or verification page.
        def opened():
            if self._screens()[0] != login:
                return None
            main = self._page(login)
            popup = self._popup(login)
            candidates = []
            for field in main.words:
                if not _QQ.fullmatch(field.text) or field.score < .9:
                    continue
                arrow = _arrow(main, field, "up") or _arrow(main, field, "dropdown")
                if arrow is None:
                    continue
                if popup == login:
                    # Additional complete rows must line up immediately below the visible selector.
                    entries = [r for r in main.words if _QQ.fullmatch(r.text) and r.score >= .9
                               and abs(r.x-field.x) <= field.h*2 and r.y > field.y+field.h]
                    if not entries or min(r.y for r in entries)-field.y > 7*field.h:
                        continue
                else:
                    menu = self._page(popup)
                    if not any(_QQ.fullmatch(r.text) and r.score >= .9 for r in menu.words):
                        continue
                candidates.append((popup, main.owner, field.text, arrow))
            return candidates[0] if len(candidates) == 1 else None
        first = opened()
        if not first:
            return
        time.sleep(.2)
        if opened() != first:
            raise RuntimeError("展开的账号列表在检查时发生变化")
        popup = first[0]
        self._check()
        if (self._screens()[0] != login or self._popup(login) != popup
                or not win32gui.IsWindowEnabled(popup)):
            raise RuntimeError("无法确认需要收起的账号列表")
        launcher._ensure_input_allowed(popup)
        win32gui.PostMessage(popup, win32con.WM_KEYDOWN, win32con.VK_ESCAPE, 1)
        win32gui.PostMessage(popup, win32con.WM_KEYUP, win32con.VK_ESCAPE, 0xC0000001)
        self._wait(lambda: self._screens()[0] == login and self._popup(login) == login and
                   _login_form(self._page(login)) and not opened(), "WeGame 未收起已展开的账号列表")

    def _warm_prefix(self, library):
        hwnd = self._popup(library)
        action = self._wait(lambda: self._library_action(self._page(hwnd)), "游戏库未显示可辨认的切换账号入口")
        prefix = []
        if action[0] == "menu":
            def menu(p):
                current = self._library_action(p)
                return current[1] if current and current[0] == "menu" else None
            prefix.append(self._click(hwnd, menu, "无法确认 WeGame 菜单"))
        def switch_window():
            target = self._popup(library)
            return target if self._page(target).one(_SWITCH) else None
        hwnd = self._wait(switch_window, "菜单中未识别到「切换账号」")
        prefix.append(self._click(hwnd, lambda p: w.point if (w := p.one(_SWITCH)) else None,
                                  "无法确认切换账号按钮"))
        def after_switch():
            login, current_library = self._screens()
            if login:
                return "login", login
            if current_library == library:
                popup = self._popup(library)
                if _confirm_switch(self._page(popup)):
                    return "confirm", popup
            return None
        stage, login = self._wait(after_switch, "切号后未确认到 QQ 快捷登录窗口")
        if stage == "confirm":
            prefix.append(self._click(login, _confirm_switch, "切换账号的确认窗口已变化"))
            login = self._wait(lambda: self._screens()[0], "确认切号后未出现登录窗口")
        self._wait(lambda: _login_form(self._page(login)), "未确认到 QQ 快捷登录页面")
        return login, tuple(prefix)

    def learn_warm_prefix(self):
        with physical_pixels():
            def library_window():
                login, library = self._screens()
                if login:
                    raise RuntimeError("WeGame 未返回已登录的游戏库，无法学习切号入口")
                return library
            library = self._wait(library_window, "未找到登录成功的 WeGame 游戏库，无法学习切号入口")
            return self._warm_prefix(library)[1]

    def confirmed_game_start(self, hwnd, *, tile_point=None):
        with physical_pixels():
            def read():
                self._check()
                if self._screens() != (None, hwnd) or not launcher._library_ready(hwnd) or win32gui.IsIconic(hwnd):
                    return None
                page = self._page(hwnd, restore=False)
                if tile_point is not None:
                    tile = page.one({"三角洲行动"}, lambda r: r.point[0] < page.image.width*.30)
                    if not tile or max(abs(a-b) for a,b in zip(tile.point,tile_point)) > 3:
                        return None
                point = game_start_point(page)
                return (page.owner,page.image.size,point) if point else None
            first = read()
            if not first:
                return None
            time.sleep(.2)
            return first[2] if read() == first else None

    def open_accounts(self):
        with physical_pixels():
            self._check()
            if self._screens() == (None, None):
                launcher._start_launcher(self.launcher, background=True)
            def first_window():
                pair = self._screens()
                return pair if any(pair) else None
            login, library = self._wait(first_window, "未识别到 WeGame 登录页或游戏库")
            prefix = ()
            if not login:
                login, prefix = self._warm_prefix(library)
            self._fold_existing_list(login)
            page = self._page(login)
            form = _login_form(page)
            if not form:
                raise RuntimeError("WeGame 未显示带完整 QQ 号码的快捷安全登录框")
            opener = self._click(login, _dropdown, "未识别到 QQ 账号框中唯一的下拉箭头", login_start=True)
            self._opener = (login, opener.point, form[1], opener, tuple(prefix))
            first = self._wait(lambda: list(self._list()[1]), "账号列表未显示完整的 QQ 号码")
            time.sleep(.2)
            if first != list(self._list()[1]):
                raise RuntimeError("账号列表在读取期间发生变化")
            return first, tuple(prefix)

    def launch_account(self, expected, expected_accounts):
        with physical_pixels():
            if self._opener is None or expected not in expected_accounts:
                raise RuntimeError("请先核对完整的 QQ 账号列表")
            hwnd, _, _, opener, _ = self._opener
            page, _, bounds = self._list()
            def account(p):
                rows = _account_rows(p, bounds)
                if set(rows) != expected_accounts or self._popup(hwnd) != p.hwnd or self._screens()[0] != hwnd:
                    raise RuntimeError("快捷登录列表已变化，已停止绑定")
                return rows[expected].point
            selected = self._click(page.hwnd, account, "无法再次核对目标账号", row=True)
            def quick_login(p):
                form = _login_form(p)
                if self._popup(hwnd) == hwnd and form and form[1].text == expected:
                    # The selected combobox and login button must have returned; refuse
                    # a still-expanded inline list even if the requested row was the default.
                    if (page.hwnd != hwnd or not any(_QQ.fullmatch(word.text)
                            and bounds[0] <= word.point[0] < bounds[2] and bounds[1] <= word.point[1] < bounds[3]
                            for word in p.words)):
                        return form[0].point
                return None
            login = self._click(hwnd, quick_login, "选中后没有在快捷登录框确认到同一个 QQ")
            self._opener = None
            def ready():
                dialog, library = self._screens()
                return library if not dialog and library and launcher._library_ready(library) else None
            library = self._wait(ready, "等待 QQ 登录完成并返回 WeGame 游戏库超时", timeout=60)
            def tile(p):
                word = p.one({"三角洲行动"}, lambda r: r.point[0] < p.image.width*.30)
                return word.point if word and ready() == library else None
            game_tile = self._click(library, tile, "游戏库左侧没有唯一的《三角洲行动》条目")
            def play(p):
                return game_start_point(p) if ready() == library else None
            button = self._click(library, play, "未同时确认三角洲详情页与启动游戏按钮")
            game = self._wait(game_window, "已发送启动请求，未出现可验证的游戏窗口",
                              timeout=launcher.GAME_START_TIMEOUT, after_start=True)
            return (opener, selected, login, game_tile, button), game
