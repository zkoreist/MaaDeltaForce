import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from agent import native_launch_probe as probe


class LaunchProbeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(probe, "exclusive_native_rotation", return_value=nullcontext()))
        self.load = self.enterContext(patch.object(probe, "load_native_profile"))
        self.require_stopped = self.enterContext(patch.object(probe, "require_stopped_game"))
        self.ready = self.enterContext(patch.object(probe, "desktop_ready", return_value=True))
        self.cancelled = Mock(return_value=False)
        self.enterContext(patch.object(probe, "gui_stop_check", return_value=self.cancelled))
        self.enterContext(patch.object(probe, "game_window", return_value=None))
        self.focus = self.enterContext(patch.object(probe, "LaunchFocus"))
        self.launch = self.enterContext(patch.object(probe, "launch_native_profile", return_value=17))
        self.client = self.enterContext(patch.object(probe, "NativeClient"))

    def test_background_binds_window_and_releases_only_its_handle(self):
        probe.probe_native_launch(4, background=True)
        self.load.assert_called_once_with(4)
        self.require_stopped.assert_called_once_with()
        self.assertEqual(self.launch.call_args.kwargs, {"background": True, "focus": self.focus.return_value})
        self.client.assert_called_once_with(17)
        client = self.client.return_value
        self.assertEqual([c[0] for c in client.method_calls], ["wait_for_background", "check_window", "release"])
        client.wait_for_background.assert_called_once_with(self.focus.return_value)

    def test_preexisting_game_or_locked_desktop_never_triggers_launch(self):
        self.require_stopped.side_effect = RuntimeError("already running")
        with self.assertRaisesRegex(RuntimeError, "already running"):
            probe.probe_native_launch(1, background=True)
        self.require_stopped.side_effect = None
        self.ready.return_value = False
        with self.assertRaisesRegex(RuntimeError, "锁定"):
            probe.probe_native_launch(1, background=False)
        self.launch.assert_not_called()
        self.client.assert_not_called()

    def test_lost_game_window_after_launch_fails_without_closing_game(self):
        client = self.client.return_value
        client.check_window.side_effect = RuntimeError("window lost")
        with self.assertRaisesRegex(RuntimeError, "window lost"):
            probe.probe_native_launch(2, background=False)
        self.focus.assert_not_called()
        self.assertEqual([c[0] for c in client.method_calls], ["check_window", "release"])

    def test_cancelling_during_replay_stops_before_window_binding(self):
        def replay(profile, check, **options):
            self.cancelled.return_value = True
            return check()

        self.launch.side_effect = replay
        with self.assertRaisesRegex(RuntimeError, "停止"):
            probe.probe_native_launch(2, background=False)
        self.client.assert_not_called()
