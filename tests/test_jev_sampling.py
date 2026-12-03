"""Jev 块级质量抽查：抽样、裁块、落库与失败隔离。"""

import io

import numpy as np
from PIL import Image

from core.database import Database
from core.jev_sampling import (
    crop_block,
    judge_and_store,
    judge_config,
    sample_blocks,
)


class FixedRNG:
    def __init__(self, values):
        self.values = list(values)

    def random(self):
        return self.values.pop(0)


class FakeJevClient:
    model = "fake-jev"

    def __init__(self, probs):
        self.probs = list(probs)
        self.calls = []

    def score(self, image, text, category="text"):
        self.calls.append((image, text, category))
        if text == "broken text":
            raise RuntimeError("jev down")
        return {"prob_yes": self.probs.pop(0), "verdict": "pass"}


def test_judge_config_defaults_off():
    assert judge_config({}) == {
        "enabled": False, "sample_rate": 0.05, "max_blocks_per_book": 20,
    }
    cfg = {"ocr": {"judge": {"enabled": "true", "sample_rate": 2,
                             "max_blocks_per_book": -3}}}
    out = judge_config(cfg)
    assert out["enabled"] is True
    assert out["sample_rate"] == 1.0
    assert out["max_blocks_per_book"] == 0


def test_sample_blocks_filters_and_caps():
    words = [
        {"text": "短", "bbox": [0, 0, 10, 10]},
        {"text": "no bbox", "bbox": None},
        {"text": "足够长的文本", "bbox": [0, 0, 20, 20]},
        {"text": "另一块文本", "bbox": [2, 2, 22, 22]},
    ]
    picked = sample_blocks(words, rate=1.0, cap=1, rng=FixedRNG([0, 0]))
    assert picked == [{"text": "足够长的文本", "bbox": [0, 0, 20, 20]}]
    assert sample_blocks(words, rate=0.0, cap=10) == []


def test_crop_block_accepts_array_and_clamps_bbox():
    img = np.full((30, 40, 3), 255, dtype=np.uint8)
    blob = crop_block(img, [35, 25, 100, 100])
    with Image.open(io.BytesIO(blob)) as cropped:
        assert cropped.size == (5, 5)


def test_judge_and_store_persists_and_isolates_errors(tmp_path):
    db = Database(str(tmp_path / "judge.db"))
    try:
        words = [
            {"text": "good text", "bbox": [0, 0, 20, 20]},
            {"text": "broken text", "bbox": [0, 0, 20, 20]},
            {"text": "low text here", "bbox": [0, 0, 20, 20]},
        ]
        client = FakeJevClient([0.98, 0.12])
        img = np.full((30, 40, 3), 255, dtype=np.uint8)
        stat = judge_and_store(client, db, 7, 3, words, img, rate=1.0, cap=3,
                               rng=FixedRNG([0, 0, 0]))
        assert stat == {"scored": 2, "low": 1, "errors": 1, "sampled": 3}
        assert len(client.calls) == 3

        summary = db.judge_summary(7)
        assert summary["scored"] == 2
        assert summary["low"] == 1
        assert summary["mean_prob"] == (0.98 + 0.12) / 2
        assert db.judge_summary(999)["scored"] == 0
    finally:
        db.close()


def test_main_jev_defaults_off_no_client():
    import main

    main._init_jev_run({}, {})
    assert main._JEV_CONFIG["enabled"] is False
    assert main._jev_client() is None
