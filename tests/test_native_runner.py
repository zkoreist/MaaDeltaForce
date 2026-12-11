from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

import maa_runner
from agent import native_background_controller, native_client, native_launcher, native_power
from agent.accounts import AccountPaths, AccountRunExit, ROTATION_PLAN_PREFIX
from agent.actions import BlackSiteCraftOrchestrator, NativeBackgroundResponseError, NativeSessionDisplacedError


class NativeRunnerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        account_paths = partial(AccountPaths, project_root=self.root)
        account_paths(1).user_config.write_text("{}\n", encoding="utf-8")
        self.profile = SimpleNamespace(uid="12345678901234567890", steps=())
        self.bound = Mock(hwnd=42)
        self.read_uid = Mock(return_value=self.profile.uid)
        self.run_cycle = Mock(return_value=([1200], set(), set()))
        actions = {}
        resource = Mock(node_list=[])
        resource.register_custom_action.side_effect = actions.__setitem__
        self.tasker = Mock()
        self.tasker.post_task.side_effect = lambda entry, override: self.execute(actions, entry, override)
        self.controller = Mock()
        self.enterContext(patch.multiple(
            maa_runner, PROJECT_ROOT=self.root, AccountPaths=account_paths, Toolkit=Mock(),
            Resource=Mock(return_value=resource), Tasker=Mock(return_value=self.tasker), Win32Controller=self.controller,
        ))
        self.enterContext(patch.multiple(
            native_client, NativeClient=Mock(return_value=self.bound),
            exclusive_native_rotation=Mock(side_effect=nullcontext),
        ))
        self.load = self.enterContext(patch.object(native_launcher, "load_native_profile", return_value=self.profile))
        self.launch = self.enterContext(patch.object(native_launcher, "launch_native_profile", return_value=42))
        self.enterContext(patch.object(native_client.win32ts, "ProcessIdToSessionId", return_value=4))
        self.processes = self.enterContext(patch.object(
            native_client.win32ts, "WTSEnumerateProcesses",
            return_value=[(4, 1000, "wegame.exe", None), (3, 2000, "DeltaForceClient.exe", None)],
        ))
        self.enterContext(patch.object(maa_runner.signal, "signal"))
        self.enterContext(patch.object(maa_runner.time, "sleep"))
        self.enterContext(patch.object(maa_runner.time, "time", return_value=2000000000))
        forbidden = Mock(side_effect=AssertionError("cloud or unbound window lookup in local rotation"))
        self.enterContext(patch.multiple(
            maa_runner, _launch_cloud_shell_process=forbidden, _account_cloud_window=forbidden,
            _finish_account_task=forbidden, close_cloud_shell_windows=forbidden, find_target_hwnd=forbidden,
        ))
        self.enterContext(patch.object(BlackSiteCraftOrchestrator, "_exit_cloud_game_for_wait", forbidden))

    def execute(self, actions, entry, override):
        action = actions["BlackSiteCraftOrchestrator"]
        self.assertEqual(action.account.slot, 5)
        self.assertEqual(action.native_uid, self.profile.uid)
        self.assertNotIn(self.profile.uid, json.dumps(override))
        params = override[entry]["custom_action_param"]
        self.assertTrue(params["native_rotation"])
        self.assertEqual(params["rotation_peer_due_at"], 0)
        self.assertEqual(params["rotation_nav_retries"], 2)
        self.assertFalse(override["ExitCloudGameEntry"]["enabled"])
        action._grab_image = Mock(return_value=object())
        action._read_native_uid = self.read_uid
        action._run_one_cycle = self.run_cycle
        action._check_security_verify = Mock(return_value=None)
        ctx = Mock()
        ctx.tasker.stopping = False
        result = action.run(ctx, SimpleNamespace(custom_action_param=json.dumps(params)))
        return SimpleNamespace(status=SimpleNamespace(done=True), succeeded=result.success)

    def invoke(self, *extra_args):
        args = ["maa_runner.py", "--controller", "native", "--account-slot", "5", "--finish-and-close",
                "--rotation-loop-step", "2", "--rotation-peer-due-at", "0"]
        with patch.object(sys, "argv", [*args, *extra_args]), redirect_stdout(io.StringIO()) as output:
            status = maa_runner.main()
        return status, output.getvalue()

    def test_idle_visit_yields_before_launch_and_holds_no_power_request_if_user_returned(self):
        with patch.object(native_power, "visit_can_start", return_value=False), patch.object(native_power, "keep_awake_for_visit") as awake:
            status, output = self.invoke("--rotation-loop-step", "0", "--native-sleep-between-visits")
        self.assertEqual(status, AccountRunExit.DESKTOP_UNAVAILABLE)
        self.assertNotIn(ROTATION_PLAN_PREFIX, output)
        awake.assert_not_called()
        self.launch.assert_not_called()

    def test_idle_visit_holds_power_request_through_launch_and_confirmed_shutdown(self):
        order = []

        @contextmanager
        def keep_awake():
            order.append("awake")
            try:
                yield
            finally:
                order.append("release")

        def start(profile, game_window, *, shared_desktop):
            self.assertTrue(shared_desktop)
            order.append("launch")
            return 42

        self.launch.side_effect = start
        self.bound.finish.side_effect = lambda tasker, shared_desktop: order.append("close" if shared_desktop else "unsafe")
        with patch.object(native_power, "visit_can_start", return_value=True), patch.object(native_power, "keep_awake_for_visit", keep_awake):
            status, output = self.invoke("--native-sleep-between-visits")
        self.assertEqual(status, AccountRunExit.FINISHED)
        self.assertIn(ROTATION_PLAN_PREFIX, output)
        self.assertEqual(order, ["awake", "launch", "close", "release"])
        self.bound.wait_for_foreground.assert_called_once()

    def test_user_game_defers_idle_visit_without_consuming_the_account(self):
        self.processes.return_value = [(4, 2345, "DeltaForceClient.exe", None)]
        with patch.object(native_power, "keep_awake_for_visit") as awake:
            status, output = self.invoke("--native-sleep-between-visits")
        self.assertEqual(status, AccountRunExit.DESKTOP_UNAVAILABLE)
        self.assertNotIn(ROTATION_PLAN_PREFIX, output)
        self.launch.assert_not_called()
        awake.assert_not_called()

    def test_user_switch_during_running_job_stops_inputs_without_closing_game_or_rescheduling(self):
        self.tasker.post_task.side_effect = None
        self.tasker.post_task.return_value = SimpleNamespace(status=SimpleNamespace(done=False, running=True, pending=False))
        self.bound.require_foreground.side_effect = [None, RuntimeError("其他应用在前台")]
        with patch.object(native_power, "visit_can_start", return_value=True), patch.object(native_power, "keep_awake_for_visit", nullcontext):
            status, output = self.invoke("--native-sleep-between-visits")
        self.assertEqual(status, AccountRunExit.UNSAFE_TO_SWITCH)
        self.assertNotIn(ROTATION_PLAN_PREFIX, output)
        self.assertIn("其他应用在前台", output)
        self.tasker.post_stop.assert_called_once()
        self.bound.finish.assert_not_called()
        self.bound.release.assert_called_once()

    def test_idle_flag_requires_managed_native_loop(self):
        for args in ([], ["--controller", "native", "--finish-and-close"],
                     ["--controller", "cloud", "--finish-and-close", "--rotation-loop-step", "0"]):
            with (self.subTest(args=args), patch.object(sys, "argv", ["runner", *args, "--native-sleep-between-visits"]),
                  redirect_stderr(io.StringIO()), self.assertRaises(SystemExit)):
                maa_runner.main()

    def test_background_visit_with_sleep_runs_while_user_is_busy(self):
        forbidden = Mock(side_effect=AssertionError("后台模式访问了用户活动或全屏状态"))
        with (patch.object(native_power, "desktop_ready", return_value=True),
              patch.object(native_power, "visit_can_start", forbidden),
              patch.object(native_power, "keep_awake_for_visit", nullcontext),
              patch.object(native_background_controller, "NativeBackgroundController") as background):
            status, output = self.invoke("--native-background", "--native-sleep-between-visits")
        self.assertEqual(status, AccountRunExit.FINISHED, output)
        self.assertIn(ROTATION_PLAN_PREFIX, output)
        self.assertTrue(self.tasker.post_task.call_args.args[1]["BlackSiteAutoCraftEntry"]["custom_action_param"]["native_background"])
        focus = self.launch.call_args.kwargs["focus"]
        self.launch.assert_called_once_with(self.profile, native_client.game_window, background=True, focus=focus)
        self.bound.wait_for_background.assert_called_once_with(focus)
        self.bound.fit_background_window.assert_called_once_with(ANY, cancelled=ANY)
        self.bound.finish.assert_called_once_with(self.tasker, background=True)
        background.assert_called_once_with(self.bound)
        self.bound.require_foreground.assert_not_called()
        self.bound.wait_for_foreground.assert_not_called()
        self.controller.assert_not_called()
        forbidden.assert_not_called()

    def test_background_visit_defers_on_lock_and_preserves_slot(self):
        with patch.object(native_power, "desktop_ready", return_value=False):
            status, output = self.invoke("--native-background")
        self.assertEqual(status, AccountRunExit.DESKTOP_UNAVAILABLE)
        self.assertNotIn(ROTATION_PLAN_PREFIX, output)
        self.launch.assert_not_called()

    def test_foreground_entry_waits_with_one_client_then_runs_background_craft(self):
        from agent.native_foreground_entry import ForegroundEntryBusy

        with (patch.object(native_power, "desktop_ready", return_value=True),
              patch.object(native_power, "can_borrow_foreground", side_effect=[False, True]),
              patch("agent.native_foreground_entry.enter_native_craft_overview",
                    side_effect=[ForegroundEntryBusy(), None]) as enter,
              patch.object(native_background_controller, "NativeBackgroundController") as background):
            status, output = self.invoke("--native-background", "--native-foreground-entry")
        self.assertEqual(status, AccountRunExit.FINISHED, output)
        self.launch.assert_called_once()
        self.assertEqual(enter.call_count, 2)
        self.assertIs(enter.call_args.args[0], self.bound)
        before, after = enter.call_args_list
        self.assertIs(before.kwargs["attempted_background"], after.kwargs["attempted_background"])
        self.assertIs(before.kwargs["attempted_foreground"], after.kwargs["attempted_foreground"])
        self.assertIsNot(after.kwargs["attempted_background"], after.kwargs["attempted_foreground"])
        background.assert_called_once_with(self.bound)
        self.run_cycle.assert_called_once()

    def test_assisted_avatar_menu_waits_without_starting_game_or_consuming_slot(self):
        from agent.native_foreground_entry import ForegroundEntryBusy

        avatar, switch = Mock(wegame_avatar=True), Mock(wegame_avatar=False)
        self.profile.launcher = Path("WeGame.exe")
        self.profile.steps = (avatar, switch)

        def try_menu(profile, checked, *, background, focus, menu_fallback):
            self.assertTrue(background)
            return menu_fallback(avatar, switch, 75)

        self.launch.side_effect = try_menu
        with (patch.object(native_power, "desktop_ready", return_value=True),
              patch("agent.wegame_menu_worker.replay_menu_isolated", side_effect=ForegroundEntryBusy) as worker):
            status, output = self.invoke("--native-background", "--native-foreground-entry")
        self.assertEqual(status, AccountRunExit.DESKTOP_UNAVAILABLE, output)
        launcher, stopped, first, second, hwnd = worker.call_args.args
        self.assertEqual((launcher, first, second, hwnd), (self.profile.launcher, avatar, switch, 75))
        self.assertFalse(stopped())
        self.assertNotIn(ROTATION_PLAN_PREFIX, output)
        self.bound.wait_for_background.assert_not_called()

    def test_avatar_menu_needs_explicit_foreground_entry_permission(self):
        self.profile.steps = (Mock(wegame_avatar=True),)
        with (patch.object(native_power, "desktop_ready", return_value=True),
              patch.object(native_background_controller, "NativeBackgroundController")):
            status, output = self.invoke("--native-background")
        self.assertEqual(status, AccountRunExit.FINISHED, output)
        self.assertNotIn("menu_fallback", self.launch.call_args.kwargs)

    def test_interrupted_foreground_entry_preserves_client_and_slot(self):
        with (patch.object(native_power, "desktop_ready", return_value=True),
              patch("agent.native_foreground_entry.enter_native_craft_overview", side_effect=RuntimeError("用户切走")),
              patch.object(native_background_controller, "NativeBackgroundController") as background):
            status, output = self.invoke("--native-background", "--native-foreground-entry")
        self.assertEqual(status, AccountRunExit.UNSAFE_TO_SWITCH, output)
        self.assertNotIn(ROTATION_PLAN_PREFIX, output)
        self.bound.finish.assert_not_called()
        background.assert_not_called()

    def test_foreground_entry_requires_native_background(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.invoke("--native-foreground-entry")
        self.launch.assert_not_called()

    def test_gui_stop_while_waiting_for_foreground_preserves_queue_and_game(self):
        from agent.native_foreground_entry import ForegroundEntryBusy
        stop = Mock(return_value=False)
        def busy(*_, cancelled):
            self.assertFalse(cancelled())
            stop.return_value = True
            raise ForegroundEntryBusy()
        with (patch.object(maa_runner, "gui_stop_check", return_value=stop),
              patch.object(native_power, "desktop_ready", return_value=True),
              patch("agent.native_foreground_entry.enter_native_craft_overview", side_effect=busy)):
            status, output = self.invoke("--native-background", "--native-foreground-entry")
        self.assertEqual(status, AccountRunExit.UNSAFE_TO_SWITCH)
        self.assertNotIn(ROTATION_PLAN_PREFIX, output)
        self.tasker.post_task.assert_not_called()
        self.bound.finish.assert_not_called()

    def test_gui_stop_during_background_task_stops_maa_and_preserves_game(self):
        stop = Mock(return_value=False)
        def pending(*_):
            stop.return_value = True
            return Mock()
        self.tasker.post_task.side_effect = pending
        with (patch.object(maa_runner, "gui_stop_check", return_value=stop),
              patch.object(native_power, "desktop_ready", return_value=True),
              patch("agent.native_foreground_entry.enter_native_craft_overview"),
              patch.object(native_background_controller, "NativeBackgroundController")):
            status, output = self.invoke("--native-background", "--native-foreground-entry")
        self.assertEqual(status, AccountRunExit.UNSAFE_TO_SWITCH)
        self.assertNotIn(ROTATION_PLAN_PREFIX, output)
        self.tasker.post_stop.assert_called_once()
        self.bound.finish.assert_not_called()

    def test_unsupported_game_size_stops_before_craft_or_close(self):
        self.bound.fit_background_window.side_effect = RuntimeError("游戏未保持 16:9")
        with (patch.object(native_power, "desktop_ready", return_value=True),
              patch.object(native_background_controller, "NativeBackgroundController") as background):
            status, output = self.invoke("--native-background")
        self.assertEqual(status, AccountRunExit.UNSAFE_TO_SWITCH, output)
        self.assertNotIn(ROTATION_PLAN_PREFIX, output)
        background.assert_not_called()
        self.tasker.post_task.assert_not_called()
        self.bound.finish.assert_not_called()

    def test_unrequested_game_reported_by_launcher_is_not_resized_controlled_or_closed(self):
        self.launch.side_effect = RuntimeError("本轮尚未请求启动游戏，已出现游戏进程")
        with (patch.object(native_power, "desktop_ready", return_value=True),
              patch.object(native_background_controller, "NativeBackgroundController") as background):
            status, output = self.invoke("--native-background")
        self.assertEqual(status, AccountRunExit.UNSAFE_TO_SWITCH, output)
        native_client.NativeClient.assert_not_called()
        self.bound.fit_background_window.assert_not_called()
        background.assert_not_called()
        self.tasker.post_task.assert_not_called()
        self.bound.finish.assert_not_called()

    def test_background_running_job_stops_if_window_is_minimized(self):
        self.tasker.post_task.side_effect = None
        self.tasker.post_task.return_value = SimpleNamespace(status=SimpleNamespace(done=False, running=True, pending=False))
        self.bound.require_background.side_effect = [None, None, RuntimeError("游戏最小化")]
        with (patch.object(native_power, "desktop_ready", return_value=True),
              patch.object(native_background_controller, "NativeBackgroundController")):
            status, output = self.invoke("--native-background")
        self.assertEqual(status, AccountRunExit.UNSAFE_TO_SWITCH)
        self.assertIn("游戏最小化", output)
        self.assertNotIn(ROTATION_PLAN_PREFIX, output)
        self.tasker.post_stop.assert_called_once()
        self.bound.finish.assert_not_called()
        self.controller.assert_not_called()

    def test_unconfirmed_background_response_leaves_game_open_and_saves_no_plan(self):
        self.run_cycle.side_effect = NativeBackgroundResponseError("后台点击后页面未响应")
        with (patch.object(native_power, "desktop_ready", return_value=True),
              patch.object(native_background_controller, "NativeBackgroundController")):
            status, output = self.invoke("--native-background")
        self.assertEqual(status, AccountRunExit.UNSAFE_TO_SWITCH, output)
        self.assertNotIn(ROTATION_PLAN_PREFIX, output)
        self.assertIn("未响应", output)
        self.bound.finish.assert_not_called()

    def test_displaced_account_pauses_all_native_modes_without_closing_game_or_rescheduling(self):
        self.run_cycle.side_effect = NativeSessionDisplacedError("强制下线")
        with (patch.object(native_power, "desktop_ready", return_value=True),
              patch.object(native_background_controller, "NativeBackgroundController")):
            for args in ((), ("--native-background",)):
                with self.subTest(args=args):
                    status, output = self.invoke(*args)
                    self.assertEqual(status, AccountRunExit.UNSAFE_TO_SWITCH, output)
                    self.assertIn("强制下线", output)
                    self.assertNotIn(ROTATION_PLAN_PREFIX, output)
                    self.bound.finish.assert_not_called()

    def test_displacement_first_seen_at_shutdown_preserves_game(self):
        self.bound.exited.return_value = False
        self.bound.check_session_before_exit.side_effect = RuntimeError("强制下线")
        status, output = self.invoke()
        self.assertEqual(status, AccountRunExit.UNSAFE_TO_SWITCH, output)
        self.assertNotIn(ROTATION_PLAN_PREFIX, output)
        self.bound.finish.assert_not_called()

    def test_background_flag_only_valid_for_managed_native_visits(self):
        for args in ([], ["--controller", "native"], ["--env", "dev", "--controller", "native", "--finish-and-close"],
                     ["--controller", "cloud", "--finish-and-close"]):
            with (self.subTest(args=args), patch.object(sys, "argv", ["runner", *args, "--native-background"]),
                  redirect_stderr(io.StringIO()), self.assertRaises(SystemExit)):
                maa_runner.main()
        with (patch.object(sys, "argv", ["runner", "--controller", "native", "--finish-and-close", "--native-background"]),
              patch.object(maa_runner, "_run_task", return_value=AccountRunExit.FINISHED) as run):
            self.assertEqual(maa_runner.main(), AccountRunExit.FINISHED)
            self.assertIsNone(run.call_args.args[0].rotation_loop_step)

    def run_local(self):
        status, output = self.invoke()
        self.load.assert_called_once_with(5, root=self.root)
        self.launch.assert_called_once_with(self.profile, native_client.game_window)
        self.assertEqual(self.controller.call_args.kwargs["hWnd"], 42)
        self.assertEqual(self.controller.call_args.kwargs["mouse_method"], maa_runner.MaaWin32InputMethodEnum.Seize)
        self.assertEqual(self.controller.call_args.kwargs["screencap_method"], maa_runner.MaaWin32ScreencapMethodEnum.DXGI_DesktopDup_Window)
        self.bound.finish.assert_called_once_with(self.tasker)
        self.bound.release.assert_called_once_with()
        self.assertNotIn(self.profile.uid, output)
        plans = [json.loads(line[len(ROTATION_PLAN_PREFIX):]) for line in output.splitlines()
                 if line.startswith(ROTATION_PLAN_PREFIX)]
        return status, plans

    def test_successful_cycle_emits_its_next_visit_after_native_exit(self):
        status, plans = self.run_local()
        self.assertEqual(status, AccountRunExit.FINISHED)
        self.assertEqual(plans, [{"next_run_at": 2000001080, "nav_retries": 2}])
        self.run_cycle.assert_called_once()

    def test_wrong_identity_reports_intervention_without_crafting_or_plan(self):
        self.read_uid.return_value = self.profile.uid + "1"
        self.assertEqual(self.run_local(), (AccountRunExit.NEEDS_LOGIN, []))
        self.run_cycle.assert_not_called()

    def test_completed_craft_with_unconfirmed_exit_discards_the_plan(self):
        self.bound.finish.side_effect = RuntimeError("游戏仍在运行")
        self.assertEqual(self.run_local(), (AccountRunExit.UNSAFE_TO_SWITCH, []))
        self.run_cycle.assert_called_once()

    def test_existing_windowless_game_in_this_session_blocks_all_launcher_actions(self):
        for executable in ("DeltaForceClient-Win64-Shipping.EXE", "DeltaForceClient.exe"):
            with self.subTest(executable=executable):
                self.processes.return_value = [(4, 2000, executable, None)]
                status, output = self.invoke()
                self.assertEqual(status, AccountRunExit.UNSAFE_TO_SWITCH)
                self.assertIn("已有三角洲客户端进程", output)
                self.launch.assert_not_called()
                self.controller.assert_not_called()
                self.bound.finish.assert_not_called()


class NativeClientExitTests(unittest.TestCase):
    def setUp(self):
        self.game = object.__new__(native_client.NativeClient)
        self.game.hwnd = 42
        self.game.pid = 123
        self.game.process = Mock()
        self.game._foreground_lost = False
        self.game._launch_focus = None
        self.game._managed_client_size = None
        self.game.background_error = ""
        self.post = self.enterContext(patch.object(native_client.win32gui, "PostMessage"))
        self.window = self.enterContext(patch.object(native_client, "game_window", return_value=42))
        self.pid = self.enterContext(patch.object(native_client.win32process, "GetWindowThreadProcessId", return_value=(1, 123)))
        self.wait = self.enterContext(patch.object(native_client.win32event, "WaitForSingleObject",
                                                  return_value=native_client.win32event.WAIT_TIMEOUT))
        self.tasker = Mock()

    def test_background_guard_allows_other_foreground_process_and_latches_window_loss(self):
        with (patch.object(native_power, "desktop_ready", return_value=True),
              patch.object(native_client.win32gui, "IsWindow", return_value=True),
              patch.object(native_client.win32gui, "IsWindowVisible", return_value=True),
              patch.object(native_client.win32gui, "IsIconic", return_value=False) as iconic,
              patch.object(self.game, "_foreground_pid", return_value=456)):
            self.game.require_background()
            iconic.return_value = True
            with self.assertRaisesRegex(RuntimeError, "最小化"):
                self.game.require_background()
            iconic.return_value = False
            with self.assertRaisesRegex(RuntimeError, "最小化"):
                self.game.require_background()

    def test_game_regaining_foreground_latches_and_blocks_inputs_and_shutdown(self):
        for foreground in (self.game.pid, None):
            with (self.subTest(foreground=foreground), patch.object(self.game, "_background_window_error", return_value=""),
                  patch.object(self.game, "_foreground_pid", return_value=foreground) as active):
                self.game.background_error = ""
                controller = native_background_controller.NativeBackgroundController(self.game)
                self.assertFalse(controller.click_key(27))
                active.return_value = 456
                self.assertFalse(controller.click(10, 10))
                with self.assertRaisesRegex(RuntimeError, "前台"):
                    self.game.finish(self.tasker, background=True)
                self.post.assert_not_called()

    def test_startup_wait_yields_to_user_without_activating_or_posting_to_game(self):
        with (patch.object(self.game, "_foreground_pid", side_effect=[self.game.pid, 456, 456]),
              patch.object(self.game, "_background_window_error", return_value=""),
              patch.object(native_client.time, "sleep") as sleep):
            self.game.wait_for_background()
        sleep.assert_called_once()
        self.post.assert_not_called()

    def test_background_guard_rejects_recycled_hwnd_and_locked_desktop(self):
        for locked, expected in [(True, "锁定"), (False, "更换")]:
            with (self.subTest(locked=locked), patch.object(native_power, "desktop_ready", return_value=not locked),
                  patch.object(native_client.win32gui, "IsWindow", return_value=True)):
                self.game.background_error = ""
                self.pid.return_value = (1, 456)
                with self.assertRaisesRegex(RuntimeError, expected):
                    self.game.require_background()

    def test_background_exit_stops_when_window_changes_before_confirmation(self):
        with (patch.object(self.game, "_wait_background_exit", return_value=False),
              patch.object(native_client.win32gui, "IsWindowVisible", return_value=True),
              patch.object(self.game, "require_background", side_effect=[None, RuntimeError("窗口已更换")])):
            with self.assertRaisesRegex(RuntimeError, "更换"):
                self.game.finish(self.tasker, background=True)
        self.post.assert_called_once_with(42, native_client.win32con.WM_CLOSE, 0, 0)
        self.tasker.post_task.assert_not_called()

    def test_owned_game_popup_is_valid_and_lost_foreground_latches(self):
        with patch.object(native_power, "desktop_ready", return_value=True), patch("win32gui.GetForegroundWindow", return_value=777):
            self.game.require_foreground()  # separate menu hwnd, same bound process
            self.pid.return_value = (1, 999)
            with self.assertRaisesRegex(RuntimeError, "已停止本轮输入"):
                self.game.require_foreground()
            self.pid.return_value = (1, 123)
            with self.assertRaises(RuntimeError):
                self.game.require_foreground()

    def test_lock_during_exit_confirmation_does_not_click_another_window(self):
        with patch.object(self.game, "require_foreground", side_effect=[None, RuntimeError("桌面已锁定")]):
            with self.assertRaises(RuntimeError):
                self.game.finish(self.tasker, shared_desktop=True)
        self.post.assert_called_once()
        self.tasker.post_task.assert_not_called()

    def test_focus_change_while_matching_exit_dialog_stops_confirmation_job(self):
        self.tasker.post_task.return_value.status = SimpleNamespace(done=False, pending=False, running=True)
        with patch.object(self.game, "require_foreground", side_effect=[None, None, RuntimeError("失去前台")]):
            with self.assertRaisesRegex(RuntimeError, "失去前台"):
                self.game.finish(self.tasker, shared_desktop=True)
        self.tasker.post_task.assert_called_once_with("NativeConfirmClientExit")
        self.tasker.post_stop.assert_called_once()

    def test_vanished_window_is_insufficient_while_process_still_runs(self):
        self.window.side_effect = [42, None]
        with self.assertRaisesRegex(RuntimeError, "进程已退出"):
            self.game.finish(self.tasker)
        self.post.assert_called_once_with(42, native_client.win32con.WM_CLOSE, 0, 0)
        self.tasker.post_task.assert_not_called()
        self.wait.assert_any_call(self.game.process, 30000)

    def test_recycled_hwnd_is_never_clicked(self):
        self.pid.side_effect = [(1, 123), (1, 456)]
        with self.assertRaisesRegex(RuntimeError, "已更换"):
            self.game.finish(self.tasker)
        self.post.assert_called_once()
        self.tasker.post_task.assert_not_called()

    def test_native_confirmation_still_requires_process_exit_and_clear_desktop(self):
        self.wait.side_effect = lambda handle, ms: (native_client.win32event.WAIT_OBJECT_0 if ms == 30000
                                                    else native_client.win32event.WAIT_TIMEOUT)
        self.window.side_effect = [42, 42, 42, 43]
        with self.assertRaises(RuntimeError):
            self.game.finish(self.tasker)
        self.tasker.post_task.assert_called_once_with("NativeConfirmClientExit")
