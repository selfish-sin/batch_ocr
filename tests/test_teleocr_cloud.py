"""天翼星辰 TeleOCR-Parse 适配器离线回归（全部 mock，零网络零额度）。"""

from unittest.mock import Mock, patch

import pytest
import requests

from core.teleocr_cloud import (
    MAX_IMAGE_BYTES,
    TeleOCRClient,
    TeleOCRError,
    TeleOCRParseEngine,
    _classify,
    pages_from_result,
)


class _Resp:
    def __init__(self, payload=None, status=200, text=""):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self.text = text

    def json(self):
        return self._payload


def _done(pages=None, markdown=""):
    words = {"pages": pages or [], "markdown": markdown}
    return {"code": 10000, "flag": 1, "seqid": "s1",
            "data": {"words_result": [words]}}


def _page(idx, text):
    return {"page_id": idx, "content": [{"type": "text", "text": text}]}


class _Clock:
    """可控时钟：只替换目标模块里的 time，不影响 pytest/其它模块。"""

    def __init__(self, now=1000.0):
        self.now = now
        self.sleeps = []

    def time(self):
        return self.now

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


# ── 页码映射 / 结果解析 ──────────────────────────────────────────

def test_page_id_zero_based_maps_with_content_types():
    result = {"data": {"words_result": [{
        "markdown": "# 整块",
        "pages": [
            {"page_id": 0, "content": [
                {"index": 0, "type": "title", "text": "第一章"},
                {"index": 1, "type": "text", "text": "正文"},
            ]},
            {"page_id": 1, "content": [
                {"index": 0, "type": "equation", "text": "E=mc^2"},
                {"index": 1, "type": "table",
                 "blocks": [{"table_body": {"html": "<table><td>甲</td></table>"}}]},
                {"index": 2, "type": "image",
                 "blocks": [{"image_caption": {"content": "图 1 说明"}}]},
            ]},
        ],
    }]}}
    pages, errors = pages_from_result(result, [11, 12])
    assert pages[11] == "第一章\n\n正文"
    assert "E=mc^2" in pages[12]
    assert "<table>" in pages[12]
    assert "图 1 说明" in pages[12]
    assert errors == {}


def test_page_id_regression_does_not_shift_one_page():
    """回归：page_id=1 必须映射块内第 2 页，不能按 1 基错回第 1 页。"""
    pages, errors = pages_from_result(_done([_page(1, "第二页")]), [11, 12])
    assert pages == {12: "第二页"}
    assert 11 not in pages
    assert errors == {}


def test_out_of_range_page_id_is_explicit_error():
    pages, errors = pages_from_result(_done([_page(2, "越界")]), [11, 12])
    assert pages == {}
    assert "越界" in errors[11]


def test_markdown_fallback_only_without_paged_content():
    pages, errors = pages_from_result(_done([], "# 整本兜底"), [7, 8])
    assert pages == {7: "# 整本兜底"}
    assert "未返回分页结果" in errors[7]
    assert 8 not in pages  # 不能把整本 md 塞进每一页


def test_empty_result_stays_empty():
    assert pages_from_result(_done([]), [1, 2]) == ({}, {})


# ── 错误分类 ────────────────────────────────────────────────────

@pytest.mark.parametrize("code,status,message,expected", [
    (10000, 200, "", "ok"),
    (10304, 200, "参数超出限制", "bad_request"),
    (10202, 200, "推理异常", "server_error"),
    (10203, 200, "上传结果存储异常", "server_error"),
    (10903, 200, "执行失败", "server_error"),
    (9999, 200, "今日免费额度不足", "quota_error"),
    (10903, 200, "免费额度已用完", "quota_error"),
    (9999, 200, "Invalid API key", "auth_error"),
    (9999, 200, "违规内容", "sensitive_content"),
    (None, 401, "", "auth_error"),
    (None, 403, "", "auth_error"),
    (None, 429, "", "rate_limited"),
    (None, 500, "", "server_error"),
    (None, 400, "", "bad_request"),
])
def test_classify(code, status, message, expected):
    assert _classify(code, status, message) == expected


def test_network_and_timeout_are_typed_not_bare():
    for exc, expected in ((requests.Timeout("slow"), "timeout"),
                          (requests.ConnectionError("offline"), "network_error")):
        client = TeleOCRClient("k", base_url="http://tele.test/aipaas")
        with patch("core.teleocr_cloud.requests.post", side_effect=exc):
            with pytest.raises(TeleOCRError) as caught:
                client.submit("b64")
        assert caught.value.error_type == expected


def test_query_payload_error_is_typed():
    client = TeleOCRClient("k", base_url="http://tele.test/aipaas")
    with patch("core.teleocr_cloud.requests.get",
               return_value=_Resp({"code": 10903, "message": "免费额度不足"})):
        with pytest.raises(TeleOCRError) as caught:
            client.query("req-1")
    assert caught.value.error_type == "quota_error"
    assert caught.value.code == 10903


def test_submit_payload_uses_pull_and_zero_based_pages():
    client = TeleOCRClient("k", base_url="http://tele.test/aipaas")
    with patch("core.teleocr_cloud.requests.post",
               return_value=_Resp({"code": 10000, "flag": 1, "requestId": "req-1"})) as post:
        rid = client.submit("b64", needed_pages=[0, 1])
    assert rid == "req-1"
    url = post.call_args.args[0]
    assert url == "http://tele.test/aipaas/ocr/v1/xingchenOcr/multimodal"
    body = post.call_args.kwargs["json"]
    assert body["return_mode"] == 1
    assert body["image_type"] == 1
    assert body["needed_pages"] == [0, 1]
    assert 1 <= len(body["seqid"]) <= 32
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer k"


# ── 1 QPS 限流 / 取消 / 轮询 ────────────────────────────────────

def test_one_qps_applies_to_submit_and_poll(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr("core.rate_limiter.time", clock)
    client = TeleOCRClient("k", base_url="http://tele.test/aipaas", qps=1,
                           poll_interval=0)
    assert client.limiter.interval == pytest.approx(1.0)
    good = _Resp({"code": 10000, "flag": 1, "requestId": "req-1"})
    with patch("core.teleocr_cloud.requests.post", return_value=good):
        client.submit("a")
        client.submit("b")
    with patch("core.teleocr_cloud.requests.get", return_value=_Resp(_done())):
        client.query("req-1")
    assert len(clock.sleeps) == 2
    assert all(sec == pytest.approx(1.0) for sec in clock.sleeps)


def test_cancel_probe_blocks_polling():
    client = TeleOCRClient("k", base_url="http://tele.test/aipaas",
                           cancel_check=lambda: True)
    with patch("core.teleocr_cloud.requests.get") as get:
        with pytest.raises(TeleOCRError) as caught:
            client.wait_async("req-1")
    assert caught.value.error_type == "cancelled"
    get.assert_not_called()


def test_pull_polling_waits_until_done(monkeypatch):
    monkeypatch.setattr("core.teleocr_cloud.time.sleep", lambda _sec: None)
    client = TeleOCRClient("k", base_url="http://tele.test/aipaas",
                           poll_interval=0, task_timeout=30)
    pending = _Resp({"code": 10000, "flag": 0})
    done = _Resp(_done([_page(0, "正文")]))
    with patch("core.teleocr_cloud.requests.get", side_effect=[pending, done]) as get:
        result = client.wait_async("req-42")
    assert get.call_count == 2
    assert get.call_args.kwargs["params"] == {"requestId": "req-42"}
    assert get.call_args.args[0].endswith("/lm/v1/asyncResult/query")
    assert pages_from_result(result, [9])[0] == {9: "正文"}


# ── 引擎契约 ────────────────────────────────────────────────────

class _FakeClient:
    def __init__(self, result=None, error=None):
        self.result = result if result is not None else _done(
            [_page(0, "甲"), _page(1, "乙")])
        self.error = error
        self.calls = []

    def submit(self, image_base64, needed_pages=None, seqid=None):
        self.calls.append(("submit", needed_pages, len(image_base64)))
        return "req-1"

    def wait_async(self, request_id):
        if self.error:
            raise self.error
        return self.result


def test_engine_flags_and_missing_key():
    engine = TeleOCRParseEngine(api_key="", api_key_env="NO_SUCH_ENV_TELEOCR")
    assert engine.engine_id == "teleocr-parse"
    assert engine.document_level is True
    assert engine.per_page_supported is False
    assert engine.billing == "pages"
    assert engine.requires_single_worker is True
    assert engine.available is False
    res = engine.ocr_document("book.pdf", [1])
    assert res["ok"] is False
    assert engine.take_usage()[0]["error_type"] == "missing_api_key"


def test_ocr_document_maps_pages_and_records_submission(monkeypatch, tmp_path):
    chunk = tmp_path / "chunk.pdf"
    chunk.write_bytes(b"%PDF-1.4 fake chunk")
    engine = TeleOCRParseEngine(api_key="k", chunk_pages=2)
    engine.client = _FakeClient()
    monkeypatch.setattr("core.teleocr_cloud._build_chunk_pdf",
                        lambda path, pages: str(chunk))
    monkeypatch.setattr("core.teleocr_cloud._safe_remove", lambda path: None)
    seen = []
    engine.set_submission_sink(seen.append)
    res = engine.ocr_document("book.pdf", [11, 12])
    assert res["ok"] is True
    assert res["pages"] == {11: "甲", 12: "乙"}
    assert res["engine"] == "teleocr-parse"
    assert res["submitted"] is True
    assert res["submission_ids"] == ["req-1"]
    assert seen == [{"submission_id": "req-1", "engine": "teleocr-parse",
                     "pages": [11, 12]}]
    assert engine.client.calls[0][1] == [0, 1]  # needed_pages 块内 0 基
    assert engine.take_usage()[0]["status"] == "ok"


def test_empty_document_result_marks_all_pages(monkeypatch, tmp_path):
    chunk = tmp_path / "chunk.pdf"
    chunk.write_bytes(b"%PDF-1.4 fake chunk")
    engine = TeleOCRParseEngine(api_key="k")
    engine.client = _FakeClient(result=_done([]))
    monkeypatch.setattr("core.teleocr_cloud._build_chunk_pdf",
                        lambda path, pages: str(chunk))
    monkeypatch.setattr("core.teleocr_cloud._safe_remove", lambda path: None)
    res = engine.ocr_document("book.pdf", [11, 12])
    assert res["ok"] is False
    assert "empty" in res["errors"][11]
    assert "empty" in res["errors"][12]


def test_oversized_chunk_is_explicit_bad_request(monkeypatch):
    engine = TeleOCRParseEngine(api_key="k")
    monkeypatch.setattr("core.teleocr_cloud._build_chunk_pdf",
                        lambda path, pages: "tmp")
    monkeypatch.setattr("core.teleocr_cloud._safe_remove", lambda path: None)
    with patch("builtins.open", Mock(return_value=Mock(
            __enter__=Mock(return_value=Mock(read=Mock(return_value=b"x" * (MAX_IMAGE_BYTES + 1)))),
            __exit__=Mock(return_value=False)))):
        res = engine.ocr_document("book.pdf", [1])
    assert res["ok"] is False
    assert "bad_request" in res["errors"][1]
    assert "10MB" in res["errors"][1]


def test_oversized_chunk_splits_before_submit(monkeypatch, tmp_path):
    """多页块超限 → 提交前二分，最终每半都作为独立块提交（页号仍按原书映射）。"""
    calls = []

    class _ChunkClient(_FakeClient):
        def submit(self, image_base64, needed_pages=None, seqid=None):
            calls.append(list(needed_pages))
            return f"req-{len(calls)}"

    engine = TeleOCRParseEngine(api_key="k", chunk_pages=4)
    engine.client = _ChunkClient()
    chunk = tmp_path / "chunk.pdf"
    chunk.write_bytes(b"%PDF-1.4")

    # 超过 2 页的块预检判超限（逼出二分），1 页块判合规。
    def fake_build(path, pages):
        return str(chunk) if len(pages) <= 1 else "big"

    monkeypatch.setattr("core.teleocr_cloud._build_chunk_pdf", fake_build)
    monkeypatch.setattr("core.teleocr_cloud._safe_remove", lambda path: None)
    real_open = open

    def selective_open(path, mode="r", *a, **kw):
        if path == "big":
            return Mock(__enter__=Mock(return_value=Mock(
                read=Mock(return_value=b"x" * (MAX_IMAGE_BYTES + 1)))),
                __exit__=Mock(return_value=False))
        return real_open(path, mode, *a, **kw)

    with patch("builtins.open", side_effect=selective_open):
        res = engine.ocr_document("book.pdf", [1, 2, 3, 4])

    assert res["ok"] is True
    # 4 页块超限 → 二分 [1,2] / [3,4]（仍超限）→ 再二分到单页，共 4 次提交。
    assert calls == [[0], [0], [0], [0]]
    assert set(res["pages"]) == {1, 2, 3, 4}
    assert len(res["submission_ids"]) == 4


def test_quota_failure_blocks_day_and_recovers_next_day(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr("core.teleocr_cloud.time", clock)
    engine = TeleOCRParseEngine(api_key="k")
    assert engine.available is True
    engine._mark_failure("quota_error")
    assert engine.available is False
    clock.now += 24 * 3600 + 60
    assert engine.available is True


def test_recover_submission_maps_pages_and_never_raises():
    engine = TeleOCRParseEngine(api_key="k")
    engine.client = _FakeClient()
    got = engine.recover_document_submission("req-old", [5, 6])
    assert got["ok"] is True
    assert got["pages"] == {5: "甲", 6: "乙"}
    assert got["submission_ids"] == ["req-old"]

    engine.client.error = TeleOCRError("server_error", "boom")
    failed = engine.recover_document_submission("req-bad", [7])
    assert failed["ok"] is False
    assert failed["error_type"] == "server_error"
    assert engine.available is True  # 恢复失败不打死引擎
