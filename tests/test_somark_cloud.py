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

    def fake_parse(path, chunk_pages):
        seen.append(list(chunk_pages))
        return ({pn: f"t{pn}" for pn in chunk_pages}, {})

    monkeypatch.setattr(engine, "_parse_one", fake_parse)
    monkeypatch.setattr("core.somark_cloud._build_chunk_pdf",
                        lambda path, pages: (f"tmp-{len(seen)}", True))
    monkeypatch.setattr("core.somark_cloud._safe_remove", lambda path: None)
    res = engine.ocr_document("book.pdf", list(range(1, 302)))
    assert [len(c) for c in seen] == [300, 1]
    assert res["pages"][301] == "t301"
