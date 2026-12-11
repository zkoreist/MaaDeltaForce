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
_SWITCH = {"切换账号", "切换帐号", "切换账户", "切换用户"}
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

    @property
    def box(self):
        return self.x, self.y, self.x + self.w, self.y + self.h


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
            if 6 <= w <= 48 and h <= 9:
                # At fractional DPI a few antialiased pixels can extend one
                # row beyond either end of an otherwise solid stroke.
                row_widths = np.bincount(ys-top)
                start = int(row_widths[0] < .5*w)
                end = h - int(row_widths[-1] < .5*w)
                core = row_widths[start:end]
                if core.size and w >= 2.5*core.size and core.mean() >= .8*w and np.all(core >= .65*w):
                    bars.append((left, top+start, w, core.size))
        elif 6 <= w <= 30 and 3 <= h <= 16 and 1.25 <= w/h <= 3.5:
            thirds = max(1, w//3)
            ly = ys[xs < left+thirds].mean()
            ry = ys[xs > right-thirds].mean()
            cy = ys[(xs >= left+thirds) & (xs <= right-thirds)].mean()
            notch = cy-max(ly, ry) if kind == "dropdown" else min(ly, ry)-cy
            if notch > h*.22 and abs(ly-ry) < h*.35:
                hits.append(((left+right)//2, (top+bottom)//2))
    if kind == "menu":
        for x, top, width, height in bars:
            # The WeGame toolbar has two long strokes and a left-aligned
            # middle stroke which can be shorter. Compare centres because
            # fractional display scales can add a pixel to either edge.
            aligned = sorted((y, w, h) for xx, y, w, h in bars
                             if abs(xx-x) <= max(1, .08*width) and .55*width <= w <= 1.2*width
                             and abs(h-height) <= 2 and top < y <= top+1.4*width)
            if len(aligned) < 2 or width < 4*height:
                continue
            (middle, _, mh), (bottom, bw, bh) = aligned[:2]
            gap1 = (middle + mh/2) - (top + height/2)
            gap2 = (bottom + bh/2) - (middle + mh/2)
            if (bw >= .80*width and middle > top+height and bottom > middle+mh
                    and .20*width <= gap1 <= .65*width and abs(gap1-gap2) <= max(1.5, .1*width)):
                hits.append((x+width//2, middle+mh//2))
    if len(hits) == 1:
        return int(bounds[0]+hits[0][0]), int(bounds[1]+hits[0][1])
    return None


def _toolbar_menu(image):
    height = min(image.height//6, max(72, min(144, image.height//10)))
    return _icon(image, (image.width//2, 0, image.width, height), "menu")


def avatar_point(page):
    menu = _toolbar_menu(page.image)
    if not menu:
        return None
    mx, my = menu
    # WeGame separates the group of social controls from the window controls
    # with a thin vertical line. Require it to be bounded on both sides.
    box = (mx-2*my, 0, mx, 2*my)
    gray = np.asarray(page.image.crop(box).convert("L"), dtype=np.int16)
    flank = max(2, round(my*.14))
    centre = gray[:, flank:-flank]
    left = centre-gray[:, :-2*flank]
    right = centre-gray[:, 2*flank:]
    mask = ((left > 18) & (right > 18)) | ((left < -18) & (right < -18))
    dividers = []
    for xs, ys in _components(mask):
        width, height = np.ptp(xs)+1, np.ptp(ys)+1
        x = int(box[0]+flank+(xs.min()+xs.max())//2)
        y = int((ys.min()+ys.max())//2)
        if (width <= max(2, height*.15) and .5*my <= height <= 1.05*my
                and abs(y-my) <= max(2, my*.1) and 1.25*height <= mx-x <= 2.1*height
                and len(xs) >= .8*width*height):
            dividers.append(x)
    if len(dividers) != 1:
        return None
    divider = dividers[0]
    spacing = mx-divider
    box = (divider-round(1.68*spacing), max(0, my-round(.63*spacing)),
           divider-round(.45*spacing), my+round(.63*spacing))
    rgb = np.asarray(page.image.crop(box).convert("RGB"), dtype=np.int16)
    # Compare each row with its local background on the sides; the profile
    # photo itself varies per QQ. Use only the observed circular outline.
    background = np.linspace(np.median(rgb[:, :2], axis=1), np.median(rgb[:, -2:], axis=1),
                             rgb.shape[1], axis=1)
    mask = np.max(np.abs(rgb-background), axis=2) >= 26
    candidates = []
    for xs, ys in _components(mask):
        w, h = np.ptp(xs)+1, np.ptp(ys)+1
        if not (.58*spacing <= w <= .94*spacing and .88 <= w/h <= 1.13):
            continue
        cx, cy = (xs.min()+xs.max())/2, (ys.min()+ys.max())/2
        if abs(box[1]+cy-my) > .13*spacing or abs(divider-box[0]-cx-spacing) > .20*spacing:
            continue
        dx, dy = (xs-cx)/(w/2), (ys-cy)/(h/2)
        radius = dx**2 + dy**2
        ring = (radius >= .78**2) & (radius <= 1.12**2)
        sectors = np.floor((np.arctan2(dy[ring], dx[ring])+np.pi)*8/np.pi).astype(int) % 16
        if len(set(sectors)) == 16 and np.quantile(radius, .99) <= 1.16**2:
            candidates.append((int(box[0]+round(cx)), int(box[1]+round(cy))))
    return candidates[0] if len(candidates) == 1 else None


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


def _game_tile(page):
    return page.one({"三角洲行动"}, lambda word: word.point[0] < page.image.width * .30)


def _selected_tile_marker(page, tile):
    # The current WeGame skin marks the selected sidebar row with a narrow
    # gold vertical stroke at the left edge. A hover background is insufficient.
    cy = tile.point[1]
    top = max(0, cy - 2 * tile.h)
    bounds = (0, top, max(5, tile.h), min(page.image.height, cy + 2 * tile.h))
    rgb = np.asarray(page.image.crop(bounds).convert("RGB"), dtype=np.int16)
    red, green, blue = rgb.transpose(2, 0, 1)
    gold = (red > 160) & (green > 115) & (red - green > 8) & (green - blue > 25)
    markers = []
    for xs, ys in _components(gold):
        x, y = int(xs.min()), int(ys.min()) + top
        w, h = int(np.ptp(xs)) + 1, int(np.ptp(ys)) + 1
        if (x <= tile.h * .5 and w <= tile.h * .4 and 4*w <= h
                and .85*tile.h <= h <= 3*tile.h and abs(y+h/2-cy) <= tile.h*.4
                and len(xs) >= .8*w*h):
            markers.append((x, y, x + w, y + h))
    return markers[0] if len(markers) == 1 else None


def game_start_controls(page):
    width, height = page.image.size
    start = page.one({"启动游戏", "开始游戏", "启动"}, lambda word: word.point[0] >= width*.30)
    if not start:
        return None
    heading = page.one({"三角洲行动"}, lambda word: word.point[0] >= width*.30 and word.y < height*.6)
    if heading:
        return start.point, (heading.box,)
    # In the dashboard layout the game name only appears in the sidebar.
    # Verify its selection and the adjacent pair of game-specific mode tabs.
    if start.point[0] < width*.65 or start.point[1] < height*.80:
        return None
    tile = _game_tile(page)
    marker = _selected_tile_marker(page, tile) if tile else None
    if not marker:
        return None

    def in_dashboard(word):
        return width*.22 <= word.point[0] < width*.8 and height*.22 <= word.point[1] < height*.85

    hazard = page.one({"烽火地带"}, in_dashboard)
    warfare = page.one({"全面战场"}, in_dashboard)
    if (hazard and warfare and hazard.x + hazard.w <= warfare.x <= hazard.x + 5*hazard.w
            and abs(hazard.point[1]-warfare.point[1]) <= min(hazard.h, warfare.h)*.45):
        return start.point, (marker, tile.box, hazard.box, warfare.box)

    def in_password_card(word):
        return width*.67 < word.point[0] < width*.97 and height*.08 < word.point[1] < height*.31

    def in_stats_row(word):
        return width*.22 < word.point[0] < width*.55 and height*.64 < word.point[1] < height*.88

    title = page.one({"每日密码"}, in_password_card)
    caption = page.one({"点击查看今日密码"}, in_password_card)
    if not (title and caption and abs(title.x - caption.x) <= width*.035
            and title.y + title.h <= caption.y <= title.y + 3.5*title.h):
        return None
    extraction = page.one({"撤离率"}, in_stats_row)
    defeats = page.one({"击败干员"}, in_stats_row)
    if (extraction and defeats and extraction.x + extraction.w <= defeats.x <= extraction.x + 4*extraction.w
            and abs(extraction.point[1] - defeats.point[1]) <= min(extraction.h, defeats.h)*.6):
        return start.point, (marker, tile.box, title.box, caption.box, extraction.box, defeats.box, start.box)
    return None


def game_start_point(page):
    controls = game_start_controls(page)
    return controls[0] if controls else None


def _confirm_switch(page):
    question = r"(?:是否|确定|确认)(?:要)?切换(?:账号|帐号|账户|用户)"
    if not any(w.score >= .85 and re.search(question, w.text) for w in page.words):
        return None
    button = page.one({"确认", "确定"}) or page.one(_SWITCH)
    return button.point if button else None


def _system_menu_open(page):
    labels = {"系统设置", "环境中心", "大屏模式", "离线模式", "帮助反馈", "关于我们", "版本修复"}
    matches = [word for word in page.words if word.text in labels and word.score >= .84]
    return any(len({other.text for other in matches if abs(other.x - word.x) <= 2 * word.h}) >= 3
               for word in matches)


def avatar_switch_word(page, bounds):
    left, top, right, bottom = bounds

    def in_panel(word):
        x, y = word.point
        return left <= x < right and top <= y < bottom

    switch = page.one({"切换用户"}, in_panel)
    if not switch:
        return None

    def same_column(word):
        return in_panel(word) and abs(word.x-switch.x) <= switch.h and word.y < switch.y

    settings = page.one({"个人设置"}, same_column)
    assets = page.one({"我的资产"}, same_column)
    if settings and assets:
        first = assets.point[1] - settings.point[1]
        second = switch.point[1] - assets.point[1]
        if 1.1*switch.h <= second <= 7*switch.h and abs(first-second) <= .35*second:
            return switch
    return None


def _avatar_panel_closed(page):
    avatar = avatar_point(page)
    if not avatar or _system_menu_open(page):
        return False
    x, y = avatar
    box = (int(x-4.7*y), int(1.6*y), int(x+4.7*y), int(11.8*y))
    if box[0] < 0 or box[2] > page.image.width or box[3] > page.image.height:
        return False
    panel_labels = _SWITCH | {"个人设置", "我的资产", "全部游戏"}
    if any(word.text in panel_labels and box[0] <= word.point[0] <= box[2]
           and box[1] <= word.point[1] <= box[3] for word in page.words):
        return False
    # The account card has thin outlines about four avatar-centre heights
    # to either side, and a bottom edge below the switch row. The shop itself
    # can be plain dark, so a flat interior does not establish an open menu.
    gray = np.asarray(page.image.convert("L"), dtype=np.int16)
    inset = max(2, round(.20*y))

    def has_edge(strip, outward):
        # Each column is one candidate edge. Compare it with the interior
        # several pixels away; textures rarely support one line across most rows.
        if outward < 0:
            strip = strip[:, ::-1]
        return bool(np.any(np.mean(strip[:, inset:] - strip[:, :-inset] >= 8, axis=0) >= .72))

    band = gray[round(3.4*y):round(10.1*y)]
    left = has_edge(band[:, box[0]:round(x-3.25*y)], -1)
    right = has_edge(band[:, round(x+3.25*y):box[2]], 1)
    bottom = has_edge(gray[round(10.5*y):box[3], round(x-3.2*y):round(x+3.2*y)].T, 1)
    return sum((left, right, bottom)) < 2


def _menu_diagnostic(page):
    # Only report labels used by this recognizer; account details stay local.
    known = {"个人设置", "我的资产", "全部游戏"} | _SWITCH
    labels = sorted({w.text for w in page.words if w.text in known and w.point[0] > .64*page.image.width})
    avatar = "已定位" if avatar_point(page) else "未定位"
    return f"头像{avatar}，菜单文字为{'、'.join(labels) if labels else '未检出'}"


class _WaitExpired(RuntimeError):
    pass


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

    def _switch_point(self, page):
        if _system_menu_open(page):
            return None
        width, height = page.image.size
        # An owned narrow popup can contain just the menu. In the main
        # library window only inspect the area below the upper-right toolbar.
        bounds = ((0, 0, width, height) if width < height or width < 450 else
                  (int(.64*width), int(.05*height), width, int(.64*height)))
        legacy = page.one(_SWITCH - {"切换用户"}, lambda w: (
            bounds[0] <= w.point[0] < bounds[2] and bounds[1] <= w.point[1] < bounds[3]))
        if legacy:
            return legacy.point
        switch = avatar_switch_word(page, bounds)
        if switch:
            return switch.point
        if self._tasker is None:
            return None
        crop = page.image.crop(bounds)
        crop = crop.resize((2*crop.width, 2*crop.height), Image.Resampling.LANCZOS)
        enlarged = Page(page.hwnd, page.owner, crop, self._words(crop))
        switch = avatar_switch_word(enlarged, (0, 0, crop.width, crop.height))
        if switch:
            x, y = switch.point
            return bounds[0] + round(x/2), bounds[1] + round(y/2)
        return None

    def _front_menu_page(self, hwnd, lease, avatar):
        lease.check()
        page = self._page(hwnd, restore=False)
        x, y = avatar
        left, top = max(0, x-5*y), max(0, int(1.65*y))
        right, bottom = min(page.image.width, x+5*y), min(page.image.height, 12*y)
        if right <= left or bottom <= top:
            raise RuntimeError("头像菜单区域发生变化")
        sx, sy = win32gui.ClientToScreen(hwnd, (left, top))
        width, height = right-left, bottom-top

        def visible():
            lease.check()
            return all(launcher._root_at((sx+dx, sy+dy)) == hwnd
                       for dx in (0, width//2, width-1) for dy in (0, height//2, height-1))

        if not visible():
            raise RuntimeError("前台头像菜单被其他窗口遮挡")
        crop = launcher._grab_rect(sx, sy, width, height)
        if not visible() or win32gui.ClientToScreen(hwnd, (left, top)) != (sx, sy):
            raise RuntimeError("读取头像菜单时窗口发生变化")
        words = [w for w in page.words if not (left <= w.point[0] < right and top <= w.point[1] < bottom)]
        words.extend(Word(w.text, w.x+left, w.y+top, w.w, w.h, w.score) for w in self._words(crop))
        page.image.paste(crop, (left, top))
        return Page(hwnd, page.owner, page.image, words)

    def _wait(self, read, message, *, timeout=25, after_start=False):
        deadline = time.monotonic()+timeout
        while time.monotonic() < deadline:
            self._check(after_start=after_start)
            result = read()
            if result:
                return result
            time.sleep(.25)
        raise _WaitExpired(message)

    def _click(self, hwnd, locate, message, *, row=False, login_start=False, avatar_step=False, lease=None,
               read_page=None, saved_step=None):
        read_page = read_page or self._page
        def observe():
            if lease:
                lease.check()
            p = read_page(hwnd)
            point = locate(p)
            return (p, point) if point else None
        first, point = self._wait(observe, message)
        login_form = _login_form(first)

        def read_same_window():
            page = read_page(hwnd)
            if (page.hwnd != hwnd or page.owner != first.owner or page.image.size != first.image.size
                    or not launcher._library_ready(hwnd)):
                raise RuntimeError(f"{message}：WeGame 窗口或尺寸发生变化，已停止点击")
            if login_form:
                current = _login_form(page)
                if current and current[1].text != login_form[1].text:
                    raise RuntimeError(f"{message}：当前 QQ 已变化，已停止点击")
            return page

        def target():
            self._check()
            if (not self._allowed(launcher._window_exe(hwnd)) or not launcher._library_ready(hwnd)
                    or win32process.GetWindowThreadProcessId(hwnd) != first.owner):
                raise RuntimeError(f"{message}：点击前 WeGame 窗口发生变化")
            launcher._ensure_input_allowed(hwnd)
            return _target_at(hwnd, point)
        destination, position = target()
        first_target = destination
        attempts = 1 if lease else 3
        deadline = time.monotonic() + 4
        for attempt in range(attempts):
            if attempt:
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"{message}：等待悬停后的控件位置稳定超时")
                time.sleep(.2)
                point = locate(read_same_window())
                if not point:
                    continue
                destination, position = target()
                if destination != first_target:
                    raise RuntimeError(f"{message}：控件所属窗口发生变化，已停止点击")
            if lease:
                lease.hover(point)
            else:
                win32gui.PostMessage(destination, win32con.WM_MOUSEMOVE, 0, position)
            time.sleep(.22)
            second = read_same_window()
            found = locate(second)
            if found and max(abs(a-b) for a,b in zip(found, point)) <= 3:
                break
        else:
            raise RuntimeError(f"{message}：悬停后未连续两帧确认同一控件，已停止点击")
        size = launcher.ACCOUNT_ROW_SIZE if row else launcher.PATCH_SIZE
        x, y = launcher._patch_origin(point, second.image.size, size)
        patch = second.image.crop((x, y, x+size[0], y+size[1]))
        if not launcher._distinctive(patch):
            raise RuntimeError(f"{message}：按钮附近未得到可重复识别的控件图像")
        step = launcher.LauncherStep(launcher._window_exe(hwnd), win32gui.GetClassName(hwnd),
                                     second.image.size, point, patch, account_row=row, login_entry=login_start,
                                     wegame_avatar=avatar_step)
        if launcher._matching_windows(step) != [hwnd] or target() != (destination, position):
            raise RuntimeError(f"{message}：点击前 WeGame 目标不再唯一")
        if lease:
            if saved_step is not None:
                if (saved_step.exe != step.exe or saved_step.window_class != step.window_class
                        or saved_step.account_row or saved_step.login_entry or saved_step.direct_after
                        or saved_step.wegame_avatar):
                    raise RuntimeError("已保存的切换用户步骤与当前游戏库不符")
                recorded = tuple(round(c*n/s) for c,n,s in zip(saved_step.point, step.client_size, saved_step.client_size))
                if max(abs(a-b) for a,b in zip(recorded, point)) > 3:
                    raise RuntimeError("已保存的切换用户位置与当前菜单不符")
            if not lease.click(saved_step or step):
                raise RuntimeError("前台复核的切号控件已变化")
            return step
        win32gui.PostMessage(destination, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, position)
        win32gui.PostMessage(destination, win32con.WM_LBUTTONUP, 0, position)
        return step

    def _library_action(self, page):
        point = self._switch_point(page)
        if point:
            return "switch", point
        avatar = avatar_point(page)
        if avatar:
            return "avatar", avatar
        menu = page.one(_MENU, lambda w: w.y < page.image.height*.24)
        if menu:
            return "menu", menu.point
        icon = _toolbar_menu(page.image)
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

    def _foreground_avatar_switch(self, library, avatar_step, anchor, *, saved_switch=None, min_idle_seconds=5):
        from agent.wegame_foreground_menu import borrow_library_menu
        with borrow_library_menu(library, self._check, min_idle_seconds=min_idle_seconds) as lease:
            def read_front(hwnd):
                if self._screens() != (None, library) or self._popup(library) != library:
                    raise RuntimeError("WeGame 菜单窗口已更换")
                return self._front_menu_page(hwnd, lease, anchor)
            front = read_front(library)
            if not self._switch_point(front):
                if not _avatar_panel_closed(front) or not _avatar_panel_closed(read_front(library)):
                    raise RuntimeError("无法确认头像菜单是否已展开，已暂停切号（" + _menu_diagnostic(front) + "）")
                print("[自动绑定] 已确认头像菜单收起，正在从前台打开。", flush=True)
                if not lease.click(avatar_step):
                    raise RuntimeError("前台未能确认头像入口，已暂停切号")
            else:
                print("[自动绑定] 已从前台画面确认头像菜单中的「切换用户」。", flush=True)
            options = {"saved_step": saved_switch} if saved_switch is not None else {}
            switch = self._click(library, self._switch_point, "前台未能核对「切换用户」",
                                 lease=lease, read_page=read_front, **options)
            print("[自动绑定] 已点击「切换用户」，正在等待 QQ 登录页。", flush=True)
        return switch, lease

    def replay_avatar_switch(self, avatar_step, switch_step, hwnd, *, min_idle_seconds=5):
        with physical_pixels():
            self._check()
            if (not avatar_step.wegame_avatar or self._screens() != (None, hwnd)
                    or self._popup(hwnd) != hwnd or launcher._matching_windows(avatar_step) != [hwnd]):
                raise RuntimeError("无法核对本轮 WeGame 头像切号步骤")
            anchor = avatar_point(self._page(hwnd, restore=False))
            if not anchor:
                raise RuntimeError("未能重新定位本轮账号的头像")
            _, lease = self._foreground_avatar_switch(hwnd, avatar_step, anchor, saved_switch=switch_step,
                                                     min_idle_seconds=min_idle_seconds)
            if type(lease.returned_input_tick) is not int:
                raise RuntimeError("用户已接管桌面，前台切号暂停")
            return lease.returned_input_tick

    def _warm_prefix(self, library):
        hwnd = self._popup(library)
        if hwnd == library and _system_menu_open(self._page(hwnd)):
            # This is the launcher's settings menu. Close it before learning
            # the path that is replayed from a normal game library.
            def system_toggle(page):
                return _toolbar_menu(page.image) if _system_menu_open(page) else None
            self._click(library, system_toggle, "无法确认系统菜单的收起按钮")
            self._wait(lambda: not _system_menu_open(self._page(library)), "WeGame 系统菜单仍处于展开状态")
        action = self._wait(lambda: self._library_action(self._page(hwnd)), "游戏库未显示可辨认的切换账号入口")
        prefix = []
        if action[0] == "avatar":
            prefix.append(self._click(hwnd, avatar_point, "无法确认 WeGame 的 QQ 头像入口", avatar_step=True))
        elif action[0] == "menu":
            def menu(p):
                current = self._library_action(p)
                return current[1] if current and current[0] == "menu" else None
            prefix.append(self._click(hwnd, menu, "无法确认 WeGame 菜单"))
        def switch_window():
            target = self._popup(library)
            return target if self._switch_point(self._page(target)) else None
        message = "QQ 头像菜单中未识别到切号选项" if action[0] == "avatar" else "菜单中未识别到「切换账号」"
        try:
            hwnd = self._wait(switch_window, message, timeout=8 if action[0] == "avatar" else 25)
        except _WaitExpired:
            if action[0] != "avatar" or hwnd != library:
                raise
            print("[自动绑定] 后台未读到「切换用户」，正在前台核对头像菜单。", flush=True)
            switch, _ = self._foreground_avatar_switch(library, prefix[-1], action[1])
        else:
            switch = self._click(hwnd, self._switch_point, "无法确认切换账号按钮")
        prefix.append(switch)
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
                    tile = _game_tile(page)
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
                word = _game_tile(p)
                return word.point if word and ready() == library else None
            game_tile = self._click(library, tile, "游戏库左侧没有唯一的《三角洲行动》条目")
            def play(p):
                return game_start_point(p) if ready() == library else None
            button = self._click(library, play, "未同时确认三角洲详情页与启动游戏按钮")
            game = self._wait(game_window, "已发送启动请求，未出现可验证的游戏窗口",
                              timeout=launcher.GAME_START_TIMEOUT, after_start=True)
            return (opener, selected, login, game_tile, button), game
