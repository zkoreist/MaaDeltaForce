from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from maa.resource import Resource
from maa.tasker import Tasker
import numpy as np
from PIL import Image

from agent import native_mode_probe as probe
from agent.native_background_probe import _RESOURCE_DIR
from maa_runner import StaticImageController
from tests.test_native_maa import _make_synthetic_frame


class ModeProbeTests(unittest.TestCase):
    def setUp(self):
        self.game, self.controller, self.resource = Mock(), Mock(), Mock()
        self.resource.get_node_object.return_value.recognition.type = "And"
        self.focus = Mock()
        self.enterContext(patch.object(probe, "_watch_foreground", return_value=nullcontext(self.focus)))
        self.size = self.enterContext(patch.object(probe, "_window_size", return_value=(1280, 720)))
        self.enterContext(patch.object(probe, "_ensure_input_allowed"))
        self.enterContext(patch.object(probe.time, "sleep"))
        self.enterContext(patch.object(probe.time, "monotonic", side_effect=range(140)))
        self.capture = self.controller.post_screencap.return_value.wait.return_value
        self.capture.get.return_value = np.zeros((720, 1280, 3), dtype=np.uint8)
        self.mode = (probe._MODE, (120, 650))
        self.modal = (probe._CONFIRM, (625, 430))
        self.ready = (probe._READY, (1240, 650))
        self.read = self.enterContext(patch.object(probe, "_mode_page", return_value=self.mode))

    def run_probe(self, read_only=False):
        return probe.check_mode_select(self.game, self.resource, Mock(), self.controller, read_only)

    def test_read_only_stays_on_mode_page(self):
        self.assertIn("只读", self.run_probe(True))
        self.controller.post_click.assert_not_called()

    def test_one_click_only_after_stable_page_and_stops_at_confirm(self):
        self.read.side_effect = [self.mode, self.mode, self.mode, self.modal, self.modal]
        self.assertIn("确认页", self.run_probe())
        self.controller.post_click.assert_called_once_with(120, 650)
        self.controller.post_click_key.assert_not_called()

    def test_click_can_enter_ready_room_directly_with_no_further_input(self):
        self.read.side_effect = [self.mode, self.mode, self.modal, self.ready, self.ready]
        self.assertIn("两帧识别到备战页", self.run_probe())
        self.assertEqual(self.read.call_count, 5)
        self.controller.post_click.assert_called_once_with(120, 650)
        self.controller.post_click_key.assert_not_called()

    def test_cannot_start_from_ready_room(self):
        self.read.return_value = self.ready
        with self.assertRaisesRegex(RuntimeError, "已处于备战页"):
            self.run_probe()
        self.controller.post_click.assert_not_called()

    def test_stale_page_and_initial_modal_do_not_trigger_retries(self):
        with self.assertRaisesRegex(RuntimeError, "未观察到"):
            self.run_probe()
        self.controller.post_click.assert_called_once_with(120, 650)
        self.read.return_value = self.modal
        with self.assertRaisesRegex(RuntimeError, "已处于确认页"):
            self.run_probe()
        self.controller.post_click.assert_called_once()

    def test_foreground_switch_invalidates_result(self):
        def click(*_):
            self.focus.side_effect = RuntimeError("前台窗口发生变化")
            return Mock()
        self.controller.post_click.side_effect = click
        with self.assertRaisesRegex(RuntimeError, "前台窗口发生变化"):
            self.run_probe()
        self.controller.post_click.assert_called_once()

    def test_size_changes_and_capture_failures_block_input(self):
        self.size.side_effect = [(1280, 720), (1280, 720), (1920, 1080)]
        with self.assertRaisesRegex(RuntimeError, "尺寸发生变化"):
            self.run_probe()
        self.size.side_effect = None
        self.capture.succeeded = False
        with self.assertRaisesRegex(RuntimeError, "截图失败"):
            self.run_probe()
        self.controller.post_click.assert_not_called()


class ModeWindowGuardTests(unittest.TestCase):
    def test_foreground_change_reports_click_phase(self):
        for sent, message in ((False, "尚未发送点击"), (True, "发送一次点击")):
            with (self.subTest(sent=sent), patch.object(probe.ctypes, "WinDLL"),
                  patch.object(probe.win32gui, "PumpWaitingMessages"),
                  patch.object(probe.win32gui, "GetForegroundWindow", side_effect=[99, 99, 100])):
                with self.assertRaisesRegex(RuntimeError, f"{message}.*前台窗口发生变化"):
                    with probe._watch_foreground(lambda: sent) as check:
                        check()

    def test_owned_modal_even_without_foreground_blocks_capture(self):
        game = Mock(hwnd=66)
        with (patch.object(probe.win32gui, "IsWindowEnabled", return_value=True),
              patch.object(probe.win32gui, "GetWindow", return_value=66),
              patch.object(probe.win32gui, "EnumWindows", side_effect=lambda fn, arg: fn(77, arg)),
              patch.object(probe.win32gui, "IsWindowVisible", return_value=True),
              patch.object(probe.win32gui, "GetAncestor", return_value=66),
              self.assertRaisesRegex(RuntimeError, "附属窗口")):
            probe._window_size(game)
        game.require_background.assert_called_once()
        game.check_window.assert_called_once()


class ModeRecognitionTests(unittest.TestCase):
    def test_real_pipeline_requires_all_anchors_and_favors_modal(self):
        with TemporaryDirectory() as scratch:
            path = Path(scratch) / "frame.png"
            labels = [(92, 20, "常驻", 21), (255, 19, "战役", 21), (55, 118, "烽火地带", 32),
                      (100, 629, "前往游玩", 29)]
            _make_synthetic_frame(path, labels)
            controller = StaticImageController(path)
            self.assertTrue(controller.post_connection().wait().succeeded)
            resource = Resource()
            self.assertTrue(resource.post_bundle(_RESOURCE_DIR).wait().succeeded)
            tasker = Tasker()
            self.assertTrue(tasker.bind(resource, controller))
            nodes = probe._mode_recognizers(resource)
            def page():
                with Image.open(path) as image:
                    frame = np.ascontiguousarray(np.asarray(image)[:, :, ::-1])
                return probe._mode_page(tasker, nodes, frame)[0]
            self.assertEqual(page(), probe._MODE)
            _make_synthetic_frame(path, labels[1:])
            self.assertIsNone(page())
            _make_synthetic_frame(path, labels + [(320, 151, "烽火地带", 23), (562, 419, "进入游戏", 26)])
            self.assertEqual(page(), probe._CONFIRM)
            ready = [(1221, 635, "表情", 19), (610, 641, "开始游戏", 21)]
            _make_synthetic_frame(path, ready)
            self.assertEqual(page(), probe._READY)
            for one in ready:
                _make_synthetic_frame(path, [one])
                self.assertIsNone(page())
