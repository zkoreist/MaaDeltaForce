from contextlib import nullcontext
import os
import unittest
from unittest.mock import MagicMock, Mock, patch

from agent import wegame_menu_worker as worker


def reply_with_pid(launcher, avatar, switch, hwnd, stop, reply):
    # Exercise the real spawn and reply path without using the desktop.
    with reply:
        reply.send(("ok", os.getpid()))


def wait_for_stop(launcher, avatar, switch, hwnd, stop, reply):
    with reply:
        stop.wait(5)


class MenuWorkerTests(unittest.TestCase):
    def test_private_process_return_value_and_early_busy(self):
        with (patch.object(worker, "_replay", reply_with_pid),
              patch.object(worker, "can_borrow_foreground", return_value=True)):
            tick = worker.replay_menu_isolated(None, lambda: False, None, None, 75)
        self.assertNotEqual(tick, os.getpid())
        with (patch.object(worker, "can_borrow_foreground", return_value=False),
              patch.object(worker.multiprocessing, "get_context") as spawn):
            with self.assertRaises(worker.ForegroundEntryBusy):
                worker.replay_menu_isolated(None, lambda: False, None, None, 75)
            with self.assertRaisesRegex(RuntimeError, "已停止"):
                worker.replay_menu_isolated(None, lambda: True, None, None, 75)
        spawn.assert_not_called()

    def test_stop_during_worker_wait_does_not_accept_a_receipt(self):
        cancelled = Mock(side_effect=[False, True])
        with (patch.object(worker, "_replay", wait_for_stop),
              patch.object(worker, "can_borrow_foreground", return_value=True)):
            with self.assertRaisesRegex(RuntimeError, "已停止"):
                worker.replay_menu_isolated(None, cancelled, None, None, 75)

    def test_private_ocr_replay_rechecks_idle_and_observes_parent_loss(self):
        stop = Mock()
        stop.is_set.return_value = False
        reply = MagicMock()
        with (patch.object(worker.multiprocessing, "parent_process") as parent,
              patch.object(worker, "private_ocr_resource", return_value=nullcontext("resource")),
              patch("agent.wegame_binding_controls.BindingControls") as controls):
            controls.return_value.replay_avatar_switch.return_value = 520
            worker._replay("WeGame", "avatar", "switch", 75, stop, reply)
            cancelled = controls.call_args.args[1]
            parent.return_value.is_alive.return_value = False
            self.assertTrue(cancelled())
            controls.return_value.replay_avatar_switch.assert_called_once_with(
                "avatar", "switch", 75, min_idle_seconds=300)
        reply.send.assert_called_once_with(("ok", 520))
