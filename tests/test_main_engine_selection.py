import unittest
from unittest.mock import patch

import main


class StubEngine:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.available = True
        self.init_error = None


class MainEngineSelectionTests(unittest.TestCase):
    def cards(self, card):
        return {"slots": {"ocr": card["id"]}, "visual_cards": [card]}

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.MinerUOCREngine", StubEngine)
    @patch("main.GLMOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_selects_glm_mineru_and_rapid_primaries(self):
        config = {
            "rapid": {"enabled": True},
            "glm": {"enabled": True},
            "paddleocr": {"enabled": True},
            "mineru": {"enabled": True},
        }
        cases = (
            ({"id": "glm-ocr", "model_id": "glm-ocr", "extra": {}}, "glm"),
            ({"id": "mineru", "model_id": "hybrid-engine", "is_local": True, "extra": {}}, "mineru"),
            ({"id": "paddleocr", "model_id": "PP-OCRv5_mobile", "is_local": True, "extra": {}}, "paddleocr"),
            ({"id": "rapid-ocr", "is_local": True, "extra": {}}, "rapid"),
        )
        for card, expected in cases:
            with self.subTest(expected=expected):
                router, _meta = main._create_ocr_router(config, self.cards(card))
                self.assertEqual(router.primary_engine_id, expected)
                if expected == "rapid":
                    self.assertIs(router.primary, router.rapid)

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.MinerUOCREngine", StubEngine)
    @patch("main.GLMOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_explicit_card_overrides_persisted_slot(self):
        config = {
            "rapid": {"enabled": True},
            "glm": {"enabled": True},
            "paddleocr": {"enabled": True},
            "mineru": {"enabled": True},
        }
        cards = {
            "slots": {"ocr": "glm-ocr"},
            "visual_cards": [
                {"id": "glm-ocr", "name": "GLM-OCR", "model_id": "glm-ocr", "extra": {}},
                {"id": "mineru", "name": "MinerU", "model_id": "hybrid-engine", "is_local": True, "extra": {}},
                {"id": "paddleocr", "name": "PaddleOCR", "model_id": "PP-OCRv5_mobile", "is_local": True, "extra": {}},
            ],
        }

        router, meta = main._create_ocr_router(config, cards, requested_card_id="mineru")

        self.assertEqual(router.primary_engine_id, "mineru")
        self.assertEqual(meta["config_source"], "--ocr-card")
        self.assertEqual(meta["card"]["id"], "mineru")

    @patch("main.PaddleOCREngine")
    @patch("main.RapidOCREngine")
    def test_invalid_explicit_card_is_rejected(self, rapid_engine, paddle_engine):
        with self.assertRaisesRegex(ValueError, "missing-card"):
            main._create_ocr_router(
                {"rapid": {"enabled": True}, "glm": {"enabled": True}, "paddleocr": {"enabled": True}},
                self.cards({"id": "glm-ocr", "extra": {}}),
                requested_card_id="missing-card",
            )
        rapid_engine.assert_not_called()
        paddle_engine.assert_not_called()

    @patch("main.PaddleOCREngine", StubEngine)
    @patch("main.GLMOCREngine", StubEngine)
    @patch("main.RapidOCREngine", StubEngine)
    def test_pure_cli_uses_persisted_slot_and_summary_has_no_secret(self):
        card = {
            "id": "glm-ocr",
            "name": "GLM-OCR",
            "model_id": "glm-ocr",
            "api_key": "must-not-appear",
            "extra": {},
        }
        router, meta = main._create_ocr_router(
            {"rapid": {"enabled": True}, "glm": {"enabled": True}, "paddleocr": {"enabled": True}},
            self.cards(card),
        )

        summary = main._format_ocr_config_summary(meta, router, rapid_ok=True, paddle_ok=True)

        self.assertEqual(meta["config_source"], "model_cards.json:slots.ocr")
        self.assertIn("card_id=glm-ocr", summary)
        self.assertIn("card_name=GLM-OCR", summary)
        self.assertIn("model_id=glm-ocr", summary)
        self.assertIn("primary=glm", summary)
        self.assertIn("rapid_fallback=ready", summary)
        self.assertNotIn("must-not-appear", summary)


if __name__ == "__main__":
    unittest.main()
