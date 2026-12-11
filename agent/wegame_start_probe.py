"""Read-only WeGame library OCR in a worker with its own Maa logging settings."""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from agent.accounts import PROJECT_ROOT


@contextmanager
def private_ocr_resource(root: Path):
    """Use only in a dedicated worker; Maa's log settings are process-wide."""
    from maa.define import LoggingLevelEnum
    from maa.resource import Resource
    from maa.tasker import Tasker
    from maa.toolkit import Toolkit

    with TemporaryDirectory(ignore_cleanup_errors=True) as scratch:
        Toolkit.init_option(scratch, {"logging": False})
        Tasker.set_log_dir("")
        Tasker.set_stdout_level(LoggingLevelEnum.Off)
        Tasker.set_debug_mode(False)
        Tasker.set_save_draw(False)
        Tasker.set_save_on_error(False)
        resource = Resource()
        if not resource.post_bundle(root / "resource").wait().succeeded:
            raise RuntimeError("无法加载游戏文字识别资源")
        yield resource


def _read_proof(wegame, hwnd, tile_point, start_point):
    from agent.wegame_binding_controls import BindingControls, game_heading

    class LibraryProbe(BindingControls):
        def _page(self, hwnd, *, restore=True):
            self.last_page = super()._page(hwnd, restore=restore)
            return self.last_page

    with private_ocr_resource(PROJECT_ROOT) as resource:
        controls = LibraryProbe(wegame, lambda: False, resource=resource)
        point = controls.confirmed_game_start(hwnd, tile_point=tile_point)
        if not point or max(abs(a - b) for a, b in zip(point, start_point)) > 3:
            return None
        page = controls.last_page
        heading = game_heading(page)
        if not heading:
            return None
        box = (heading.x, heading.y, heading.x + heading.w, heading.y + heading.h)
        return box, hashlib.sha256(page.image.crop(box).tobytes()).hexdigest()


def _read_login_proof(wegame, hwnd, row_image, row_point, button_point):
    from agent.native_background import physical_pixels
    from agent.wegame_binding_controls import BindingControls, _login_form, _QQ

    with private_ocr_resource(PROJECT_ROOT) as resource, physical_pixels():
        controls = BindingControls(wegame, lambda: False, resource=resource)

        def selected():
            if controls._screens()[0] != hwnd or controls._popup(hwnd) != hwnd:
                return None
            page = controls._page(hwnd, restore=False)
            form = _login_form(page)
            if not form or max(abs(a-b) for a,b in zip(form[0].point, button_point)) > 3:
                return None
            return page, form[1]

        first = selected()
        if not first:
            return None
        # Read the actual row that received the previous click. The strip
        # spans the popup width so a different QQ sharing a suffix cannot pass.
        hits = [w for w in controls._words(row_image)
                if w.score >= .90 and _QQ.fullmatch(w.text) and 0 < w.x < w.x+w.w < row_image.width
                and max(abs(a-b) for a,b in zip(w.point, row_point)) <= 3]
        if len(hits) != 1 or hits[0].text != first[1].text:
            return None
        time.sleep(.2)
        second = selected()
        if (not second or second[0].owner != first[0].owner or second[0].image.size != first[0].image.size
                or second[1].text != hits[0].text or second[1].point != first[1].point):
            return None
        page, number = second
        box = number.x, number.y, number.x + number.w, number.y + number.h
        return box, hashlib.sha256(page.image.crop(box).tobytes()).hexdigest()


def read_login_proof(wegame, hwnd, row_image, row_point, button_point):
    with io.BytesIO() as stream:
        row_image.save(stream, format="PNG")
        return _run_probe("login", wegame, hwnd, row_point, button_point, stream.getvalue())


def read_start_proof(wegame, hwnd, tile_point, start_point):
    return _run_probe("library", wegame, hwnd, tile_point, start_point)


def _run_probe(mode, wegame, hwnd, source_point, target_point, data=None):
    # Captured launcher text must never enter the normal task runner's Maa logs.
    try:
        result = subprocess.run(
            [sys.executable, "-m", "agent.wegame_start_probe", mode, str(wegame), str(hwnd),
             *map(str, source_point), *map(str, target_point)],
            cwd=PROJECT_ROOT, input=data, stdin=subprocess.DEVNULL if data is None else None,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=25,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("WeGame 文字识别超时，请检查当前页面") from exc
    if result.returncode:
        raise RuntimeError("无法核对 WeGame 当前页面和按钮")
    return json.loads(result.stdout)


def heading_matches(frame, proof):
    if not proof:
        return False
    box, digest = proof
    return (0 <= box[0] < box[2] <= frame.width and 0 <= box[1] < box[3] <= frame.height
            and hashlib.sha256(frame.crop(box).tobytes()).hexdigest() == digest)


if __name__ == "__main__":
    mode, exe = sys.argv[1:3]
    hwnd, tx, ty, sx, sy = map(int, sys.argv[3:])
    if mode == "login":
        from PIL import Image
        with Image.open(sys.stdin.buffer) as row:
            result = _read_login_proof(Path(exe), hwnd, row.convert("RGB"), (tx, ty), (sx, sy))
    elif mode == "library":
        result = _read_proof(Path(exe), hwnd, (tx, ty), (sx, sy))
    else:
        raise ValueError("未知的识别阶段")
    print(json.dumps(result), flush=True)
