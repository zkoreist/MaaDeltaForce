from __future__ import annotations

import json
import unittest
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QProcess

from agent.accounts import AccountPaths, AccountRunExit
from agent.craft_service import consume_queue_item, load_user_config
from gui import state as gui


class RotationLoopTests(unittest.TestCase):
    ENTRY = "BlackSiteAutoCraftEntry"

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.account = partial(AccountPaths, project_root=self.root)
        self.account(1).user_config.write_text("{}\n", encoding="utf-8")
        self.enterContext(patch.multiple(
            gui,
            PROJECT_ROOT=self.root,
            GUI_SETTINGS_PATH=self.root / "settings.json",
            GUI_SESSION_LOG_PATH=self.root / "session.log",
            RELEASE_MODE_PATH=self.root / "release_mode.json",
            AccountPaths=self.account,
        ))
        self.enterContext(patch.object(gui, "_find_preview_hwnd", return_value=None))
        self.start = self.enterContext(patch.object(QProcess, "start"))
        self.output = self.enterContext(patch.object(QProcess, "readAllStandardOutput", return_value=b""))
        self.clock = self.enterContext(patch.object(gui.time, "time", return_value=1_800_000_000.0))
        self.state = gui.AppState()
        self.state.set_qq_account_count(2)
        self.addCleanup(self.state._tick_timer.stop)
        self.addCleanup(self.state._preview_timer.stop)

    def launched_slots(self) -> list[int]:
        slots = []
        for call in self.start.call_args_list:
            args = call.args[1]
            self.assertIn("--finish-and-close", args)
            self.assertEqual(args[args.index("--task") + 1], self.ENTRY)
            slots.append(int(args[args.index("--account-slot") + 1]))
        return slots

    def finish(
        self, result: AccountRunExit = AccountRunExit.FINISHED, *, ready_in: int | None = 3600, nav_retries: int = 0,
    ) -> None:
        proc = self.state._runner_proc
        self.assertIsNotNone(proc)
        if result in (AccountRunExit.FINISHED, AccountRunExit.PARTIAL) and ready_in is not None:
            plan = {"next_run_at": self.clock.return_value + ready_in, "nav_retries": nav_retries}
            self.output.return_value = f"QQ_ROTATION_PLAN {json.dumps(plan)}\n".encode()
            proc.readyReadStandardOutput.emit()
            self.output.return_value = b""
        proc.finished.emit(int(result), QProcess.ExitStatus.NormalExit)

    def tick_after(self, seconds: int) -> None:
        self.clock.return_value += seconds
        self.state._tick_timer.timeout.emit()

    def enable_idle_rotation(self):
        from agent import native_power
        self.state.save_gui_settings({"controller": "native", "native_sleep_between_visits": True})
        self.state.set_qq_account_count(2)
        self.enterContext(patch("agent.native_launcher.validate_native_profiles"))
        self.game_running = self.enterContext(patch("agent.native_client.game_process_running", return_value=False))
        ready = self.enterContext(patch.object(native_power, "desktop_ready", return_value=True))
        idle = self.enterContext(patch.object(native_power, "idle_seconds", return_value=600))
        display = self.enterContext(patch.object(native_power, "display_in_use", return_value=False))
        timer = self.enterContext(patch.object(native_power, "NativeWakeTimer", side_effect=lambda _: Mock()))
        return ready, idle, display, timer

    def test_idle_rotation_waits_for_user_lock_and_display_then_arms_earliest_deadline(self) -> None:
        ready, idle, display, timer = self.enable_idle_rotation()
        idle.return_value = 20
        self.state.start_qq_rotation(self.ENTRY, loop=True)
        timer.assert_called_once_with(self.clock.return_value + 280)
        idle_timer = self.state._native_wake_timer
        self.assertFalse(self.launched_slots())
        ready.return_value = False
        self.tick_after(280)
        idle_timer.close.assert_called_once()
        self.assertIn("解锁", self.state.rotation_summary)
        self.assertFalse(self.launched_slots())
        ready.return_value = True
        idle.return_value = 600
        display.return_value = True
        self.tick_after(3)
        self.assertIn("演示", self.state.rotation_summary)
        self.assertFalse(self.launched_slots())
        display.return_value = False
        self.game_running.return_value = True
        self.tick_after(10)
        self.assertIn("游戏退出", self.state.rotation_summary)
        self.assertFalse(self.launched_slots())
        self.game_running.return_value = False
        self.tick_after(15)
        self.assertEqual(self.launched_slots(), [1])
        self.assertIn("--native-sleep-between-visits", self.start.call_args.args[1])
        self.finish(ready_in=7200)
        self.finish(ready_in=3600)
        self.assertEqual(self.launched_slots(), [1, 2])
        timer.assert_called_with(self.clock.return_value + 3600)
        deadline_timer = self.state._native_wake_timer
        self.tick_after(3605)  # Windows resumes after this slot's deadline.
        deadline_timer.close.assert_called_once()
        self.assertEqual(self.launched_slots(), [1, 2, 2])
        self.finish(ready_in=900)
        final_timer = self.state._native_wake_timer
        self.state.stop_maa_task()
        final_timer.close.assert_called_once()
        self.tick_after(7200)
        self.assertFalse(self.state.is_running)
        self.assertEqual(self.launched_slots(), [1, 2, 2])

    def test_desktop_change_before_launch_keeps_the_pending_account(self) -> None:
        self.enable_idle_rotation()
        self.state.start_qq_rotation(self.ENTRY, loop=True)
        for _ in range(7):
            self.finish(AccountRunExit.DESKTOP_UNAVAILABLE)
            self.assertIsNone(self.state._runner_proc)
            self.assertEqual(self.state._rotation_schedule.next_account(), (1, 0))
            self.tick_after(3)
        self.assertEqual(set(self.launched_slots()), {1})
        self.finish()
        self.assertEqual(self.launched_slots()[-1], 2)

    def test_background_five_accounts_run_while_busy_then_wait_for_unlock(self) -> None:
        ready, idle, display, timer = self.enable_idle_rotation()
        self.state.save_gui_settings({"native_background": True})
        self.state.set_qq_account_count(5)
        idle.return_value = 0
        display.return_value = True
        self.state.start_qq_rotation(self.ENTRY, loop=True)
        for slot in range(1, 6):
            self.assertIn("--native-background", self.start.call_args.args[1])
            self.finish(ready_in=100 * slot)
        self.assertEqual(self.launched_slots(), [1, 2, 3, 4, 5])
        timer.assert_called_once_with(self.clock.return_value + 100)
        ready.return_value = False
        self.tick_after(100)
        self.assertIn("解锁", self.state.rotation_summary)
        ready.return_value = True
        self.game_running.return_value = True
        self.tick_after(3)
        self.assertIn("游戏退出", self.state.rotation_summary)
        self.game_running.return_value = False
        self.tick_after(15)
        self.assertEqual(self.launched_slots(), [1, 2, 3, 4, 5, 1])
        idle.assert_not_called()
        display.assert_not_called()

    def test_background_single_run_requires_binding_and_never_routes_cloud(self) -> None:
        self.state.save_gui_settings({"controller": "native", "native_background": True})
        self.state.set_qq_account_count(1)
        self.state.start_maa_task(self.ENTRY, "收菜")
        self.state.start_maa_task(self.ENTRY, "仅识别", dry_run=True)
        self.start.assert_not_called()
        with patch("agent.native_launcher.load_native_profile"):
            self.state.start_maa_task(self.ENTRY, "收菜")
        self.assertIn("--native-background", self.start.call_args.args[1])
        self.assertNotIn("--native-foreground-entry", self.start.call_args.args[1])
        self.assertNotIn("--native-sleep-between-visits", self.start.call_args.args[1])
        self.finish(ready_in=None)
        self.state.save_gui_settings({"controller": "cloud"})
        self.state.start_qq_rotation(self.ENTRY, loop=True)
        self.assertNotIn("--native-background", self.start.call_args.args[1])

    def test_foreground_entry_option_reaches_every_slot_in_single_pass(self) -> None:
        self.state.save_gui_settings({"controller": "native", "native_background": True, "native_foreground_entry": True})
        self.state.set_qq_account_count(5)
        with patch("agent.native_launcher.validate_native_profiles"):
            self.state.start_qq_rotation(self.ENTRY)
        for slot in range(1, 6):
            args = self.start.call_args.args[1]
            self.assertEqual(args[args.index("--account-slot") + 1], str(slot))
            self.assertIn("--native-background", args)
            self.assertIn("--native-foreground-entry", args)
            self.assertNotIn("--rotation-loop-step", args)
            self.finish(ready_in=None)
        self.assertFalse(self.state.is_running)

    def test_stop_releases_foreground_before_finishing_native_batch(self) -> None:
        self.state.save_gui_settings({"controller": "native", "native_background": True, "native_foreground_entry": True})
        with patch("agent.native_launcher.validate_native_profiles"):
            self.state.start_qq_rotation(self.ENTRY)
        self.assertTrue(self.state.foreground_entry_running)
        with (patch.object(QProcess, "write") as write, patch.object(QProcess, "closeWriteChannel") as close,
              patch.object(QProcess, "terminate") as terminate, patch.object(gui.QTimer, "singleShot") as later):
            self.state.stop_maa_task()
        write.assert_called_once_with(b"STOP\n")
        close.assert_called_once()
        terminate.assert_not_called()
        self.assertGreaterEqual(later.call_args.args[0], 10000)
        self.finish(AccountRunExit.UNSAFE_TO_SWITCH, ready_in=None)
        self.assertEqual(self.launched_slots(), [1])
        self.assertFalse(self.state.foreground_entry_running)

    def test_current_slot_loop_forwards_foreground_entry_each_visit(self) -> None:
        self.enable_idle_rotation()
        self.state.save_gui_settings({
            "native_background": True, "native_foreground_entry": True, "native_sleep_between_visits": False,
        })
        self.state.select_qq_account(2)
        with patch("agent.native_launcher.load_native_profile"):
            self.state.start_maa_task("BlackSiteCraftLoopEntry", "当前账号无人值守循环")
        self.finish(ready_in=60)
        self.tick_after(60)
        self.assertEqual(self.launched_slots(), [2, 2])
        for call in self.start.call_args_list:
            args = call.args[1]
            self.assertIn("--native-foreground-entry", args)
            self.assertIn("--native-background", args)
            self.assertIn("--rotation-loop-step", args)

    def test_saved_foreground_entry_preference_only_applies_to_native_background(self) -> None:
        self.assertFalse(self.state.gui_settings["native_foreground_entry"])
        self.state.save_gui_settings({"controller": "native", "native_background": False, "native_foreground_entry": True})
        with patch("agent.native_launcher.validate_native_profiles"):
            self.state.start_qq_rotation(self.ENTRY)
        self.assertNotIn("--native-foreground-entry", self.start.call_args.args[1])
        self.finish(ready_in=None)
        self.state.save_gui_settings({"controller": "cloud", "native_background": True})
        self.state.start_qq_rotation(self.ENTRY)
        self.assertFalse(self.state.native_background)
        self.assertNotIn("--native-foreground-entry", self.start.call_args.args[1])

    def test_probe_runs_without_a_binding_or_a_craft_task(self) -> None:
        self.state.save_gui_settings({"controller": "native"})
        self.state.start_native_background_probe()
        self.assertEqual(self.start.call_args.args[1][-2:], ["-m", "agent.native_background_probe"])
        self.assertFalse(self.state.rotation_running)
        self.state.start_native_background_probe()
        self.start.assert_called_once()

    def test_native_launch_probe_tests_only_the_selected_slot(self) -> None:
        self.state.start_native_launch_probe()
        self.start.assert_not_called()
        self.state.save_gui_settings({"controller": "native", "native_background": True})
        self.state.set_qq_account_count(3)
        self.state.select_qq_account(3)
        self.state.start_native_launch_probe()
        self.start.assert_not_called()
        self.assertIn("账号 3 · WeGame 请点「自动绑定已登录的 QQ」", self.state.rotation_summary)
        from agent.native_launcher import native_profile_dir

        profile_dir = native_profile_dir(3, self.root)
        profile_dir.mkdir(parents=True)
        (profile_dir / "profile.json").write_text("{}", encoding="utf-8")
        self.state.start_native_launch_probe()
        self.state.start_native_launch_probe()
        self.start.assert_called_once()
        self.assertEqual(self.start.call_args.args[1][3:], ["-m", "agent.native_launch_probe",
                                                            "--account-slot", "3", "--background"])
        self.assertFalse(self.state.rotation_running)
        self.assertTrue(self.state.foreground_entry_running)
        self.finish(ready_in=None)
        self.assertEqual(self.state.rotation_summary, "账号 3 · 游戏窗口已打开")
        self.state.save_gui_settings({"native_background": False})
        self.state.start_native_launch_probe()
        self.assertNotIn("--background", self.start.call_args.args[1])
        self.output.return_value = "[启动测试] 账号 3 启动失败：当前窗口需要管理员权限\n".encode()
        self.finish(AccountRunExit.FAILED, ready_in=None)
        self.assertEqual(self.state.rotation_summary, "账号 3 · 启动失败。当前窗口需要管理员权限")
        self.output.return_value = b""
        self.state.start_native_launch_probe()
        self.finish(AccountRunExit.FAILED, ready_in=None)
        self.assertNotIn("管理员权限", self.state.rotation_summary)

    def test_wegame_auto_bind_reports_progress_and_uses_enabled_count(self):
        self.state.start_wegame_auto_bind()
        self.start.assert_not_called()
        self.state.save_gui_settings({"controller": "native"})
        self.state.set_qq_account_count(3)
        self.state.select_qq_account(2)
        self.state.start_wegame_auto_bind()
        self.state.start_wegame_auto_bind()
        self.start.assert_called_once()
        self.assertEqual(self.start.call_args.args[1][3:], ["-m", "agent.wegame_auto_bind", "--count", "3"])
        self.assertTrue(self.state.foreground_entry_running)
        self.assertFalse(self.state.rotation_running)
        self.state._handle_runner_log("[自动绑定] 正在绑定账号 2/3")
        self.assertEqual(self.state.rotation_summary, "正在绑定账号 2/3")
        self.output.return_value = "[自动绑定] 已完成 3 个账号的绑定。\n".encode()
        self.finish(ready_in=None)
        self.assertEqual(self.state.rotation_summary, "已完成 3 个账号的绑定。")
        self.assertFalse(self.state.is_running)

    def test_wegame_auto_bind_shows_failure_reason_and_handles_stop(self):
        self.state.save_gui_settings({"controller": "native"})
        self.state.set_qq_account_count(1)
        self.state.start_wegame_auto_bind()
        self.assertEqual(self.start.call_args.args[1][-2:], ["--count", "1"])
        self.output.return_value = "[自动绑定] 失败：可见快捷登录账号数量与启用数量不一致。\n".encode()
        self.finish(AccountRunExit.FAILED, ready_in=None)
        self.assertIn("数量与启用数量不一致", self.state.rotation_summary)
        self.output.return_value = b""
        self.state.set_qq_account_count(5)
        self.state.start_wegame_auto_bind()
        self.assertEqual(self.start.call_args.args[1][-2:], ["--count", "5"])
        with patch.object(QProcess, "write") as cancel, patch.object(QProcess, "closeWriteChannel"):
            self.state.stop_maa_task()
            cancel.assert_called_once_with(gui.STOP_COMMAND)
        self.finish(ready_in=None)
        self.assertEqual(self.state.rotation_summary, "已停止自动绑定")

    def test_stop_after_binding_saved_shows_the_committed_success(self):
        self.state.save_gui_settings({"controller": "native"})
        self.state.set_qq_account_count(3)
        self.state.start_wegame_auto_bind()
        with patch.object(QProcess, "write"), patch.object(QProcess, "closeWriteChannel"):
            self.state.stop_maa_task()
        self.output.return_value = "[自动绑定] 已完成 3 个账号的绑定。\n".encode()
        self.finish(ready_in=None)
        self.assertEqual(self.state.rotation_summary, "已完成 3 个账号的绑定。")
        self.assertEqual(self.state.qq_account_count, 3)
        self.assertFalse(self.state.is_running)

    def test_unsupported_wake_still_runs_after_manual_resume(self) -> None:
        _, _, _, timer = self.enable_idle_rotation()
        timer.side_effect = OSError("wake timers unavailable")
        self.state.start_qq_rotation(self.ENTRY, loop=True)
        self.finish(ready_in=1000)
        self.finish(ready_in=300)
        self.assertIn("自行唤醒", self.state.rotation_summary)
        self.tick_after(299)
        self.assertEqual(self.launched_slots(), [1, 2])
        self.tick_after(501)
        self.assertEqual(self.launched_slots(), [1, 2, 2])

    def test_idle_option_is_limited_to_bound_native_loops(self) -> None:
        ready, _, _, timer = self.enable_idle_rotation()
        self.state.set_qq_account_count(1)
        self.state.start_maa_task("BlackSiteCraftLoopEntry", "当前账号无人值守循环")
        self.start.assert_not_called()  # Missing binding must not fall back to an attached foreground game.
        self.state.start_qq_rotation(self.ENTRY)
        self.assertNotIn("--native-sleep-between-visits", self.start.call_args.args[1])
        self.finish()
        self.state.save_gui_settings({"controller": "cloud"})
        self.state.start_qq_rotation(self.ENTRY, loop=True)
        self.assertNotIn("--native-sleep-between-visits", self.start.call_args.args[1])
        ready.assert_not_called()
        timer.assert_not_called()

    def test_native_loop_runs_one_or_five_profiles_without_cloud_cleanup(self) -> None:
        self.state.save_gui_settings({"controller": "native"})
        with (
            patch("agent.native_launcher.validate_native_profiles") as validate,
            patch.object(self.state, "_close_other_profiles") as close_cloud,
            patch.object(gui, "_find_preview_hwnd") as find_cloud,
            patch.object(self.state, "_launch_shell_worker") as launch_cloud,
        ):
            self.state.launch_cloud_shell()
            for count in (1, 5):
                with self.subTest(count=count):
                    self.start.reset_mock()
                    self.state.set_qq_account_count(count)
                    self.state.start_qq_rotation(self.ENTRY, loop=True)
                    validate.assert_called_with(count, root=self.root)
                    for slot in range(1, count + 1):
                        self.finish(ready_in=10 if slot == count else 60)
                    self.assertEqual(self.launched_slots(), list(range(1, count + 1)))
                    self.assertIsNone(self.state._runner_proc)
                    self.tick_after(10)
                    self.assertEqual(self.launched_slots()[-1], count)
                    for call in self.start.call_args_list:
                        args = call.args[1]
                        self.assertEqual(args[args.index("--controller") + 1], "native")
                        self.assertIn("--rotation-loop-step", args)
                    self.state.stop_maa_task()
                    self.finish()
                    self.assertFalse(self.state.is_running)
            find_cloud.assert_not_called()
            close_cloud.assert_not_called()
            launch_cloud.assert_not_called()

    def test_native_current_account_loop_keeps_selected_slot(self) -> None:
        self.state.save_gui_settings({"controller": "native"})
        self.state.set_qq_account_count(5)
        self.state.select_qq_account(4)
        with (
            patch("agent.native_launcher.validate_native_profiles") as validate_all,
            patch("agent.native_launcher.load_native_profile") as load_one,
        ):
            self.state.start_maa_task("BlackSiteCraftLoopEntry", "当前账号循环")
        load_one.assert_called_once_with(4, root=self.root)
        validate_all.assert_not_called()
        self.finish(ready_in=30)
        self.tick_after(30)
        self.assertEqual(self.launched_slots(), [4, 4])
        for call in self.start.call_args_list:
            args = call.args[1]
            self.assertEqual(args[args.index("--controller") + 1], "native")
            self.assertNotIn("--rotation-peer-due-at", args)
        self.finish(AccountRunExit.UNSAFE_TO_SWITCH)
        self.assertFalse(self.state.is_running)
        self.assertIn("账号 4", self.state.rotation_summary)
        self.assertNotIn("未运行账号", self.state.rotation_summary)

    def test_stopping_selected_native_slot_before_result_lists_only_that_slot(self) -> None:
        self.state.save_gui_settings({"controller": "native"})
        self.state.set_qq_account_count(5)
        self.state.select_qq_account(3)
        with patch("agent.native_launcher.load_native_profile"):
            self.state.start_maa_task("BlackSiteCraftLoopEntry", "当前账号循环")
        self.state.stop_maa_task()
        self.finish()
        self.assertFalse(self.state.is_running)
        self.assertEqual(self.state.rotation_summary, "轮换已停止 · 未运行账号 3")

    def test_native_loop_requires_all_calibrations_before_any_launch(self) -> None:
        self.state.save_gui_settings({"controller": "native"})
        self.state.set_qq_account_count(5)
        notices = []
        self.state.toast_requested.connect(lambda _level, title, message: notices.append((title, message)))
        with patch("agent.native_launcher.validate_native_profiles", side_effect=FileNotFoundError("账号 5 缺少配置")) as validate:
            self.state.start_qq_rotation(self.ENTRY, loop=True)
        validate.assert_called_once_with(5, root=self.root)
        self.assertIn(("请先绑定本地账号", "账号 5 缺少配置"), notices)
        self.start.assert_not_called()
        self.tick_after(86400)
        self.start.assert_not_called()
        self.assertFalse(self.state.is_running)

    def test_all_enabled_counts_run_a_fair_first_pass_and_tied_deadlines(self) -> None:
        for count in range(2, 6):
            with self.subTest(count=count):
                self.start.reset_mock()
                self.state.set_qq_account_count(count)
                self.state.start_qq_rotation(self.ENTRY, loop=True)
                slots = list(range(1, count + 1))
                for _ in slots:
                    self.finish(ready_in=60)
                self.assertEqual(self.launched_slots(), slots)
                self.assertIsNone(self.state._runner_proc)

                self.tick_after(60)
                for _ in slots:
                    # A slot becoming ready immediately must still yield to its waiting peers.
                    self.finish(ready_in=0)
                self.assertEqual(self.launched_slots(), slots + slots + [1])
                self.state.stop_maa_task()
                self.finish()
                self.tick_after(120)
                self.assertEqual(self.launched_slots(), slots + slots + [1])
                self.assertFalse(self.state.is_running)

    def test_fifth_slot_recovers_while_login_and_verification_slots_stay_suspended(self) -> None:
        now = self.clock.return_value
        self.state.set_qq_account_count(5)
        self.state.start_qq_rotation(self.ENTRY, loop=True)
        self.finish(ready_in=100)
        self.finish(ready_in=200)
        self.finish(AccountRunExit.NEEDS_LOGIN)
        self.finish(AccountRunExit.NEEDS_SECURITY_VERIFICATION)
        self.finish(AccountRunExit.FAILED)

        self.tick_after(3)
        self.assertEqual(self.launched_slots(), [1, 2, 3, 4, 5, 5])
        args = self.start.call_args.args[1]
        self.assertEqual(float(args[args.index("--rotation-peer-due-at") + 1]), now + 100)
        self.finish(AccountRunExit.PARTIAL, ready_in=97, nav_retries=2)
        self.tick_after(97)
        self.finish(ready_in=1000)
        self.assertEqual(self.launched_slots(), [1, 2, 3, 4, 5, 5, 1, 5])
        args = self.start.call_args.args[1]
        self.assertEqual(args[args.index("--rotation-loop-step") + 1], "2")
        self.assertEqual(float(args[args.index("--rotation-peer-due-at") + 1]), now + 200)
        self.finish(AccountRunExit.UNSAFE_TO_SWITCH)
        self.tick_after(86400)
        self.assertEqual(self.launched_slots(), [1, 2, 3, 4, 5, 5, 1, 5])
        self.assertFalse(self.state.is_running)

    def test_missing_slots_take_queue_snapshot_before_first_slot_consumes_a_recipe(self) -> None:
        # A restored five-slot setting can predate the creation of the individual profiles.
        self.state.save_gui_settings({"qq_account_count": 5})
        first_config = self.account(1).user_config
        first_config.write_text("tech:\n  - [first-recipe, 2]\n", encoding="utf-8")
        existing_config = self.account(2).ensure_user_config()
        existing_config.write_text("tech:\n  - [custom-recipe, 7]\n", encoding="utf-8")
        for slot in (3, 4, 5):
            self.assertFalse(self.account(slot).user_config.exists())

        self.state.start_qq_rotation(self.ENTRY, loop=True)
        self.assertEqual(self.launched_slots(), [1])
        consume_queue_item("tech", first_config)
        self.assertEqual(load_user_config(first_config)["tech"], [["first-recipe", 1]])
        self.assertEqual(load_user_config(existing_config)["tech"], [["custom-recipe", 7]])
        for slot in (3, 4, 5):
            self.assertEqual(load_user_config(self.account(slot).user_config)["tech"], [["first-recipe", 2]])

    def test_revisits_only_due_slots_and_runs_one_process_at_a_time(self) -> None:
        self.state.start_qq_rotation(self.ENTRY, loop=True)
        self.finish(ready_in=7200, nav_retries=1)
        self.finish(ready_in=3600, nav_retries=2)
        self.assertEqual(self.launched_slots(), [1, 2])
        self.assertTrue(self.state.is_running)
        self.assertTrue(self.state.rotation_running)
        self.assertTrue(self.state.can_stop_task)
        self.assertIsNone(self.state._runner_proc)

        self.state.start_qq_rotation(self.ENTRY, loop=True)
        self.state.start_maa_task("BlackSiteCraftLoopEntry", "单账号循环")
        self.state.set_qq_account_count(5)
        self.tick_after(1)
        self.assertEqual(self.state.qq_account_count, 2)
        self.assertEqual(self.launched_slots(), [1, 2])
        self.tick_after(3600)
        self.assertEqual(self.launched_slots(), [1, 2, 2])
        self.tick_after(3600)
        self.assertEqual(self.launched_slots(), [1, 2, 2])
        self.finish()
        self.assertEqual(self.launched_slots(), [1, 2, 2, 1])
        retry_counts = []
        for call in self.start.call_args_list:
            args = call.args[1]
            retry_counts.append(int(args[args.index("--rotation-loop-step") + 1]))
        self.assertEqual(retry_counts, [0, 0, 2, 1])

    def test_stop_while_waiting_cancels_wakeup_and_allows_fresh_start(self) -> None:
        self.state.start_qq_rotation(self.ENTRY, loop=True)
        self.finish()
        self.finish()
        self.state.stop_maa_task()
        self.assertFalse(self.state.is_running)
        self.assertFalse(self.state.rotation_running)
        self.assertFalse(self.state.can_stop_task)
        self.tick_after(86400)
        self.assertEqual(self.launched_slots(), [1, 2])
        self.state.start_qq_rotation(self.ENTRY, loop=True)
        self.assertEqual(self.launched_slots(), [1, 2, 1])

    def test_login_and_verification_suspend_only_affected_accounts(self) -> None:
        self.state.start_qq_rotation(self.ENTRY, loop=True)
        self.finish(AccountRunExit.NEEDS_LOGIN)
        self.finish()
        self.tick_after(3600)
        self.assertEqual(self.launched_slots(), [1, 2, 2])
        self.finish(AccountRunExit.NEEDS_SECURITY_VERIFICATION)
        self.assertFalse(self.state.is_running)
        self.tick_after(86400)
        self.assertEqual(self.launched_slots(), [1, 2, 2])

    def test_unconfirmed_shell_exit_stops_every_account(self) -> None:
        self.state.start_qq_rotation(self.ENTRY, loop=True)
        with patch.object(self.state, "_refresh_account_snapshot", side_effect=OSError("snapshot unavailable")):
            self.finish(AccountRunExit.UNSAFE_TO_SWITCH)
        self.tick_after(86400)
        self.assertFalse(self.state.is_running)
        self.assertEqual(self.launched_slots(), [1])

    def test_invalid_keepalive_in_fifth_slot_leaves_loop_stoppable_and_restartable(self) -> None:
        self.state.set_qq_account_count(5)
        self.account(5).user_config.write_text("cloud_keepalive_interval: .inf\n", encoding="utf-8")
        self.state.start_qq_rotation(self.ENTRY, loop=True)
        for _ in range(4):
            self.finish()
        self.assertFalse(self.state.is_running)
        self.tick_after(86400)
        self.assertEqual(self.launched_slots(), [1, 2, 3, 4])
        self.account(5).user_config.write_text("{}\n", encoding="utf-8")
        self.state.start_qq_rotation(self.ENTRY, loop=True)
        self.assertEqual(self.launched_slots(), [1, 2, 3, 4, 1])

    def test_runner_crash_stops_even_if_other_accounts_are_due(self) -> None:
        self.state.start_qq_rotation(self.ENTRY, loop=True)
        self.state._runner_proc.finished.emit(0, QProcess.ExitStatus.CrashExit)
        self.tick_after(86400)
        self.assertFalse(self.state.is_running)
        self.assertEqual(self.launched_slots(), [1])

    def test_missing_report_retries_later_without_reusing_previous_slot_plan(self) -> None:
        self.state.start_qq_rotation(self.ENTRY, loop=True)
        self.finish(ready_in=86400)
        self.finish(ready_in=None)
        self.tick_after(1)
        self.assertTrue(self.state.is_running)
        self.assertEqual(self.launched_slots(), [1, 2])
        self.tick_after(43200)
        self.assertEqual(self.launched_slots(), [1, 2, 2])

    def test_existing_rotation_finishes_after_one_pass(self) -> None:
        self.state.start_qq_rotation(self.ENTRY)
        self.finish()
        self.finish()
        self.tick_after(86400)
        self.assertFalse(self.state.is_running)
        self.assertEqual(self.launched_slots(), [1, 2])
        for call in self.start.call_args_list:
            self.assertNotIn("--rotation-loop-step", call.args[1])


if __name__ == "__main__":
    unittest.main()
