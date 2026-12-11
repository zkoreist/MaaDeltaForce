from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from PySide6.QtWidgets import QApplication, QWidget

from agent.native_launcher import LauncherStep
from gui import native_profiles as ui


class NativeProfileDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["native-profile-tests", "-platform", "offscreen"])
        if not isinstance(cls.app, QApplication):
            raise unittest.SkipTest("Qt GUI tests need QApplication")

    def setUp(self):
        self.parent = QWidget()
        self.addCleanup(self.parent.close)
        self.exe = Path("C:/Games/WeGame/wegame.exe")
        self.step = LauncherStep(self.exe, "TestWindow", (960, 540), (10, 10), Image.new("RGB", (96, 40)))
        self.resolve = self.enterContext(patch.object(ui, "resolve_wegame_launcher", return_value=self.exe))
        self.discover = self.enterContext(patch.object(ui, "discover_game_launchers", return_value=[]))
        self.save = self.enterContext(patch.object(ui, "save_native_profile"))

    def open_binding(self, steps, *, direct):
        profile = SimpleNamespace(launcher=self.exe, uid="123456789", steps=steps, wegame_direct=direct)
        with patch.object(ui, "load_native_profile", return_value=profile):
            dialog = ui.NativeProfileDialog(2, self.parent)
        self.addCleanup(dialog.reject)
        return dialog

    def test_existing_ui_binding_keeps_all_steps_and_mode(self):
        dialog = self.open_binding([self.step], direct=False)
        self.assertFalse(dialog.wegame_direct.isChecked())
        self.resolve.assert_not_called()
        self.assertTrue(dialog.yesButton.isEnabled())
        dialog.wegame_direct.setChecked(True)
        self.assertFalse(dialog.yesButton.isEnabled())
        self.assertIn("Shift+F8", dialog.login_hint.text())
        dialog.wegame_direct.setChecked(False)
        self.assertEqual(dialog.steps, [self.step])
        self.assertTrue(dialog.yesButton.isEnabled())
        dialog.accept()
        self.assertFalse(self.save.call_args.kwargs["wegame_direct"])

    def test_direct_binding_requires_target_account_then_login_button(self):
        account = replace(self.step, account_row=True)
        dialog = self.open_binding([account], direct=True)
        self.assertTrue(dialog.wegame_direct.isChecked())
        self.assertFalse(dialog.yesButton.isEnabled())
        self.assertIn("快捷安全登录", dialog.login_hint.text())
        dialog._append_step(self.step)
        dialog._sync_buttons()
        self.assertTrue(dialog.yesButton.isEnabled())
        self.assertIn("末步直启", dialog.step_list.item(1).text())
        self.resolve.side_effect = ValueError("请选择 WeGame")
        dialog.launcher_path.setText("C:/OtherApp.exe")
        self.assertFalse(dialog.record_button.isEnabled())
        self.assertFalse(dialog.yesButton.isEnabled())
        self.assertIn("请选择 WeGame", dialog.login_hint.text())
        self.resolve.side_effect = None
        dialog.launcher_path.setText(str(self.exe))
        dialog.accept()
        self.save.assert_called_once_with(2, "123456789", str(self.exe), [account, self.step], wegame_direct=True)

    def test_convert_old_binding_by_marking_login_and_keeping_library_fallback(self):
        account = replace(self.step, account_row=True, login_entry=True)
        dialog = self.open_binding([account, self.step, self.step, self.step], direct=False)
        dialog.wegame_direct.setChecked(True)
        dialog.step_list.setCurrentRow(0)
        self.assertFalse(dialog.direct_button.isEnabled())
        dialog.step_list.setCurrentRow(1)
        dialog.direct_button.click()
        self.assertTrue(dialog.steps[1].direct_after)
        self.assertIn("直启点", dialog.step_list.item(1).text())
        self.assertIn("后备", dialog.step_list.item(2).text())
        self.assertIn("后备", dialog.step_list.item(3).text())
        self.assertTrue(dialog.yesButton.isEnabled())
        dialog.accept()
        self.assertEqual(self.save.call_args.args[3], [account, replace(self.step, direct_after=True), self.step, self.step])

    def test_loaded_marker_and_fallback_validation_and_return_to_full_replay(self):
        account = replace(self.step, account_row=True)
        marker = replace(self.step, direct_after=True)
        dialog = self.open_binding([account, marker, self.step], direct=True)
        dialog._append_step(account)
        dialog._sync_buttons()
        self.assertFalse(dialog.yesButton.isEnabled())
        self.assertIn("之后只可", dialog.login_hint.text())
        dialog._undo()
        self.assertTrue(dialog.yesButton.isEnabled())
        dialog.wegame_direct.setChecked(False)
        self.assertTrue(dialog.direct_button.isHidden())
        dialog.accept()
        self.assertEqual(self.save.call_args.args[3], [account, self.step, self.step])

    def test_local_game_launcher_only_selected_on_explicit_click(self):
        installed = Path("F:/WeGameApps/rail_apps/DeltaForce(2001918)/WeGameLauncher/launcher.exe")
        self.discover.return_value = [installed]
        dialog = self.open_binding([self.step], direct=False)
        self.assertEqual(dialog.launcher_path.text(), str(self.exe))
        self.assertEqual(dialog.browse.text(), "选择入口")
        dialog.wegame_direct.setChecked(True)
        self.assertEqual(dialog.browse.text(), "浏览")
        dialog.wegame_direct.setChecked(False)
        dialog._entry_menu.menuActions()[0].trigger()
        self.assertEqual(dialog.launcher_path.text(), str(installed))

    def test_new_slot_prefers_installed_standalone_and_existing_slot_keeps_wegame(self):
        standalone = Path("F:/Games/Delta Force/launcher/delta_force_launcher.exe")
        self.discover.return_value = [self.exe, standalone]
        with patch.object(ui, "load_native_profile", side_effect=FileNotFoundError):
            new = ui.NativeProfileDialog(1, self.parent)
        self.addCleanup(new.reject)
        self.assertEqual(new.launcher_path.text(), str(standalone))
        self.assertFalse(new.wegame_direct.isChecked())
        saved = self.open_binding([self.step], direct=False)
        self.assertEqual(saved.launcher_path.text(), str(self.exe))
