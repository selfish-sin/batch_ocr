"""PaddleOCR-VL 文档级适配器（全离线 mock）。"""

import json
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import main
from core.database import Database
from core.paddleocr_vl_cloud import (
    PaddleVLEngine,
    PaddleVLError,
    pages_from_jsonl,
)


def _jsonl(one_page_texts):
    results = [{"markdown": {"text": text, "images": {}}}
               for text in one_page_texts]
    return json.dumps({"result": {"layoutParsingResults": results}}) + "\n"


class FakeClient:
    def __init__(self, fail_times=0):
        self.fail_times = fail_times
        self.submits = []
        self.max_retries = 5
        self.request_timeout = 1.0

    def submit(self, path):
        self.submits.append(path)
        return f"job-{len(self.submits)}"

    def wait(self, job_id):
        if self.fail_times > 0:
            self.fail_times -= 1
            raise PaddleVLError("task_failed", "服务端 500", retryable=True)
        return {"state": "done", "resultUrl": {"jsonUrl": "http://result"}}

    def download_jsonl(self, url):
        return _jsonl(["第一页正文", "第二页正文"])


def test_pages_from_jsonl_maps_in_chunk_order():
    assert pages_from_jsonl(_jsonl(["甲", "乙"]), [7, 9]) == {7: "甲", 9: "乙"}


def test_pages_from_jsonl_ignores_extra_results():
    assert pages_from_jsonl(_jsonl(["甲", "乙", "丙"]), [7]) == {7: "甲"}


def test_engine_retries_retryable_server_failure():
    engine = PaddleVLEngine(token="t", chunk_pages=25)
    engine.client = FakeClient(fail_times=2)
    ids: list[str] = []
    with patch("core.paddleocr_vl_cloud.time.sleep") as sleep:
        got, attempts, gate = engine._parse_one("book.pdf", [1, 2], None, ids, [])
    assert gate is None
    assert got == {1: "第一页正文", 2: "第二页正文"}
    assert attempts == 3
    assert sleep.call_count == 2
    # 每次重提都是一个新云端任务：per-call 局部列表里应有 3 条
    assert len(ids) == 3


def test_engine_gives_up_after_max_retries():
    engine = PaddleVLEngine(token="t", chunk_pages=25)
    engine.client = FakeClient(fail_times=10)
    with patch("core.paddleocr_vl_cloud.time.sleep"):
        try:
            engine._parse_one("book.pdf", [1], None)
        except PaddleVLError as exc:
            assert exc.retryable is True
        else:
            raise AssertionError("应当重试耗尽后失败")


def test_ocr_document_chunks_25_pages_and_maps_original_numbers(monkeypatch):
    engine = PaddleVLEngine(token="t", chunk_pages=25)
    seen = []

    def fake_parse(path, chunk_pages, assets_dir, submission_ids=None, records=None):
        seen.append(list(chunk_pages))
        return ({pn: f"text-{pn}" for pn in chunk_pages}, 1, None)

    monkeypatch.setattr(engine, "_parse_one", fake_parse)
    monkeypatch.setattr("core.paddleocr_vl_cloud._build_chunk_pdf",
                        lambda path, pages: (f"tmp-{len(seen)}", True))
    monkeypatch.setattr("core.paddleocr_vl_cloud._safe_remove", lambda path: None)

    res = engine.ocr_document("book.pdf", list(range(1, 31)))
    assert [len(c) for c in seen] == [25, 5]
    assert res["pages"][1] == "text-1"
    assert res["pages"][30] == "text-30"
    assert res["ok"] is True


def test_quota_error_cools_until_next_midnight():
    """额度耗尽当日停手（对齐 TeleOCR / SoMark），不是 60s 瞬时重试。"""
    engine = PaddleVLEngine(token="t", chunk_pages=25)
    engine._mark_failure("quota_error")
    assert engine.available is False
    assert engine._cooldown_until - time.time() > 60.0


def test_ocr_document_without_token_is_unavailable():
    engine = PaddleVLEngine(token="", token_env="NO_SUCH_PADDLE_TOKEN")
    res = engine.ocr_document("book.pdf", [1])
    assert res["ok"] is False
    assert engine.take_usage()[0]["error_type"] == "missing_api_key"


def test_pages_from_jsonl_downloads_images(tmp_path):
    payload = json.dumps({"result": {"layoutParsingResults": [{
        "markdown": {
            "text": "正文\n<div style=\"text-align:center\"><img src=\"images/fig1.jpg\" /></div>",
            "images": {"images/fig1.jpg": "http://img/fig1.jpg"},
        }
    }]}}) + "\n"

    class Resp:
        status_code = 200
        headers = {"Content-Type": "image/jpeg"}
        content = b"\xff\xd8\xff" + b"x" * 20

    with patch("core.paddleocr_vl_cloud.requests.get", return_value=Resp()):
        pages = pages_from_jsonl(payload, [3], assets_dir=str(tmp_path))
    assert "![](images/" in pages[3]
    assert "<img" not in pages[3] and "<div" not in pages[3]
    assert "images/fig1.jpg" not in pages[3]
    files = list((Path(tmp_path) / "images").iterdir())
    assert len(files) == 1
    assert files[0].read_bytes().startswith(b"\xff\xd8\xff")


def test_ledger_failure_blocks_submit():
    """账本预留失败：一个请求都不发，页错误带 ledger_error。"""
    engine = PaddleVLEngine(token="t", chunk_pages=25)
    engine.client = FakeClient()
    engine.submission_sink = lambda rec, heartbeat=False: {
        "ok": False, "error_type": "ledger_error", "pages": []}
    got, attempts, gate = engine._parse_one("book.pdf", [1, 2], None)
    assert got == {} and attempts == 0
    assert set(gate or {}) == {1, 2}
    assert "ledger_error" in (gate or {})[1]
    assert engine.client.submits == []


def test_same_engine_pending_pages_skip_chunk():
    """同家未决提交覆盖本块：不发请求，错误为 submission_pending。"""
    engine = PaddleVLEngine(token="t", chunk_pages=25)
    engine.client = FakeClient()
    engine.submission_sink = lambda rec, heartbeat=False: {
        "ok": True, "pages": []}
    got, attempts, gate = engine._parse_one("book.pdf", [1, 2], None)
    assert got == {} and attempts == 0
    assert "submission_pending" in (gate or {})[1]
    assert engine.client.submits == []


def test_partial_reservation_abandons_chunk():
    """只预留到部分页：本块整块跳过，并用 abandon 释放刚写的预留。"""
    engine = PaddleVLEngine(token="t", chunk_pages=25)
    engine.client = FakeClient()
    seen = []

    def _sink(rec, heartbeat=False):
        seen.append(dict(rec))
        if rec.get("abandon"):
            return {"ok": True, "pages": []}
        rec["pages"] = [1]
        return {"ok": True, "pages": [1]}

    engine.submission_sink = _sink
    got, attempts, gate = engine._parse_one("book.pdf", [1, 2], None)
    assert got == {} and attempts == 0
    assert "submission_pending" in (gate or {})[1]
    assert any(r.get("abandon") for r in seen)
    assert engine.client.submits == []


def _paddle_ledger_run(fail_times, monkeypatch):
    """用真实账本跑一次文档级识别（全离线 mock 云端）。"""
    tmp = tempfile.mkdtemp()
    db = Database(os.path.join(tmp, "t.db"))
    book = os.path.join(tmp, "book.pdf")
    db.add_file(book, 2)
    fid = db.get_file_by_path(book)["id"]

    engine = PaddleVLEngine(token="t", chunk_pages=25)
    engine.client = FakeClient(fail_times=fail_times)
    engine.submission_sink = main._make_submission_sink(db, fid, engine.engine_id)
    monkeypatch.setattr("core.paddleocr_vl_cloud._build_chunk_pdf",
                        lambda path, pages: ("tmp-chunk", True))
    monkeypatch.setattr("core.paddleocr_vl_cloud._safe_remove", lambda path: None)
    with patch("core.paddleocr_vl_cloud.time.sleep"):
        res = engine.ocr_document(book, [1, 2])
    main._finalize_submission_records(db, res)
    return db, fid, res


def test_retry_submits_create_independent_ledger_rows(monkeypatch):
    """每次重提是独立远端任务：3 次 submit = 3 行独立账本与 3 个 job_id。"""
    db, fid, res = _paddle_ledger_run(fail_times=2, monkeypatch=monkeypatch)
    rows = db.list_submissions(file_id=fid)
    assert len(rows) == 3
    assert {r["submission_id"] for r in rows} == {"job-1", "job-2", "job-3"}
    assert len({r["idempotency_key"] for r in rows}) == 3
    assert all(r["status"] == "resolved" for r in rows)
    assert all(r["billing_units"] == 1 for r in rows)
    assert all(json.loads(r["pages_json"]) == [1, 2] for r in rows)
    assert res["submission_ids"] == ["job-1", "job-2", "job-3"]


def test_retry_exhausted_keeps_all_job_ids_recoverable(monkeypatch):
    """重试耗尽时所有已发任务都保留独立账本行，重启可逐个按 ID 取回。"""
    db, fid, res = _paddle_ledger_run(fail_times=10, monkeypatch=monkeypatch)
    assert res["ok"] is False
    rows = db.get_recoverable_submissions(fid)
    assert len(rows) == 6  # max_retries=5 → 首次 + 5 次重提
    assert {r["submission_id"] for r in rows} == {f"job-{i}" for i in range(1, 7)}
    # 同家页仍受未决提交抑制，不会导致重传
    assert db.get_unreserved_submission_pages(fid, "paddleocr-vl", [1, 2]) == []


def test_default_model_is_1_8_and_legacy_card_override_works():
    """官方异步 API 已支持 PaddleOCR-VL-1.8；旧卡片 id 仍可提供参数覆盖。"""
    from core.extra_engines import _card_override
    from core.paddleocr_vl_cloud import DEFAULT_MODEL
    assert DEFAULT_MODEL == "PaddleOCR-VL-1.8"
    legacy = {"visual_cards": [{"id": "paddleocr-vl-1.6",
                                "model_id": "PaddleOCR-VL-1.6",
                                "extra": {"qpm": 30}}]}
    assert _card_override(legacy, "paddleocr-vl-1.8").get("rpm") == 30
    assert _card_override(legacy, "paddleocr-vl-1.8").get("model") == "PaddleOCR-VL-1.6"

