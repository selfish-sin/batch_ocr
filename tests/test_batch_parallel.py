"""多批次并行（批次维度 + 引擎绑定）测试。"""

import os
from unittest.mock import patch

import main
from core.database import Database


class StubEngine:
    def __init__(self, *args, **kwargs):
        self.available = True
        self.init_error = None


def _db(tmp_path):
    return Database(str(tmp_path / "batch_ocr.db"))


def test_files_table_has_batch_id_and_index(tmp_path):
    db = _db(tmp_path)
    try:
        cols = {row[1] for row in db._exec("PRAGMA table_info(files)").fetchall()}
        assert "batch_id" in cols
        indexes = {row[1] for row in db._exec("PRAGMA index_list(files)").fetchall()}
        assert "idx_files_batch" in indexes
    finally:
        db.close()


def test_set_file_batch_and_batch_summary(tmp_path):
    db = _db(tmp_path)
    try:
        a = db.add_file("a.pdf", 10)
        b = db.add_file("b.pdf", 5)
        db.set_file_batch(a["id"], "batchA")
        db.set_file_batch(b["id"], "batchB")
        db.update_file_status(a["id"], "done")
        db.increment_processed(a["id"])

        rows = {r["batch_id"]: r for r in db.list_batches()}
        assert rows["batchA"]["files"] == 1
        assert rows["batchA"]["done_files"] == 1
        assert rows["batchB"]["pending_files"] == 1

        summary = db.get_batch_summary("batchA")
        assert summary["files"] == 1
        assert summary["total_pages"] == 10
        assert summary["processed_pages"] == 1

        empty = db.get_batch_summary("missing")
        assert empty["files"] == 0
        assert empty["batch_id"] == "missing"
    finally:
        db.close()


def test_derive_batch_id_from_dir_and_file(tmp_path):
    d = tmp_path / "books_甲"
    d.mkdir()
    f = d / "book.pdf"
    f.write_bytes(b"x")
    assert main._derive_batch_id(str(d)) == "books_甲"
    assert main._derive_batch_id(str(f)) == "books_甲"


def test_safe_batch_slug_keeps_chinese_and_replaces_separators():
    assert main._safe_batch_slug("A/B C") == "A_B_C"
    assert main._safe_batch_slug("批次-01") == "批次-01"
    assert main._safe_batch_slug("") == "default"


def test_output_workers_config_defaults_and_serial_override():
    cfg = main._load_config()
    assert cfg["batch"]["output_workers"] == 2
    assert cfg["generation"]["structure"]["budget_sec"] == 300
    assert cfg["generation"]["structure"]["layer_cooldown_sec"] == 1800
    assert main._output_workers({}) == 2
    assert main._output_workers({"batch": {"output_workers": 1}}) == 1
    assert main._output_workers({"batch": {"output_workers": 0}}) == 1
    assert main._output_workers({"batch": {"output_workers": "bad"}}) == 2


@patch("main.PaddleOCREngine", StubEngine)
@patch("main.XiaomiOCREngine", StubEngine)
@patch("main.RapidOCREngine", StubEngine)
def test_primary_flag_binds_extra_cloud_engine(monkeypatch):
    monkeypatch.setenv("MODELBEST_API_KEY", "unit-key")
    config = {
        "rapid": {"enabled": True},
        "xiaomi": {"enabled": False},
        "paddleocr": {"enabled": True},
        "modelbest": {"enabled": True, "rpm": 6000},
    }
    cards = {"slots": {"ocr": "rapid-ocr"},
             "visual_cards": [{"id": "rapid-ocr", "extra": {}}]}
    router, meta = main._create_ocr_router(
        config, cards, requested_card_id="modelbest")
    assert router.primary_engine_id == "modelbest"
    assert meta["card"]["id"] == "modelbest-ocr"


def test_extra_engines_absent_when_config_omits_them(tmp_path, monkeypatch):
    """默认 config 不含新引擎时，工厂返回空，不影响原有主引擎解析。"""
    # 工厂对 unisound 走「有 Key 就构建」的缺省开关，本机 .env 里有
    # U2OCR_API_KEY，不清掉就测不到「配置缺省即不构建」。
    monkeypatch.delenv("U2OCR_API_KEY", raising=False)
    monkeypatch.delenv("MODELBEST_API_KEY", raising=False)
    config = {"rapid": {"enabled": True}}
    from core.extra_engines import build_extra_engines
    assert build_extra_engines(config) == {}


def test_drain_output_futures_unpacks_run_output_tuple():
    """池化出书结果必须拆包，否则末尾汇总误报「无输出文件」（11-29 实测）。"""
    class _Future:
        def result(self):
            return (1, {"md": "a.md", "epub": "a.epub", "txt": "a.txt"})

    result = {"file": "a.pdf", "_output_future": _Future(),
              "output": {"status": "queued"}}
    main._drain_output_futures([result])
    assert result["output"] == {"md": "a.md", "epub": "a.epub", "txt": "a.txt"}
    assert "_output_future" not in result
