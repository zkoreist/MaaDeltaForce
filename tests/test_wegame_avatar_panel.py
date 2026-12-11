import unittest
from unittest.mock import Mock

from PIL import Image

from agent.wegame_binding_controls import BindingControls, Page, Word


def label(text, x, y, scale=1):
    return Word(text, x, y, 52*scale, 13*scale, .99)


class AvatarPanelTests(unittest.TestCase):
    def setUp(self):
        self.adapter = BindingControls.__new__(BindingControls)
        self.adapter._tasker = object()
        self.adapter._words = Mock(return_value=[])
        self.image = Image.new("RGB", (1280, 720))
        self.labels = [label("个人设置", 1000, 162), label("我的资产", 1000, 206),
                       label("切换用户", 1000, 250)]

    def page(self, words):
        return Page(7, (1, 7), self.image, words)

    def test_exact_column_labels_above_switch(self):
        self.assertEqual(self.adapter._switch_point(self.page(self.labels)), self.labels[-1].point)
        self.adapter._words.assert_not_called()

    def test_text_in_ads_wrong_menu_or_scattered_across_columns_cannot_switch(self):
        settings, assets, switch = self.labels
        for words in ([switch], [label("切换用户", 465, 251)],
                      [label("个人设置", 870, 162), assets, switch],
                      [label("帮助反馈", 1000, 162), assets, switch],
                      [settings, label("我的资产", 1000, 85), switch]):
            with self.subTest(words=words):
                self.assertIsNone(self.adapter._switch_point(self.page(words)))

    def test_enlarged_panel_fallback_maps_ocr_box_back_to_window(self):
        left, top = int(.64*self.image.width), int(.05*self.image.height)
        self.adapter._words.return_value = [
            label(w.text, 2*(w.x-left), 2*(w.y-top), 2) for w in self.labels]
        self.assertEqual(self.adapter._switch_point(self.page([])), self.labels[-1].point)
        self.assertLess(self.adapter._words.call_args.args[0].width, self.image.width)
