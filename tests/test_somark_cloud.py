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


def _usage_data(today, month=None):
    return {
        "remaining_free_pages_today": today,
        "remaining_free_pages_this_month": today if month is None else month,
        "remaining_paid_pages": 4,
    }


class _SeqClient(FakeClient):
    """带 /usage 序列返回的测试 client：按调用次序返回 usage_seq 中的值。"""

    def __init__(self, usage_seq):
        super().__init__()
        self.usage_seq = list(usage_seq)
        self.usage_calls = 0

    def usage(self):
        idx = min(self.usage_calls, len(self.usage_seq) - 1)
        self.usage_calls += 1
        item = self.usage_seq[idx]
        if isinstance(item, Exception):
            raise item
        return item


def _patch_noop_pdf(monkeypatch):
    monkeypatch.setattr("core.somark_cloud._build_chunk_pdf",
                        lambda path, pages: "tmp")
    monkeypatch.setattr("core.somark_cloud._safe_remove", lambda path: None)


def test_code_1131_preflight_slices_to_remaining_monthly_budget(monkeypatch):
    """1131 语境下先做预算预判：月度剩余 37 页比日剩余 120 页更严，只传 37 页。"""
    engine = SoMarkEngine(api_key="k")
    engine.async_over_bytes = 0
    engine.chunk_pages = 300
    engine.client = _SeqClient([_usage_data(120, month=37)])
    _patch_noop_pdf(monkeypatch)
    seen = []

    def fake_parse(path, chunk_pages, submission_ids=None, records=None):
        seen.append(list(chunk_pages))
        return ({pn: f"t{pn}" for pn in chunk_pages}, {}, True)

    monkeypatch.setattr(engine, "_parse_one", fake_parse)
    res = engine.ocr_document("book.pdf", list(range(1, 202)))

    assert seen == [list(range(1, 38))]
    assert len(res["pages"]) == 37
    for pn in range(38, 202):
        assert res["errors"][pn].startswith("quota_partial_skip:")
    assert engine.available is True
    assert engine._cooldown_until == 0


def test_preflight_zero_budget_locks_to_midnight_without_upload(monkeypatch, caplog):
    """免费预算真为 0（含月度上限见底）才锁到午夜，且不再发解析上传。"""
    clock = _with_fake_clock(monkeypatch)
    engine = SoMarkEngine(api_key="k")
    engine.async_over_bytes = 0
    engine.client = _SeqClient([_usage_data(0, month=0)])
    _patch_noop_pdf(monkeypatch)
    seen = []
    monkeypatch.setattr(
        engine, "_parse_one",
        lambda *a, **k: seen.append(1) or ({}, {}, False))

    with caplog.at_level("WARNING", logger="core.somark_cloud"):
        res = engine.ocr_document("book.pdf", [1, 2, 3])

    assert seen == [], "预算已确认为 0 时不发任何解析请求"
    assert res["ok"] is False
    assert "quota_error" in res["errors"][1]
    assert engine.available is False
    assert "剩余 0 页" in caplog.text
    assert "月度" in caplog.text
    clock.now += 3600
    assert engine.available is False
    clock.now += 24 * 3600
    assert engine.available is True


def test_runtime_1131_with_remaining_budget_continues_without_midnight_lock(monkeypatch):
    """远端仍回 1131（并发消耗竞态）：复查预算 >0 不锁全天，后续块继续按预算处理。"""
    engine = SoMarkEngine(api_key="k")
    engine.async_over_bytes = 0
    engine.chunk_pages = 100
    msg = "解析失败（HTTP 200，code=1131）：今日免费额度不足解析这篇文档"
    engine.client = _SeqClient([
        _usage_data(200, month=200),  # 首次预算 200，本块 100 不预切
        _usage_data(150, month=150),  # 1131 后复查仍剩 150 → 不锁午夜
    ])
    _patch_noop_pdf(monkeypatch)
    calls = []

    def fake_parse(path, chunk_pages, submission_ids=None, records=None):
        calls.append(list(chunk_pages))
        if len(calls) == 1:
            raise SoMarkError("quota_error", msg, code=1131)
        return ({pn: f"t{pn}" for pn in chunk_pages}, {}, True)

    monkeypatch.setattr(engine, "_parse_one", fake_parse)
    res = engine.ocr_document("book.pdf", list(range(1, 301)))

    # 第 1 块（1-100）1131 跳过；第 2 块（101-200）成功；剩余预算 50 → 第 3 块切成 201-250。
    assert [c[0] for c in calls] == [1, 101, 201]
    assert [len(c) for c in calls] == [100, 100, 50]
    assert set(res["pages"]) == set(range(101, 251))
    for pn in list(range(1, 101)) + list(range(251, 301)):
        assert res["errors"][pn].startswith("quota_partial_skip:")
    assert engine.available is True, "预算仍有 150/50 页时绝不可把引擎锁到零点"


def test_runtime_1131_when_usage_query_fails_cools_300s_not_midnight(monkeypatch):
    clock = _with_fake_clock(monkeypatch)
    engine = SoMarkEngine(api_key="k")
    engine.async_over_bytes = 0
    engine.client = _SeqClient([
        SoMarkError("network_error", "usage timeout"),
        SoMarkError("network_error", "usage timeout"),
    ])
    _patch_noop_pdf(monkeypatch)
    msg = "解析失败（HTTP 200，code=1131）：今日免费额度不足解析这篇文档"

    def fake_parse(path, chunk_pages, submission_ids=None, records=None):
        raise SoMarkError("quota_error", msg, code=1131)

    monkeypatch.setattr(engine, "_parse_one", fake_parse)
    res = engine.ocr_document("book.pdf", [1, 2, 3])

    assert res["ok"] is False
    assert all(v.startswith("quota_partial_skip:") for v in res["errors"].values())
    assert engine.available is False
    clock.now += 301
    assert engine.available is True, "usage 查询失败只短冷却 300s，而非锁到午夜"


def test_client_usage_queries_usage_endpoint_without_parsing_upload():
    from core.somark_cloud import SoMarkClient

    client = SoMarkClient(api_key="secret-k")
    captured = {}

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"code": 0, "message": "", "data": {
                "remaining_free_pages_today": 37}}

    class _Sess:
        def post(self, url, data=None, timeout=None, proxies=None):
            captured.update(url=url, data=data, timeout=timeout, proxies=proxies)
            return _Resp()

    client._session = _Sess()
    data = client.usage()

    assert data == {"remaining_free_pages_today": 37}
    assert captured["url"].endswith("/usage")
    assert captured["data"] == {"api_key": "secret-k"}
    assert "file" not in (captured["data"] or {})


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
    assert "今日不再调用" in caplog.text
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
