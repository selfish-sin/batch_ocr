# -*- coding: utf-8 -*-
"""unisound 异步文档解析适配器：按页回填 / 页码映射 / 错误分类。

真实链路见 `_jobs/u2_ocr_probe/`（2026-11-29 首探）；2026-12-09 复测：
u2-ocr 已开通（建任务返回 100002 data not found），u2-flash 有 5 小时
上限（100110）。这里全部用假客户端，不联网。
"""
import pytest

from core import unisound_async_adapter as ua


class FakeClient:
    """只实现引擎用到的四个方法；按调用次序返回预设结果。"""

    def __init__(self, payloads, fail_at=None):
        self.payloads = payloads
        self.fail_at = fail_at
        self.calls = 0
        self.uploads = []

    def upload_file(self, path):
        self.uploads.append(path)
        return f"file-{len(self.uploads)}"

    def create_task(self, file_id):
        if self.fail_at is not None and self.calls == self.fail_at:
            raise ua.UnisoundApiError("model_permission", "no model permission")
        self.calls += 1
        return f"task-{self.calls}"

    def wait(self, task_id):
        return {"json_file_url": "https://example.invalid/result.json",
                "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                          "total_tokens": 15}}

    def fetch_json(self, url):
        return self.payloads[self.calls - 1]


def _engine(client, **kw):
    eng = ua.UnisoundAsyncEngine(api_key="k", rpm=6000, **kw)
    eng.client = client
    return eng


def _block(pn, *texts):
    return {"page_number": pn, "content": [
        {"type": "paragraph", "content": t,
         "sentenceList": [{"content": t}]} for t in texts]}


@pytest.fixture(autouse=True)
def _no_pdf(monkeypatch):
    """不真造 PDF：子集导出直接返回原路径，删除变空操作。"""
    monkeypatch.setattr(ua, "_build_chunk_pdf", lambda path, pages: str(path))
    monkeypatch.setattr(ua, "_safe_remove", lambda path: None)


def test_pages_from_json_groups_by_page_without_dup_sentences():
    payload = [
        _block(1, "第一页正文"),
        {"page_number": 2, "content": [
            {"type": "paragraph", "content": "第二页第一段"},
            {"type": "table", "content": "<table><tr><td>a</td></tr></table>"},
        ]},
        {"page_number": 0, "content": [{"content": "无页码块应忽略"}]},
    ]
    pages = ua.pages_from_json(payload)
    assert set(pages) == {1, 2}
    assert pages[1] == "第一页正文"          # sentenceList 不重复拼接
    assert "第二页第一段" in pages[2]
    assert "<table>" in pages[2]


def test_pages_from_json_reads_page_numbers_nested_in_content():
    """真实云端 JSON：顶层只有章节块，正文页号藏在 content[i]。

    2026-12-03 实测 100 页只有 7 个顶层块、86 个内层页码；旧实现只遍历
    顶层，526 页只捞回 82 页。这里锁死内层页码必须被收集。
    """
    payload = [
        {"page_number": 1, "chapterTitle": "第一章", "content": [
            {"type": "paragraph", "content": "顶层块正文", "page_number": 1},
            {"type": "paragraph", "content": "第二页正文", "page_number": 2,
             "id": "p2", "sentenceList": [{"content": "第二页正文"}]},
            {"type": "paragraph", "content": "第三页正文", "page_number": 3},
        ]},
        {"page_number": 4, "content": [
            {"type": "paragraph", "content": "第四页正文"},
        ]},
    ]
    pages = ua.pages_from_json(payload)
    assert set(pages) == {1, 2, 3, 4}
    assert pages[2] == "第二页正文"          # sentenceList 不重复拼接
    assert pages[4] == "第四页正文"          # 无页码内层节点继承祖先页码


def test_pages_from_json_does_not_duplicate_paragraph_via_sentence_list():
    """真实云端 JSON：段落节点 content 是整段，sentenceList 是逐句切分。

    旧实现把整段和每个分句都追加进页文本；分句互不相同，dict.fromkeys
    去不掉，成书出现「整段 + 逐句副本」。这里锁死：有整段 content 时
    不再把 sentenceList 分句当新段落收集。
    """
    paragraph = "第一句。第二句。第三句。"
    payload = [
        {"page_number": 7, "content": [
            {"type": "paragraph", "content": paragraph, "id": "p7",
             "sentenceList": [
                 {"content": "第一句。"},
                 {"content": "第二句。"},
                 {"content": "第三句。"},
             ]},
        ]},
    ]
    pages = ua.pages_from_json(payload)
    assert pages == {7: paragraph}


def test_pages_from_json_sentence_list_fallback_without_paragraph_content():
    """节点没有整段 content（缺失/空白）时，sentenceList 仍作兜底收集。"""
    payload = [
        {"page_number": 3, "content": [
            {"type": "paragraph", "content": "  ",
             "sentenceList": [{"content": "分句一"}, {"content": "分句二"}]},
        ]},
    ]
    pages = ua.pages_from_json(payload)
    assert pages == {3: "分句一\n\n分句二"}


def test_ocr_document_maps_chunk_pages_back_to_book_pages():
    # 4 页、每块 2 页：云端每块都从 page_number=1 开始
    client = FakeClient([[_block(1, "A"), _block(2, "B")],
                         [_block(1, "C"), _block(2, "D")]])
    eng = _engine(client, chunk_pages=2)
    res = eng.ocr_document("book.pdf", [5, 6, 7, 8])
    assert res["ok"] is True
    assert res["pages"] == {5: "A", 6: "B", 7: "C", 8: "D"}
    assert res["errors"] == {}
    assert res["submitted"] is True
    assert res["engine"] == "unisound"


def test_ocr_document_image_single_page():
    client = FakeClient([[_block(1, "图片页")]])
    eng = _engine(client)
    res = eng.ocr_document("scan.png", [3])
    assert res["pages"] == {3: "图片页"}
    assert client.uploads == ["scan.png"]


def test_model_permission_stops_remaining_chunks():
    client = FakeClient([], fail_at=0)
    eng = _engine(client, chunk_pages=2)
    res = eng.ocr_document("book.pdf", [1, 2, 3, 4, 5])
    assert res["ok"] is False
    assert set(res["errors"]) == {1, 2, 3, 4, 5}
    assert all("model_permission" in v for v in res["errors"].values())
    assert eng.available is False          # 永久错误：直接判死，不反复重试
    assert len(client.uploads) == 1          # 只上传了第一块


def test_empty_page_is_reported_not_dropped():
    client = FakeClient([[_block(1, "只有第一页")]])
    eng = _engine(client, chunk_pages=2)
    res = eng.ocr_document("book.pdf", [1, 2])
    assert res["pages"] == {1: "只有第一页"}
    assert 2 in res["errors"]


def test_ocr_image_fails_fast():
    eng = _engine(FakeClient([]))
    res = eng.ocr_image(object())
    assert res["error_type"] == "internal_error"
    assert res["error_code"] == "unisound_document_level_only"


def test_missing_key_is_unavailable():
    # 显式指定一个不存在的环境变量名：测试进程可能已经 load_env() 过 .env
    eng = ua.UnisoundAsyncEngine(api_key="", api_key_env="__NO_SUCH_UNISOUND_KEY__")
    assert eng.available is False
    res = eng.ocr_document("book.pdf", [1])
    assert res["ok"] is False
    assert eng.take_usage()[0]["error_type"] == "missing_api_key"


def test_arrears_403_maps_to_quota_error():
    import json as _json
    body = _json.dumps({"base_resp": {"status_code": 100104,
                                      "status_msg": "您的账户已欠费"}})

    class _Resp:
        status_code = 403
        text = body

        @staticmethod
        def json():
            return _json.loads(body)

    with pytest.raises(ua.UnisoundApiError) as ei:
        ua._raise_for(_Resp(), _json.loads(body), body, "建任务")
    assert ei.value.error_type == "quota_error"


def test_quota_error_cools_down_engine():
    eng = _engine(FakeClient([]))
    assert eng.available is True
    eng._mark_failure("quota_error")
    assert eng.available is False


def test_endpoint_urls_keep_v1_prefix():
    """GUI 探针与适配器同口径：卡片写 /v1 不能变成 /v1/v1 或丢掉 /v1。

    2026-12-01：探针曾自己拼 `root + '/files/upload'`，把 /v1 剥掉后必得
    100301 path error，让一张配置正确的卡在界面上「测试失败」。
    """
    upload, task = ua.endpoint_urls("https://maas-api.unisound.com/v1")
    assert upload == "https://maas-api.unisound.com/v1/files/upload"
    assert task == "https://maas-api.unisound.com/v1/files/parser/tasks"
    upload2, task2 = ua.endpoint_urls("https://maas-api.unisound.com")
    assert upload2 == upload
    assert task2 == task


def test_normalize_model_uses_official_u2_ocr_id():
    """权益名/旧别名收敛到官方 u2-ocr；显式指定的其他模型原样保留。"""
    assert ua.DEFAULT_MODEL == "u2-ocr"
    for raw in ("U2-OCR", "u2-ocr", "u2_ocr", "u2ocr", "u2", "", None):
        assert ua.normalize_model(raw) == "u2-ocr"
    assert ua.normalize_model("u2-flash") == "u2-flash"
    assert ua.normalize_model("u2-med") == "u2-med"


def test_five_hour_quota_limit_is_not_auth_error():
    """100110（5 小时上限）带 HTTP 403：归 quota_error，不能永久判死。"""
    import json as _json
    body = _json.dumps({"base_resp": {
        "status_code": 100110,
        "status_msg": "已达到 5 小时的使用上限。您的限额将在23:38重置。",
    }})

    class _Resp:
        status_code = 403
        text = body

        @staticmethod
        def json():
            return _json.loads(body)

    with pytest.raises(ua.UnisoundApiError) as ei:
        ua._raise_for(_Resp(), _json.loads(body), body, "建任务")
    assert ei.value.error_type == "quota_error"

    eng = _engine(FakeClient([]))
    eng._mark_failure("quota_error")
    assert eng.available is False
    assert eng._fatal_error is None          # 限时冷却，不是永久判死


def test_ledger_failure_blocks_upload():
    """账本预留失败：一个请求都不发，页错误带 ledger_error。"""
    client = FakeClient([[_block(1, "不应被调用")]])
    eng = _engine(client)
    eng.submission_sink = lambda rec, heartbeat=False: {
        "ok": False, "error_type": "ledger_error", "pages": []}
    res = eng.ocr_document("book.pdf", [1])
    assert res["ok"] is False
    assert client.uploads == []
    assert "ledger_error" in res["errors"][1]


def test_same_engine_pending_pages_skip_chunk():
    """同家未决提交覆盖本块：不发请求，错误为 submission_pending。"""
    client = FakeClient([[_block(1, "不应被调用")]])
    eng = _engine(client)
    eng.submission_sink = lambda rec, heartbeat=False: {"ok": True, "pages": []}
    res = eng.ocr_document("book.pdf", [1])
    assert res["ok"] is False
    assert client.uploads == []
    assert "submission_pending" in res["errors"][1]


def _client_with_task_payload(monkeypatch, payload):
    client = ua.UnisoundAsyncClient(api_key="k", poll_interval=1.0)
    monkeypatch.setattr(client, "get_task", lambda task_id: payload)
    monkeypatch.setattr(ua.time, "sleep", lambda s: None)
    return client


def test_wait_failed_without_reason_does_not_dump_json(monkeypatch):
    client = _client_with_task_payload(monkeypatch, {
        "base_resp": {"status_code": 0, "status_msg": "success"},
        "status": "Failed",
    })
    with pytest.raises(ua.UnisoundApiError) as ei:
        client.wait("t1")
    msg = str(ei.value)
    assert "status=failed" in msg
    assert "云端未返回失败原因" in msg
    assert "base_resp" not in msg and "{" not in msg
    assert ei.value.error_type == "task_failed"


def test_wait_failed_extracts_detail_and_keeps_classification(monkeypatch):
    client = _client_with_task_payload(monkeypatch, {
        "base_resp": {"status_code": 0, "status_msg": "ok"},
        "status": "Failed",
        "task": {"error": "insufficient quota 额度不足"},
    })
    with pytest.raises(ua.UnisoundApiError) as ei:
        client.wait("t2")
    assert "insufficient quota" in str(ei.value)
    assert "{" not in str(ei.value)
    assert ei.value.error_type == "quota_error"
