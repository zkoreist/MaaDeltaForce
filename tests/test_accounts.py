from __future__ import annotations

import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent.accounts import MAX_ACCOUNT_SLOTS, AccountPaths
from agent.updater import is_protected_relative_path
from tools import build_release


class AccountPathsTests(unittest.TestCase):
    def test_default_slot_preserves_legacy_paths(self) -> None:
        root = Path("application")
        account = AccountPaths(project_root=root)
        self.assertEqual(account.user_config, root / "user_config.yaml")
        self.assertEqual(account.bench_state, root / "config" / "bench_state.json")
        self.assertEqual(account.stash_alert, root / "config" / "stash_alert.json")
        self.assertEqual(account.profit_plan, root / "config" / "profit_plan.json")
        self.assertEqual(account.profit_exclude, root / "config" / "profit_exclude.json")
        self.assertEqual(account.webview_user_data_dir, root / "cloud-shell/cache/start-qq/WebView2")
        self.assertEqual(account.captures_dir, root / "captures")
        self.assertEqual(account.window_title, "DeltaForce CloudShell")

    def test_slots_isolate_account_paths_and_window_titles(self) -> None:
        root = Path("application")
        for slot in range(2, MAX_ACCOUNT_SLOTS + 1):
            with self.subTest(slot=slot):
                account = AccountPaths(slot=slot, project_root=root)
                state_dir = root / "config" / "accounts" / str(slot)
                for prop in ("user_config", "bench_state", "stash_alert", "profit_plan", "profit_exclude"):
                    self.assertEqual(getattr(account, prop).parent, state_dir)
                self.assertEqual(account.webview_user_data_dir, root / f"cloud-shell/cache/start-qq-{slot}/WebView2")
                self.assertEqual(account.captures_dir, root / "captures" / "accounts" / str(slot))
                self.assertEqual(account.window_title, f"DeltaForce CloudShell [Account {slot}]")

    def test_invalid_slots_are_rejected(self) -> None:
        for slot in (None, True, "2", 2.0, 0, MAX_ACCOUNT_SLOTS + 1):
            with self.subTest(slot=slot), self.assertRaises(ValueError):
                AccountPaths(slot=slot)

    def test_configuration_is_initialized_once_and_preserves_edits(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            template = root / "user_config.yaml"
            default_account = AccountPaths(project_root=root)
            self.assertEqual(default_account.ensure_user_config(), template)
            self.assertFalse(template.exists())
            original = b"# configuration\r\ntech: []\r\n"
            template.write_bytes(original)
            account = AccountPaths(slot=2, project_root=root)

            with ThreadPoolExecutor(max_workers=4) as workers:
                configs = list(workers.map(lambda _: account.ensure_user_config(), range(8)))

            self.assertEqual(configs, [account.user_config] * 8)
            self.assertEqual(account.user_config.read_bytes(), original)
            self.assertEqual(list(account.user_config.parent.iterdir()), [account.user_config])
            account.user_config.write_bytes(b"tech: [slot-two-item]\n")
            self.assertEqual(account.ensure_user_config().read_bytes(), b"tech: [slot-two-item]\n")
            self.assertEqual(template.read_bytes(), original)


class AccountPackagingTests(unittest.TestCase):
    def test_account_state_and_webview_data_are_protected(self) -> None:
        self.assertTrue(is_protected_relative_path(r"Config\Accounts\2\user_config.yaml"))
        self.assertTrue(is_protected_relative_path("cloud-shell/cache/start-qq-5/WebView2/data"))
        self.assertFalse(is_protected_relative_path("agent/accounts.py"))

    def test_release_includes_module_and_excludes_private_data(self) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            source = base / "source"
            stage = base / "stage"
            stage.mkdir()
            for folder in ("agent", "gui", "resource"):
                (source / folder).mkdir(parents=True)
            (source / "agent/accounts.py").write_text("# account module", encoding="utf-8")
            account = AccountPaths(slot=2, project_root=source)
            account.bench_state.parent.mkdir(parents=True)
            account.bench_state.write_text("private", encoding="utf-8")
            account.webview_user_data_dir.mkdir(parents=True)
            (account.webview_user_data_dir / "session").write_text("private", encoding="utf-8")

            with patch.object(build_release, "PROJECT_ROOT", source):
                build_release.copy_project_files(stage, "0.0.0")

            self.assertTrue((stage / "agent/accounts.py").is_file())
            self.assertFalse((stage / "config/accounts").exists())
            self.assertFalse((stage / "cloud-shell/cache").exists())

            # The update archive must also exclude state if created from a running installation.
            staged_account = AccountPaths(slot=2, project_root=stage)
            staged_account.bench_state.parent.mkdir(parents=True)
            staged_account.bench_state.write_text("private", encoding="utf-8")
            update_archive = base / "update.zip"
            build_release.create_app_update_archive(stage, update_archive)
            with zipfile.ZipFile(update_archive) as archive:
                self.assertIn("agent/accounts.py", archive.namelist())
                self.assertNotIn("config/accounts/2/bench_state.json", archive.namelist())


if __name__ == "__main__":
    unittest.main()
