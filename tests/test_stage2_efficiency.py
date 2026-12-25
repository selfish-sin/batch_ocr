"""Stage 2 效率优化回归测试：RapidOCR 懒加载、二道云端空白页预检、lane 精确建池。"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import main
from core.ocr_engine import RapidOCREngine

# ── RapidOCREngine 懒加载 ──────────────────────────────────────────

def test_rapidocr_lazy_skips_init_until_ocr_image():
    calls = []

    class FakeRapid:
        def __call__(self, image):
            return [([[0, 0], [10, 0], [10, 10], [0, 10]], "hello", 0.99)], [0.01]

    def fake_init(self):
        calls.append("init")
        self.engine = FakeRapid()
        self.available = True

    with patch.object(RapidOCREngine, "_init_engine", fake_init), \
         patch("core.ocr_engine.importlib.util.find_spec", return_value=object()):
        eng = RapidOCREngine(lazy=True)
        assert calls == []
        assert eng.engine is None
        assert eng.available is True
        assert calls == []  # 探测 available 不触发模型加载

        res = eng.ocr_image(np.full((10, 10, 3), 255, dtype=np.uint8))
        assert res["text"] == "hello"
        assert calls == ["init"]

        # 第二次调用不再重复初始化
        res2 = eng.ocr_image(np.full((10, 10, 3), 255, dtype=np.uint8))
        assert res2["text"] == "hello"
        assert calls == ["init"]


def test_rapidocr_lazy_available_false_when_package_missing():
    with patch.object(RapidOCREngine, "_init_engine") as mock_init, \
         patch("core.ocr_engine.importlib.util.find_spec", return_value=None):
        eng = RapidOCREngine.create_engine(lazy=True)
        assert eng.available is False
        mock_init.assert_not_called()


def test_rapidocr_lazy_available_setter_controls_flag():
    with patch.object(RapidOCREngine, "_init_engine") as mock_init, \
         patch("core.ocr_engine.importlib.util.find_spec", return_value=object()):
        eng = RapidOCREngine(lazy=True)
        eng.available = False
        assert eng.available is False
        assert eng._init_attempted is True
        mock_init.assert_not_called()

        eng2 = RapidOCREngine(lazy=True)
        eng2.available = True
        assert eng2.available is True
        mock_init.assert_not_called()


def test_rapidocr_lazy_concurrent_ocr_image_initializes_once():
    calls = []
    barrier = threading.Barrier(4)

    class FakeRapid:
        def __call__(self, image):
            return [([[0, 0], [5, 0], [5, 5], [0, 5]], "ok", 0.95)], [0.0]

    def slow_init(self):
        calls.append(threading.get_ident())
        time.sleep(0.05)
        self.engine = FakeRapid()
        self.available = True

    with patch.object(RapidOCREngine, "_init_engine", slow_init):
        eng = RapidOCREngine(lazy=True)
        results = []
        lock = threading.Lock()

        def worker():
            barrier.wait()
            r = eng.ocr_image(np.zeros((8, 8, 3), dtype=np.uint8))
            with lock:
                results.append(r)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

    assert len(calls) == 1
    assert len(results) == 4
    assert all(r["text"] == "ok" for r in results)


def test_thread_local_ocr_router_creates_lazy_rapid():
    from core.ocr_router import OCREngineRouter

    base_rapid = MagicMock(spec=RapidOCREngine)
    base_rapid.confidence_threshold = 0.42
    base_rapid.available = True
    base = OCREngineRouter(
        rapid_engine=base_rapid,
        primary_engine=base_rapid,
        primary_engine_id="rapid",
    )
    with patch.object(RapidOCREngine, "_init_engine") as mock_init:
        clone = main._thread_local_ocr_router(base)
        assert clone is not base
        assert isinstance(clone.rapid, RapidOCREngine)
        assert clone.rapid._lazy is True
        assert clone.rapid.confidence_threshold == pytest.approx(0.42)
        mock_init.assert_not_called()


# ── 二道云端前空白页预检 ──────────────────────────────────────────

def _make_fake_db():
    db = MagicMock()
    return db


def test_filter_blank_pages_skips_blank_and_keeps_text_fallback(tmp_path):
    pdf_file = tmp_path / "sample.pdf"
    pdf_file.write_bytes(b"%PDF-1.4")
    white = np.full((100, 100, 3), 255, dtype=np.uint8)
    dark = np.zeros((100, 100, 3), dtype=np.uint8)

    db = _make_fake_db()
    results = {}
    with patch("main.pdf_to_images", return_value=[(1, white), (2, white), (3, dark)]):
        remaining = main._filter_blank_pages_before_cloud(
            db, 10, str(pdf_file), {1, 2, 3}, results,
            text_fallback={2: "第一章 绪论"},
        )

    assert remaining == {3}
    assert results[1]["engine"] == "blank_skip"
    assert results[1]["text"] == ""
    assert results[2]["engine"] == "pdf_text_fallback"
    assert results[2]["text"] == "第一章 绪论"
    assert 3 not in results
    assert db.increment_processed.call_count == 2
    assert db.update_page_ocr.call_count == 2


def test_filter_blank_pages_skips_when_too_many_pages(tmp_path):
    pdf_file = tmp_path / "big.pdf"
    pdf_file.write_bytes(b"%PDF-1.4")
    pnums = set(range(1, main._BLANK_PRECHECK_MAX_PAGES + 2))
    db = _make_fake_db()

    with patch("main.pdf_to_images") as mock_render:
        remaining = main._filter_blank_pages_before_cloud(
            db, 1, str(pdf_file), pnums, {},
        )

    assert remaining == pnums
    mock_render.assert_not_called()


def test_filter_blank_pages_skips_missing_or_non_pdf(tmp_path):
    img_file = tmp_path / "page.png"
    img_file.write_bytes(b"png")
    db = _make_fake_db()

    with patch("main.pdf_to_images") as mock_render:
        assert main._filter_blank_pages_before_cloud(
            db, 1, str(tmp_path / "missing.pdf"), {1}, {},
        ) == {1}
        assert main._filter_blank_pages_before_cloud(
            db, 1, str(img_file), {1}, {},
        ) == {1}
        mock_render.assert_not_called()


def test_filter_blank_pages_error_does_not_block_fallback(tmp_path):
    pdf_file = tmp_path / "broken.pdf"
    pdf_file.write_bytes(b"%PDF-1.4")
    db = _make_fake_db()

    with patch("main.pdf_to_images", side_effect=RuntimeError("render boom")):
        remaining = main._filter_blank_pages_before_cloud(
            db, 1, str(pdf_file), {1, 2}, {},
        )

    assert remaining == {1, 2}


def test_try_document_chain_skips_cloud_when_all_leftover_pages_blank(tmp_path):
    pdf_file = tmp_path / "blank_tail.pdf"
    pdf_file.write_bytes(b"%PDF-1.4")
    white = np.full((100, 100, 3), 255, dtype=np.uint8)

    second_cloud = MagicMock()
    second_cloud.available = True
    second_cloud.engine_id = "somark"
    ocr = SimpleNamespace(
        primary=object(),
        early_document_fallbacks=[second_cloud],
        document_fallbacks=[],
    )
    db = _make_fake_db()
    results = {}

    with patch("main.pdf_to_images", return_value=[(5, white)]):
        remaining, _used, tried = main._try_document_chain(
            db, ocr, 42, str(pdf_file), {5}, results,
            render_dpi=150, total_pages=5, filename="blank_tail",
            used_engine="mineru",
        )

    assert remaining == set()
    assert results[5]["engine"] == "blank_skip"
    assert tried == []
    second_cloud.ocr_document.assert_not_called()


# ── auto_dynamic lane 精确建池 ─────────────────────────────────────

def test_main_auto_pool_probe_cap_and_lane_sizing_present():
    src = (PROJECT_ROOT / "main.py").read_text(encoding="utf-8")
    assert "_probe_cap = min(auto_lanes, max(1, len(files)))" in src
    assert "lane_cards = list(auto_pool[:len(queue_files)]) if queue_files else []" in src
