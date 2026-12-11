import json
import tempfile
import unittest
import winreg
from pathlib import Path
from unittest.mock import patch

from agent import wegame_entry as entry


class WeGameEntryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "Tencent Games"
        self.root.mkdir()
        self.wegame = self.root / "WeGame.exe"
        self.wegame.touch()

    def test_protocol_launch_uses_one_fixed_argument_even_for_a_shortcut(self):
        link = self.root / "WeGame.lnk"
        link.touch()
        with patch("agent.native_launcher._shortcut_command", return_value=(self.wegame, "/othergame", self.root)), \
                patch.object(entry.subprocess, "Popen") as start:
            entry.launch_wegame_game(link, background=True)
        start.assert_called_once()
        self.assertEqual(start.call_args.args[0], [str(self.wegame), "wegame://StartFor=2001918"])
        self.assertEqual(start.call_args.kwargs["cwd"], self.root)
        startup = start.call_args.kwargs["startupinfo"]
        self.assertEqual(startup.wShowWindow, 4)
        self.assertTrue(startup.dwFlags & entry.subprocess.STARTF_USESHOWWINDOW)

    def test_resolves_registered_launcher_and_skips_untrusted_command_arguments(self):
        with patch.object(entry, "_registry_text", return_value=f'"{self.wegame}" "%1" --other'), \
                patch.object(entry.subprocess, "Popen") as start:
            entry.launch_wegame_game(background=False)
        start.assert_called_once_with([str(self.wegame), entry.GAME_URI], cwd=self.root, startupinfo=None)
        other = self.root / "other.exe"
        other.touch()
        with patch.object(entry, "_registry_text", return_value=f'"{other}" "{self.wegame}" "%1"'), \
                self.assertRaisesRegex(ValueError, "WeGame.exe"):
            entry.resolve_wegame_launcher()

    def test_elevation_error_explains_how_to_start_the_console(self):
        denied = OSError("elevation required")
        denied.winerror = 740
        with patch.object(entry.subprocess, "Popen", side_effect=denied) as start, \
                self.assertRaisesRegex(PermissionError, "管理员"):
            entry.launch_wegame_game(self.wegame, background=True)
        start.assert_called_once()

    def test_game_identity_and_stale_independent_launcher(self):
        game = self.root / "DeltaForce(2001918)"
        wegame_entry = game / "WeGameLauncher" / "launcher.exe"
        wegame_entry.parent.mkdir(parents=True)
        wegame_entry.touch()
        identity = game / "rail_files" / "rail_game_identify.json"
        identity.parent.mkdir()
        independent = self.root / "launcher" / "delta_force_launcher.exe"

        def registered(hive, key, name, view=0):
            if hive == winreg.HKEY_LOCAL_MACHINE and key == entry._UNINSTALL and name == "UninstallString":
                return f'{game / "三角洲行动卸载.exe"} /uninstall'
            if key == r"Software\Rail\DeltaForceLauncher" and name == "InstallPath":
                return str(independent.parent)
            return ""

        with patch.object(entry, "_registry_text", side_effect=registered):
            for payload in ("", "[]", json.dumps({"game_id": "42"})):
                identity.write_text(payload, encoding="utf-8")
                self.assertEqual(entry.discover_game_launchers(), [])
            identity.write_text(json.dumps({"game_id": 2001918}), encoding="utf-8-sig")
            self.assertEqual(entry.discover_game_launchers(), [wegame_entry])
            independent.parent.mkdir()
            independent.touch()
            self.assertEqual(entry.discover_game_launchers(), [wegame_entry, independent])
