import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw, ImageFont

from agent import wegame_binding_controls as bind


def word(text, x, y, w=60, h=16, score=.98):
    return bind.Word(text, x, y, w, h, score)


def page(hwnd, words):
    image = Image.new("RGB", (800, 500), "#202020")
    draw = ImageDraw.Draw(image)
    for item in words:
        draw.rectangle((item.x, item.y, item.x+item.w-1, item.y+item.h-1), fill="white")
    return bind.Page(hwnd, (1, hwnd), image, words)


class BindingControlTests(unittest.TestCase):
    def setUp(self):
        self.exe = Path("C:/Games/WeGame/wegame.exe")
        self.helper = self.exe.parent / "qbblinktrial/browser.exe"
        self.enterContext(patch.object(bind, "resolve_wegame_launcher", return_value=self.exe))
        self.controls = bind.BindingControls(self.exe, lambda: False, resource=Mock())
        self.enterContext(patch.object(bind, "physical_pixels", nullcontext))
        self.enterContext(patch.object(bind, "desktop_ready", return_value=True))
        self.enterContext(patch.object(bind, "game_process_running", return_value=False))
        self.enterContext(patch.object(bind.win32gui, "GetWindowLong", return_value=0))
        self.enterContext(patch.object(bind.win32gui, "IsWindowEnabled", return_value=True))
        self.enterContext(patch.object(bind.win32gui, "IsIconic", return_value=False))
        self.enterContext(patch.object(bind.win32gui, "GetClassName",
                                      side_effect=lambda h: "TWINCONTROL" if h == 1 else "CefTopWindow"))
        self.enterContext(patch.object(bind.win32process, "GetWindowThreadProcessId", side_effect=lambda h: (1,h)))
        self.enterContext(patch.object(bind.launcher, "_library_ready", return_value=True))
        self.enterContext(patch.object(bind.launcher, "_window_exe", side_effect=lambda h: self.exe if h == 1 else self.helper))
        self.enterContext(patch.object(bind.launcher, "_matching_windows",
                                      side_effect=lambda s: [1] if s.window_class == "TWINCONTROL" else [2]))
        self.enterContext(patch.object(bind.launcher, "_ensure_input_allowed"))
        self.enterContext(patch.object(bind, "_target_at", side_effect=lambda h,p:(h,p)))
        self.enterContext(patch.object(self.controls, "_popup", side_effect=lambda h:h))
        self.tick = 0
        self.enterContext(patch.object(bind.time, "sleep", side_effect=self.advance))
        self.enterContext(patch.object(bind.time, "monotonic", side_effect=lambda:self.tick))
        self.state = "library"
        self.selected = "123456001"
        self.accounts = [self.selected, "123456002","123456003"]
        self.clicked = []
        self.wrong_selection = False
        self.other_game = False
        self.enterContext(patch.object(self.controls, "_page", side_effect=self.screen))
        self.enterContext(patch.object(self.controls, "_screens", side_effect=lambda:
            (1,None) if self.state in ("login","list") else (None,2)))
        self.enterContext(patch.object(bind.win32gui, "PostMessage", side_effect=self.post))
        self.enterContext(patch.object(bind, "game_window", side_effect=lambda: 4321 if self.state == "game" else None))

    def advance(self, seconds):
        self.tick += seconds

    def screen(self, hwnd, *, restore=True):
        if self.state in ("login","list"):
            labels = [word(self.selected,350,210,76),word("快捷安全登录",344,265,96)]
            if self.state == "list":
                labels = labels[:1] + [word(s,350,245+i*30,76) for i,s in enumerate(self.accounts)]
            p = page(hwnd, labels)
            ImageDraw.Draw(p.image).line([(445,211),(451,217),(457,211)],fill="white",width=2)
            # Include the actual combobox border; calibration needs distinctive pixels as well as the arrow.
            ImageDraw.Draw(p.image).rectangle((300,195,470,235),outline="gray",width=2)
            return p
        labels = [word("三角洲行动",45,120),word("主菜单",688,18)]
        if self.state == "menu":
            labels.append(word("切换账号",690,170))
        if self.state == "detail":
            labels += [word("其他游戏" if self.other_game else "三角洲行动",480,150),word("启动游戏",620,410)]
        return page(hwnd, labels)

    def post(self, hwnd, message, flags, point):
        if message == bind.win32con.WM_KEYUP and flags == bind.win32con.VK_ESCAPE and self.state == "list":
            self.state = "login"
            return
        if message != bind.win32con.WM_LBUTTONUP:
            return
        self.clicked.append(self.state)
        if self.state == "list":
            if not self.wrong_selection:
                self.selected = self.accounts[(point[1]-253)//30]
            self.state = "login"
        elif self.state == "login":
            self.state = "list" if point[0] > 440 else "signed_in"
        else:
            self.state = {"library":"menu","menu":"login","signed_in":"detail","detail":"game"}[self.state]

    def test_warm_library_discovers_menu_then_targets_reordered_account(self):
        order, prefix = self.controls.open_accounts()
        self.assertEqual(order, self.accounts)
        self.assertEqual(len(prefix),2)
        self.accounts.reverse()
        steps, hwnd = self.controls.launch_account("123456003",frozenset(order))
        self.assertEqual(hwnd,4321)
        self.assertEqual(self.selected,"123456003")
        self.assertTrue(steps[0].login_entry)
        self.assertEqual([s.account_row for s in steps],[False,True,False,False,False])
        self.assertEqual(self.clicked,["library","menu","login","list","login","signed_in","detail"])

    def test_hover_animation_requires_two_new_matching_frames_before_click(self):
        start = page(2, [word("启动", 510, 260)])
        moved = page(2, [word("启动", 525, 270)])
        for transition in (page(2, []), moved):
            read = Mock(side_effect=[start, transition, moved, moved])
            locate = lambda p: w.point if (w := p.one({"启动"})) else None
            with self.subTest(transition=transition.words), patch.object(bind.win32gui, "PostMessage") as post:
                step = self.controls._click(2, locate, "无法核对启动按钮", read_page=read)
                self.assertEqual(step.point, moved.words[0].point)
                self.assertEqual(read.call_count, 4)
                down = [c for c in post.call_args_list if c.args[1] == bind.win32con.WM_LBUTTONDOWN]
                self.assertEqual([c.args[-1] for c in down], [step.point])

    def test_still_unstable_foreground_target_or_new_owner_or_qq_never_gets_clicked(self):
        self.state = "login"
        start = self.screen(1)
        self.selected = self.accounts[-1]
        changed = self.screen(1)
        moved = replace(start, words=[start.words[0], replace(start.words[1], x=start.words[1].x+8)])
        locate = lambda p: p.one({"快捷安全登录"}).point
        for frame, lease, error in ((changed, None, "当前 QQ 已变化"),
                                    (replace(start, owner=(3, 1)), None, "窗口或尺寸发生变化"),
                                    (replace(start, image=start.image.resize((640, 480))), None, "窗口或尺寸发生变化"),
                                    (moved, Mock(), "悬停后未连续两帧")):
            read = Mock(side_effect=[start, frame])
            with self.subTest(error=error), self.assertRaisesRegex(RuntimeError, f"核对快捷按钮.*{error}"):
                self.controls._click(1, locate, "核对快捷按钮", read_page=read, lease=lease)
            self.assertEqual(read.call_count, 2)
            self.assertFalse(self.clicked)
            if lease:
                lease.click.assert_not_called()

    def test_switch_user_menu_and_confirmation_require_explicit_account_action(self):
        switch = word("切换用户", 580, 215)
        ok = word("确定", 445, 250)
        account_panel = page(2, [word("个人设置", 580, 135), word("我的资产", 580, 175), switch])
        self.assertEqual(self.controls._library_action(account_panel), ("switch", switch.point))
        dialog = page(2, [switch, word("是否要切换用户？", 350, 210), ok])
        self.assertEqual(bind._confirm_switch(dialog), ok.point)
        self.assertIsNone(bind._confirm_switch(page(2, [word("确定退出游戏？", 350, 210), ok])))

    def test_five_complete_binding_visits_follow_accounts_when_wegame_resorts_the_list(self):
        from agent.wegame_auto_bind import _learn_profiles

        self.accounts.extend(["123456004", "123456005"])
        initial = list(self.accounts)
        roles = {qq: str(8100000 + i) for i, qq in enumerate(initial)}
        visits = []

        def read_and_exit(hwnd):
            self.assertEqual((hwnd, self.state), (4321, "game"))
            visits.append(self.selected)
            self.accounts = [self.selected, *(q for q in reversed(self.accounts) if q != self.selected)]
            self.state = "library"
            return roles[self.selected]

        with (patch.object(bind.launcher, "_launcher_path", return_value=self.exe),
              patch("agent.wegame_auto_bind._progress")):
            learned = _learn_profiles(5, self.controls, self.exe, read_and_exit, lambda: None)
        self.assertEqual(visits, initial)
        self.assertEqual([p.uid for p in learned], list(roles.values()))
        self.assertEqual(self.clicked.count("detail"), 5)

    def test_cold_start_and_selection_that_did_not_take(self):
        self.state = "login"
        order, prefix = self.controls.open_accounts()
        self.assertFalse(prefix)
        self.wrong_selection = True
        with self.assertRaisesRegex(RuntimeError,"同一个 QQ"):
            self.controls.launch_account(order[-1], frozenset(order))
        self.assertEqual(self.clicked,["login","list"])

    def test_accessible_start_for_another_game_is_not_clicked(self):
        order, _ = self.controls.open_accounts()
        self.other_game = True
        with self.assertRaisesRegex(RuntimeError,"详情页"):
            self.controls.launch_account(order[0],frozenset(order))
        self.assertNotIn("detail",self.clicked)

    def test_masked_duplicate_or_unreadable_rows_are_never_silently_skipped(self):
        for extra in (word("***200",350,305), word("昵称",350,306), word("123456001",350,305),
                      word("123456002",350,305,score=.62),word("12345 6002",350,305)):
            p = page(1,[word("123456001",350,250),extra])
            with self.subTest(extra=extra.text), self.assertRaises(RuntimeError):
                bind._account_rows(p,(330,230,460,400))

    def test_ambiguous_arrows_and_unlabeled_empty_header_never_get_default_point(self):
        self.state = "login"
        p = self.screen(1)
        self.assertIsNotNone(bind._dropdown(p))
        ImageDraw.Draw(p.image).line([(429,212),(435,218),(441,212)],fill="white",width=2)
        self.assertIsNone(bind._dropdown(p))
        self.assertIsNone(self.controls._library_action(page(2,[])))

    def test_toolbar_menu_with_short_middle_stroke_at_different_dpi(self):
        image = Image.new("RGB", (500, 500), "#252a2d")
        draw = ImageDraw.Draw(image)
        # The recent WeGame toolbar uses three left-aligned strokes, 14/10/13
        # pixels wide. The minimise and maximise controls sit to its right.
        for y, width in ((21, 14), (26, 10), (31, 13)):
            draw.rectangle((365, y, 365+width-1, y+1), fill="#dddddd")
        draw.rectangle((404, 28, 418, 29), fill="#dddddd")
        draw.rectangle((440, 21, 452, 31), outline="#dddddd", width=2)
        for scale in (.75, 1, 1.25, 1.5, 1.75, 2, 2.5, 3):
            with self.subTest(scale=scale):
                scaled = image.resize((round(500*scale), round(500*scale)), Image.Resampling.LANCZOS)
                kind, (x, y) = self.controls._library_action(bind.Page(2, (), scaled, []))
                self.assertEqual(kind, "menu")
                self.assertLessEqual(abs(x-372*scale), 2)
                self.assertLessEqual(abs(y-27*scale), 2)

        for y, width in ((21, 14), (26, 14), (31, 14)):
            draw.rectangle((300, y, 300+width-1, y+1), fill="#dddddd")
        self.assertIsNone(self.controls._library_action(bind.Page(2, (), image, [])))

    def test_avatar_requires_menu_divider_and_round_photo_across_accounts(self):
        def toolbar(*, divider=True, menu=True, photo="circle", fill="#f2a760"):
            image = Image.new("RGB", (500, 500), "#1f2327")
            draw = ImageDraw.Draw(image)
            if menu:
                for y, width in ((21, 14), (26, 10), (31, 13)):
                    draw.rectangle((365, y, 365+width-1, y+1), fill="#dddddd")
            if divider:
                draw.line((340, 17, 340, 36), fill="#55585a")
            if photo:
                shape = draw.ellipse if photo == "circle" else draw.rectangle
                shape((294, 15, 317, 38), fill=fill, outline="#c2dae8")
                draw.rectangle((302, 21, 309, 30), fill="#393c45")
            # Another circular toolbar icon must not be mistaken for the photo.
            draw.ellipse((250, 16, 272, 37), outline="#9a9a9a", width=2)
            return bind.Page(2, (), image, [])

        for fill in ("#f2a760", "#1f2327", "#597dba"):
            self.assertEqual(bind.avatar_point(toolbar(fill=fill)), (306, 27))
        for missing in ({"menu":False}, {"divider":False}, {"photo":None}, {"photo":"square"}):
            with self.subTest(missing=missing):
                self.assertIsNone(bind.avatar_point(toolbar(**missing)))

    def test_scrollable_account_list_stops_before_any_account_is_chosen(self):
        self.state = "login"
        with patch.object(bind.win32gui, "GetWindowLong", return_value=bind.win32con.WS_VSCROLL):
            with self.assertRaisesRegex(RuntimeError, "滚动"):
                self.controls.open_accounts()
        self.assertEqual(self.clicked,["login"])

    def test_resuming_expanded_account_list_records_the_collapsed_opener(self):
        self.state = "list"
        order, prefix = self.controls.open_accounts()
        self.assertEqual((order, prefix), (self.accounts, ()))
        self.assertEqual(self.clicked, ["login"])
        self.assertEqual(self.state, "list")

    def test_cold_binding_can_complete_the_warm_prefix_without_selecting_another_account(self):
        self.assertEqual(len(self.controls.learn_warm_prefix()), 2)
        self.assertEqual(self.state, "login")
        self.assertEqual(self.clicked, ["library", "menu"])

    def test_read_only_game_start_point_requires_verified_detail(self):
        self.state = "detail"
        self.assertEqual(self.controls.confirmed_game_start(2), (650,418))
        self.other_game = True
        self.assertIsNone(self.controls.confirmed_game_start(2))
        self.assertFalse(self.clicked)

    def test_account_digits_next_to_the_same_native_dropdown_can_change_across_visits(self):
        font = ImageFont.truetype("segoeui.ttf", 16)
        def field(qq, arrow=True):
            image = Image.new("RGB",(250,70),"#1b1b1b")
            draw = ImageDraw.Draw(image)
            draw.rectangle((12,12,240,56),outline="#606060")
            draw.text((64,21),qq,font=font,fill="white")
            if arrow:
                draw.line([(178,30),(184,36),(190,30)],fill="white",width=2)
            return image
        rect = (136,13,232,53)
        ref = field("1234567890").crop(rect)
        changed = field("1234567888")
        actual = changed.crop(rect)
        opener = bind.launcher.LauncherStep(self.exe,"TWINCONTROL",(250,70),(184,33),ref,login_entry=True)
        self.assertFalse(bind.launcher._same_control(ref, actual))
        self.assertTrue(bind.launcher._step_matches(opener, actual))
        for step in (replace(opener,login_entry=False),replace(opener,account_row=True),
                     replace(opener,window_class="OtherWindow"),replace(opener,exe=self.helper)):
            self.assertFalse(bind.launcher._step_matches(step,actual))
        self.assertFalse(bind.launcher._step_matches(opener,field("1234567888",False).crop(rect)))
        # Both the foreground hover check and the background controller must
        # compare the same click target with the same restricted rule.
        with (patch.object(bind.launcher,"_active_window",return_value=True),
              patch.object(bind.launcher,"_uncovered",return_value=True),
              patch.object(bind.launcher,"_root_at",return_value=1),
              patch.object(bind.launcher,"_grab_rect",return_value=actual),
              patch.object(bind.win32gui,"GetClientRect",return_value=(0,0,250,70)),
              patch.object(bind.win32gui,"ClientToScreen",side_effect=lambda h,p:p),
              patch.object(bind.win32gui,"GetCursorPos",return_value=opener.point)):
            self.assertTrue(bind.launcher._hover_matches(1,opener.point,ref.size,opener))
        from agent import native_launcher_replay
        with (patch.object(native_launcher_replay,"_guard"), patch.object(native_launcher_replay,"_target_at",return_value=(1,1)),
              patch.object(native_launcher_replay,"capture_background_client",return_value=changed),
              patch.object(bind.win32gui,"PostMessage") as post):
            self.assertTrue(native_launcher_replay.BackgroundLauncherReplay().click(opener,None,lambda:None))
            self.assertEqual(sum(call.args[1] == bind.win32con.WM_LBUTTONDOWN for call in post.call_args_list),1)
