"""工作槽位显示名：下拉显示 name、slot 存 id（用户改名必须看得见）。"""

import unittest

from gui import card_display_options


class TestCardDisplayOptions(unittest.TestCase):
    def setUp(self):
        self.cards = {"visual_cards": [
            {"id": "custom_1795848732", "name": "u2-ocr"},
            {"id": "mineru-ocr", "name": "MinerU Cloud"},
            {"id": "auto-ocr", "name": ""},
        ]}

    def test_uses_display_name_not_id(self):
        opts = dict(card_display_options(self.cards))
        self.assertIn("u2-ocr", opts)
        self.assertEqual(opts["u2-ocr"], "custom_1795848732")
        self.assertNotIn("custom_1795848732", opts)

    def test_empty_name_falls_back_to_id(self):
        opts = dict(card_display_options(self.cards))
        self.assertIn("auto-ocr", opts)
        self.assertEqual(opts["auto-ocr"], "auto-ocr")

    def test_duplicate_names_disambiguated_by_id(self):
        cards = {"visual_cards": [
            {"id": "id-a", "name": "同名"},
            {"id": "id-b", "name": "同名"},
        ]}
        opts = card_display_options(cards)
        self.assertEqual(len(opts), 2)
        self.assertEqual(len({lab for lab, _ in opts}), 2)
        # 与既有 _task_card_options 口径一致：首张保留原名，后续重名加 id 后缀
        self.assertEqual(dict(opts)["同名"], "id-a")
        self.assertEqual(dict(opts)["同名 [id-b]"], "id-b")

    def test_long_name_truncated(self):
        cards = {"visual_cards": [
            {"id": "x", "name": "一个非常非常非常非常非常非常非常长的模型名称"},
        ]}
        lab, cid = card_display_options(cards, max_label=6)[0]
        self.assertEqual(lab, "一个非常非常…"[:7])
        self.assertEqual(cid, "x")

    def test_missing_or_invalid_pool(self):
        self.assertEqual(card_display_options({}), [])
        self.assertEqual(card_display_options(None), [])
        self.assertEqual(card_display_options({"visual_cards": [
            {"id": "", "name": "无 id"},
        ]}), [])

    def test_roundtrip_id_preserved(self):
        opts = card_display_options(self.cards)
        by_label = dict(opts)
        for expected_id in ("custom_1795848732", "mineru-ocr", "auto-ocr"):
            label = next(lab for lab, cid in opts if cid == expected_id)
            self.assertEqual(by_label[label], expected_id)


if __name__ == "__main__":
    unittest.main()
