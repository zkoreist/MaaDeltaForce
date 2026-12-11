from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import ANY, Mock, patch

import numpy as np
from maa.define import LoggingLevelEnum
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit

from agent import native_binding_uid as binding
from agent import native_foreground_entry as entry
from maa_runner import RESOURCE_DIR, StaticImageController
from tests.test_native_maa import _make_synthetic_frame


class BindingWatermarkTests(unittest.TestCase):
    def test_real_resource_rejects_displaced_and_security_even_with_valid_uid(self):
        folder = Path(self.enterContext(TemporaryDirectory(ignore_cleanup_errors=True)))
        Toolkit.init_option(str(folder), {"logging": False})
        Tasker.set_stdout_level(LoggingLevelEnum.Off)
        Tasker.set_save_draw(False)
        Tasker.set_save_on_error(False)
        uid = (13, 3, "CN-UID: 123456789_20260123114539", 21)
        good = _make_synthetic_frame(folder / "normal.png", [uid])
        ctrl = StaticImageController(good)
        self.assertTrue(ctrl.post_connection().wait().succeeded)
        resource = Resource()
        self.assertTrue(resource.post_bundle(RESOURCE_DIR).wait().succeeded)
        tasker = Tasker()
        self.assertTrue(tasker.bind(resource, ctrl))
        self.assertEqual(binding._observe(tasker, resource, ctrl.screencap(), [])[0], "123456789")
        for message, lines in [
            ("安全验证", [(480, 318, "G.T.I. SECURITY", 30), (540, 386, "安全验证", 29)]),
            ("其他设备", [(410, 300, "其他设备登录被强制下线", 24), (595, 422, "退出游戏", 23)]),
        ]:
            path = _make_synthetic_frame(folder / "warning.png", [uid, *lines])
            with self.subTest(message=message), self.assertRaisesRegex(RuntimeError, message):
                binding._observe(tasker, resource, StaticImageController(path).screencap(), [])

    def test_uid_must_repeat_without_an_intervening_blank(self):
        read = Mock(side_effect=[("12345", (None, None)), (None, (None, None)),
                                 ("23456", (None, None)), ("23456", (None, None))])
        navigate = Mock()
        with patch.object(binding.time, "sleep"):
            self.assertEqual(binding._discover(read, navigate, None), "23456")
        self.assertEqual(read.call_count, 4)
        navigate.assert_not_called()

    def test_only_one_navigation_per_stable_page_and_expected_mismatch_fails(self):
        mode = (None, (binding._MODE, (80, 90)))
        read = Mock(side_effect=[mode, mode, mode, ("12345", (None, None))])
        navigate = Mock(return_value=True)
        with patch.object(binding.time, "sleep"), self.assertRaisesRegex(RuntimeError, "不一致"):
            binding._discover(read, navigate, "23456")
        navigate.assert_called_once_with(mode[1])


class BindingVisitTests(unittest.TestCase):
    def setUp(self):
        self.game = self.enterContext(patch.object(binding, "NativeClient")).return_value
        self.game.hwnd = 17
        self.enterContext(patch.object(binding, "physical_pixels", nullcontext))
        self.enterContext(patch.object(binding, "desktop_ready", return_value=True))
        gui = self.gui = self.enterContext(patch.object(binding, "win32gui"))
        gui.GetClientRect.return_value = (0, 0, 1280, 720)
        gui.IsIconic.return_value = False
        gui.IsWindowVisible.return_value = gui.IsWindowEnabled.return_value = True
        gui.GetWindow.return_value = 0
        gui.GetForegroundWindow.return_value = 29  # Office window.
        self.seize = self.enterContext(patch.object(binding, "_connect"))
        self.enterContext(patch.object(binding, "_watch_foreground", return_value=nullcontext(lambda: None)))
        self.ctrl = self.enterContext(patch.object(binding, "Win32Controller")).return_value
        self.ctrl.post_screencap.return_value.wait.return_value.get.return_value = np.ones((720, 1280), dtype="uint8")
        self.tk = self.enterContext(patch.object(binding, "Tasker")).return_value
        self.observe = self.enterContext(patch.object(binding, "_observe"))
        self.enterContext(patch.object(binding.time, "sleep"))
        self.watermark = ("12345678", (None, None))
        self.mode = (None, (binding._MODE, (123, 410)))

    def test_background_menu_never_borrows_focus_and_quits_only_after_recheck(self):
        self.observe.side_effect = [self.mode] * 3 + [self.watermark] * 3
        self.assertEqual(binding.discover_and_close(17, Mock()), self.watermark[0])
        self.seize.assert_not_called()
        self.ctrl.post_click.assert_called_once_with(*self.mode[1][1])
        self.game.check_session_before_exit.assert_called_once_with(self.tk)
        self.game.finish.assert_called_once_with(self.tk, shared_desktop=False, background=True, cancelled=ANY)
        self.game.release.assert_called_once()

    def test_unresponsive_background_mode_borrows_once_and_returns_focus_before_uid(self):
        now = 0.0
        front = 29
        clicked = False
        def advance(seconds):
            nonlocal now
            now += seconds
        def activate(hwnd):
            nonlocal front
            front = hwnd

        self.enterContext(patch.object(binding.time, "monotonic", side_effect=lambda: now))
        self.enterContext(patch.object(binding.time, "sleep", side_effect=advance))
        self.enterContext(patch.object(binding, "can_borrow_foreground", side_effect=lambda n: n == 5))
        self.enterContext(patch.object(entry, "win32gui", self.gui))
        self.enterContext(patch.object(entry, "_window_identity", side_effect=lambda h: (h, h, h)))
        self.enterContext(patch.object(entry, "_watch_foreground", side_effect=lambda: nullcontext(lambda: None)))
        self.enterContext(patch.object(entry, "desktop_ready", return_value=True))
        self.enterContext(patch.object(entry.win32api, "GetLastInputInfo", return_value=11))
        self.gui.GetForegroundWindow.side_effect = lambda: front
        self.gui.SetForegroundWindow.side_effect = activate
        self.gui.GetAncestor.return_value = self.game.hwnd
        self.gui.GetWindowLong.return_value = 0
        fg = Mock()
        fg.post_screencap.side_effect = self.ctrl.post_screencap
        self.enterContext(patch.object(entry, "_connect", return_value=(None, fg)))

        def foreground_click(*_):
            nonlocal clicked
            self.assertEqual(front, self.game.hwnd)
            self.assertGreaterEqual(now, 8)
            clicked = True
            return Mock()
        fg.post_click.side_effect = foreground_click
        def observe(*_):
            if clicked:
                self.assertEqual(front, 29)
                return self.watermark
            return self.mode
        self.observe.side_effect = observe
        result = binding.discover_and_close(17, Mock())
        self.assertEqual(result, self.watermark[0])
        self.ctrl.post_click.assert_called_once_with(*self.mode[1][1])
        fg.post_click.assert_called_once_with(*self.mode[1][1])
        self.assertEqual([c.args for c in self.gui.SetForegroundWindow.call_args_list], [(17,), (29,)])

    def test_identity_change_before_exit_preserves_game(self):
        self.observe.side_effect = [self.watermark, self.watermark, ("234567", (None, None))]
        with self.assertRaisesRegex(RuntimeError, "退出前"):
            binding.discover_and_close(17, Mock())
        self.game.finish.assert_not_called()
        self.game.release.assert_called_once()

    def test_replay_focus_handoff_surrounds_only_the_verified_exit(self):
        focus = Mock()
        events = Mock()
        events.attach_mock(focus, "focus")
        events.attach_mock(self.game.finish, "finish")
        self.gui.GetForegroundWindow.return_value = self.game.hwnd
        self.observe.return_value = self.watermark
        with self.assertRaisesRegex(RuntimeError, "不一致"):
            binding.discover_and_close(17, Mock(), expected_uid="234567", focus=focus)
        focus.before_verified_exit.assert_not_called()
        focus.after_exit.assert_not_called()
        events.reset_mock()
        binding.discover_and_close(17, Mock(), expected_uid=self.watermark[0], focus=focus)
        self.assertEqual([c[0] for c in events.mock_calls],
                         ["focus.check_target", "focus.before_verified_exit", "finish", "focus.after_exit"])

    def test_cancelled_before_launch_binding_or_wrong_watermark_never_quits(self):
        with self.assertRaisesRegex(RuntimeError, "已取消"):
            binding.discover_and_close(17, Mock(), cancelled=lambda: True)
        self.game.fit_visit_window.assert_not_called()
        self.observe.return_value = self.watermark
        with self.assertRaisesRegex(RuntimeError, "不一致"):
            binding.discover_and_close(17, Mock(), expected_uid="234567")
        self.game.finish.assert_not_called()
        self.assertEqual(self.game.release.call_count, 2)
