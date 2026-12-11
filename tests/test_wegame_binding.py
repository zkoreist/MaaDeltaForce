from __future__ import annotations

import tempfile
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication, QDialog, QWidget

from agent import native_launcher as launcher
from gui import native_profiles, wegame_binding


class WeGameBindingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["wegame-binding-tests", "-platform", "offscreen"])
        if not isinstance(cls.app, QApplication):
            raise unittest.SkipTest("Qt GUI tests need QApplication")

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.exe = self.root / "wegame.exe"
        self.exe.touch()
        self.helper = self.root / "qbblinktrial" / "browser.exe"
        self.parent = QWidget()
        self.addCleanup(self.parent.close)
        self.enterContext(patch.object(native_profiles, "native_profile_dir",
                                       partial(launcher.native_profile_dir, root=self.root)))
        self.enterContext(patch.object(native_profiles, "resolve_wegame_launcher", return_value=self.exe))
        self.enterContext(patch.object(wegame_binding, "save_native_profile",
                                       partial(launcher.save_native_profile, root=self.root)))
        self.capture = self.enterContext(patch.object(wegame_binding, "capture_launcher_step"))
        self.key = self.enterContext(patch.object(wegame_binding.ctypes.windll.user32, "GetAsyncKeyState",
                                                 return_value=0))
        self.enterContext(patch.object(wegame_binding.QToolTip, "showText"))

    def begin(self, dialog):
        self.assertFalse(dialog.yesButton.isEnabled())
        dialog.uid.setText("123456789")
        dialog.yesButton.click()
        self.assertTrue(dialog.timer.isActive())

    def press_f8(self, dialog, window_class, point=(75, 80)):
        def capture(path, *, account_row, login_entry):
            self.assertEqual(path, self.exe)
            size = launcher.ACCOUNT_ROW_SIZE if account_row else launcher.PATCH_SIZE
            image = Image.new("RGB", size, "#222222")
            ImageDraw.Draw(image).rectangle((8, 4, 26, 17), fill="white")
            exe = self.helper if window_class == "CefTopWindow" else self.exe
            return launcher.LauncherStep(exe, window_class, (1000, 700), point, image, account_row, login_entry)

        self.capture.side_effect = capture
        self.key.return_value = 0x8000
        dialog._poll()
        self.key.return_value = 0
        dialog._poll()

    def test_first_time_entry_saves_and_reopens_real_slot_for_library_launch(self):
        def bind(dialog):
            self.begin(dialog)
            self.press_f8(dialog, "CefTopWindow")
            dialog.yesButton.click()
            for window_class in ("TWINCONTROL", "AccountMenu", "TWINCONTROL", "CefTopWindow"):
                self.press_f8(dialog, window_class)
            self.press_f8(dialog, "CefTopWindow")
            self.assertFalse(dialog.yesButton.isEnabled(), "the game tile cannot also be the launch button")
            self.press_f8(dialog, "CefTopWindow", point=(810, 620))
            self.assertTrue(dialog.yesButton.isEnabled())
            finished = QSignalSpy(dialog.finished)
            dialog.yesButton.click()
            self.assertFalse(dialog.timer.isActive())
            self.assertTrue(finished.count() or finished.wait(1000))
            return dialog.result()

        with patch.object(wegame_binding.WeGameBindingDialog, "exec", bind):
            self.assertEqual(native_profiles.edit_native_profile(2, self.parent), QDialog.DialogCode.Accepted)
        profile = launcher.load_native_profile(2, self.root)
        self.assertEqual(profile.uid, "123456789")
        self.assertEqual(profile.launcher, self.exe)
        self.assertFalse(profile.wegame_direct)
        self.assertEqual([i for i, s in enumerate(profile.steps) if s.login_entry], [1])
        self.assertEqual([i for i, s in enumerate(profile.steps) if s.account_row], [2])
        self.assertFalse(any(s.direct_after for s in profile.steps))
        self.assertEqual([s.exe for s in profile.steps[4:]], [self.helper, self.helper])
        with (patch.object(native_profiles, "NativeProfileDialog") as editor,
              patch.object(wegame_binding.WeGameBindingDialog, "exec", side_effect=AssertionError("new-slot guide"))):
            native_profiles.edit_native_profile(2, self.parent)
            editor.assert_called_once_with(2, self.parent)

    def test_undo_restores_recording_stage_and_wrong_windows_do_not_advance(self):
        dialog = wegame_binding.WeGameBindingDialog(1, self.exe, self.parent)
        self.begin(dialog)
        self.press_f8(dialog, "TWINCONTROL")
        self.assertEqual(dialog.steps, [])
        self.press_f8(dialog, "CefTopWindow")
        dialog.yesButton.click()
        dialog.undo.click()
        self.assertIsNone(dialog.login_start)
        dialog.yesButton.click()
        self.press_f8(dialog, "CefTopWindow")
        self.assertEqual(len(dialog.steps), 1, "library control recorded as QQ dropdown")
        self.press_f8(dialog, "TWINCONTROL")
        self.press_f8(dialog, "CefTopWindow")
        self.assertEqual(len(dialog.steps), 2, "library control recorded as account")
        self.press_f8(dialog, "AccountMenu")
        dialog.undo.click()
        self.press_f8(dialog, "AccountMenu")
        self.press_f8(dialog, "CefTopWindow")
        self.assertEqual(len(dialog.steps), 3)
        self.press_f8(dialog, "TWINCONTROL")
        self.press_f8(dialog, "TWINCONTROL")
        self.assertEqual(len(dialog.steps), 4)
        dialog.cancelButton.click()
        self.assertFalse(dialog.timer.isActive())
        self.assertFalse((launcher.native_profile_dir(1, self.root) / "profile.json").exists())

    def test_manual_button_routes_to_original_editor_without_saving(self):
        def choose_manual(dialog):
            dialog.manual.click()
            return QDialog.DialogCode.Rejected

        with (patch.object(wegame_binding.WeGameBindingDialog, "exec", choose_manual),
              patch.object(native_profiles, "NativeProfileDialog") as editor):
            editor.return_value.exec.return_value = QDialog.DialogCode.Rejected
            self.assertEqual(native_profiles.edit_native_profile(1, self.parent), QDialog.DialogCode.Rejected)
            editor.assert_called_once_with(1, self.parent)
            editor.return_value.exec.assert_called_once()
        self.assertFalse((launcher.native_profile_dir(1, self.root) / "profile.json").exists())
