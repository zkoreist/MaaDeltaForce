from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from maa.resource import Resource
from maa.tasker import Tasker

from agent import native_background_probe as probe
from maa_runner import StaticImageController
from tests.test_native_maa import _make_synthetic_frame


class BackgroundProbeNavigationTests(unittest.TestCase):
    def setUp(self):
        self.controller = Mock()
        self.controller.post_click_key.return_value.wait.return_value.succeeded = True
        self.controller.post_click.return_value.wait.return_value.succeeded = True
        self.enterContext(patch.object(probe.time, "sleep"))
        self.overview = ("技术中心", (151, 174))
        self.base = ("特勤处", (551, 38))
        self.craft = ("升级制造", (116, 78))

    def test_requires_recognized_overview_before_any_input(self):
        with self.assertRaisesRegex(RuntimeError, "未识别到制造总览"):
            probe._check_navigation(lambda: self.base, self.controller, False)
        self.controller.post_click_key.assert_not_called()
        self.controller.post_click.assert_not_called()

    def test_read_only_sends_no_input(self):
        self.assertIn("只读", probe._check_navigation(lambda: self.overview, self.controller, True))
        self.controller.post_click_key.assert_not_called()
        self.controller.post_click.assert_not_called()

    def test_unchanged_capture_cannot_verify_input(self):
        with self.assertRaisesRegex(RuntimeError, "往返未经验证"):
            probe._check_navigation(lambda: self.overview, self.controller, False)
        self.controller.post_click_key.assert_called_once_with(27)
        self.controller.post_click.assert_not_called()

    def test_round_trip_only_clicks_known_tabs(self):
        read = Mock(side_effect=[self.overview] * 2 + [self.base] * 2 + [self.craft] * 2 + [self.overview] * 2)
        self.assertIn("重新识别", probe._check_navigation(read, self.controller, False))
        self.controller.post_click_key.assert_called_once_with(27)
        self.assertEqual(self.controller.post_click.call_args_list, [call(551, 38), call(116, 78)])

    def test_clicked_but_unconfirmed_return_fails_without_retry(self):
        read = Mock(side_effect=[self.overview] * 2 + [self.craft] * 10)
        with self.assertRaisesRegex(RuntimeError, "未证实返回"):
            probe._check_navigation(read, self.controller, False)
        self.controller.post_click.assert_called_once_with(116, 78)

    def test_ready_room_uses_tab_then_menu_click(self):
        ready = ("备战界面", None)
        read = Mock(side_effect=[self.overview] * 2 + [ready] * 2 + [self.base] * 2 + [self.overview] * 2)
        self.assertIn("重新识别", probe._check_navigation(read, self.controller, False))
        self.assertEqual(self.controller.post_click_key.call_args_list, [call(27), call(9)])
        self.controller.post_click.assert_called_once_with(551, 38)

    def test_foreground_guard_blocks_probe_before_controller_connects(self):
        for foreground in (17, None):
            game = object.__new__(probe.NativeClient)
            game.pid = 17
            game._launch_focus = None
            game._managed_client_size = None
            game.background_error = ""
            with (self.subTest(foreground=foreground), patch.object(probe, "exclusive_native_rotation"),
                  patch.object(probe, "game_window", return_value=88),
                  patch.object(probe, "NativeClient", return_value=game),
                  patch.object(probe.win32ts, "ProcessIdToSessionId", return_value=4),
                  patch.object(game, "_background_window_error", return_value=""),
                  patch.object(game, "_foreground_pid", return_value=foreground),
                  patch.object(game, "release") as release,
                  patch.object(probe, "NativeBackgroundController") as controller):
                with self.assertRaises(RuntimeError):
                    probe.probe_native_background()
                self.assertTrue(game.background_error)
                controller.assert_not_called()
                release.assert_called_once()


class BackgroundProbeOcrTests(unittest.TestCase):
    def test_only_exact_labels_in_navigation_regions_are_located(self):
        with tempfile.TemporaryDirectory() as scratch:
            frame_path = _make_synthetic_frame(Path(scratch) / "overview.png", [
                (115, 160, "技术中心", 23), (485, 15, "特勤处", 23), (60, 55, "立即升级制造", 21),
                (580, 480, "升级制造", 24),
            ])
            resource = Resource()
            self.assertTrue(resource.post_bundle(probe._RESOURCE_DIR).wait().succeeded)
            controller = StaticImageController(frame_path)
            self.assertTrue(controller.set_screenshot_target_short_side(720))
            self.assertTrue(controller.post_connection().wait().succeeded)
            tasker = Tasker()
            self.assertTrue(tasker.bind(resource, controller))
            image = controller.post_screencap().get(wait=True)
            for label, name in probe._LABELS:
                with self.subTest(label=label):
                    roi = resource.get_node_object(name).recognition.param.roi
                    point = probe._locate(tasker, image, label, roi)
                    if label == "升级制造":
                        self.assertIsNone(point)
                    else:
                        self.assertIsNotNone(point)
                        self.assertTrue(roi[0] <= point[0] < roi[0] + roi[2])
                        self.assertTrue(roi[1] <= point[1] < roi[1] + roi[3])

    def test_public_probe_reads_fixture_without_operating_desktop(self):
        with tempfile.TemporaryDirectory() as scratch:
            frame = _make_synthetic_frame(Path(scratch) / "overview.png", [(115, 160, "技术中心", 23)])
            controller = StaticImageController(frame)
            controller.touch_down = Mock(side_effect=AssertionError("unexpected mouse input"))
            controller.click_key = Mock(side_effect=AssertionError("unexpected keyboard input"))
            game = Mock(pid=77)
            with patch.object(probe, "exclusive_native_rotation"), \
                    patch.object(probe, "game_window", return_value=88), \
                    patch.object(probe, "NativeClient", return_value=game), \
                    patch.object(probe.win32ts, "ProcessIdToSessionId", return_value=4), \
                    patch.object(probe, "NativeBackgroundController", return_value=controller):
                self.assertIn("只读", probe.probe_native_background(read_only=True))
            game.release.assert_called_once()
            controller.touch_down.assert_not_called()
            controller.click_key.assert_not_called()


if __name__ == "__main__":
    unittest.main()
