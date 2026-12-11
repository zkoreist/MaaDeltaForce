"""Exercise one saved launcher binding up to the new game's window."""
from __future__ import annotations

import argparse

import pywintypes

from agent.accounts import MAX_ACCOUNT_SLOTS
from agent.native_client import NativeClient, exclusive_native_rotation, game_window, require_stopped_game
from agent.native_focus import LaunchFocus
from agent.native_launcher import launch_native_profile, load_native_profile
from agent.native_power import desktop_ready
from agent.runner_stop import gui_stop_check


def probe_native_launch(slot: int, *, background: bool) -> None:
    stopped = gui_stop_check()

    def checked_window():
        if stopped():
            raise RuntimeError("已停止测试")
        if not desktop_ready():
            raise RuntimeError("桌面已锁定或断开")
        return game_window()

    with exclusive_native_rotation():
        profile = load_native_profile(slot)
        require_stopped_game()
        checked_window()
        focus = LaunchFocus() if background else None
        hwnd = launch_native_profile(profile, checked_window, background=background, focus=focus)
        client = NativeClient(hwnd)
        try:
            if background:
                client.wait_for_background(focus)
            client.check_window()
        finally:
            client.release()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="按当前槽位的绑定启动游戏并验证客户端窗口。")
    parser.add_argument("--account-slot", type=int, choices=range(1, MAX_ACCOUNT_SLOTS + 1), required=True)
    parser.add_argument("--background", action="store_true")
    args = parser.parse_args(argv)
    try:
        probe_native_launch(args.account_slot, background=args.background)
    except (RuntimeError, ValueError, OSError, pywintypes.error) as exc:
        print(f"[启动测试] 账号 {args.account_slot} 启动失败：{exc}", flush=True)
        return 1
    print(f"[启动测试] 账号 {args.account_slot} 的启动流程已打开本地游戏窗口，客户端已保留。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
