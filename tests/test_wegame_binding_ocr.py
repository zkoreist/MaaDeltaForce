from pathlib import Path
from contextlib import nullcontext
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from maa.resource import Resource
from PIL import Image, ImageDraw

from agent import wegame_binding_controls as controls
from agent import wegame_start_probe as probe
from maa_runner import RESOURCE_DIR, StaticImageController
from tests.test_native_maa import _load_cjk_font


class WeGameLoginRecognitionTests(unittest.TestCase):
    def test_actual_ocr_finds_selected_account_arrow_and_three_list_rows(self):
        # No account or window data from this PC is used in the fixture.
        root = Path(self.enterContext(TemporaryDirectory(ignore_cleanup_errors=True))).resolve()
        exe = root / "wegame.exe"
        exe.touch()
        resource = Resource()
        self.assertTrue(resource.post_bundle(RESOURCE_DIR).wait().succeeded)
        example = Image.new("RGB", (960, 540), "#202020")
        draw = ImageDraw.Draw(example)
        font = _load_cjk_font(19)
        draw.text((420, 277), "123456789", font=font, fill="white")
        draw.line([(558, 286), (565, 293), (572, 286)], fill="white", width=2)
        draw.text((428, 337), "快捷安全登录", font=font, fill="white")
        path = root / "fixture.png"
        example.save(path)
        with (patch.object(controls.launcher, "_window_exe", return_value=exe),
              patch.object(controls.win32gui, "IsWindowEnabled", return_value=True),
              patch.object(controls.win32gui, "IsIconic", return_value=False),
              patch.object(controls.win32process, "GetWindowThreadProcessId", return_value=(1, 7)),
              patch.object(controls, "Win32Controller", side_effect=lambda *_: StaticImageController(path)),
              patch.object(controls, "capture_background_client", return_value=example),
              patch.object(controls, "desktop_ready", return_value=True),
              patch.object(controls, "game_process_running", return_value=False)):
            adapter = controls.BindingControls(exe, lambda: False, resource=resource)
            page = adapter._page(7)
            self.assertEqual(controls._login_form(page)[1].text, "123456789")
            arrow = controls._dropdown(page)
            self.assertIsNotNone(arrow)
            self.assertLessEqual(abs(arrow[0] - 565), 2)
            button, number = controls._login_form(page)
            # A separate popup can disappear while the already-selected QQ
            # leaves the parent form identical. Read its last clicked row.
            row = example.crop((380, number.point[1]-24, 549, number.point[1]+25))
            row_point = number.point[0]-380, 24
            with (patch.object(probe, "private_ocr_resource", return_value=nullcontext(resource)),
                  patch.object(controls.BindingControls, "_screens", return_value=(7, None)),
                  patch.object(controls.BindingControls, "_popup", return_value=7)):
                proof = probe._read_login_proof(exe, 7, row, row_point, button.point)
                self.assertTrue(probe.heading_matches(example, proof))
                different = Image.new("RGB", row.size, "#202020")
                ImageDraw.Draw(different).text((40, 277-number.point[1]+24), "123456788", font=font, fill="white")
                self.assertIsNone(probe._read_login_proof(exe, 7, different, row_point, button.point))
            draw.rectangle((400, 315, 610, 475), fill="#242424")
            for i, qq in enumerate(("123456789", "234567891", "345678912")):
                draw.text((420, 320 + 42 * i), qq, font=font, fill="white")
            listed = adapter._page(7)
            self.assertEqual(list(controls._account_rows(listed, (400, 315, 610, 475))),
                             ["123456789", "234567891", "345678912"])
