from __future__ import annotations

from contextlib import contextmanager, nullcontext
import unittest
from unittest.mock import Mock, call, patch

import win32con
from maa.controller import MaaWin32InputMethodEnum, MaaWin32ScreencapMethodEnum

from agent import native_foreground_entry as entry, native_power


class ForegroundEntryTests(unittest.TestCase):
    def setUp(self):
        self.game = Mock(hwnd=100, pid=101, _managed_client_size=(1280, 720))
        self.game._launch_focus = Mock()
        self.office = 200
        self.front = self.office
        self.page = entry._MODE
        self.clock = 0.0
        self.topmost = 0
        self.inputs = []
        self.frames = []
        self.transitions = {}
        self.enterContext(patch.object(entry, "physical_pixels", nullcontext))
        self.connect = self.enterContext(patch.object(entry, "_connect", side_effect=self.controller))
        self.enterContext(patch.object(entry, "_recognizers"))
        self.seen = self.enterContext(patch.object(entry, "_mode_page", side_effect=self.recognize))
        self.can_borrow = self.enterContext(patch.object(entry, "can_borrow_foreground", return_value=True))
        self.enterContext(patch.object(entry, "desktop_ready", return_value=True))
        self.enterContext(patch.object(entry, "_watch_foreground", side_effect=self.watch))
        self.enterContext(patch.object(entry, "_window_identity", side_effect=lambda h: (h, h + 1, h + 1)))
        self.enterContext(patch.object(entry, "time", monotonic=lambda: self.clock, sleep=self.sleep))
        self.last_input = self.enterContext(patch.object(entry.win32api, "GetLastInputInfo", return_value=1))
        self.gui = self.enterContext(patch.object(entry, "win32gui"))
        self.gui.IsWindow.return_value = self.gui.IsWindowEnabled.return_value = self.gui.IsWindowVisible.return_value = True
        self.gui.IsIconic.return_value = False
        self.gui.GetClientRect.return_value = (0, 0, 1280, 720)
        self.gui.GetWindow.return_value = 0
        self.gui.GetWindowLong.side_effect = lambda *_: self.topmost
        self.gui.GetForegroundWindow.side_effect = lambda: self.front
        self.gui.SetForegroundWindow.side_effect = self.switch

    def controller(self, *_, foreground, menu=False):
        ctrl = Mock()
        ctrl.post_screencap.return_value.wait.return_value.get.return_value.shape = (720, 1280, 3)
        ctrl.post_click.side_effect = lambda *_: self.input(foreground, menu, "click")
        ctrl.post_click_key.side_effect = lambda key: self.input(foreground, menu, key)
        return Mock(), ctrl

    def recognize(self, *_):
        self.frames.append((self.front, self.page))
        return (self.page, (100, 80)) if self.page else (None, None)

    def input(self, foreground, menu, action):
        self.assertTrue(foreground or menu)
        self.assertEqual(self.front, self.game.hwnd if foreground else self.office)
        self.inputs.append((self.page, self.front, action))
        if foreground:
            self.topmost = win32con.WS_EX_TOPMOST
        target = self.transitions.get((self.page, foreground), self.page)
        if callable(target):
            target()
        else:
            self.page = target
        return Mock()

    def switch(self, hwnd):
        self.front = hwnd

    def sleep(self, seconds):
        # All polling and waiting, including loading, belongs to the office window.
        self.assertNotEqual(self.front, self.game.hwnd)
        self.clock += seconds

    @contextmanager
    def watch(self):
        front = self.front
        def check():
            if self.front != front:
                raise RuntimeError("用户切换")
        yield check
        check()

    def run_entry(self, **kwargs):
        entry.enter_native_craft_overview(self.game, Mock(), **kwargs)

    def test_background_mode_and_optional_confirm_then_lobby_tab_while_busy(self):
        self.page = entry._INTRO
        self.can_borrow.return_value = False
        self.transitions.update({
            (entry._INTRO, False): entry._MODE,
            (entry._MODE, False): entry._CONFIRM, (entry._CONFIRM, False): entry._READY,
            (entry._READY, False): entry._BASE, (entry._BASE, False): entry._UPGRADE,
            (entry._UPGRADE, False): entry._OVERVIEW,
        })
        tried = set()
        self.run_entry(attempted_background=tried)
        self.assertEqual(tried, set(entry._PAGES[:-1]))
        self.assertEqual(self.inputs[0], (entry._INTRO, self.office, "click"))
        self.assertEqual(self.inputs[3], (entry._READY, self.office, win32con.VK_TAB))
        self.can_borrow.assert_not_called()
        self.gui.SetForegroundWindow.assert_not_called()

    def test_only_stuck_mode_action_borrows_then_loading_and_menus_use_background(self):
        loading = 0
        def recognize(*args):
            nonlocal loading
            if self.page is None:
                self.assertEqual(self.front, self.office)
                loading += 1
                if loading >= 5:
                    self.page = entry._READY
            return self.recognize(*args)
        self.seen.side_effect = recognize
        self.transitions.update({
            (entry._MODE, True): None, (entry._READY, False): entry._BASE,
            (entry._BASE, False): entry._OVERVIEW,
        })
        self.run_entry()
        self.assertEqual(self.inputs, [(entry._MODE, self.office, "click"), (entry._MODE, self.game.hwnd, "click"),
                                      (entry._READY, self.office, win32con.VK_TAB), (entry._BASE, self.office, "click")])
        self.assertEqual(self.gui.SetForegroundWindow.call_args_list, [call(100), call(200)])
        self.assertTrue(self.gui.SetWindowPos.call_args.args[-1] & win32con.SWP_NOACTIVATE)

    def test_already_overview_needs_no_idle_desktop_or_activation(self):
        self.page = entry._OVERVIEW
        self.can_borrow.return_value = False
        self.run_entry()
        self.gui.SetForegroundWindow.assert_not_called()
        self.can_borrow.assert_not_called()
        self.assertFalse(self.inputs)

    def test_unresponsive_background_step_is_not_repeated_across_busy_retries(self):
        for page in (entry._MODE, entry._READY, entry._UPGRADE):
            with self.subTest(page=page):
                self.page = page
                self.inputs.clear()
                self.can_borrow.return_value = False
                tried = set()
                for _ in range(2):
                    with self.assertRaises(entry.ForegroundEntryBusy):
                        self.run_entry(attempted_background=tried)
                self.assertEqual(len(self.inputs), 1)
                self.assertEqual(tried, {page})
        self.gui.SetForegroundWindow.assert_not_called()

    def test_regression_stops_without_foreground_fallback(self):
        self.page = entry._BASE
        self.transitions[(self.page, False)] = entry._READY
        with self.assertRaisesRegex(RuntimeError, "其他页面"):
            self.run_entry()
        self.assertEqual(len(self.inputs), 1)
        self.gui.SetForegroundWindow.assert_not_called()

    def test_startup_unknown_and_displacement_never_click(self):
        self.page = None
        with patch.object(entry, "GAME_START_TIMEOUT", 0.8), self.assertRaisesRegex(RuntimeError, "等待游戏启动"):
            self.run_entry()
        self.page = entry._DISPLACED
        with self.assertRaisesRegex(RuntimeError, "强制下线"):
            self.run_entry()
        self.assertFalse(self.inputs)
        self.gui.SetForegroundWindow.assert_not_called()

    def test_user_switch_during_foreground_action_does_not_restore_or_continue(self):
        self.transitions[(entry._MODE, True)] = lambda: self.switch(300)
        with self.assertRaisesRegex(RuntimeError, "用户切换"):
            self.run_entry(attempted_background={entry._MODE})
        self.gui.SetForegroundWindow.assert_called_once_with(100)
        self.assertEqual(self.front, 300)

    def test_cancel_or_hook_failure_restores_office(self):
        with self.assertRaisesRegex(RuntimeError, "已请求停止"):
            self.run_entry(attempted_background={entry._MODE}, cancelled=lambda: self.front == self.game.hwnd)
        with patch.object(entry, "_watch_foreground", side_effect=OSError("hook")), self.assertRaises(OSError):
            self.run_entry(attempted_background={entry._MODE})
        self.assertEqual(self.front, self.office)
        self.assertFalse(self.inputs)

    def test_physical_input_before_click_stops(self):
        self.last_input.side_effect = [1, 1, 2]
        with self.assertRaisesRegex(RuntimeError, "用户输入"):
            self.run_entry(attempted_background={entry._MODE})
        self.assertEqual(self.front, self.office)
        self.assertFalse(self.inputs)

    def test_no_duplicate_foreground_click_when_loading_stalls_or_runner_reenters(self):
        tried = {entry._MODE}
        foreground = set()
        with self.assertRaisesRegex(RuntimeError, "下一导航页面"):
            self.run_entry(attempted_background=tried, attempted_foreground=foreground)
        self.assertEqual(self.inputs, [(entry._MODE, self.game.hwnd, "click")])
        self.assertEqual(self.front, self.office)
        with self.assertRaisesRegex(RuntimeError, "停止重复操作"):
            self.run_entry(attempted_background=tried, attempted_foreground=foreground)
        self.assertEqual(len(self.inputs), 1)

    def test_changed_page_at_activation_is_not_clicked(self):
        def switch_at_activation(hwnd):
            self.switch(hwnd)
            if hwnd == self.game.hwnd:
                self.page = entry._READY
        self.gui.SetForegroundWindow.side_effect = switch_at_activation
        self.transitions[(entry._READY, False)] = entry._OVERVIEW
        self.run_entry(attempted_background={entry._MODE})
        self.assertEqual(self.inputs, [(entry._READY, self.office, win32con.VK_TAB)])

    def test_single_black_front_frame_allows_one_recheck_without_duplicate_click(self):
        first = True
        def blank_once(*args):
            nonlocal first
            if first and self.front == self.game.hwnd:
                first = False
                return None, None
            return self.recognize(*args)
        self.seen.side_effect = blank_once
        self.transitions[(entry._MODE, True)] = entry._OVERVIEW
        self.run_entry(attempted_background={entry._MODE})
        self.assertEqual(self.inputs, [(entry._MODE, self.game.hwnd, "click")])
        self.assertEqual(self.gui.SetForegroundWindow.call_args_list, [call(100), call(200), call(100), call(200)])

    def test_unmanaged_client_is_rejected_before_connect(self):
        self.game._launch_focus = None
        with self.assertRaisesRegex(RuntimeError, "本轮启动"):
            self.run_entry()
        self.connect.assert_not_called()


class ForegroundPowerTests(unittest.TestCase):
    def test_uses_original_pc_backend_only_during_foreground_phase(self):
        game = Mock(hwnd=219)
        with patch.object(entry, "Win32Controller") as controller, patch.object(entry, "Tasker"):
            entry._connect(game, Mock(), foreground=False)
            self.assertEqual(controller.call_args.args, (219, MaaWin32ScreencapMethodEnum.PrintWindow, 0, 0))
            entry._connect(game, Mock(), foreground=True)
            self.assertEqual(controller.call_args.args, (219, MaaWin32ScreencapMethodEnum.DXGI_DesktopDup_Window,
                                                         MaaWin32InputMethodEnum.Seize, MaaWin32InputMethodEnum.Seize))

    def test_running_game_display_request_ignored_but_desktop_activity_is_respected(self):
        with (patch.object(native_power, "_query_power", side_effect=AssertionError("queried global display request")),
              patch.object(native_power, "_shell_busy", return_value=False) as shell,
              patch.object(native_power, "desktop_ready", return_value=True) as ready,
              patch.object(native_power, "idle_seconds", return_value=301) as idle):
            self.assertTrue(native_power.can_borrow_foreground())
            shell.return_value = True
            self.assertFalse(native_power.can_borrow_foreground())
            shell.return_value = False
            idle.return_value = 299
            self.assertFalse(native_power.can_borrow_foreground())
            idle.return_value = 301
            ready.return_value = False
            self.assertFalse(native_power.can_borrow_foreground())
