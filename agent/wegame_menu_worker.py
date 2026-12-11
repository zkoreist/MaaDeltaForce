"""Perform one assisted WeGame menu replay with isolated Maa OCR settings."""
from __future__ import annotations

import multiprocessing
import time

from agent.accounts import PROJECT_ROOT
from agent.native_foreground_entry import ForegroundEntryBusy
from agent.native_power import DESKTOP_IDLE_SECONDS, can_borrow_foreground
from agent.wegame_start_probe import private_ocr_resource


def _replay(launcher, avatar, switch, hwnd, stop, reply):
    from agent.wegame_binding_controls import BindingControls

    parent = multiprocessing.parent_process()

    def cancelled():
        return stop.is_set() or not parent.is_alive()

    with reply:
        try:
            with private_ocr_resource(PROJECT_ROOT) as resource:
                controls = BindingControls(launcher, cancelled, resource=resource)
                tick = controls.replay_avatar_switch(avatar, switch, hwnd, min_idle_seconds=DESKTOP_IDLE_SECONDS)
            result = ("ok", tick)
        except ForegroundEntryBusy:
            result = ("busy", None)
        except Exception:
            result = ("failed", None)
        reply.send(result)


def replay_menu_isolated(launcher, cancelled, avatar, switch, hwnd):
    if cancelled():
        raise RuntimeError("已停止 WeGame 切号")
    if not can_borrow_foreground():
        raise ForegroundEntryBusy("桌面尚未空闲，WeGame 菜单等待前台协助")

    # Only the two saved launcher controls cross this private pipe boundary.
    # Maa settings are global within a process; normal runner diagnostics
    # must never receive the account menu's OCR or frames.
    ctx = multiprocessing.get_context("spawn")
    stop = ctx.Event()
    read, send = ctx.Pipe(duplex=False)
    with read, send:
        child = ctx.Process(target=_replay, args=(launcher, avatar, switch, hwnd, stop, send), daemon=True)
        child.start()
        send.close()
        try:
            deadline = time.monotonic() + 45
            while not read.poll(.10):
                if cancelled():
                    raise RuntimeError("已停止 WeGame 切号")
                if not child.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("WeGame 菜单校验中断或超时")
            try:
                status, tick = read.recv()
            except EOFError as exc:
                raise RuntimeError("WeGame 菜单校验未返回结果") from exc
        finally:
            stop.set()
            child.join(15)  # let an in-progress focus loan restore the office window
            if child.is_alive():
                child.terminate()
                child.join()
            child.close()
    if cancelled():
        raise RuntimeError("已停止 WeGame 切号")
    if status == "busy":
        raise ForegroundEntryBusy("桌面尚未空闲，WeGame 菜单等待前台协助")
    if status != "ok" or type(tick) is not int:
        raise RuntimeError("未确认当前 WeGame 菜单切号成功，已暂停轮换")
    return tick
