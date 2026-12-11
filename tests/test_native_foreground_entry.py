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
        self.topmost = 0
        self.clock = 0
        self.enterContext(patch.object(entry, "physical_pixels", nullcontext))
        self.connect = self.enterContext(patch.object(entry, "_connect", return_value=(Mock(), Mock())))
        self.controller = self.connect.return_value[1]
        self.controller.post_click.side_effect = self.input
        self.controller.post_click_key.side_effect = self.input
        self.enterContext(patch.object(entry, "_recognizers"))
        self.seen = self.enterContext(patch.object(entry, "_mode_page"))
        self.controller.post_screencap.return_value.wait.return_value.get.return_value.shape = (720, 1280, 3)
        self.can_borrow = self.enterContext(patch.object(entry, "can_borrow_foreground", return_value=True))
        self.enterContext(patch.object(entry, "desktop_ready", return_value=True))
        self.enterContext(patch.object(entry, "_watch_foreground", side_effect=self.watch))
        self.enterContext(patch.object(entry, "_window_identity", side_effect=lambda h: (h, h + 1, h + 1)))
        self.enterContext(patch.object(entry, "time", monotonic=lambda: self.clock, sleep=self.sleep))
        self.gui = self.enterContext(patch.object(entry, "win32gui"))
        self.gui.IsWindow.return_value = self.gui.IsWindowEnabled.return_value = self.gui.IsWindowVisible.return_value = True
        self.gui.IsIconic.return_value = False
        self.gui.GetClientRect.return_value = (0, 0, 1280, 720)
        self.gui.GetWindow.return_value = 0
        self.gui.GetWindowLong.side_effect = lambda *_: self.topmost
        self.gui.GetForegroundWindow.side_effect = lambda: self.front
        self.gui.SetForegroundWindow.side_effect = self.switch

    def input(self, *_):
        self.assertEqual(self.front, self.game.hwnd)
        self.topmost = win32con.WS_EX_TOPMOST
        return Mock()

    def switch(self, hwnd):
        self.front = hwnd

    def sleep(self, seconds):
        self.clock += seconds

    @contextmanager
    def watch(self):
        def check():
            if self.front != self.game.hwnd:
                raise RuntimeError("用户切换")
        yield check
        check()

    def screens(self, *pages):
        self.seen.side_effect = [(page, (100, 80)) if page else (None, None) for page in pages]

    def test_only_confirmed_navigation_then_restore_previous_window(self):
        pairs = [name for name in entry._PAGES for _ in range(2)]
        self.screens(entry._MODE, entry._MODE, *pairs)
        entry.enter_native_craft_overview(self.game, Mock())
        self.assertEqual(self.controller.post_click.call_count, 4)
        self.controller.post_click_key.assert_called_once_with(win32con.VK_TAB)
        self.assertEqual(self.gui.SetForegroundWindow.call_args_list, [call(100), call(200)])
        self.assertTrue(self.gui.SetWindowPos.call_args.args[-1] & win32con.SWP_NOACTIVATE)

    def test_already_overview_needs_no_idle_desktop_or_activation(self):
        self.screens(entry._OVERVIEW, entry._OVERVIEW)
        self.can_borrow.return_value = False
        entry.enter_native_craft_overview(self.game, Mock())
        self.gui.SetForegroundWindow.assert_not_called()
        self.can_borrow.assert_not_called()
        self.assertFalse(self.connect.call_args.kwargs["foreground"])

    def test_background_tabs_reach_overview_while_desktop_is_busy(self):
        self.can_borrow.return_value = False
        self.screens(entry._BASE, entry._BASE, entry._BASE, entry._BASE,
                     entry._UPGRADE, entry._UPGRADE, entry._OVERVIEW, entry._OVERVIEW)
        self.controller.post_click.side_effect = lambda *_: Mock()
        tried = set()
        with patch.object(entry, "_watch_foreground", return_value=nullcontext(lambda: None)):
            entry.enter_native_craft_overview(self.game, Mock(), attempted_background=tried)
        self.assertEqual(tried, {entry._BASE, entry._UPGRADE})
        self.assertEqual(self.controller.post_click.call_count, 2)
        self.assertTrue(self.connect.call_args.kwargs["menu"])
        self.can_borrow.assert_not_called()
        self.gui.SetForegroundWindow.assert_not_called()

    def test_unresponsive_background_tab_is_sent_only_once_across_busy_retries(self):
        self.can_borrow.return_value = False
        self.seen.return_value = (entry._UPGRADE, (100, 80))
        self.controller.post_click.side_effect = lambda *_: Mock()
        tried = set()
        with patch.object(entry, "_watch_foreground", return_value=nullcontext(lambda: None)):
            for _ in range(2):
                with self.assertRaises(entry.ForegroundEntryBusy):
                    entry.enter_native_craft_overview(self.game, Mock(), attempted_background=tried)
        self.controller.post_click.assert_called_once()
        self.gui.SetForegroundWindow.assert_not_called()

    def test_unexpected_page_after_background_menu_action_stops_without_foreground_fallback(self):
        self.screens(entry._BASE, entry._BASE, entry._BASE, entry._BASE, entry._READY, entry._READY)
        self.controller.post_click.side_effect = lambda *_: Mock()
        with (patch.object(entry, "_watch_foreground", return_value=nullcontext(lambda: None)),
              self.assertRaisesRegex(RuntimeError, "其他页面")):
            entry.enter_native_craft_overview(self.game, Mock())
        self.controller.post_click.assert_called_once()
        self.controller.post_click_key.assert_not_called()
        self.gui.SetForegroundWindow.assert_not_called()

    def test_unchanged_menu_after_one_background_click_can_fall_back_when_idle(self):
        def recognize(*_):
            name = entry._OVERVIEW if self.controller.post_click.call_count == 2 else entry._UPGRADE
            return name, (100, 80)

        before_click = []
        self.seen.side_effect = recognize
        self.controller.post_click.side_effect = lambda *_: before_click.append(self.front) or Mock()
        with patch.object(entry, "_watch_foreground", return_value=nullcontext(lambda: None)):
            entry.enter_native_craft_overview(self.game, Mock(), attempted_background=set())
        self.assertEqual(before_click, [self.office, self.game.hwnd])
        self.assertEqual(self.front, self.office)

    def test_busy_loading_or_displaced_never_activates_game(self):
        self.seen.return_value = (entry._MODE, (100, 80))
        self.can_borrow.return_value = False
        with self.assertRaises(entry.ForegroundEntryBusy):
            entry.enter_native_craft_overview(self.game, Mock())
        self.can_borrow.return_value = True
        self.seen.return_value = (None, None)
        with patch.object(entry, "GAME_START_TIMEOUT", 0.8), self.assertRaisesRegex(RuntimeError, "等待游戏启动"):
            entry.enter_native_craft_overview(self.game, Mock())
        self.seen.return_value = (entry._DISPLACED, (100, 80))
        with self.assertRaisesRegex(RuntimeError, "强制下线"):
            entry.enter_native_craft_overview(self.game, Mock())
        self.gui.SetForegroundWindow.assert_not_called()
        self.controller.post_click.assert_not_called()

    def test_user_switch_during_action_does_not_restore_or_continue(self):
        self.screens(*([entry._MODE] * 4))
        def user_switch(*args):
            result = self.input(*args)
            self.front = 300
            return result
        self.controller.post_click.side_effect = user_switch
        with self.assertRaisesRegex(RuntimeError, "用户切换"):
            entry.enter_native_craft_overview(self.game, Mock())
        self.gui.SetForegroundWindow.assert_called_once_with(100)
        self.assertEqual(self.front, 300)
        self.assertTrue(self.gui.SetWindowPos.call_args.args[-1] & win32con.SWP_NOACTIVATE)

    def test_cancel_or_hook_failure_restores_office(self):
        self.screens(entry._MODE, entry._MODE)
        with self.assertRaisesRegex(RuntimeError, "已请求停止"):
            entry.enter_native_craft_overview(self.game, Mock(), cancelled=lambda: self.front == self.game.hwnd)
        self.screens(entry._MODE, entry._MODE)
        with patch.object(entry, "_watch_foreground", side_effect=OSError("hook")), self.assertRaises(OSError):
            entry.enter_native_craft_overview(self.game, Mock())
        self.assertEqual(self.front, self.office)
        self.controller.post_click.assert_not_called()

    def test_unknown_after_entry_not_reclicked_and_restores_office(self):
        self.seen.return_value = (entry._MODE, (100, 80))
        with self.assertRaisesRegex(RuntimeError, "下一导航页面"):
            entry.enter_native_craft_overview(self.game, Mock())
        self.controller.post_click.assert_called_once()
        self.assertEqual(self.front, self.office)

    def test_unmanaged_client_is_rejected_before_connect(self):
        self.game._launch_focus = None
        with self.assertRaisesRegex(RuntimeError, "本轮启动"):
            entry.enter_native_craft_overview(self.game, Mock())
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
