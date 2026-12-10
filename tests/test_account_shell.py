from __future__ import annotations

import argparse
import io
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import launch_cloud_shell
import maa_runner
from agent.accounts import AccountPaths, AccountRunExit


class AccountShellTests(unittest.TestCase):
    def test_launcher_uses_distinct_title_and_login_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shell = root / "maaend-cloud.exe"
            shell.touch()
            args = argparse.Namespace(
                env="prod", account_slot=3, url="", title="", debug_port=None,
                user_data_dir="", width=1280, height=720, inject="", devtools=False,
            )
            with patch.multiple(launch_cloud_shell, BASE_DIR=root, SHELL_EXE=shell):
                command = launch_cloud_shell.build_command(args)
            account = AccountPaths(3, root)
            self.assertEqual(command[command.index("--title") + 1], account.window_title)
            profile_dir = Path(command[command.index("--user-data-dir") + 1])
            self.assertTrue(profile_dir.samefile(account.webview_user_data_dir))
            self.assertTrue(account.webview_user_data_dir.is_dir())
            self.assertFalse(AccountPaths(1, root).webview_user_data_dir.exists())
            self.assertIsNone(re.search(maa_runner.cloud_shell_window_regex("prod"), account.window_title))

    def test_batch_accepts_only_one_window_for_the_requested_account(self) -> None:
        first = SimpleNamespace(hwnd=42, class_name=maa_runner.CLOUD_SHELL_CLASS, window_name=AccountPaths(2).window_title)
        other = SimpleNamespace(hwnd=43, class_name=maa_runner.CLOUD_SHELL_CLASS, window_name=AccountPaths(5).window_title)
        with patch.object(maa_runner.Toolkit, "find_desktop_windows", return_value=[first, other]):
            self.assertEqual(maa_runner._account_cloud_window(2, exclusive=False)[0], 42)
            with self.assertRaisesRegex(RuntimeError, "另一个账号"):
                maa_runner._account_cloud_window(2, exclusive=True)
        with patch.object(maa_runner.Toolkit, "find_desktop_windows", return_value=[first, first]):
            with self.assertRaisesRegex(RuntimeError, "多个外壳窗口"):
                maa_runner._account_cloud_window(2, exclusive=False)

    def test_unconfirmed_exit_leaves_shell_open(self) -> None:
        outcome = SimpleNamespace(last_cycle_status=AccountRunExit.FAILED, last_exit_confirmed=False)
        with patch.object(maa_runner, "_account_cloud_window") as find_window, redirect_stdout(io.StringIO()):
            status = maa_runner._finish_account_task(3, 42, outcome, close_only=False)
        self.assertEqual(status, AccountRunExit.UNSAFE_TO_SWITCH)
        find_window.assert_not_called()

    def test_confirmed_login_screen_still_requires_shell_closure(self) -> None:
        account = AccountPaths(3)
        selected = (42, maa_runner.CLOUD_SHELL_CLASS, account.window_title)
        outcome = SimpleNamespace(last_cycle_status=AccountRunExit.NEEDS_LOGIN, last_exit_confirmed=True)
        with (
            patch.object(maa_runner, "_account_cloud_window", side_effect=[selected, None]),
            patch.object(maa_runner, "_is_hwnd_alive", return_value=False),
            patch.object(maa_runner.ctypes, "windll", create=True) as windll,
        ):
            status = maa_runner._finish_account_task(account.slot, 42, outcome, close_only=False)
        self.assertEqual(status, AccountRunExit.NEEDS_LOGIN)
        hwnd, message, wparam, lparam = windll.user32.PostMessageW.call_args.args
        self.assertEqual((hwnd.value, message, wparam, lparam), (42, 0x0010, 0, 0))

        with (
            patch.object(maa_runner, "_account_cloud_window", return_value=selected),
            patch.object(maa_runner, "_is_hwnd_alive", return_value=True),
            patch.object(maa_runner.ctypes, "windll", create=True),
            patch.object(maa_runner.time, "monotonic", side_effect=[0.0, 6.0]),
            self.assertRaisesRegex(RuntimeError, "无法确认.*外壳已关闭"),
        ):
            maa_runner._finish_account_task(account.slot, 42, outcome, close_only=False)


if __name__ == "__main__":
    unittest.main()
