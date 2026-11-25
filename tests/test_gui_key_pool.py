"""MinerU Key 池：纯函数与卡片映射（不创建窗口、不读真实 .env）。"""
import unittest

import gui


class NormalizeKeyPoolTests(unittest.TestCase):
    def test_splits_common_separators(self):
        self.assertEqual(gui.normalize_key_pool(" k1 , k2 ;k3\nk4 "),
                         ["k1", "k2", "k3", "k4"])

    def test_dedupes_and_keeps_order(self):
        """顺序即轮换顺序（第一位为主 Key），所以只去重、不排序。"""
        self.assertEqual(gui.normalize_key_pool(["b", "a", " b ", "c"]),
                         ["b", "a", "c"])

    def test_strips_quotes(self):
        self.assertEqual(gui.normalize_key_pool('"k1"'), ["k1"])
        self.assertEqual(gui.normalize_key_pool("'k1'"), ["k1"])

    def test_empty_inputs(self):
        for value in ("", None, [], ["", "  "]):
            self.assertEqual(gui.normalize_key_pool(value), [])


class PoolCardMappingTests(unittest.TestCase):
    def setUp(self):
        # 只借用映射方法，不跑 __init__（那里会建 Tk 窗口/托盘）
        self.g = gui.BatchOCRGUI.__new__(gui.BatchOCRGUI)

    def test_mineru_card_maps_to_pool(self):
        card = {"id": "mineru-ocr"}
        self.assertEqual(self.g._pool_env_for_card(card), "MINERU_API_KEYS")
        self.assertEqual(self.g._pool_fallback_env(card), "MINERU_API_KEY")

    def test_card_without_pool(self):
        card = {"id": "custom_deepseek"}
        self.assertEqual(self.g._pool_env_for_card(card), "")
        self.assertEqual(self.g._pool_fallback_env(card), "")

    def test_pool_names_come_before_single_key(self):
        """池优先：.env 取值顺序必须保持 _ENV_KEY_FOR_CARD 的元组顺序。"""
        self.assertEqual(self.g._card_env_names({"id": "mineru-ocr"}),
                         ("MINERU_API_KEYS", "MINERU_API_KEY"))


class CloudCardNoteTests(unittest.TestCase):
    """额度/限免信息必须在 UI 卡片上写清楚（2026-11-25 计费口径事故后用户要求）。"""

    def test_default_cards_carry_billing_notes(self):
        cards = gui.BatchOCRGUI._default_cards(None)
        by_id = {c["id"]: c for c in cards["visual_cards"]}
        self.assertIn("2026-12-31 10:00", by_id["xf-ocr"]["note"])
        self.assertIn("限免", by_id["xf-ocr"]["name"],
                      "优惠信息要写在模型名后面，用户一眼能看到")
        self.assertIn("20,000 页/天", by_id["paddle-cloud"]["note"])
        self.assertIn("190 页/块", by_id["mineru-ocr"]["note"],
                      "MinerU 按块计份，不能让人以为是按本")

    def test_existing_card_gets_note_and_legacy_name(self):
        g = gui.BatchOCRGUI.__new__(gui.BatchOCRGUI)
        cards = {
            "slots": {"ocr": "xf-ocr"},
            "visual_cards": [{
                "id": "xf-ocr",
                "name": "讯飞 MaaS OCR（逐页 / xoppaddleocrv16）",
                "type": "visual",
            }],
            "text_cards": [],
        }
        out = g._ensure_builtin_cards(cards)
        card = next(c for c in out["visual_cards"] if c["id"] == "xf-ocr")
        self.assertEqual(card["name"],
                         "讯飞 MaaS OCR（逐页 / xoppaddleocrv16）· 限免至 12-31")
        self.assertIn("2026-12-31", card["note"])

    def test_user_renamed_card_is_not_overwritten(self):
        g = gui.BatchOCRGUI.__new__(gui.BatchOCRGUI)
        cards = {
            "slots": {"ocr": "xf-ocr"},
            "visual_cards": [{"id": "xf-ocr", "name": "我的讯飞", "type": "visual"}],
            "text_cards": [],
        }
        out = g._ensure_builtin_cards(cards)
        card = next(c for c in out["visual_cards"] if c["id"] == "xf-ocr")
        self.assertEqual(card["name"], "我的讯飞")


if __name__ == "__main__":
    unittest.main()
