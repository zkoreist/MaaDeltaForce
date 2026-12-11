from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from maa.custom_action import CustomAction
from maa.tasker import Tasker
from maa.toolkit import Toolkit

import test_native_maa as fixtures
from agent.accounts import AccountRunExit
from agent.actions import (
    BlackSiteCraftOrchestrator, CycleWait, NATIVE_ENTRY_OVERRIDE, NativeBackgroundResponseError,
    read_native_watermark,
)


class NativeAccountActionTests(unittest.TestCase):
    def setUp(self):
        self.action = BlackSiteCraftOrchestrator()
        self.action.native_uid = "1234567890"
        self.ctx = Mock()
        self.ctx.tasker.stopping = False
        self.action._grab_image = Mock(return_value=object())
        self.action._check_security_verify = Mock(return_value=None)
        self.action._exit_cloud_game_for_wait = Mock(side_effect=AssertionError("cloud exit invoked"))
        self.action._run_one_cycle = Mock(return_value=([1800], set(), set()))

    def step(self):
        return self.action._run_rotation_step(self.ctx, {"native_rotation": True}, 0, close_only=False)

    def test_uid_requires_two_complete_readings_from_different_scales(self):
        image = np.zeros((720, 1280, 3), dtype=np.uint8)
        uid, other = "12345678901", "12345678902"

        def result(digits, continuation=None):
            line = SimpleNamespace(text="CN-UID:" + digits, box=(5, 2, 200, 20))
            parts = [line]
            if continuation:
                parts.append(SimpleNamespace(text=continuation, box=(207, 3, 44, 18)))
            return SimpleNamespace(hit=True, filtered_results=[line], all_results=parts)

        for readings, expected in (
            ([result(uid), result(uid)], uid),  # Two enlarged views agree without consulting 1x.
            ([result(other), result(uid), result(uid)], uid),
            ([result(uid[:-2], uid[-2:]), result(uid), result(uid)], uid),
            ([result(uid), result(uid, "_202612111200"), result(other)], None),
            ([result(uid), result(other), result(uid[:-1])], None),
        ):
            with self.subTest(expected=expected):
                ocr = Mock(side_effect=readings)
                self.assertEqual(read_native_watermark(image, ocr), expected)
                widths = [call.args[0].shape[1] for call in ocr.call_args_list]
                self.assertEqual(widths, [1280, 1920, 640][:len(readings)])

    def test_requires_two_matching_frames_before_crafting_and_leaves_closure_to_runner(self):
        self.action._read_native_uid = Mock(side_effect=[None, "1234567890", "1234567890"])
        with patch("agent.actions.time.sleep"):
            self.assertTrue(self.step().success)
        self.ctx.run_task.assert_called_once_with("NativeIdentityEntryStep")
        self.action._run_one_cycle.assert_called_once()
        self.assertFalse(self.action.last_exit_confirmed)

    def test_shared_desktop_exits_even_for_short_wait_or_auto_exit_disabled(self):
        params = {"native_rotation": True, "native_sleep_between_visits": True,
                  "rotation_nav_retries": 0, "rotation_peer_due_at": None}
        self.action._verify_native_identity = Mock()
        self.action._sleep_with_keepalive = Mock(side_effect=AssertionError("held the desktop during a wait"))
        for seconds, auto_exit, expected in ((45, True, 45), (2400, False, 2400), (2400, True, 2250)):
            with self.subTest(seconds=seconds, auto_exit=auto_exit), patch("agent.actions.time.time", return_value=100):
                self.action._cycle_wait = Mock(return_value=CycleWait(seconds, 600, 150, auto_exit))
                self.assertTrue(self.action._run_rotation_step(self.ctx, params, 0, close_only=False).success)
                self.assertEqual(self.action.last_sleep_request, {"next_run_at": 100 + expected, "nav_retries": 0})
                self.action._run_one_cycle.assert_called_once()
                self.action._run_one_cycle.reset_mock()
        self.action._sleep_with_keepalive.assert_not_called()

    def test_lost_foreground_stops_pending_click_after_recognition(self):
        self.action.before_native_input = Mock(side_effect=RuntimeError("桌面不可用"))
        with self.assertRaises(RuntimeError):
            self.action._click(self.ctx, 200, 300)
        self.ctx.run_action.assert_not_called()

    def test_background_visits_close_and_report_deadline_even_for_short_wait(self):
        self.action._verify_native_identity = Mock()
        self.action._cycle_wait = Mock(return_value=CycleWait(45, 600, 150, False))
        self.action._sleep_with_keepalive = Mock(side_effect=AssertionError("background visit kept the game running"))
        params = {"native_rotation": True, "native_background": True, "rotation_nav_retries": 0}
        with patch("agent.actions.time.time", return_value=100):
            self.assertTrue(self.action._run_rotation_step(self.ctx, params, 0, close_only=False).success)
        self.assertEqual(self.action.last_sleep_request["next_run_at"], 145)
        self.action._run_one_cycle.side_effect = NativeBackgroundResponseError("页面未推进")
        self.assertFalse(self.action._run_rotation_step(self.ctx, params, 0, close_only=False).success)
        self.assertEqual(self.action.last_cycle_status, AccountRunExit.UNSAFE_TO_SWITCH)

    def test_wrong_uid_same_prefix_never_starts_cycle(self):
        self.action._read_native_uid = Mock(return_value="12345678901")
        self.assertFalse(self.step().success)
        self.assertEqual(self.action.last_cycle_status, AccountRunExit.NEEDS_LOGIN)
        self.action._run_one_cycle.assert_not_called()
        self.ctx.run_task.assert_not_called()

    def test_rechecks_identity_on_craft_page_after_startup(self):
        self.action._verify_native_identity = Mock()  # Initial launcher/game handoff already passed.
        del self.action._run_one_cycle
        self.action._resolve_department_candidates = Mock(return_value=({}, True))
        self.action._is_on_craft_page = Mock(return_value=True)
        self.action._read_native_uid = Mock(return_value="1098765432")
        self.action._scan_all_departments = Mock()
        with patch("agent.actions.load_user_config", return_value={}):
            self.assertFalse(self.step().success)
        self.assertEqual(self.action.last_cycle_status, AccountRunExit.NEEDS_LOGIN)
        self.action._scan_all_departments.assert_not_called()
        self.ctx.run_task.assert_not_called()

    def test_timeout_or_missing_binding_never_starts_cycle(self):
        self.action._read_native_uid = Mock(return_value=None)
        with patch("agent.actions.time.monotonic", side_effect=[0, 0, 121]), patch("agent.actions.time.sleep"):
            self.assertFalse(self.step().success)
        self.assertEqual(self.action.last_cycle_status, AccountRunExit.NEEDS_LOGIN)
        self.action.native_uid = None
        self.assertFalse(self.step().success)
        self.action._run_one_cycle.assert_not_called()

    def test_security_verification_precedes_all_navigation(self):
        self.action._check_security_verify.return_value = "安全验证"
        self.assertFalse(self.step().success)
        self.assertEqual(self.action.last_cycle_status, AccountRunExit.NEEDS_SECURITY_VERIFICATION)
        self.ctx.run_task.assert_not_called()
        self.action._run_one_cycle.assert_not_called()

    def test_displaced_session_seen_at_startup_or_after_identity_stops_all_actions(self):
        del self.action._grab_image
        self.ctx.run_recognition.side_effect = lambda name, image: SimpleNamespace(hit=True)
        self.action._read_native_uid = Mock(return_value=self.action.native_uid)
        for during_craft in (False, True):
            with self.subTest(during_craft=during_craft):
                if during_craft:
                    self.action._verify_native_identity = Mock()
                    self.action._run_one_cycle.side_effect = lambda ctx, *_: self.action._grab_image(ctx)
                self.assertFalse(self.step().success)
                self.assertEqual(self.action.last_cycle_status, AccountRunExit.UNSAFE_TO_SWITCH)
                self.assertIsNone(self.action.last_sleep_request)
                self.ctx.run_task.assert_not_called()
                self.ctx.run_action.assert_not_called()
                self.action._read_native_uid.assert_not_called()


class NativeAccountImageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        Toolkit.init_option(str(cls.root))
        Tasker.set_log_dir(str(cls.root))
        Tasker.set_save_draw(False)
        Tasker.set_save_on_error(False)

    def test_reads_only_full_anchored_uid_in_top_left(self):
        action = BlackSiteCraftOrchestrator()
        for name, text, x, y, expected in [
            ("stamped", "CNUID:1234567890_202612111200", 8, 2, "1234567890"),
            ("plain", "CN-UID:12345678901", 8, 2, "12345678901"),
            ("long", "CN-UID:12345678901234567890_202612080804", 8, 3, "12345678901234567890"),
            ("no_anchor", "1234567890", 8, 2, None),
            ("elsewhere", "CNUID:1234567890", 8, 300, None),
        ]:
            with self.subTest(name=name):
                frame = fixtures._make_synthetic_frame(self.root / (name + ".png"), [(x, y, text, 20)])
                tasker, resource, controller = fixtures.NativeMaaTests().make_tasker(frame)
                seen = []

                class ReadUid(CustomAction):
                    def run(self, context, argv):
                        seen.append(action._read_native_uid(context, action._grab_image(context)))
                        return CustomAction.RunResult(success=True)

                resource.register_custom_action("ReadUid", ReadUid())
                tasker.post_task("ReadUid", {"ReadUid": {"action": "Custom", "custom_action": "ReadUid"}}).wait()
                self.assertEqual(seen, [expected])
                controller.touch_down.assert_not_called()

    def test_local_exit_requires_exit_question_and_button(self):
        confirm = (700, 455, "确定", 28)
        for name, lines, expected in (
            ("exit", [(475, 320, "确定要退出游戏吗？", 26), confirm], True),
            ("other", [(475, 320, "购买失败", 26), confirm], False),
        ):
            with self.subTest(name=name):
                frame = fixtures._make_synthetic_frame(self.root / (name + ".png"), lines)
                tasker, _, controller = fixtures.NativeMaaTests().make_tasker(frame)
                job = tasker.post_task("NativeConfirmClientExit", {"NativeConfirmClientExit": {"timeout": 700}}).wait()
                self.assertEqual(job.succeeded, expected)
                self.assertEqual(controller.touch_down.call_count, int(expected))

    def test_displaced_session_requires_reason_and_exit_button_and_takes_no_action(self):
        reason = (430, 309, "账号已经在其它设备登录，此设备账号被强制下线", 18)
        button = (607, 432, "退出游戏", 21)
        for name, lines, expected in (("displaced", [reason, button], True),
                                      ("reason_only", [reason], False), ("exit_only", [button], False)):
            with self.subTest(name=name):
                frame = fixtures._make_synthetic_frame(self.root / (name + ".png"), lines)
                tasker, _, controller = fixtures.NativeMaaTests().make_tasker(frame)
                detail = tasker.post_task("NativeCheckBeforeExit").get(wait=True)
                self.assertEqual(detail.nodes[-1].name, "NativeSessionDisplaced" if expected else "NativeWaitForGame")
                if expected:
                    for entry in ("NativeIdentityEntryStep", "NativeEnterBlackSite"):
                        self.assertEqual(tasker.post_task(entry).get(wait=True).nodes[-1].name, "NativeSessionDisplaced")
                controller.touch_down.assert_not_called()

    def test_local_recovery_never_clicks_start_game_on_cloud_like_page(self):
        frame = fixtures._make_synthetic_frame(self.root / "cloud.png", [(470, 300, "立即启动", 26)])
        tasker, _, controller = fixtures.NativeMaaTests().make_tasker(frame)
        job = tasker.post_task(
            "EnterBlackSiteEntry", {**NATIVE_ENTRY_OVERRIDE, "NativeEnterBlackSite": {"timeout": 800}}
        ).wait()
        self.assertFalse(job.succeeded)
        controller.touch_down.assert_not_called()
