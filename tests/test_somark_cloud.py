"""SoMark 文档级适配器（全离线 mock）。"""

from core.somark_cloud import (
    SoMarkEngine,
    SoMarkError,
    pages_from_result,
)


def _result(pages):
    return {"outputs": {"json": {"pages": pages}}}


def test_wrapped_data_result_is_unwrapped():
    wrapped = {"result": _result([{"page_num": 0, "blocks": [
        {"idx": 1, "type": "text", "content": "外层 result"}]}])}
    pages, errors = pages_from_result(wrapped, [9])
    assert pages == {9: "外层 result"}
    assert errors == {}


def test_zero_based_page_num_maps_to_original_page():
    result = _result([{
        "page_num": 0,
        "blocks": [
            {"idx": 0, "type": "title", "content": "第一章"},
            {"idx": 1, "type": "text", "content": "正文"},
        ],
    }])
    pages, errors = pages_from_result(result, [11, 12])
    assert pages == {11: "第一章\n\n正文"}
    assert errors == {}


def test_blocks_preserve_table_html_and_wrap_formula():
    result = _result([{
        "page_num": 0,
        "blocks": [
            {"idx": 0, "type": "table", "format": "html",
             "content": "<table><tr><td>甲</td></tr></table>"},
            {"idx": 1, "type": "formula", "format": "latex", "content": "E=mc^2"},
        ],
    }])
    pages, _ = pages_from_result(result, [3])
    assert "<table>" in pages[3]
    assert "$$E=mc^2$$" in pages[3]


def test_markdown_fallback_only_when_pages_missing():
    result = {"outputs": {"markdown": "# 整本兜底", "json": {"pages": []}}}
    pages, errors = pages_from_result(result, [7, 8])
    assert pages == {7: "# 整本兜底"}
    assert "未返回分页" in errors[7]


class FakeClient:
    def __init__(self, sync_result=None, sync_error=None, async_result=None):
        self.sync_result = sync_result
        self.sync_error = sync_error
        self.async_result = async_result
        self.submitted = 0

    def parse_sync(self, path):
        if self.sync_error:
            raise self.sync_error
        return self.sync_result or {}

    def submit_async(self, path):
        self.submitted += 1
        return "task-1"

    def wait_async(self, task_id):
        return {"status": "success", "result": self.async_result or {}}


def test_invalid_api_key_code_is_auth_error():
    from core.somark_cloud import _classify
    assert _classify(1107, 200, "Invalid API key.") == "auth_error"


def test_quota_code_1131_and_message_are_quota_error():
    from core.somark_cloud import _classify
    assert _classify(1131, 200, "解析失败：今日免费额度不足解析这篇文档") == "quota_error"
    assert _classify(9999, 200, "今日免费额度不足解析这篇文档") == "quota_error"


def test_code_1131_takes_engine_out_for_day(monkeypatch):
    from core.somark_cloud import _classify
    engine = SoMarkEngine(api_key="k")
    engine.async_over_bytes = 0
    msg = "解析失败：今日免费额度不足"
    engine.client = FakeClient(
        sync_error=SoMarkError(_classify(1131, 200, msg), msg, code=1131))
    monkeypatch.setattr("core.somark_cloud._build_chunk_pdf",
                        lambda path, pages: "tmp")
    monkeypatch.setattr("core.somark_cloud._safe_remove", lambda path: None)
    res = engine.ocr_document("book.pdf", [1])
    assert res["ok"] is False
    assert engine.available is False


def test_quota_error_is_explicit_and_not_swallowed(monkeypatch):
    engine = SoMarkEngine(api_key="k")
    engine.async_over_bytes = 0
    engine.client = FakeClient(sync_error=SoMarkError("quota_error", "余额不足", code=1108))
    monkeypatch.setattr("core.somark_cloud._build_chunk_pdf",
                        lambda path, pages: "tmp")
    monkeypatch.setattr("core.somark_cloud._safe_remove", lambda path: None)
    res = engine.ocr_document("book.pdf", [1, 2])
    assert res["ok"] is False
    assert "quota_error" in res["errors"][1]
    assert engine.take_usage()[0]["error_type"] == "quota_error"


def test_sync_timeout_falls_back_to_async(monkeypatch):
    engine = SoMarkEngine(api_key="k")
    engine.async_over_bytes = 0
    engine.client = FakeClient(
        sync_error=SoMarkError("timeout", "sync timeout"),
        async_result=_result([{"page_num": 0, "blocks": [
            {"idx": 0, "type": "text", "content": "异步正文"}]}]))
    monkeypatch.setattr("core.somark_cloud._build_chunk_pdf",
                        lambda path, pages: "tmp")
    monkeypatch.setattr("core.somark_cloud._safe_remove", lambda path: None)
    res = engine.ocr_document("book.pdf", [5])
    assert res["pages"] == {5: "异步正文"}
    assert res["submission_ids"] == ["task-1"]
    assert engine.client.submitted == 1


def test_chunks_300_pages(monkeypatch):
    engine = SoMarkEngine(api_key="k")
    seen = []

    def fake_parse(path, chunk_pages, submission_ids=None, records=None):
        seen.append(list(chunk_pages))
        return ({pn: f"t{pn}" for pn in chunk_pages}, {}, True)

    monkeypatch.setattr(engine, "_parse_one", fake_parse)
    monkeypatch.setattr("core.somark_cloud._build_chunk_pdf",
                        lambda path, pages: (f"tmp-{len(seen)}", True))
    monkeypatch.setattr("core.somark_cloud._safe_remove", lambda path: None)
    res = engine.ocr_document("book.pdf", list(range(1, 302)))
    assert [len(c) for c in seen] == [300, 1]
    assert res["pages"][301] == "t301"


class _FakeClock:
    """可控时钟：只替换 somark_cloud 模块里的 time，不动全局 time。"""

    def __init__(self, now=1000.0):
        self.now = now

    def time(self):
        return self.now


def _with_fake_clock(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr("core.somark_cloud.time", clock)
    return clock


def test_quota_error_blocks_rest_of_day_and_recovers_next_day(monkeypatch, caplog):
    """今日额度耗尽 → 当日不再调用；次日零点后自动恢复（坑点 94）。"""
    clock = _with_fake_clock(monkeypatch)
    engine = SoMarkEngine(api_key="k")
    assert engine.available is True

    with caplog.at_level("WARNING", logger="core.somark_cloud"):
        engine._mark_failure("quota_error")
    assert engine.available is False
    assert "今日不再调用 SoMark" in caplog.text
    assert "明日自动恢复" in caplog.text

    # 模拟跨到次日零点之后：无需重建对象，available 自然恢复
    clock.now += 24 * 3600 + 60
    assert engine.available is True


def test_non_quota_errors_keep_short_cooldown(monkeypatch):
    """网络/服务端错误仍是 60s 冷却，次日零点口径不影响它们。"""
    clock = _with_fake_clock(monkeypatch)
    engine = SoMarkEngine(api_key="k")
    engine._mark_failure("server_error")
    assert engine.available is False
    clock.now += 61
    assert engine.available is True


def test_auth_is_still_permanent_fatal(monkeypatch):
    """auth 仍是永久 fatal，不随跨天恢复。"""
    clock = _with_fake_clock(monkeypatch)
    engine = SoMarkEngine(api_key="k")
    engine._mark_failure("auth_error")
    assert engine.available is False
    clock.now += 48 * 3600
    assert engine.available is False


def test_ledger_failure_blocks_upload(monkeypatch):
    """账本预留失败：同步/异步都不发请求，页错误带 ledger_error。"""
    engine = SoMarkEngine(api_key="k")
    engine.async_over_bytes = 0
    engine.client = FakeClient(sync_result=_result([{"page_num": 0, "blocks": [
        {"idx": 0, "type": "text", "content": "不应被调用"}]}]))
    engine.submission_sink = lambda rec, heartbeat=False: {
        "ok": False, "error_type": "ledger_error", "pages": []}
    monkeypatch.setattr("core.somark_cloud._build_chunk_pdf",
                        lambda path, pages: "tmp")
    monkeypatch.setattr("core.somark_cloud._safe_remove", lambda path: None)

    res = engine.ocr_document("book.pdf", [1])

    assert res["ok"] is False
    assert res["pages"] == {}
    assert "ledger_error" in res["errors"][1]
    assert res["submission_records"] == []


def test_same_engine_pending_pages_skip_chunk(monkeypatch):
    engine = SoMarkEngine(api_key="k")
    engine.async_over_bytes = 0
    engine.client = FakeClient(sync_result=_result([{"page_num": 0, "blocks": [
        {"idx": 0, "type": "text", "content": "不应被调用"}]}]))
    engine.submission_sink = lambda rec, heartbeat=False: {"ok": True, "pages": []}
    monkeypatch.setattr("core.somark_cloud._build_chunk_pdf",
                        lambda path, pages: "tmp")
    monkeypatch.setattr("core.somark_cloud._safe_remove", lambda path: None)

    res = engine.ocr_document("book.pdf", [1, 2])

    assert res["ok"] is False
    assert res["pages"] == {}
    assert "submission_pending" in res["errors"][1]
    assert res["submission_records"] == []


def test_sync_success_marks_record_final(monkeypatch):
    """同步路径没有 task_id，但结果就是终局：账本记录带 final 供上层收口。"""
    engine = SoMarkEngine(api_key="k")
    engine.async_over_bytes = 0
    engine.client = FakeClient(sync_result=_result([{"page_num": 0, "blocks": [
        {"idx": 0, "type": "text", "content": "同步正文"}]}]))
    seen = []

    def _sink(rec, heartbeat=False):
        seen.append(dict(rec))
        return {"ok": True, "pages": list(rec["pages"])}

    engine.submission_sink = _sink
    monkeypatch.setattr("core.somark_cloud._build_chunk_pdf",
                        lambda path, pages: "tmp")
    monkeypatch.setattr("core.somark_cloud._safe_remove", lambda path: None)

    res = engine.ocr_document("book.pdf", [5])

    assert res["pages"] == {5: "同步正文"}
    assert seen and seen[0]["pages"] == [5]
    rec = res["submission_records"][0]
    assert rec["final"] is True
    assert not rec.get("submission_id")
