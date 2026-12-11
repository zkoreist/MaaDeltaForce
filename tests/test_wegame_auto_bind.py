from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from agent import wegame_auto_bind as binding
from agent.native_launcher import (
    ACCOUNT_ROW_SIZE, PATCH_SIZE, LauncherStep, load_native_profile, native_profile_dir, save_native_profile,
)


class AutoBindTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.exe = self.root / "wegame.exe"
        self.exe.touch()
        self.numbers = [str(5100001 + i) for i in range(5)]
        self.roles = {number: str(9100001 + i) for i, number in enumerate(self.numbers)}
        self.controls = Mock()
        self.visits = []

        def step(text, *, row=False, entry=False):
            size = ACCOUNT_ROW_SIZE if row else PATCH_SIZE
            image = Image.new("RGB", size, "#e0e0e0")
            ImageDraw.Draw(image).text((2, 2), text, fill="black")
            return LauncherStep(self.exe, "Login", (960, 540), (220, 110), image, row, entry)

        self.prefix = (step("switch account"),)
        self.steps = (step("picker", entry=True), step("saved row", row=True), step("login"),
                      step("Delta Force"), step("start game"))
        def launch(qq, expected):
            self.assertIn(qq, expected)
            self.visits.append(qq)
            return self.steps, self.numbers.index(qq) + 1
        self.controls.launch_account.side_effect = launch
        self.guard = Mock()
        self.enterContext(patch.object(binding, "_progress"))

    def uid(self, hwnd):
        return self.roles[self.numbers[hwnd - 1]]

    def learn(self, count, *, discovery=None):
        return binding._learn_profiles(count, self.controls, self.exe, discovery or self.uid, self.guard)

    def test_cold_and_warm_accounts_follow_identity_across_recent_login_reordering(self):
        for count in (1, 3, 5):
            with self.subTest(count=count):
                self.visits.clear()
                initial = self.numbers[:count]
                self.controls.learn_warm_prefix.reset_mock()
                self.controls.learn_warm_prefix.return_value = self.prefix
                self.controls.open_accounts.side_effect = [(initial, ()), *[(initial[::-1], self.prefix)] * (count - 1)]
                profiles = self.learn(count)
                self.assertEqual(self.visits, initial)
                self.assertEqual([p.uid for p in profiles], [self.roles[n] for n in initial])
                self.assertTrue(all(p.steps == self.prefix + self.steps for p in profiles))
                self.assertEqual(self.controls.learn_warm_prefix.call_count, int(count == 1))

    def test_ambiguous_missing_or_extra_accounts_stop_before_login(self):
        for rows in (["51***01"], [self.numbers[0]] * 2, self.numbers, []):
            with self.subTest(rows=rows):
                self.controls.open_accounts.return_value = (rows, self.prefix)
                with self.assertRaises(RuntimeError):
                    self.learn(3)
                self.controls.launch_account.assert_not_called()

    def test_initially_expanded_menu_records_the_full_path_from_a_fresh_library(self):
        menu = replace(self.prefix[0], point=(900, 25))
        complete = (menu, *self.prefix)
        for count in (1, 3):
            with self.subTest(count=count):
                rows = self.numbers[:count]
                self.controls.open_accounts.side_effect = [(rows, self.prefix), *[(rows, complete)] * (count - 1)]
                self.controls.learn_warm_prefix.reset_mock()
                self.controls.learn_warm_prefix.return_value = complete
                profiles = self.learn(count)
                self.assertTrue(all(profile.steps == complete + self.steps for profile in profiles))
                self.assertEqual(self.controls.learn_warm_prefix.call_count, int(count == 1))

    def test_changed_membership_and_duplicate_game_roles_do_not_continue(self):
        self.controls.open_accounts.side_effect = [(self.numbers[:3], self.prefix), (self.numbers[1:4], self.prefix)]
        with self.assertRaisesRegex(RuntimeError, "账号列表发生变化"):
            self.learn(3)
        self.assertEqual(self.visits, self.numbers[:1])
        self.visits.clear()
        self.controls.open_accounts.side_effect = None
        self.controls.open_accounts.return_value = self.numbers[:3], self.prefix
        with self.assertRaisesRegex(RuntimeError, "同一个游戏角色"):
            self.learn(3, discovery=lambda _: "990001")
        self.assertEqual(self.visits, self.numbers[:2])

    def mock_host(self):
        self.controls.open_accounts.return_value = self.numbers[:3], self.prefix
        self.enterContext(patch.object(binding, "exclusive_native_rotation", return_value=nullcontext()))
        self.enterContext(patch.object(binding, "keep_awake_for_visit", return_value=nullcontext()))
        self.enterContext(patch.object(binding, "require_stopped_game"))
        self.enterContext(patch.object(binding, "desktop_ready", return_value=True))
        self.enterContext(patch.object(binding, "gui_stop_check", return_value=lambda: False))
        self.enterContext(patch.object(binding, "LaunchFocus", side_effect=lambda *, allow_idle_launcher: Mock()))
        self.enterContext(patch.object(binding, "resolve_wegame_launcher", return_value=self.exe))
        self.enterContext(patch.object(binding, "private_ocr_resource", return_value=nullcontext(Mock())))
        self.enterContext(patch("agent.wegame_binding_controls.BindingControls", return_value=self.controls))

    def test_failed_return_to_first_role_leaves_all_three_slots_unbound(self):
        self.mock_host()
        self.enterContext(patch.object(binding, "launch_native_profile", side_effect=[1, 2, 3, 2]))
        self.enterContext(patch("agent.native_binding_uid.discover_and_close",
                                side_effect=lambda hwnd, *args, **kwargs: self.uid(hwnd)))
        with self.assertRaisesRegex(RuntimeError, "账号 1"):
            binding.bind_accounts(3, verify_cycle=True, root=self.root)
        self.assertTrue(all(not (native_profile_dir(slot, self.root) / "profile.json").exists()
                            for slot in (1, 2, 3)))

    def test_stop_while_rechecking_existing_profiles_prevents_first_save(self):
        self.mock_host()
        self.enterContext(patch("agent.native_binding_uid.discover_and_close",
                                side_effect=lambda hwnd, *args, **kwargs: self.uid(hwnd)))
        cancelled = False
        reads = 0
        def read(_root):
            nonlocal reads, cancelled
            reads += 1
            cancelled = reads == 2
            return {}
        with (patch.object(binding, "_existing_profiles", side_effect=read),
              patch.object(binding, "gui_stop_check", return_value=lambda: cancelled),
              patch.object(binding, "save_native_profile") as save,
              self.assertRaisesRegex(RuntimeError, "已停止")):
            binding.bind_accounts(3, root=self.root)
        self.assertEqual(reads, 2)
        save.assert_not_called()

    def test_entire_command_verifies_replay_cycle_before_writing_real_profiles(self):
        self.mock_host()
        numbers = self.numbers[:3]
        visit_uids = []
        def replay(profile, checked, *, background, focus, menu_fallback):
            self.assertTrue(background)
            self.assertIs(menu_fallback, self.controls.replay_avatar_switch)
            self.assertFalse((native_profile_dir(1, self.root) / "profile.json").exists())
            visit_uids.append(profile.uid)
            return next(i for i, n in enumerate(numbers, 1) if self.roles[n] == profile.uid)
        self.enterContext(patch.object(binding, "launch_native_profile", side_effect=replay))
        def discover(hwnd, resource, *, cancelled, expected_uid, focus):
            self.assertFalse(cancelled())
            self.assertEqual(focus is not None, expected_uid is not None)
            actual = self.uid(hwnd)
            if expected_uid is not None:
                self.assertEqual(actual, expected_uid)
            return actual
        self.enterContext(patch("agent.native_binding_uid.discover_and_close", side_effect=discover))
        binding.bind_accounts(3, verify_cycle=True, root=self.root)
        uids = [self.roles[n] for n in numbers]
        self.assertEqual(visit_uids, uids + uids[:1])
        saved = [load_native_profile(i, self.root) for i in range(1, 4)]
        self.assertEqual([p.uid for p in saved], uids)
        arranged = binding._assign_slots(saved[::-1], {2: saved[1]})
        self.assertIs(arranged[2], saved[1])
        self.assertEqual(arranged[1].uid, saved[2].uid)
        unrelated = replace(saved[0], uid="55555555")
        with self.assertRaisesRegex(RuntimeError, "已有角色"):
            binding._assign_slots(saved, {1: unrelated})
        with self.assertRaisesRegex(RuntimeError, "已绑定在账号 4"):
            binding._assign_slots(saved, {4: saved[2]})
        with self.assertRaises(FileExistsError):
            save_native_profile(1, unrelated.uid, self.exe, saved[0].steps, self.root, new_only=True)
        self.assertEqual(load_native_profile(1, self.root).uid, uids[0])
