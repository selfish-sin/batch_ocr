"""页级 OCR 并发默认值：云端逐页 2，本地/文档级/编排层 1。"""

import unittest
from types import SimpleNamespace

import gui
import main


class OcrWorkersDefaultTests(unittest.TestCase):
    def test_cloud_per_page_lanes_default_to_two(self):
        for pid in ("xf-ocr", "deepseek-ocr", "modelbest-ocr"):
            with self.subTest(pid=pid):
                self.assertEqual(main.default_ocr_workers_for_primary(pid), 2)

    def test_local_document_and_auto_lanes_stay_at_one(self):
        for pid in ("xiaomi-ocr", "paddleocr", "rapid", "mineru-ocr",
                    "auto-ocr", "u2-ocr", "paddleocr-vl-1.6", "somark-ocr"):
            with self.subTest(pid=pid):
                self.assertEqual(main.default_ocr_workers_for_primary(pid), 1)

    def test_real_engine_id_is_also_checked(self):
        """自建卡 id 可能是 custom_<ts>，真实 engine_id 仍能判出文档级。"""
        self.assertEqual(
            main.default_ocr_workers_for_primary(
                "custom_123", SimpleNamespace(engine_id="unisound")),
            1)

    def test_gui_auto_preset_matches_cli_default(self):
        preset = next(p for p in gui._CONC_PRESETS if p["label"] == "自动分发（推荐）")
        self.assertEqual(preset["ocr_workers"], 2)
        self.assertIn("2 页并行", preset["hint"])


if __name__ == "__main__":
    unittest.main()
