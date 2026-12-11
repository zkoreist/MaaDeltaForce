from contextlib import contextmanager
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from agent import wegame_binding_controls as bind


class WeGameWarmMenuTests(unittest.TestCase):
    library, login = 11, 22
    avatar = (690, 20)

    def setUp(self):
        self.enterContext(patch.object(bind, "resolve_wegame_launcher", return_value=Path("WeGame.exe")))
        self.controls = bind.BindingControls(Path("WeGame.exe"), lambda: False, resource=None)
        self.stage = "closed"
        self.after_background_click = "open"
        self.front_stage = "closed"
        self.calls = []
        self.lease = Mock()
        self.lease.click.side_effect = self.foreground_click
        self.borrow = self.enterContext(patch("agent.wegame_foreground_menu.borrow_library_menu",
                                              side_effect=self.loan))
        self.enterContext(patch.object(bind, "avatar_point", return_value=self.avatar))
        self.enterContext(patch.object(bind.time, "sleep"))
        self.enterContext(patch.object(self.controls, "_screens", side_effect=lambda:
            (self.login, None) if self.stage == "login" else (None, self.library)))
        self.enterContext(patch.object(self.controls, "_popup", side_effect=lambda hwnd: hwnd))
        self.enterContext(patch.object(self.controls, "_page", side_effect=self.page))
        self.front_reads = self.enterContext(patch.object(self.controls, "_front_menu_page",
                                                          side_effect=self.front_page))
        self.enterContext(patch.object(self.controls, "_wait", side_effect=self.wait))
        self.enterContext(patch.object(self.controls, "_click", side_effect=self.click))

    def page(self, hwnd, *, restore=True):
        return self.render(hwnd, self.stage)

    def front_page(self, hwnd, lease, avatar):
        self.assertEqual((hwnd, lease, avatar), (self.library, self.lease, self.avatar))
        lease.check()
        return self.render(hwnd, self.front_stage)

    def render(self, hwnd, stage):
        image = Image.new("RGB", (800, 500), "#303030")
        words = []
        if stage == "login":
            self.assertEqual(hwnd, self.login)
            words = [bind.Word("123456789", 345, 210, 75, 16, .99),
                     bind.Word("快捷安全登录", 340, 265, 96, 16, .99)]
        elif stage in ("unreadable", "open"):
            # The blank shop and the open card can both have plain dark
            # backgrounds; the open card has a border centred below the avatar.
            x, y = self.avatar
            ImageDraw.Draw(image).rectangle((x-4*y, 2*y, x+4*y, 11*y),
                                            fill="#141414", outline="#303030")
            if stage == "open":
                words = [bind.Word(label, 655, y, 60, 16, .99) for y, label in
                         ((85, "个人设置"), (120, "我的资产"), (155, "切换用户"))]
        return bind.Page(hwnd, (1, hwnd), image, words)

    @staticmethod
    def wait(read, message, **kwargs):
        result = read()
        if not result:
            raise bind._WaitExpired(message)
        return result

    def click(self, hwnd, locate, message, *, avatar_step=False, lease=None, read_page=None):
        self.assertEqual(hwnd, self.library)
        self.assertIsNotNone(locate((read_page or self.page)(hwnd)), message)
        step = "avatar" if avatar_step else "switch"
        if lease is None:
            self.calls.append(("background", step))
            self.stage = self.after_background_click if avatar_step else "login"
        else:
            self.assertIs(lease, self.lease)
            self.assertTrue(lease.click(step))
        return step

    def foreground_click(self, step):
        self.calls.append(("foreground", step))
        if step == "avatar":
            self.assertGreaterEqual(self.front_reads.call_count, 2)
            self.front_stage = "open"
        else:
            self.stage = "login"
        return True

    @contextmanager
    def loan(self, library, check, *, min_idle_seconds=5):
        self.assertEqual(library, self.library)
        self.calls.append("borrow")
        try:
            yield self.lease
        finally:
            self.calls.append("release")

    def test_background_open_and_switch_do_not_borrow_foreground(self):
        self.assertEqual(self.controls._warm_prefix(self.library), (self.login, ("avatar", "switch")))
        self.assertEqual(self.calls, [("background", "avatar"), ("background", "switch")])
        self.borrow.assert_not_called()

    def test_unreadable_expanded_card_never_repeats_the_avatar_click(self):
        self.after_background_click = "unreadable"
        self.front_stage = "unreadable"
        with self.assertRaisesRegex(RuntimeError, "无法确认头像菜单"):
            self.controls._warm_prefix(self.library)
        self.assertEqual(self.calls, [("background", "avatar"), "borrow", "release"])
        self.lease.click.assert_not_called()

    def test_unreadable_background_with_open_foreground_clicks_only_the_switch(self):
        self.after_background_click = "unreadable"
        self.front_stage = "open"
        self.assertEqual(self.controls._warm_prefix(self.library), (self.login, ("avatar", "switch")))
        self.assertEqual(self.calls, [("background", "avatar"), "borrow", ("foreground", "switch"), "release"])
        self.lease.click.assert_called_once_with("switch")

    def test_confirmed_closed_card_borrows_once_and_returns_to_login(self):
        self.after_background_click = "closed"
        self.assertEqual(self.controls._warm_prefix(self.library), (self.login, ("avatar", "switch")))
        self.assertEqual(self.calls, [("background", "avatar"), "borrow",
                                     ("foreground", "avatar"), ("foreground", "switch"), "release"])
        self.lease.check.assert_called()
