from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from maa.custom_action import CustomAction
from maa.tasker import Tasker
from maa.toolkit import Toolkit

import test_native_maa as fixtures
from agent.accounts import AccountRunExit
from agent.actions import BlackSiteCraftOrchestrator, NATIVE_ENTRY_OVERRIDE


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

    def test_requires_two_matching_frames_before_crafting_and_leaves_closure_to_runner(self):
        self.action._read_native_uid = Mock(side_effect=[None, "1234567890", "1234567890"])
        with patch("agent.actions.time.sleep"):
            self.assertTrue(self.step().success)
        self.ctx.run_task.assert_called_once_with("NativeIdentityEntryStep")
        self.action._run_one_cycle.assert_called_once()
        self.assertFalse(self.action.last_exit_confirmed)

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

    def test_local_recovery_never_clicks_start_game_on_cloud_like_page(self):
        frame = fixtures._make_synthetic_frame(self.root / "cloud.png", [(470, 300, "立即启动", 26)])
        tasker, _, controller = fixtures.NativeMaaTests().make_tasker(frame)
        job = tasker.post_task(
            "EnterBlackSiteEntry", {**NATIVE_ENTRY_OVERRIDE, "NativeEnterBlackSite": {"timeout": 800}}
        ).wait()
        self.assertFalse(job.succeeded)
        controller.touch_down.assert_not_called()
