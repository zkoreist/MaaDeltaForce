"""Bind visible, saved WeGame accounts to the roles observed in the local game."""
from __future__ import annotations

import argparse
import re
from pathlib import Path

import pywintypes

from agent.accounts import MAX_ACCOUNT_SLOTS, PROJECT_ROOT
from agent.native_client import exclusive_native_rotation, game_window, require_stopped_game
from agent.native_focus import LaunchFocus
from agent.native_launcher import (
    NativeProfile, _validate_profile, launch_native_profile, load_native_profile, native_profile_dir, save_native_profile,
)
from agent.native_power import desktop_ready, keep_awake_for_visit
from agent.runner_stop import gui_stop_check
from agent.wegame_entry import resolve_wegame_launcher
from agent.wegame_start_probe import private_ocr_resource


def _progress(message):
    print(f"[自动绑定] {message}", flush=True)


def _account_set(rows, count) -> frozenset[str]:
    if (any(not isinstance(row, str) or not re.fullmatch(r"[1-9][0-9]{4,11}", row) for row in rows)
            or len(set(rows)) != len(rows)):
        raise RuntimeError("快捷登录列表中有无法区分的号码。请在 WeGame 查看保存的账号。")
    if len(rows) != count:
        raise RuntimeError(f"快捷登录列表识别到 {len(rows)} 个可区分账号，本次选择了 {count} 个。请核对列表和启用数量。")
    return frozenset(rows)


def _existing_profiles(root: Path) -> dict[int, NativeProfile]:
    return {slot: load_native_profile(slot, root) for slot in range(1, MAX_ACCOUNT_SLOTS + 1)
            if (native_profile_dir(slot, root) / "profile.json").exists()}


def _assign_slots(learned: list[NativeProfile], existing: dict[int, NativeProfile]) -> dict[int, NativeProfile]:
    by_uid = {profile.uid: profile for profile in learned}
    if len(by_uid) != len(learned):
        raise RuntimeError("不同 QQ 启动了同一角色，请检查 WeGame 是否实际切换了账号。")
    count = len(learned)
    assigned = {}
    for slot, saved in existing.items():
        if slot <= count:
            if saved.uid not in by_uid:
                raise RuntimeError(f"账号 {slot} 的已有角色与本次列表不符，绑定已保留。")
            assigned[slot] = saved
            del by_uid[saved.uid]
        elif any(saved.uid == profile.uid for profile in learned):
            raise RuntimeError(f"本次识别到的角色已绑定在账号 {slot}，请核对启用数量。")
    remaining = iter(by_uid.values())
    for slot in range(1, count + 1):
        if slot not in assigned:
            assigned[slot] = next(remaining)
    return assigned


def _learn_profiles(count, controls, launcher, discover, check):
    check()
    _progress("正在 WeGame 快捷登录列表中识别账号。")
    order, _ = controls.open_accounts()
    # The initial menu may already be open. Learn the replay path from
    # the library reached after our own login and game exit instead.
    prefix = ()
    order = tuple(order)  # The list can reorder after a successful login.
    expected = _account_set(order, count)
    found = []
    for index, qq in enumerate(order):
        check()
        if index:
            rows, warm_prefix = controls.open_accounts()
            if _account_set(rows, count) != expected:
                raise RuntimeError("WeGame 的账号列表发生变化，已停止绑定。")
            if not prefix:
                prefix = warm_prefix
        _progress(f"正在启动第 {index + 1}/{count} 个 QQ，并识别游戏角色。")
        steps, hwnd = controls.launch_account(qq, expected)
        # The saved recording must identify this account on both cold and warm starts.
        account_steps = [i for i, step in enumerate(steps) if step.account_row]
        if (not steps or not steps[0].login_entry or len(account_steps) != 1
                or not 0 < account_steps[0] < len(steps) - 1):
            raise RuntimeError("没有取得可核验的 QQ 选择和启动步骤，已停止绑定。")
        uid = discover(hwnd)
        check()  # discover returns only after this client's process has exited.
        if not isinstance(uid, str) or not re.fullmatch(r"[0-9]{5,24}", uid):
            raise RuntimeError("未能从本轮游戏核对角色 CN-UID，已停止绑定。")
        if any(uid == previous for previous, _ in found):
            raise RuntimeError("两个 QQ 启动了同一个游戏角色，已停止绑定。")
        found.append((uid, tuple(steps)))
        _progress(f"已从游戏画面核对第 {index + 1}/{count} 个角色，并确认退出。")
    if not prefix:
        prefix = controls.learn_warm_prefix()
        if not prefix:
            raise RuntimeError("未能确认游戏库的切号入口，已停止保存。")
    return [_validate_profile(uid, launcher, (*prefix, *steps)) for uid, steps in found]


def _verify_cycle(profiles, discover, check, cancelled, menu_fallback):
    def checked_window():
        if cancelled() or not desktop_ready():
            raise RuntimeError("启动验证已停止或桌面已锁定。")
        return game_window()

    order = sorted(profiles)
    if len(order) > 1:
        order.append(order[0])
    for slot in order:
        check()
        _progress(f"正在按已绑定的步骤验证账号 {slot}。")
        profile = profiles[slot]
        focus = LaunchFocus(allow_idle_launcher=True)
        hwnd = launch_native_profile(profile, checked_window, background=True, focus=focus,
                                     menu_fallback=menu_fallback)
        if discover(hwnd, expected_uid=profile.uid, focus=focus) != profile.uid:
            raise RuntimeError(f"账号 {slot} 的游戏角色与绑定不符。")
    check()
    _progress("已核对轮换顺序和各账号的游戏角色。")


def bind_accounts(count: int, *, verify_cycle=False, root: Path = PROJECT_ROOT):
    from agent.native_binding_uid import discover_and_close
    from agent.wegame_binding_controls import BindingControls

    if type(count) is not int or not 1 <= count <= MAX_ACCOUNT_SLOTS:
        raise ValueError("启用账号数量应为 1–5。")
    cancelled = gui_stop_check()

    def check():
        if cancelled():
            raise RuntimeError("本次自动绑定已停止。")
        if not desktop_ready():
            raise RuntimeError("Windows 桌面已锁定或断开。")
        require_stopped_game()

    with exclusive_native_rotation():
        check()
        existing = _existing_profiles(root)
        launcher = resolve_wegame_launcher()
        with private_ocr_resource(root) as resource, keep_awake_for_visit():
            controls = BindingControls(launcher, cancelled, resource=resource)

            def discover(hwnd, *, expected_uid=None, focus=None):
                return discover_and_close(hwnd, resource, cancelled=cancelled, expected_uid=expected_uid, focus=focus)

            learned = _learn_profiles(count, controls, launcher, discover, check)
            assigned = _assign_slots(learned, existing)
            if verify_cycle:
                _verify_cycle(assigned, discover, check, cancelled, controls.replay_avatar_switch)
            check()
            # Re-read after the game visits. Another console may have edited a binding.
            latest = _existing_profiles(root)
            final = _assign_slots(learned, latest)
            if latest.keys() != existing.keys() or any(final[slot] != profile for slot, profile in assigned.items()):
                raise RuntimeError("验证期间本地绑定已被修改，请重新运行。")
            # Honour a stop arriving during the final reread. Once saving starts,
            # finish these per-slot writes before acknowledging the outcome.
            check()
            for slot, profile in sorted(final.items()):
                if slot not in latest:
                    save_native_profile(slot, profile.uid, launcher, profile.steps, root, new_only=True)
    _progress(f"已完成 {count} 个账号的绑定。")


def main(argv=None):
    parser = argparse.ArgumentParser(description="从 WeGame 快捷登录列表自动绑定本地游戏角色")
    parser.add_argument("--count", type=int, required=True, choices=range(1, MAX_ACCOUNT_SLOTS + 1))
    parser.add_argument("--verify-cycle", action="store_true", help="保存前用录下的启动步骤逐号核对并返回首号")
    args = parser.parse_args(argv)
    try:
        bind_accounts(args.count, verify_cycle=args.verify_cycle)
    except (OSError, RuntimeError, ValueError, pywintypes.error) as exc:
        _progress(f"失败：{exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
