import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import gui


class FakeVar:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value


class GuiMinerUTests(unittest.TestCase):
    def make_gui(self):
        return gui.BatchOCRGUI.__new__(gui.BatchOCRGUI)

    def test_default_cards_include_configurable_mineru(self):
        app = self.make_gui()
        cards = app._default_cards()
        mineru = next(card for card in cards["visual_cards"] if card["id"] == "mineru")
        self.assertEqual(mineru["base_url"], "http://127.0.0.1:8000")
        self.assertEqual(mineru["model_id"], "hybrid-engine")
        self.assertEqual(mineru["extra"]["root_dir"], r"D:\Games\MinerU")
        self.assertTrue(mineru["extra"]["auto_start"])

    def test_old_card_file_gains_mineru_without_changing_slot(self):
        app = self.make_gui()
        old = {
            "slots": {"ocr": "rapid-ocr"},
            "visual_cards": [
                {"id": "rapid-ocr", "name": "RapidOCR", "is_local": True, "extra": {}}
            ],
            "text_cards": [],
        }
        merged = app._ensure_builtin_cards(old)
        self.assertEqual(merged["slots"]["ocr"], "rapid-ocr")
        self.assertIn("mineru", [card["id"] for card in merged["visual_cards"]])

    def test_sync_env_uses_glm_card_even_when_mineru_is_selected(self):
        app = self.make_gui()
        app.cards = app._default_cards()
        app.cards["slots"]["ocr"] = "mineru"
        glm_card = next(card for card in app.cards["visual_cards"] if card["id"] == "glm-ocr")
        glm_card["api_key"] = "test-key"

        with tempfile.TemporaryDirectory() as tmp:
            fake_gui_file = str(Path(tmp) / "gui.py")
            with patch.object(gui, "__file__", fake_gui_file):
                app._sync_env_file()
            env_text = (Path(tmp) / ".env").read_text(encoding="utf-8")

        self.assertIn("GLM_API_KEY=test-key", env_text)

    def test_mineru_connection_dispatches_real_health_test(self):
        app = self.make_gui()
        app._update_status = Mock()
        app._test_mineru_card = Mock()
        card = next(
            card for card in app._default_cards()["visual_cards"] if card["id"] == "mineru"
        )

        app._do_test_connection(card, dialog="dialog")

        app._test_mineru_card.assert_called_once_with(card, "dialog")

    def test_process_command_uses_live_unsaved_ocr_selection(self):
        app = self.make_gui()
        app.input_var = FakeVar("input.pdf")
        app.output_var = FakeVar("output")
        app.workers_var = FakeVar(2)
        app.ocr_workers_var = FakeVar(0)
        app.max_inflight_var = FakeVar(0)
        app.force_var = FakeVar(False)
        app.force_ocr_var = FakeVar(True)
        app.out_md_var = FakeVar(True)
        app.slot_vars = {"ocr": FakeVar("mineru")}
        app.cards = app._default_cards()
        # 持久化槽位默认是 paddleocr 中层，但命令行必须用 GUI 当前未保存选择（mineru）
        self.assertEqual(app.cards["slots"]["ocr"], "paddleocr")

        command = app._build_process_cmd("main.py", ["recognize", "output"], ["md"])

        card_index = command.index("--ocr-card")
        self.assertEqual(command[card_index + 1], "mineru")
        self.assertIn("--force-ocr", command)


if __name__ == "__main__":
    unittest.main()
