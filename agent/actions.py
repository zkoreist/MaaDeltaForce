from __future__ import annotations

import json
import os
import re
import time
import traceback
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import numpy as np
from PIL import Image
from maa.context import Context
from maa.custom_action import CustomAction
from rapidfuzz import fuzz

from agent.accounts import AccountPaths, AccountRunExit
from agent.craft_service import (
    DEPARTMENTS,
    DEPARTMENT_LABELS,
    USER_CONFIG_PATH,
    best_match_item,
    consume_queue_item,
    get_720p_coords,
    load_static_config,
    load_user_config,
    normalize_ocr_text,
    parse_price,
    parse_remain_seconds,
    resolve_wait_list,
)
from agent.profit_service import (
    DEFAULT_EXCLUDE_NAMES,
    add_persisted_exclude,
    fetch_best_hourly_plan,
    load_cached_profit_plan,
    print_profit_plan,
    sync_plan_to_user_config,
)


ROTATION_LOGIN_OVERRIDE = {
    "CloudStartLoginRequired": {"any_of": ["CloudLoginScreenConfirmed"], "action": "DoNothing"}
}

NATIVE_ENTRY_OVERRIDE = {
    "EnterBlackSiteEntry": {"next": ["NativeEnterBlackSite"]},
    "CloudStartEntry": {"enabled": False},
    "ExitCloudGameEntry": {"enabled": False},
}

# CNUID 数字串是游戏身份，末尾可另带下划线和时间戳。仅接受水印整行。
_NATIVE_UID_LINE = re.compile(
    r"CN[\s-]*UID\s*[:：=]?\s*([0-9]+)(?:(?:\s*_\s*|\s+)(?:20[0-9]{10}|20[0-9]{12}))?",
    re.IGNORECASE | re.ASCII,
)


def read_native_watermark(image: np.ndarray, recognize: Callable) -> str | None:
    # A small moving watermark can lose a digit in a single OCR pass.
    # Accept a frame only when two render scales agree on the entire number.
    height, width = image.shape[:2]
    band = Image.fromarray(image[:max(1, height // 16), :max(1, width // 2)])
    seen = set()
    for scale in (2, 3, 1):
        crop = band if scale == 1 else band.resize((band.width * scale, band.height * scale), Image.Resampling.BICUBIC)
        result = recognize(np.asarray(crop))
        if not result or not result.hit:
            continue
        matches = [(item, _NATIVE_UID_LINE.fullmatch(item.text.strip())) for item in result.filtered_results]
        candidates = [(item, match[1]) for item, match in matches if match]
        if len(candidates) > 1:
            return None
        if not candidates:
            continue
        item, uid = candidates[0]
        x, y, w, h = item.box
        if x + w >= crop.width - 1 or not 5 <= len(uid) <= 24:
            continue
        for other in result.all_results:
            ox, oy, _, oh = other.box
            if (x + w - 2 <= ox <= x + w + h and oy < y + h and y < oy + oh
                    and re.match(r"\s*[_0-9]", other.text)):
                break  # A split line is not a complete reading at this scale.
        else:
            if uid in seen:
                return uid
            seen.add(uid)
    return None


class NativeIdentityError(RuntimeError):
    """本地客户端未能确认预期游戏身份。"""


class NativeSessionDisplacedError(RuntimeError):
    """游戏明确提示当前账号的会话已被另一台设备替代。"""


class NativeBackgroundResponseError(RuntimeError):
    """目标游戏未显示后台操作的预期结果。"""


class SecurityVerifyRequiredError(RuntimeError):
    """交易处购买触发账号安全验证（如 G.T.I. SECURITY 扫码解锁），需立即中止本轮避免加重风控。"""


class StartLoginRequiredError(RuntimeError):
    """当前 START 会话需要用户重新扫码登录。"""


@dataclass(frozen=True)
class CycleWait:
    wait_sec: int
    exit_min_wait: int
    wake_lead: int
    auto_exit: bool

    @property
    def should_exit(self) -> bool:
        return self.auto_exit and self.wait_sec >= self.exit_min_wait

    @property
    def next_visit_delay(self) -> int:
        if self.should_exit:
            return max(30, self.wait_sec - self.wake_lead)
        return self.wait_sec


class BlackSiteFetchProfitsAction(CustomAction):
    """
    MaaFramework CustomAction：联机从 moligod.com 拉取实时特勤处制造快照，
    筛选各制造台每小时利润最高的 Top-N 方案并保存到 config/profit_plan.json。
    """

    def __init__(self, account: AccountPaths | None = None) -> None:
        super().__init__()
        self.account = account or AccountPaths()

    def run(self, context: Context, argv: CustomAction.RunArg) -> CustomAction.RunResult:
        params: dict[str, Any] = {}
        if argv.custom_action_param:
            try:
                loaded = json.loads(argv.custom_action_param)
                if isinstance(loaded, dict):
                    params = loaded
            except Exception:
                params = {}

        level = params.get("level", "all")
        top_n = int(params.get("top_n", 5))
        min_hourly_profit = float(params.get("min_hourly_profit", 0.0))
        exclude = params.get("exclude", list(DEFAULT_EXCLUDE_NAMES))
        sync_user_cfg = bool(params.get("sync_user_config", False))

        try:
            plan = fetch_best_hourly_plan(
                level=level,
                top_n=top_n,
                min_hourly_profit=min_hourly_profit,
                exclude=exclude,
                save_path=self.account.profit_plan,
                exclude_path=self.account.profit_exclude,
            )
            print_profit_plan(plan)
            if sync_user_cfg:
                sync_plan_to_user_config(plan, self.account.ensure_user_config())
                print("[ProfitPlan] 已将各部门每小时利润第 1 名同步写入 user_config.yaml")
            return CustomAction.RunResult(success=True)
        except Exception as exc:
            print(f"[ProfitPlan] 联机获取收益方案失败: {exc}")
            cached = load_cached_profit_plan(self.account.profit_plan)
            if cached:
                print("[ProfitPlan] 将回退使用本地缓存的 config/profit_plan.json")
                print_profit_plan(cached)
                return CustomAction.RunResult(success=True)
            return CustomAction.RunResult(success=False)


class BlackSiteCraftOrchestrator(CustomAction):
    """
    特勤处自动制造编排器（MaaFramework CustomAction）：
    - 所有图像识别优先调用 MaaFramework 内置 PP-OCRv6（720p 统一坐标）
    - 所有点击/滚轮/按键均通过 Pipeline 原子节点执行，天然自适应任意 16:9 分辨率
    - 支持两种规划来源：
      1. 静态队列模式 (use_profit_plan=False)：读取 user_config.yaml 队列并在制造后扣减数量
      2. 联机最高每小时利润模式 (use_profit_plan=True)：自动拉取/读取 moligod 实时 Top-N 方案并支持缺料自动顺延
    """

    def __init__(self, account: AccountPaths | None = None) -> None:
        super().__init__()
        self.account = account or AccountPaths()
        self.static_cfg = load_static_config()
        self.coords = get_720p_coords(self.static_cfg)
        self.last_sleep_request: dict[str, Any] | None = None
        self.last_cycle_status = AccountRunExit.FAILED
        self.last_exit_confirmed = False
        self.native_uid: str | None = None
        self.before_native_input: Callable[[], None] | None = None
        self._consecutive_nav_retries = 0

    # ---------- MaaFramework 原子操作封装（全 720p 坐标） ----------

    def _check_native_input(self) -> None:
        if self.before_native_input is not None:
            self.before_native_input()

    def _grab_image(self, context: Context) -> np.ndarray:
        self._check_native_input()
        img = context.tasker.controller.post_screencap().wait().get()
        if img is None:
            raise RuntimeError("MaaFramework 截图失败（返回 None）")
        if self.native_uid is not None:
            displaced = context.run_recognition("NativeSessionDisplaced", img)
            if displaced and displaced.hit:
                raise NativeSessionDisplacedError("游戏提示账号在其他设备登录并被强制下线")
        return img

    def _click(self, context: Context, x: int, y: int, post_delay_ms: int = 250) -> None:
        self._check_native_input()
        result = context.run_action(
            "BlackSiteClickAt",
            pipeline_override={
                "BlackSiteClickAt": {
                    "target": [int(x), int(y)],
                    "post_delay": int(post_delay_ms),
                }
            },
        )
        if not result or not result.success:
            raise RuntimeError(f"点击失败: ({x}, {y})")

    def _hover(self, context: Context, x: int, y: int) -> None:
        self._check_native_input()
        context.run_action(
            "BlackSiteHoverAt",
            pipeline_override={
                "BlackSiteHoverAt": {
                    "begin": [int(x), int(y)],
                    "end": [int(x), int(y)],
                }
            },
        )

    def _scroll_down(self, context: Context) -> None:
        self._check_native_input()
        context.run_action(
            "BlackSiteScrollListDown",
            pipeline_override={
                "BlackSiteScrollListDown": {
                    "target": [220, 360],
                }
            },
        )

    def _press_esc(self, context: Context) -> None:
        self._check_native_input()
        context.run_action("BlackSitePressEsc")

    def _press_space(self, context: Context) -> None:
        self._check_native_input()
        context.run_action("BlackSitePressSpace")

    # ---------- 识别辅助 ----------

    def _is_on_craft_page(self, context: Context, image: np.ndarray) -> bool:
        reco = context.run_recognition("BlackSiteCraftPageReady", image)
        return bool(reco and reco.hit)

    def _scan_department_status(self, context: Context, image: np.ndarray, dep: str) -> tuple[int, str]:
        """
        返回 (state, raw_info):
        -2: 空闲中
        -1: 制造完成待领取
        >=0: 剩余制造秒数
        """
        dc = self.coords["dash_page"][dep]

        free_reco = context.run_recognition(
            "BlackSiteScanFreeStatus",
            image,
            pipeline_override={
                "BlackSiteScanFreeStatus": {
                    "roi": dc["free_roi"],
                }
            },
        )
        if free_reco and free_reco.hit:
            txt = getattr(free_reco.best_result, "text", "空闲中")
            return -2, f"free={txt!r}"

        timer_reco = context.run_recognition(
            "BlackSiteScanTimer",
            image,
            pipeline_override={
                "BlackSiteScanTimer": {
                    "roi": dc["timer_roi"],
                }
            },
        )
        if timer_reco and timer_reco.hit and timer_reco.best_result is not None:
            raw_txt = getattr(timer_reco.best_result, "text", "")
            secs = parse_remain_seconds(raw_txt)
            if secs is not None:
                return secs, f"timer={raw_txt!r}"

        return -1, "completed(no free/timer)"

    def _scan_all_departments(self, context: Context, image: np.ndarray) -> dict[str, tuple[int, str]]:
        return {dep: self._scan_department_status(context, image, dep) for dep in DEPARTMENTS}

    def _build_reference_list(self, dep: str, category: str | None, target: str) -> list[str]:
        dep_catalog = self.static_cfg["departments"].get(dep) or {}
        if category and category in dep_catalog:
            ref = list(dep_catalog[category])
        else:
            ref = [item for items in dep_catalog.values() for item in items]
        if target not in ref:
            ref.append(target)
        return ref

    def _read_action_button_and_hint(
        self, context: Context, image: np.ndarray
    ) -> tuple[str, tuple[int, int] | None, str]:
        btn_reco = context.run_recognition("BlackSiteReadActionButton", image)
        btn_text = ""
        btn_center: tuple[int, int] | None = None
        if btn_reco and btn_reco.best_result is not None:
            btn_text = normalize_ocr_text(getattr(btn_reco.best_result, "text", ""))
            box = getattr(btn_reco.best_result, "box", None)
            if box is not None:
                if isinstance(box, (list, tuple)):
                    btn_center = (int(box[0] + box[2] // 2), int(box[1] + box[3] // 2))
                else:
                    btn_center = (int(box.x + box.w // 2), int(box.y + box.h // 2))

        hint_reco = context.run_recognition("BlackSiteReadActionHint", image)
        hint_text = ""
        if hint_reco and hint_reco.all_results:
            hint_text = " ".join(
                normalize_ocr_text(getattr(r, "text", ""))
                for r in hint_reco.all_results
                if getattr(r, "text", "")
            ).strip()
        return btn_text, btn_center, hint_text

    def _is_locked_by_prerequisite(self, btn_text: str, hint_text: str) -> bool:
        if any(k in btn_text for k in ("前往", "查看", "解锁", "升级")):
            return True
        if any(k in hint_text for k in ("可生产", "未解锁", "达到", "需要")):
            return True
        return False

    def _execute_selected_item_craft(
        self,
        context: Context,
        dep: str,
        target: str,
        *,
        consume_config: bool,
    ) -> bool:
        """
        处理新版制造详情页右下角按钮状态：
        - 有制造门槛（前往查看 / 可生产提示）-> 自动持久化排除到 config/profit_exclude.json 并返回 False
        - 一键补齐 -> 打开一键补齐清单并点击总价按钮购买（支持最多 3 次重试）
        - 生产 / 开始生产 -> 直接点击开始制造
        """
        img = self._grab_image(context)
        btn_text, btn_center, hint_text = self._read_action_button_and_hint(context, img)
        click_xy = btn_center or (1120, 633)
        print(f"[MaaCraft] {target} 详情按钮={btn_text!r} | 提示={hint_text!r}")

        if self._is_locked_by_prerequisite(btn_text, hint_text):
            reason = hint_text or f"按钮显示: {btn_text}"
            print(f"[MaaCraft] ⚠️ 检测到制造门槛，自动标记排除 {target} ({reason})")
            add_persisted_exclude(target, dep=dep, reason=reason, path=self.account.profit_exclude)
            return False

        # 若缺少材料，走新版“一键补齐”清单
        if "补齐" in btn_text:
            for retry in range(3):
                if context.tasker.stopping:
                    return False
                print(f"[MaaCraft] 点击一键补齐 (第 {retry + 1} 次) {click_xy}...")
                self._click(context, click_xy[0], click_xy[1], post_delay_ms=1500)
                modal_img = self._grab_image(context)
                modal_title = context.run_recognition("BlackSiteBuyModalTitle", modal_img)
                if not (modal_title and modal_title.hit):
                    print("[MaaCraft] 未检测到一键补齐清单弹窗，复核按钮状态")
                else:
                    price_reco = context.run_recognition("BlackSiteScanPrice", modal_img)
                    price = None
                    price_xy = (640, 502)
                    if price_reco and price_reco.hit and price_reco.best_result is not None:
                        price = parse_price(getattr(price_reco.best_result, "text", ""))
                        pbox = getattr(price_reco.best_result, "box", None)
                        if pbox is not None:
                            if isinstance(pbox, (list, tuple)):
                                price_xy = (int(pbox[0] + pbox[2] // 2), int(pbox[1] + pbox[3] // 2))
                            else:
                                price_xy = (int(pbox.x + pbox.w // 2), int(pbox.y + pbox.h // 2))

                    if price is None or price <= 0:
                        print(f"[MaaCraft] 一键补齐价格异常/含不可购材料 (price={price})，按 Esc 放弃该物品")
                        self._press_esc(context)
                        return False

                    print(f"[MaaCraft] 一键补齐清单总价 {price:,}，点击购买 {price_xy}...")
                    self._click(context, price_xy[0], price_xy[1], post_delay_ms=2500)

                # 买完后复检详情页按钮状态
                img = self._grab_image(context)

                # 优先检测交易冻结 / G.T.I. SECURITY 扫码安全验证弹窗，命中后立即熔断避免继续撞风控
                sec_hint = self._check_security_verify(context, img)
                if sec_hint:
                    raise SecurityVerifyRequiredError(sec_hint)

                # 处理交易行价格波动导致的购买失败确认弹窗（点掉后继续下一轮补齐重试）
                dismissed_confirm = self._dismiss_popup_confirm(context, img)
                if dismissed_confirm:
                    print("[MaaCraft] 检测到价格波动/购买确认弹窗，已自动点击确认并重试一键补齐...")
                    time.sleep(0.6)
                    img = self._grab_image(context)
                    sec_hint = self._check_security_verify(context, img)
                    if sec_hint:
                        raise SecurityVerifyRequiredError(sec_hint)

                # 如果补齐弹窗依然开着（比如涨价/部分缺货），关闭后再复检按钮
                still_modal = context.run_recognition("BlackSiteBuyModalTitle", img)
                if still_modal and still_modal.hit:
                    print("[MaaCraft] 一键补齐弹窗未关闭（可能缺货/价格波动），按 Esc 关闭")
                    self._press_esc(context)
                    time.sleep(0.5)
                    img = self._grab_image(context)

                btn_text, btn_center, hint_text = self._read_action_button_and_hint(context, img)
                if dismissed_confirm and not btn_text:
                    # 刚关闭价格波动弹窗后按钮可能仍在淡入过渡，补抓一帧再判断
                    time.sleep(0.6)
                    img = self._grab_image(context)
                    btn_text, btn_center, hint_text = self._read_action_button_and_hint(context, img)
                click_xy = btn_center or (1120, 633)
                if "生产" in btn_text or "制造" in btn_text:
                    break
                if "补齐" not in btn_text:
                    break

        if "生产" in btn_text or "制造" in btn_text:
            print(f"[MaaCraft] 材料已齐，点击 {btn_text!r} ({click_xy}) 开始制造 {target}")
            self._click(context, click_xy[0], click_xy[1], post_delay_ms=2500)
            # 回特勤处主界面复核该制造台确实已进入倒计时，确认开造成功后再扣减静态队列
            dash_img = self._ensure_back_on_craft_page(context)
            if not self._is_on_craft_page(context, dash_img):
                raise RuntimeError(f"{target} 点击生产后无法确认制造台状态")
            state, raw = self._scan_department_status(context, dash_img, dep)
            if state < 0:
                print(f"[MaaCraft] {target} 点击生产后未检测到制造倒计时 ({raw})，保留队列")
                return False
            self._last_confirmed_craft = (dep, state, raw, time.time())
            if consume_config:
                queue_path = self.account.ensure_user_config()
                if queue_path == USER_CONFIG_PATH:
                    consume_queue_item(dep)
                else:
                    consume_queue_item(dep, queue_path)
            return True

        print(f"[MaaCraft] {target} 当前按钮状态无法直接生产 ({btn_text!r})，跳过")
        return False

    _LIST_OVERLAY_NOISE_KEYWORDS = (
        "菜单栏",
        "shift+tab",
        "shift",
        "快速唤起",
        "已解锁",
        "未解锁",
    )

    @classmethod
    def _is_list_overlay_noise(cls, text: str, bx: int, by: int) -> bool:
        """过滤制造列表左侧图标角标与 START 云游戏顶部悬浮提示（如「菜单栏在这里 / Shift+Tab / 8ms」）。"""
        if bx < 115 or by < 130:
            return True
        cleaned = normalize_ocr_text(text)
        if len(cleaned) < 2:
            return True
        lower = cleaned.lower()
        if any(kw in lower for kw in cls._LIST_OVERLAY_NOISE_KEYWORDS):
            return True
        if re.fullmatch(r"\d+\s*ms", lower) or re.fullmatch(r"\d+", lower):
            return True
        return False

    def _craft_in_list(
        self,
        context: Context,
        dep: str,
        category: str | None,
        target: str,
        *,
        consume_config: bool,
    ) -> bool:
        reference = self._build_reference_list(dep, category, target)
        factor = float(self.static_cfg["OCR_factors"][dep])

        self._hover(context, 220, 360)
        last_page_signature = ""
        stagnant_count = 0
        first_seen_item = ""
        last_seen_item = ""

        for page_idx in range(55):
            if context.tasker.stopping:
                return False

            img = self._grab_image(context)
            if self._is_on_craft_page(context, img):
                print(f"[MaaCraft] ⚠️ 当前已位于特勤处主界面，未处于 {dep} 物品列表，跳过本轮搜索（不按 Esc）")
                return False

            reco = context.run_recognition("BlackSiteScanItemList", img)

            ocr_entries: list[tuple[int, str, tuple[int, int, int, int]]] = []
            if reco and reco.all_results:
                for res in reco.all_results:
                    text = normalize_ocr_text(getattr(res, "text", ""))
                    box = getattr(res, "box", None)
                    if text and box is not None:
                        if isinstance(box, (list, tuple)):
                            bx, by, bw, bh = int(box[0]), int(box[1]), int(box[2]), int(box[3])
                        else:
                            bx, by, bw, bh = int(box.x), int(box.y), int(box.w), int(box.h)
                        if self._is_list_overlay_noise(text, bx, by):
                            continue
                        ocr_entries.append((by, text, (bx, by, bw, bh)))
                ocr_entries.sort(key=lambda item: item[0])

            if not ocr_entries:
                print(f"[MaaCraft] {dep} 第 {page_idx + 1} 页未识别到列表文本，尝试下滚")
                self._hover(context, 220, 360)
                self._scroll_down(context)
                continue

            if not first_seen_item:
                first_seen_item = ocr_entries[0][1]
            last_seen_item = ocr_entries[-1][1]

            for _, text, (bx, by, bw, bh) in ocr_entries:
                matched, score = best_match_item(text, reference)
                if matched == target and score >= factor:
                    cx = bx + bw // 2
                    cy = by + bh // 2
                    print(
                        f"[MaaCraft] 命中目标 {dep}/{target} "
                        f"(OCR={text!r}, score={score:.1f}, box=({cx},{cy}))"
                    )
                    self._click(context, cx, cy, post_delay_ms=1200)
                    ok = self._execute_selected_item_craft(
                        context,
                        dep,
                        target,
                        consume_config=consume_config,
                    )
                    self._ensure_back_on_craft_page(context)
                    return ok

            # 使用整页全部有效物品名作为签名，并要求连续 2 次无变化（第 1 次重校准悬停补滚）才判触底，
            # 彻底避免云游戏悬浮提示干扰或偶发丢滚轮导致提前误判触底。
            page_sig = "|".join(t[1] for t in ocr_entries)
            if last_page_signature and fuzz.ratio(last_page_signature, page_sig) >= 92:
                stagnant_count += 1
                if stagnant_count >= 2:
                    print(
                        f"[MaaCraft] 未找到 {dep}/{target}（已到列表底部，"
                        f"共扫描 {page_idx + 1} 页，首项={first_seen_item!r}，末项={last_seen_item!r}）"
                    )
                    self._ensure_back_on_craft_page(context)
                    return False
                self._hover(context, 220, 360)
                self._scroll_down(context)
                continue

            stagnant_count = 0
            last_page_signature = page_sig
            self._scroll_down(context)

        print(
            f"[MaaCraft] {dep}/{target} 超过最大滚动页数（首项={first_seen_item!r}，末项={last_seen_item!r}），返回主页面"
        )
        self._ensure_back_on_craft_page(context)
        return False

    def _resolve_department_candidates(
        self,
        *,
        use_profit_plan: bool,
        refresh_profit: bool,
        profit_level: int | str,
        profit_top_n: int,
        profit_min_hourly: float,
        profit_exclude: list[str],
    ) -> tuple[dict[str, list[tuple[str | None, str, str]]], bool]:
        """
        返回 ({dep: [(category_or_None, target_name, meta_desc), ...]}, consume_user_config)。
        """
        if use_profit_plan:
            plan = None
            if refresh_profit:
                try:
                    plan = fetch_best_hourly_plan(
                        level=profit_level,
                        top_n=profit_top_n,
                        min_hourly_profit=profit_min_hourly,
                        exclude=profit_exclude,
                        save_path=self.account.profit_plan,
                        exclude_path=self.account.profit_exclude,
                    )
                    print_profit_plan(plan)
                except Exception as exc:
                    print(f"[MaaCraft] 实时拉取收益失败，尝试读取本地缓存: {exc}")
            if plan is None:
                plan = load_cached_profit_plan(self.account.profit_plan)
                if plan is not None:
                    print("[MaaCraft] 使用本地缓存收益方案 config/profit_plan.json")
                    print_profit_plan(plan)

            if plan is not None:
                result: dict[str, list[tuple[str | None, str, str]]] = {dep: [] for dep in DEPARTMENTS}
                deps_plan = plan.get("departments") or {}
                for dep in DEPARTMENTS:
                    dep_catalog = self.static_cfg["departments"].get(dep) or {}
                    for cand in deps_plan.get(dep) or []:
                        name = str(cand["game_name"])
                        cat = next((c for c, items in dep_catalog.items() if name in items), None)
                        meta = f"+{round(cand['profit_per_hour']):,}/h"
                        result[dep].append((cat, name, meta))
                return result, False

            print("[MaaCraft] 无可用联机收益方案，回退到 user_config.yaml 队列")

        user_cfg = load_user_config(self.account.ensure_user_config())
        wait_list = resolve_wait_list(self.static_cfg, user_cfg)
        result = {dep: [] for dep in DEPARTMENTS}
        for dep, entry in wait_list.items():
            if entry is not None:
                result[dep].append((entry[0], entry[1], "user_config"))
        return result, True

    def _check_stash_full(self, context: Context, image: np.ndarray) -> str | None:
        reco = context.run_recognition("BlackSiteDetectStashFull", image)
        if reco and reco.hit and reco.best_result is not None:
            return normalize_ocr_text(getattr(reco.best_result, "text", "仓库空间不足"))
        return None

    def _check_security_verify(self, context: Context, image: np.ndarray) -> str | None:
        reco = context.run_recognition("BlackSiteDetectSecurityVerify", image)
        if reco and reco.hit and reco.best_result is not None:
            return normalize_ocr_text(getattr(reco.best_result, "text", "安全验证"))
        return None

    def _check_game_entry_screen(
        self, context: Context, image: np.ndarray, *, webhook_url: str, check_start_login: bool
    ) -> None:
        sec_hint = self._check_security_verify(context, image)
        if sec_hint:
            self._notify_security_verify(sec_hint, webhook_url=webhook_url)
            raise SecurityVerifyRequiredError(sec_hint)
        if check_start_login and self._is_start_login_required(context, image):
            raise StartLoginRequiredError("START 需要登录，请在云游戏窗口扫码")

    def _dismiss_popup_confirm(self, context: Context, image: np.ndarray) -> bool:
        """安全点击识别到的通用确认/确定弹窗，先排查安全验证，再显式传入识别 box 并校验点击结果。"""
        sec_hint = self._check_security_verify(context, image)
        if sec_hint:
            raise SecurityVerifyRequiredError(sec_hint)
        confirm = context.run_recognition("BlackSiteDismissPopupConfirm", image)
        if not (confirm and confirm.hit):
            return False
        box = getattr(confirm, "box", None)
        if box is None and confirm.best_result is not None:
            box = getattr(confirm.best_result, "box", None)
        if box is None:
            return False
        self._check_native_input()
        result = context.run_action("BlackSiteDismissPopupConfirm", box=box)
        if not result or not result.success:
            raise RuntimeError("提示弹窗确认按钮点击失败")
        return True

    def _notify_security_verify(self, reason: str, webhook_url: str = "") -> None:
        msg = (
            f"[账号安全验证告警] 账号 {self.account.slot} 的交易处购买触发安全验证（{reason}），"
            "已立即中止本轮购买，请在游戏窗口完成验证后再继续。"
        )
        print(f"[MaaCraft] ⚠️ {msg}")

        try:
            import winsound

            winsound.Beep(1000, 300)
            time.sleep(0.1)
            winsound.Beep(750, 350)
        except Exception:
            pass

        if webhook_url:
            try:
                body = json.dumps(
                    {
                        "msg_type": "text",
                        "msgtype": "text",
                        "title": "三角洲账号安全验证提醒",
                        "content": {"text": msg},
                        "text": {"content": msg},
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                req = urllib.request.Request(
                    webhook_url,
                    data=body,
                    headers={"Content-Type": "application/json; charset=utf-8"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5):
                    pass
                print("[MaaCraft] 已发送安全验证 Webhook 告警通知")
            except Exception as exc:
                print(f"[MaaCraft] 发送安全验证 Webhook 失败（忽略）: {exc}")

    def _is_outside_blacksite(self, context: Context, image: np.ndarray) -> bool:
        """检测是否已误退到大厅/ESC菜单/3D备战界面，避免继续盲按 Esc。"""
        for node in ("PopupDismissEscMenu", "BlackSiteClickTopTab", "ReadyRoomPressTab"):
            reco = context.run_recognition(node, image)
            if reco and reco.hit:
                return True
        return False

    def _ensure_back_on_craft_page(self, context: Context, *, allow_enter: bool = True) -> np.ndarray:
        """若当前停留在提示弹窗/子页面/甚至大厅与ESC菜单，安全恢复到特勤处制造主页面。"""
        for _ in range(3):
            img = self._grab_image(context)
            if self._is_on_craft_page(context, img):
                return img
            sec_hint = self._check_security_verify(context, img)
            if sec_hint:
                raise SecurityVerifyRequiredError(sec_hint)
            if allow_enter and self._is_outside_blacksite(context, img):
                print("[MaaCraft] 检测到已不在特勤处内（大厅/ESC菜单），调用 EnterBlackSiteEntry 自动返回...")
                self._check_native_input()
                context.run_task("EnterBlackSiteEntry")
                img = self._grab_image(context)
                if self._is_on_craft_page(context, img):
                    return img
                continue
            if self._dismiss_popup_confirm(context, img):
                time.sleep(0.5)
                continue
            self._press_esc(context)
            time.sleep(0.6)

        img = self._grab_image(context)
        if allow_enter and not self._is_on_craft_page(context, img):
            print("[MaaCraft] 多次返回未见特勤处主界面，调用 EnterBlackSiteEntry 兜底恢复...")
            self._check_native_input()
            context.run_task("EnterBlackSiteEntry")
            img = self._grab_image(context)
        return img

    def _enter_department_list(self, context: Context, dep: str, click_pt: list[int]) -> bool:
        """确保从特勤处主界面点击进入目标制造台列表，防止后台无悬停点击或瞬时弹窗吞点击。"""
        label = DEPARTMENT_LABELS[dep]
        max_attempts = 3
        last_after_img: np.ndarray | None = None
        for attempt in range(max_attempts):
            if context.tasker.stopping:
                return False
            dash_img = self._ensure_back_on_craft_page(context)
            if not self._is_on_craft_page(context, dash_img):
                print(f"[MaaCraft] ⚠️ 无法回到特勤处主界面，放弃进入 {label}")
                return False
            # 先发送一次悬停移动指针到目标卡片，避免刚从上一部门按 Esc 返回后 PostMessage 直接点击被吞
            self._hover(context, click_pt[0], click_pt[1])
            self._click(context, click_pt[0], click_pt[1], post_delay_ms=2000)
            after_img = self._grab_image(context)
            last_after_img = after_img
            if not self._is_on_craft_page(context, after_img):
                return True
            # 若存在未遮挡左上角“技术中心”的局部确认弹窗，尝试先关闭再重试
            if self._dismiss_popup_confirm(context, after_img):
                print(f"[MaaCraft] 点击 {label} 后检测到局部弹窗，尝试关闭后重试...")
                time.sleep(0.5)
            if attempt + 1 < max_attempts:
                print(
                    f"[MaaCraft] 点击 {label} ({click_pt}) 后仍停留在主界面，"
                    f"重试第 {attempt + 2}/{max_attempts} 次..."
                )
                time.sleep(0.5)
        diag_info = ""
        if last_after_img is not None:
            try:
                _, raw_info = self._scan_department_status(context, last_after_img, dep)
                diag_info = f"（当前卡片识别={raw_info}）"
            except Exception:
                pass
        print(f"[MaaCraft] ⚠️ 多次点击仍未能进入 {label} 列表页{diag_info}")
        return False

    def _notify_stash_full(self, dep: str, reason: str, webhook_url: str = "") -> None:
        label = DEPARTMENT_LABELS[dep]
        msg = (
            f"[特勤处满仓告警] 账号 {self.account.slot} 的{label}({dep}) 产物无法领取（{reason}），"
            "已跳过该部门，其余部门继续运行，请上线清理仓库。"
        )
        print(f"[MaaCraft] ⚠️ {msg}")

        # 1. 本地蜂鸣提醒（非阻塞，失败忽略）
        try:
            import winsound

            winsound.Beep(900, 250)
            time.sleep(0.1)
            winsound.Beep(650, 350)
        except Exception:
            pass

        # 2. 落盘告警状态，便于外部监控/UI读取
        try:
            alert_path = self.account.stash_alert
            existing: dict[str, Any] = {}
            if alert_path.is_file():
                try:
                    existing = json.loads(alert_path.read_text(encoding="utf-8"))
                except Exception:
                    existing = {}
            blocked = existing.get("blocked_departments") if isinstance(existing.get("blocked_departments"), dict) else {}
            blocked[dep] = {
                "label": label,
                "reason": reason,
                "detected_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
            alert_path.parent.mkdir(parents=True, exist_ok=True)
            alert_path.write_text(
                json.dumps(
                    {
                        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                        "message": msg,
                        "blocked_departments": blocked,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception as exc:
            print(f"[MaaCraft] 写入 stash_alert.json 失败（忽略）: {exc}")

        # 3. 可选 Webhook 推送（兼容飞书/钉钉/通用 JSON Webhook）
        if webhook_url:
            try:
                body = json.dumps(
                    {
                        "msg_type": "text",
                        "msgtype": "text",
                        "title": "三角洲特勤处满仓提醒",
                        "content": {"text": msg},
                        "text": {"content": msg},
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                req = urllib.request.Request(
                    webhook_url,
                    data=body,
                    headers={"Content-Type": "application/json; charset=utf-8"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5):
                    pass
                print("[MaaCraft] 已发送满仓 Webhook 通知")
            except Exception as exc:
                print(f"[MaaCraft] 发送满仓 Webhook 失败（忽略）: {exc}")

    def _clear_stash_alert_if_resolved(self, dep: str) -> None:
        alert_path = self.account.stash_alert
        if not alert_path.is_file():
            return
        try:
            data = json.loads(alert_path.read_text(encoding="utf-8"))
            blocked = data.get("blocked_departments")
            if isinstance(blocked, dict) and dep in blocked:
                del blocked[dep]
                if not blocked:
                    alert_path.unlink(missing_ok=True)
                else:
                    data["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
                    alert_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _claim_completed_department(
        self, context: Context, dep: str, click_pt: list[int], webhook_url: str = "", *, background: bool = False
    ) -> tuple[bool, str]:
        """
        安全领取已完成部门产物，带瞬时顶部 Toast 检测与主界面状态双保险复核：
        - 点击后 450ms 立即抓帧检测顶部瞬时 Toast「仓库空间不足」（该提示约 1s 内消失）
        - 若未出现满仓 Toast，则等待领取弹窗出现并按 Space 确认
        - 最后回到特勤处主界面复核该部门是否确实变为空闲中(-2)
        """
        label = DEPARTMENT_LABELS[dep]
        print(f"[MaaCraft] 收取 {label} 完成物品...")
        self._click(context, click_pt[0], click_pt[1], post_delay_ms=450)

        # 第 1 道防线：450ms 立即捕捉顶部瞬时“仓库空间不足” Toast
        img_fast = self._grab_image(context)
        full_hint = self._check_stash_full(context, img_fast)
        if full_hint:
            self._notify_stash_full(dep, full_hint, webhook_url=webhook_url)
            return False, full_hint

        # 若仍留在主页面再快速补查一帧（防止网络延迟导致 Toast 稍晚弹出）
        if self._is_on_craft_page(context, img_fast):
            time.sleep(0.45)
            img_mid = self._grab_image(context)
            full_hint = self._check_stash_full(context, img_mid)
            if full_hint:
                self._notify_stash_full(dep, full_hint, webhook_url=webhook_url)
                return False, full_hint
            img_after_click = img_mid
        else:
            time.sleep(1.2)
            img_after_click = self._grab_image(context)

        if not self._is_on_craft_page(context, img_after_click):
            self._press_space(context)
            time.sleep(1.5)
            img_after_space = self._grab_image(context)
            full_hint = self._check_stash_full(context, img_after_space)

        # 第 2 道防线：回到主界面复核部门状态是否真的变为“空闲中”
        dash_img = self._ensure_back_on_craft_page(context)
        if not full_hint:
            full_hint = self._check_stash_full(context, dash_img)

        if background and not self._is_on_craft_page(context, dash_img):
            raise NativeBackgroundResponseError("领取后无法确认制造总览")
        new_state, raw_info = self._scan_department_status(context, dash_img, dep)
        if new_state == -2:
            self._clear_stash_alert_if_resolved(dep)
            print(f"[MaaCraft] {label} 领取成功（当前已变为空闲中）")
            return True, ""

        if background and not full_hint:
            raise NativeBackgroundResponseError("后台点击后未见领取结果或满仓提示")
        reason = full_hint or f"领取后仍未变为空闲（{raw_info}，疑似仓库空间不足）"
        self._notify_stash_full(dep, reason, webhook_url=webhook_url)
        return False, reason

    def _save_bench_state(
        self,
        status: dict[str, tuple[int, str]],
        stash_full_deps: set[str] | None = None,
        finish_ts_map: dict[str, float] | None = None,
    ) -> None:
        """将当前 4 个制造台状态与预计完工时间戳原子落盘到 config/bench_state.json，供 GUI 实时同步与重启后继续倒计时。"""
        blocked = stash_full_deps or set()
        ts_map = finish_ts_map or {}
        now = time.time()
        benches: dict[str, dict[str, Any]] = {}
        for dep in DEPARTMENTS:
            state, _ = status.get(dep, (-2, ""))
            if dep in blocked:
                benches[dep] = {"status": "stash_full", "finish_ts": 0.0, "note": "仓库空间不足，等待人工清仓"}
            elif state == -2:
                benches[dep] = {"status": "idle", "finish_ts": 0.0, "note": "当前空闲"}
            elif state == -1:
                benches[dep] = {"status": "completed", "finish_ts": 0.0, "note": "已完成，待领取"}
            else:
                ft = float(ts_map.get(dep) or 0.0)
                if ft <= 0.0:
                    ft = now + int(state)
                benches[dep] = {
                    "status": "crafting",
                    "finish_ts": round(ft, 3),
                    "note": "制造中",
                }
        try:
            path = self.account.bench_state
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp_path.write_text(
                json.dumps(
                    {
                        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                        "benches": benches,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            os.replace(tmp_path, path)
        except Exception:
            pass

    def _run_one_cycle(
        self, context: Context, params: dict[str, Any], cycle_idx: int
    ) -> tuple[list[int], set[str], set[str]]:
        dry_run = bool(params.get("dry_run", False))
        background = bool(params.get("native_background"))
        use_profit_plan = bool(params.get("use_profit_plan", False))
        refresh_profit = bool(params.get("refresh_profit", True)) if cycle_idx == 0 else True
        profit_level = params.get("profit_level", "all")
        profit_top_n = int(params.get("profit_top_n", 5))
        profit_min_hourly = float(params.get("profit_min_hourly", 0.0))
        profit_exclude = list(params.get("profit_exclude", list(DEFAULT_EXCLUDE_NAMES)))

        user_cfg = load_user_config(self.account.ensure_user_config())
        webhook_url = str(params.get("notify_webhook_url") or user_cfg.get("notify_webhook_url") or "").strip()

        candidates_map, consume_config = self._resolve_department_candidates(
            use_profit_plan=use_profit_plan,
            refresh_profit=refresh_profit,
            profit_level=profit_level,
            profit_top_n=profit_top_n,
            profit_min_hourly=profit_min_hourly,
            profit_exclude=profit_exclude,
        )

        img = self._grab_image(context)
        if not self._is_on_craft_page(context, img):
            finish_and_close = bool(params.get("finish_and_close", False)) and not params.get("native_rotation")
            self._check_game_entry_screen(context, img, webhook_url=webhook_url, check_start_login=finish_and_close)
            if dry_run:
                raise RuntimeError("当前不在特勤处制造主页面（dry_run 模式不自动跳转）")
            print("[MaaCraft] 当前不在特勤处制造主页面，尝试自动进入...")
            if finish_and_close:
                context.run_task(
                    "EnterBlackSiteEntry",
                    pipeline_override=ROTATION_LOGIN_OVERRIDE,
                )
            else:
                self._check_native_input()
                context.run_task("EnterBlackSiteEntry")
            img = self._grab_image(context)
            if not self._is_on_craft_page(context, img):
                if finish_and_close or params.get("native_rotation"):
                    self._check_game_entry_screen(context, img, webhook_url=webhook_url, check_start_login=finish_and_close)
                if background:
                    raise NativeBackgroundResponseError("后台导航后未能识别制造总览")
                raise RuntimeError("无法进入特勤处制造主页面，请检查游戏画面")

        if params.get("native_rotation"):
            # 启动和实际进入制造页之间可能经历重新登录或账号变更。
            self._check_game_entry_screen(context, img, webhook_url=webhook_url, check_start_login=False)
            if self._read_native_uid(context, img) != self.native_uid:
                raise NativeIdentityError("制造页未显示已绑定账号的完整 UID")
        status = self._scan_all_departments(context, img)
        scan_ts = time.time()
        live_status: dict[str, tuple[int, str]] = dict(status)
        live_finish_ts: dict[str, float] = {
            dep: (scan_ts + int(st) if st >= 0 else 0.0)
            for dep, (st, _) in status.items()
        }
        self._save_bench_state(live_status, finish_ts_map=live_finish_ts)
        mode_tag = "联机每小时最高利润" if (use_profit_plan and not consume_config) else "user_config队列"
        print(f"[MaaCraft] 当前特勤处状态（规划模式: {mode_tag}）：")
        for dep in DEPARTMENTS:
            state, raw = status[dep]
            label = DEPARTMENT_LABELS[dep]
            if state == -2:
                desc = "空闲中"
            elif state == -1:
                desc = "已完成(待领取)"
            else:
                desc = f"制造中 {state // 3600}:{(state % 3600) // 60:02d}:{state % 60:02d}"
            cands = candidates_map[dep]
            plan_desc = f"{cands[0][1]} ({cands[0][2]})" if cands else "None"
            if len(cands) > 1:
                plan_desc += f" [+{len(cands) - 1}备选]"
            print(f"  - {label}({dep:<7}): {desc:<18} | {raw} | 目标={plan_desc}")

        if dry_run:
            return [s for s, _ in status.values() if s >= 0], set(), set()

        stash_full_deps: set[str] = set()
        failed_deps: set[str] = set()
        navigation_failed_deps: set[str] = set()
        for dep in DEPARTMENTS:
            if context.tasker.stopping:
                break
            state, _ = status[dep]
            click_pt = self.coords["dash_page"][dep]["click_point"]

            if state not in (-1, -2):
                continue

            dash_img = self._ensure_back_on_craft_page(context)
            if not self._is_on_craft_page(context, dash_img):
                if background:
                    raise NativeBackgroundResponseError("操作制造台前无法确认制造总览")
                print(f"[MaaCraft] ⚠️ 无法回到特勤处主界面，中止 {DEPARTMENT_LABELS[dep]} 处理")
                failed_deps.add(dep)
                break

            if state == -1:
                claimed_ok, _ = self._claim_completed_department(
                    context, dep, click_pt, webhook_url=webhook_url, background=background
                )
                if claimed_ok:
                    state = -2
                    live_status[dep] = (-2, "claimed")
                    live_finish_ts[dep] = 0.0
                    self._save_bench_state(
                        live_status,
                        stash_full_deps=stash_full_deps,
                        finish_ts_map=live_finish_ts,
                    )
                else:
                    stash_full_deps.add(dep)
                    live_finish_ts[dep] = 0.0
                    self._save_bench_state(
                        live_status,
                        stash_full_deps=stash_full_deps,
                        finish_ts_map=live_finish_ts,
                    )
                    continue

            if state == -2 and candidates_map[dep]:
                crafted_ok = False
                for rank, (category, target, meta) in enumerate(candidates_map[dep], start=1):
                    if context.tasker.stopping:
                        break
                    print(
                        f"[MaaCraft] 进入 {DEPARTMENT_LABELS[dep]} 尝试第 {rank} 候选: "
                        f"{target} ({meta})"
                    )
                    if not self._enter_department_list(context, dep, click_pt):
                        if background:
                            raise NativeBackgroundResponseError("后台点击后未能进入制造台列表")
                        navigation_failed_deps.add(dep)
                        break
                    self._last_confirmed_craft = None
                    try:
                        ok = self._craft_in_list(
                            context,
                            dep,
                            category,
                            target,
                            consume_config=consume_config,
                        )
                    except SecurityVerifyRequiredError as exc:
                        self._notify_security_verify(str(exc), webhook_url=webhook_url)
                        try:
                            self._press_esc(context)
                        except Exception:
                            pass
                        raise
                    if ok:
                        crafted_ok = True
                        confirmed = getattr(self, "_last_confirmed_craft", None)
                        if confirmed and confirmed[0] == dep and confirmed[1] >= 0:
                            c_state, c_raw, c_ts = confirmed[1], confirmed[2], confirmed[3]
                            live_status[dep] = (c_state, c_raw)
                            live_finish_ts[dep] = c_ts + int(c_state)
                            self._save_bench_state(
                                live_status,
                                stash_full_deps=stash_full_deps,
                                finish_ts_map=live_finish_ts,
                            )
                            print(
                                f"  - {DEPARTMENT_LABELS[dep]}({dep:<7}): "
                                f"剩余 {c_state // 3600}:{(c_state % 3600) // 60:02d}:{c_state % 60:02d}"
                                f"（已开工 {target}）"
                            )
                        break
                    print(f"[MaaCraft] 候选 #{rank} ({target}) 未成功，自动顺延下一候选...")
                if not crafted_ok:
                    failed_deps.add(dep)

        final_img = self._ensure_back_on_craft_page(context)
        if not self._is_on_craft_page(context, final_img):
            if background:
                raise NativeBackgroundResponseError("本轮结束后无法确认已返回制造总览")
            raise RuntimeError("本轮结束后无法返回特勤处主页面，停止读取制造台状态")
        final_status = self._scan_all_departments(context, final_img)
        self._save_bench_state(final_status, stash_full_deps=stash_full_deps)
        remain_times: list[int] = []
        print("[MaaCraft] 本轮结束状态：")
        for dep in DEPARTMENTS:
            state, _ = final_status[dep]
            label = DEPARTMENT_LABELS[dep]
            if dep in stash_full_deps:
                print(f"  - {label}({dep:<7}): 已完成（仓库满跳过，等待人工清仓）")
                continue
            if state == -2:
                if dep in failed_deps:
                    print(f"  - {label}({dep:<7}): 空闲中（本轮候选均未成功，已跳过立即重试）")
                    if dep in navigation_failed_deps and self._consecutive_nav_retries < 2:
                        # 偶发导航点击漏进列表页时 60 秒内快速补试（最多连续 2 次，避免持续遮挡导致无限空转）
                        remain_times.append(30)
                else:
                    if candidates_map[dep]:
                        remain_times.append(0)
                    print(f"  - {label}({dep:<7}): 空闲中")
            elif state == -1:
                remain_times.append(0)
                print(f"  - {label}({dep:<7}): 已完成")
            else:
                failed_deps.discard(dep)
                self._clear_stash_alert_if_resolved(dep)
                remain_times.append(state)
                print(
                    f"  - {label}({dep:<7}): 剩余 "
                    f"{state // 3600}:{(state % 3600) // 60:02d}:{state % 60:02d}"
                )
        if navigation_failed_deps:
            self._consecutive_nav_retries += 1
        else:
            self._consecutive_nav_retries = 0
        return remain_times, stash_full_deps, failed_deps

    def _sleep_with_keepalive(self, context: Context, total_sec: int, interval: int) -> None:
        wake_ts = time.time() + total_sec
        wake_at = datetime.fromtimestamp(wake_ts)
        print(
            f"[MaaCraft] 等待 {total_sec // 3600}:{(total_sec % 3600) // 60:02d}:{total_sec % 60:02d} "
            f"（预计 {wake_at.strftime('%H:%M:%S')} 激活，保活间隔={interval}s）"
        )
        remaining = total_sec
        spot = self.coords["list_black_spot"]
        while remaining > 0 and not context.tasker.stopping:
            step = min(remaining, interval if interval > 0 else 5)
            for _ in range(step):
                if context.tasker.stopping or time.time() >= wake_ts:
                    return
                time.sleep(1)
            remaining -= step
            if remaining > 0 and interval > 0 and not context.tasker.stopping:
                if self.native_uid is not None:
                    self._grab_image(context)
                try:
                    self._hover(context, spot[0], spot[1])
                except Exception as exc:
                    print(f"[MaaCraft] 保活悬停失败（忽略）: {exc}")

    def _is_cloud_exited(self, context: Context, image: np.ndarray) -> bool:
        for node in ("CloudExitAlreadyExited", "CloudExitSummaryModal"):
            reco = context.run_recognition(node, image)
            if reco and reco.hit:
                return True
        return False

    def _is_start_login_required(self, context: Context, image: np.ndarray) -> bool:
        reco = context.run_recognition("CloudLoginScreenConfirmed", image)
        return bool(reco and reco.hit)

    def _read_native_uid(self, context: Context, image: np.ndarray) -> str | None:
        return read_native_watermark(image, lambda crop: context.run_recognition("NativeAccountWatermark", crop))

    def _verify_native_identity(self, context: Context) -> None:
        if not isinstance(self.native_uid, str) or not re.fullmatch(r"[0-9]+", self.native_uid):
            raise NativeIdentityError("尚未绑定有效的游戏 UID")
        deadline = time.monotonic() + 120
        previous_match = False
        while not context.tasker.stopping and time.monotonic() < deadline:
            frame = self._grab_image(context)
            security = self._check_security_verify(context, frame)
            if security:
                raise SecurityVerifyRequiredError(security)
            uid = self._read_native_uid(context, frame)
            if uid is not None:
                if uid != self.native_uid:
                    raise NativeIdentityError("当前游戏 UID 与绑定账号不匹配")
                if previous_match:
                    return
                previous_match = True
            else:
                previous_match = False
                # 进入游戏的模式选择界面可能还没有水印，只允许既有的多锚点入口。
                self._check_native_input()
                context.run_task("NativeIdentityEntryStep")
            time.sleep(0.5)
        raise NativeIdentityError("未能确认绑定账号的游戏 UID")

    def _exit_cloud_game_for_wait(self, context: Context, image: np.ndarray | None = None) -> bool:
        """通过 START 菜单安全退游，并确认已经回到云游戏网页。"""
        try:
            img = self._grab_image(context) if image is None else image
            if self._is_cloud_exited(context, img):
                return True
            context.run_task("ExitCloudGameEntry")
            after_img = self._grab_image(context)
            return self._is_cloud_exited(context, after_img)
        except Exception as exc:
            print(f"[MaaCraft] ⚠️ 尝试退出云游戏时出现异常: {exc}")
            return False

    def _run_rotation_step(
        self, context: Context, params: dict[str, Any], cycle_idx: int, *, close_only: bool
    ) -> CustomAction.RunResult:
        if context.tasker.stopping:
            return CustomAction.RunResult(success=False)

        self.last_cycle_status = AccountRunExit.FINISHED
        native_rotation = bool(params.get("native_rotation"))
        try:
            if not close_only:
                nav_retries = params.get("rotation_nav_retries")
                if nav_retries is not None:
                    self._consecutive_nav_retries = int(nav_retries)
                while not context.tasker.stopping:
                    if native_rotation:
                        self._verify_native_identity(context)
                    remain_times, stash_full, failed = self._run_one_cycle(context, params, cycle_idx)
                    self.last_cycle_status = AccountRunExit.PARTIAL if stash_full or failed else AccountRunExit.FINISHED
                    if nav_retries is None:
                        break
                    wait = self._cycle_wait(params, remain_times, stash_full, failed)
                    next_run_at = time.time() + wait.next_visit_delay
                    peer_due = params.get("rotation_peer_due_at", 0.0)
                    exit_after_visit = params.get("native_sleep_between_visits") or params.get("native_background")
                    keep_online = not exit_after_visit and not wait.should_exit
                    if keep_online and (peer_due is None or next_run_at < peer_due):
                        self._sleep_with_keepalive(context, wait.wait_sec, int(params.get("keepalive_interval", 180)))
                        # 系统休眠或时钟调整可能让其他账号在等待期间也已到期。
                        if peer_due is None or time.time() < peer_due:
                            cycle_idx += 1
                            continue
                    self.last_sleep_request = {
                        "next_run_at": next_run_at,
                        "nav_retries": min(2, self._consecutive_nav_retries),
                    }
                    break
        except NativeSessionDisplacedError as exc:
            print(f"[MaaCraft] {exc}，已保留游戏窗口并暂停账号轮换")
            self.last_cycle_status = AccountRunExit.UNSAFE_TO_SWITCH
        except NativeBackgroundResponseError as exc:
            print(f"[MaaCraft] {exc}，暂停后台轮换")
            self.last_cycle_status = AccountRunExit.UNSAFE_TO_SWITCH
        except NativeIdentityError as exc:
            print(f"[MaaCraft] 账号 {self.account.slot}：{exc}，请检查本地启动器登录及 UID 绑定")
            self.last_cycle_status = AccountRunExit.NEEDS_LOGIN
        except StartLoginRequiredError as exc:
            print(f"[MaaCraft] {exc}")
            self.last_cycle_status = AccountRunExit.NEEDS_LOGIN
            self.last_exit_confirmed = True
            return CustomAction.RunResult(success=False)
        except SecurityVerifyRequiredError as exc:
            print(f"[MaaCraft] 账号需要手动完成交易安全验证: {exc}")
            self.last_cycle_status = AccountRunExit.NEEDS_SECURITY_VERIFICATION
        except Exception as exc:
            print(f"[MaaCraft] 本轮执行失败: {exc}")
            self.last_cycle_status = AccountRunExit.FAILED

        if context.tasker.stopping:
            return CustomAction.RunResult(success=False)

        if native_rotation:
            # 本地 runner 独占目标进程，负责正常关闭并等待该进程退出。
            return CustomAction.RunResult(success=self.last_cycle_status in (AccountRunExit.FINISHED, AccountRunExit.PARTIAL))

        img = self._grab_image(context)
        if self._check_security_verify(context, img):
            self.last_cycle_status = AccountRunExit.NEEDS_SECURITY_VERIFICATION
        elif self._is_start_login_required(context, img):
            if self.last_cycle_status != AccountRunExit.NEEDS_SECURITY_VERIFICATION:
                self.last_cycle_status = AccountRunExit.NEEDS_LOGIN
            self.last_exit_confirmed = True
        if not self.last_exit_confirmed:
            self.last_exit_confirmed = self._exit_cloud_game_for_wait(context, img)

        return CustomAction.RunResult(
            success=self.last_exit_confirmed
            and self.last_cycle_status in (AccountRunExit.FINISHED, AccountRunExit.PARTIAL)
        )

    def _sleep_while_exited(self, context: Context, total_sec: int, lead_sec: int) -> None:
        wake_at = datetime.now() + timedelta(seconds=total_sec)
        print(
            f"[MaaCraft] 已退出云游戏省时长，休眠 "
            f"{total_sec // 3600}:{(total_sec % 3600) // 60:02d}:{total_sec % 60:02d} "
            f"（预计 {wake_at.strftime('%H:%M:%S')} 提前 {lead_sec}s 自动重启云游戏并收菜）"
        )
        for _ in range(total_sec):
            if context.tasker.stopping:
                return
            time.sleep(1)

    @staticmethod
    def _resolve_bool_setting(params: dict[str, Any], user_cfg: dict[str, Any], key: str, default: bool) -> bool:
        if key in params and params[key] is not None:
            return bool(params[key])
        if key in user_cfg and user_cfg[key] is not None:
            return bool(user_cfg[key])
        return default

    def run(self, context: Context, argv: CustomAction.RunArg) -> CustomAction.RunResult:
        try:
            return self._run(context, argv)
        except Exception as exc:
            # 防止未捕获异常逃逸到 MaaFramework ctypes 回调边界导致误报成功
            print(f"[MaaCraft] 任务失败: {exc}")
            traceback.print_exc()
            return CustomAction.RunResult(success=False)

    def _cycle_wait(
        self, params: dict[str, Any], remain_times: list[int], stash_full_deps: set[str], failed_deps: set[str]
    ) -> CycleWait:
        # 单账号与轮换均在每轮结束后读取当前账号的设置。
        user_cfg = load_user_config(self.account.ensure_user_config())
        retry = int(params.get("stash_full_retry_interval") or user_cfg.get("stash_full_retry_interval") or 1800)
        if retry <= 0:
            retry = 1800
        if remain_times:
            wait_sec = min(remain_times) + 30
        elif stash_full_deps:
            print(f"[MaaCraft] 所有可操作部门均因仓库满暂停，将在 {retry // 60} 分钟后复检")
            wait_sec = retry
        elif failed_deps:
            names = "、".join(DEPARTMENT_LABELS[d] for d in DEPARTMENTS if d in failed_deps)
            print(f"[MaaCraft] {names} 本轮候选均未成功，将在 {retry // 60} 分钟后重试（避免无限滚动）")
            wait_sec = retry
        else:
            wait_sec = 60
        return CycleWait(
            wait_sec=wait_sec,
            exit_min_wait=int(params.get("cloud_exit_min_wait") or user_cfg.get("cloud_exit_min_wait") or 600),
            wake_lead=int(params.get("cloud_wake_lead_seconds") or user_cfg.get("cloud_wake_lead_seconds") or 150),
            auto_exit=self._resolve_bool_setting(params, user_cfg, "auto_exit_cloud_on_wait", True),
        )

    def _run(self, context: Context, argv: CustomAction.RunArg) -> CustomAction.RunResult:
        params: dict[str, Any] = {}
        if argv.custom_action_param:
            try:
                loaded = json.loads(argv.custom_action_param)
                if isinstance(loaded, dict):
                    params = loaded
            except Exception:
                params = {}

        dry_run = bool(params.get("dry_run", False))
        loop = bool(params.get("loop", False))
        keepalive_interval = int(params.get("keepalive_interval", 180))
        runner_handles_shell_sleep = bool(params.get("runner_handles_shell_sleep", False))

        self.last_sleep_request = None
        self.last_cycle_status = AccountRunExit.FAILED
        self.last_exit_confirmed = False
        cycle_idx = int(params.get("cycle_idx", 0))
        close_only = bool(params.get("close_existing_shell", False))
        if close_only or params.get("finish_and_close", False):
            if loop or dry_run:
                print("[MaaCraft] 账号轮换需要使用单次正式任务")
                return CustomAction.RunResult(success=False)
            return self._run_rotation_step(context, params, cycle_idx, close_only=close_only)
        while not context.tasker.stopping:
            try:
                remain_times, stash_full_deps, failed_deps = self._run_one_cycle(context, params, cycle_idx)
            except SecurityVerifyRequiredError as exc:
                # 账号触发交易安全验证/冻结时绝不继续重连撞墙，若开启了省时长退出则先退游释放时长再安全停止
                user_cfg = load_user_config(self.account.ensure_user_config())
                auto_exit_cloud = self._resolve_bool_setting(params, user_cfg, "auto_exit_cloud_on_wait", True)
                if loop and auto_exit_cloud and not context.tasker.stopping:
                    print("[MaaCraft] 正在安全退出云游戏以节省时长，等待人工扫码解锁...")
                    if self._exit_cloud_game_for_wait(context) and runner_handles_shell_sleep:
                        self.last_sleep_request = {
                            "action": "close_shell_and_stop",
                            "reason": str(exc),
                            "cycle_idx": cycle_idx,
                        }
                return CustomAction.RunResult(success=False)
            except Exception as exc:
                if context.tasker.stopping:
                    return CustomAction.RunResult(success=True)
                err_msg = str(exc)
                print(f"[MaaCraft] ⚠️ 本轮执行异常: {err_msg}")
                if runner_handles_shell_sleep and loop and not dry_run:
                    self.last_sleep_request = {
                        "action": "rebind_shell_and_retry",
                        "reason": err_msg,
                        "cycle_idx": cycle_idx,
                    }
                    return CustomAction.RunResult(success=True)
                return CustomAction.RunResult(success=False)
            cycle_idx += 1
            if not loop or dry_run:
                return CustomAction.RunResult(success=True)

            wait = self._cycle_wait(params, remain_times, stash_full_deps, failed_deps)
            if wait.should_exit and not context.tasker.stopping:
                print(
                    f"[MaaCraft] 距下次收菜还需 {wait.wait_sec // 3600}:{(wait.wait_sec % 3600) // 60:02d}:{wait.wait_sec % 60:02d} "
                    f"（>= {wait.exit_min_wait // 60} 分钟），自动退出云游戏以节省时长..."
                )
                if self._exit_cloud_game_for_wait(context):
                    if runner_handles_shell_sleep:
                        # 交由 maa_runner 关闭云游戏外壳并休眠，唤醒时再重新拉起干净外壳并重绑控制器
                        self.last_sleep_request = {
                            "action": "close_shell_and_sleep",
                            "sleep_sec": wait.next_visit_delay,
                            "wake_lead": wait.wake_lead,
                            "cycle_idx": cycle_idx,
                        }
                        return CustomAction.RunResult(success=True)
                    self._sleep_while_exited(context, wait.next_visit_delay, wait.wake_lead)
                    continue
                print("[MaaCraft] 未确认退回 START 主页，回退为在线保活等待")

            self._sleep_with_keepalive(context, wait.wait_sec, keepalive_interval)

        return CustomAction.RunResult(success=True)
