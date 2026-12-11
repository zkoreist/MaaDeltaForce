from dataclasses import replace
import unittest

from PIL import Image, ImageDraw

from agent.wegame_binding_controls import Page, Word, game_start_controls
from agent.wegame_start_probe import _pixel_proof, heading_matches


class LibraryDashboardTests(unittest.TestCase):
    def setUp(self):
        self.frame = Image.new("RGB", (1272, 720), "#121315")
        self.tile = Word("三角洲行动", 62, 291, 67, 13, .99)
        self.hazard = Word("烽火地带", 374, 365, 51, 14, .99)
        self.warfare = Word("全面战场", 507, 365, 50, 14, .99)
        self.start = Word("启动", 1052, 657, 44, 22, .99)
        self.words = [self.tile, self.hazard, self.warfare, self.start]
        ImageDraw.Draw(self.frame).rectangle((2, 286, 4, 309), fill=(255, 218, 132))

    def read(self, words):
        return game_start_controls(Page(7, (1, 7), self.frame, words))

    def test_selected_game_and_both_mode_tabs_prove_the_dashboard(self):
        point, regions = self.read(self.words)
        self.assertEqual(point, self.start.point)
        self.assertEqual(regions[1:], (self.tile.box, self.hazard.box, self.warfare.box))
        proof = _pixel_proof(self.frame, regions)
        self.assertTrue(heading_matches(self.frame, proof))
        for box in regions:
            with self.subTest(box=box):
                changed = self.frame.copy()
                ImageDraw.Draw(changed).rectangle(box, fill="gray")
                self.assertFalse(heading_matches(changed, proof))

    def test_unselected_tile_missing_mode_or_unrelated_start_stops(self):
        for changed in (
            [replace(self.tile, y=360), *self.words[1:]],  # Gold stripe belongs to another game.
            [self.tile, self.hazard, self.start],
            [self.tile, self.hazard, replace(self.warfare, y=439), self.start],
            [self.tile, self.hazard, self.warfare, replace(self.start, y=291)],
        ):
            with self.subTest(words=changed):
                self.assertIsNone(self.read(changed))

    def test_dashboard_with_partial_tab_uses_password_card_and_aligned_stats(self):
        card = Word("每日密码", 1003, 107, 60, 16, .99)
        caption = Word("点击查看今日密码", 1019, 132, 112, 14, .99)
        extraction = Word("撤离率", 365, 554, 42, 14, .99)
        defeats = Word("击败干员", 438, 555, 56, 14, .99)
        common = [self.tile, replace(self.hazard, text="烽火地"), self.start]
        anchors = [card, caption, extraction, defeats]
        point, boxes = self.read(common + anchors)
        self.assertEqual(point, self.start.point)
        self.assertEqual(boxes[1:], (self.tile.box, *(w.box for w in anchors), self.start.box))
        proof = _pixel_proof(self.frame, boxes)
        for box in boxes:
            changed = self.frame.copy()
            ImageDraw.Draw(changed).rectangle(box, fill="gray")
            self.assertFalse(heading_matches(changed, proof))
        for i, word in enumerate(anchors):
            with self.subTest(missing=word.text):
                self.assertIsNone(self.read(common + anchors[:i] + anchors[i+1:]))
        for i, moved in [(1, replace(caption, y=95)), (1, replace(caption, x=1120)),
                         (2, replace(extraction, y=590)), (3, replace(defeats, text="击败"))]:
            with self.subTest(moved=moved):
                self.assertIsNone(self.read(common + anchors[:i] + [moved] + anchors[i+1:]))
