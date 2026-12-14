"""天翼星辰 TeleOCR-Parse 适配器离线回归（全部 mock，零网络零额度）。"""

from unittest.mock import Mock, patch

import pytest
import requests

import main
from core.database import Database
from core.teleocr_cloud import (
    MAX_IMAGE_BYTES,
    TeleOCRClient,
    TeleOCRError,
    TeleOCRParseEngine,
    _classify,
    pages_from_result,
)


@pytest.fixture(autouse=True)
def _isolate_teleocr_env(monkeypatch):
    """隔离真实 .env：全量跑时其它测试 import gui/main 会触发 load_env()，
    把 TELEOCR_API_KEYS/KEY 注入 os.environ，导致池优先于用例里的假 Key。
    默认清空；需要测池的用例再用 monkeypatch.setenv 显式设置。"""
    monkeypatch.delenv("TELEOCR_API_KEYS", raising=False)
    monkeypatch.delenv("TELEOCR_API_KEY", raising=False)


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
    # 实测 2026-12-13：True 会把表格返回成 `&lt;table&gt;` 字面串，交付 MD 无法渲染。
    assert body["html_escape"] is False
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
    """满足引擎契约的最小假客户端（Key 池相关接口与经济客户端同形）。"""

    def __init__(self, result=None, error=None, api_key="k", api_keys=None):
        self.result = result if result is not None else _done(
            [_page(0, "甲"), _page(1, "乙")])
        self.error = error
        self.calls = []
        self.api_keys = list(api_keys or [api_key])
        self._key_index = 0
        self._dead_keys = set()
        self._mark_dead_calls = []

    @property
    def api_key(self):
        return self.api_keys[self._key_index % len(self.api_keys)]

    @property
    def available(self):
        return any(i not in self._dead_keys for i in range(len(self.api_keys)))

    @staticmethod
    def _fingerprint_key(key):
        return (key[:8] + "…") if key else "(none)"

    def recovery_owner_key(self, request_id):
        return self.api_keys[0] if self.api_keys else ""

    def _mark_key_dead(self, reason, key=None):
        self._mark_dead_calls.append((reason, key))
        target = key if key in self.api_keys else self.api_key
        self._dead_keys.add(self.api_keys.index(target))
        for i in range(len(self.api_keys)):
            if i not in self._dead_keys:
                self._key_index = i
                break
        return self.available

    def submit(self, image_base64, needed_pages=None, seqid=None):
        self.calls.append(("submit", needed_pages, len(image_base64)))
        return "req-1"

    def wait_async(self, request_id, owner_key=None):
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


def test_submit_timeout_keeps_preposted_unknown_ledger_row(monkeypatch, tmp_path):
    chunk = tmp_path / "chunk.pdf"
    chunk.write_bytes(b"%PDF-1.4 fake chunk")
    db = Database(str(tmp_path / "batch.db"))
    db.add_file(str(tmp_path / "book.pdf"), 1)
    file_id = db.get_file_by_path(str(tmp_path / "book.pdf"))["id"]

    class _AcceptedThenTimeout:
        available = True
        api_key = "k"

        def __init__(self):
            self.rows_at_post = None

        @staticmethod
        def _fingerprint_key(key):
            return (key[:8] + "…") if key else "(none)"

        def submit(self, image_base64, needed_pages=None, seqid=None):
            self.rows_at_post = db.list_submissions(file_id=file_id)
            raise TeleOCRError("timeout", "response timed out after acceptance")

    engine = TeleOCRParseEngine(api_key="k")
    client = _AcceptedThenTimeout()
    engine.client = client
    engine.set_submission_sink(main._make_submission_sink(
        db, file_id, "teleocr-parse"))
    monkeypatch.setattr("core.teleocr_cloud._build_chunk_pdf",
                        lambda path, pages: str(chunk))
    monkeypatch.setattr("core.teleocr_cloud._safe_remove", lambda path: None)

    result = engine.ocr_document("book.pdf", [1])

    assert client.rows_at_post is not None
    assert len(client.rows_at_post) == 1
    assert client.rows_at_post[0]["status"] == "unknown"
    assert client.rows_at_post[0]["submission_id"] is None
    assert result["pages"] == {}
    assert db.get_recoverable_submissions(file_id) == []
    assert db.list_submissions(file_id=file_id)[0]["status"] == "unknown"
    db.close()


def test_submit_permanent_failure_releases_ledger_pages(monkeypatch, tmp_path):
    """submit 确定性失败（远端没建任务）→ 收口 lost，同家这些页可再次预留。"""
    chunk = tmp_path / "chunk.pdf"
    chunk.write_bytes(b"%PDF-1.4 fake chunk")
    db = Database(str(tmp_path / "batch.db"))
    db.add_file(str(tmp_path / "book.pdf"), 1)
    file_id = db.get_file_by_path(str(tmp_path / "book.pdf"))["id"]

    class _RejectedBeforeTask:
        available = True
        api_key = "k"
        calls = 0

        @staticmethod
        def _fingerprint_key(key):
            return (key[:8] + "…") if key else "(none)"

        def submit(self, image_base64, needed_pages=None, seqid=None):
            self.calls += 1
            raise TeleOCRError("bad_request", "请求参数被拒绝")

    engine = TeleOCRParseEngine(api_key="k")
    client = _RejectedBeforeTask()
    engine.client = client
    engine.set_submission_sink(main._make_submission_sink(
        db, file_id, "teleocr-parse"))
    monkeypatch.setattr("core.teleocr_cloud._build_chunk_pdf",
                        lambda path, pages: str(chunk))
    monkeypatch.setattr("core.teleocr_cloud._safe_remove", lambda path: None)

    result = engine.ocr_document("book.pdf", [1])
    main._finalize_submission_records(db, result)

    assert client.calls == 1
    assert result["pages"] == {}
    assert db.list_submissions(file_id=file_id)[0]["status"] == "lost"
    assert db.get_unreserved_submission_pages(
        file_id, "teleocr-parse", [1]) == [1]
    db.close()


def test_ledger_reservation_failure_stops_before_remote_post(monkeypatch, tmp_path):
    chunk = tmp_path / "chunk.pdf"
    chunk.write_bytes(b"%PDF-1.4 fake chunk")

    class _NeverPost:
        available = True
        calls = 0

        def submit(self, image_base64, needed_pages=None, seqid=None):
            self.calls += 1
            return "unexpected-request-id"

    client = _NeverPost()
    engine = TeleOCRParseEngine(api_key="k")
    engine.client = client
    engine.set_submission_sink(lambda rec: {
        "ok": False, "error_type": "ledger_error", "pages": []})
    monkeypatch.setattr("core.teleocr_cloud._build_chunk_pdf",
                        lambda path, pages: str(chunk))
    monkeypatch.setattr("core.teleocr_cloud._safe_remove", lambda path: None)

    result = engine.ocr_document("book.pdf", [1])

    assert client.calls == 0
    assert result["pages"] == {}
    assert "ledger_error" in result["errors"][1]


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


# ── 双账号 Key 池（额度叠加 + 故障切换，全局仍 1 QPS 串行）──────

def test_pool_priority_explicit_env_then_single(monkeypatch):
    """显式 api_keys > TELEOCR_API_KEYS > 单把 api_key/env。"""
    monkeypatch.setenv("TELEOCR_API_KEYS", "env1,env2")
    monkeypatch.setenv("TELEOCR_API_KEY", "single-env")
    monkeypatch.setenv("TELE_CUSTOM_ENV", "custom-single")

    explicit = TeleOCRClient(api_key="explicit", api_keys=["k1", "k2"],
                             api_key_env="TELE_CUSTOM_ENV")
    assert explicit.api_keys == ["k1", "k2"]

    from_env = TeleOCRClient(api_key="single", api_key_env="TELE_CUSTOM_ENV")
    assert from_env.api_keys == ["env1", "env2"]

    monkeypatch.delenv("TELEOCR_API_KEYS")
    from_single = TeleOCRClient(api_key="", api_key_env="TELE_CUSTOM_ENV")
    assert from_single.api_keys == ["custom-single"]


def test_pool_comma_split_strip_dedupe(monkeypatch):
    monkeypatch.setenv("TELEOCR_API_KEYS", " k1 , k2 ,, k1 ,")
    client = TeleOCRClient(api_key_env="NO_SUCH_TELE_ENV")
    assert client.api_keys == ["k1", "k2"]


def test_rotate_skips_dead_key():
    client = TeleOCRClient(api_keys=["k1", "k2", "k3"])
    assert client.api_key == "k1"
    client._dead_keys.add(1)  # k2 已死
    assert client._rotate_key("quota_error") is True
    assert client.api_key == "k3"  # 跳过 k2 落到 k3
    assert client.available is True


def test_mark_key_dead_by_actual_key_not_current_index():
    """当前是 k3 但真正失败的是 k1：必须按 k1 判死，不能误伤当前索引。"""
    client = TeleOCRClient(api_keys=["k1", "k2", "k3"])
    client._key_index = 2
    assert client._mark_key_dead("auth_error", "k1") is True
    assert 0 in client._dead_keys
    assert 2 not in client._dead_keys
    assert client.api_key == "k2"  # 从 k3 往后找：k1 已死 → k2


def test_key_fingerprint_never_leaks_full_key(caplog):
    full = "abcdefgh1234567890"
    client = TeleOCRClient(api_keys=[full, "k2"])
    assert client.key_fingerprint == "abcdefgh…"
    assert full not in client.key_fingerprint
    assert client._fingerprint_key(full) == "abcdefgh…"
    assert full not in client._fingerprint_key(full)
    with caplog.at_level("WARNING", logger="core.teleocr_cloud"):
        client._mark_key_dead("quota_error", full)
    assert full not in caplog.text  # 日志只露前缀，绝不泄露明文 Key


def test_owner_key_binding_survives_rotation():
    """submit 用 k1；即便索引被推进到 k2，query 仍用 k1（任务属提交账号）。"""
    client = TeleOCRClient(api_keys=["k1", "k2"], base_url="http://tele.test/aipaas")
    with patch("core.teleocr_cloud.requests.post",
               return_value=_Resp({"code": 10000, "flag": 1,
                                   "requestId": "req-a"})) as post:
        rid = client.submit("b64")
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer k1"

    assert client._mark_key_dead("quota_error", "k1") is True
    assert client.api_key == "k2"
    with patch("core.teleocr_cloud.requests.get", return_value=_Resp(_done())) as get:
        client.wait_async(rid)
    assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer k1"


def test_recovery_without_owner_falls_back_to_first_key(caplog):
    """重启后无归属记录：回退第一把并 WARN，不按当前索引猜。"""
    client = TeleOCRClient(api_keys=["k1", "k2"], base_url="http://tele.test/aipaas")
    client._key_index = 1  # 当前是 k2，但恢复必须回退第一把 k1
    with caplog.at_level("WARNING", logger="core.teleocr_cloud"):
        owner = client.recovery_owner_key("req-old")
    assert owner == "k1"
    assert "无归属" in caplog.text

    with patch("core.teleocr_cloud.requests.get", return_value=_Resp(_done())) as get:
        client.wait_async("req-old", owner_key=owner)
    assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer k1"


def test_single_key_compat_and_exhaustion(monkeypatch):
    monkeypatch.delenv("TELEOCR_API_KEYS", raising=False)
    client = TeleOCRClient("only-one", api_key_env="NO_SUCH_TELE_ENV")
    assert client.api_keys == ["only-one"]
    assert client.available is True
    assert client._mark_key_dead("quota_error", "only-one") is False
    assert client.available is False  # 单把判死即无可用的 Key


def test_engine_quota_switch_continues_with_next_key(monkeypatch, tmp_path):
    """第一把 quota → 切第二把、当前块照记 error、后续块用新 Key 跑完。"""
    chunk = tmp_path / "chunk.pdf"
    chunk.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setattr("core.teleocr_cloud._build_chunk_pdf",
                        lambda path, pages: str(chunk))
    monkeypatch.setattr("core.teleocr_cloud._safe_remove", lambda path: None)

    engine = TeleOCRParseEngine(api_keys=["k1", "k2"],
                                base_url="http://tele.test/aipaas",
                                chunk_pages=1, poll_interval=0, qps=100)
    assert engine.available is True
    quota = _Resp({"code": 10903, "message": "免费额度已用完"})
    ok_submit = _Resp({"code": 10000, "flag": 1, "requestId": "req-2"})
    done = _Resp(_done([_page(0, "第二把的内容")]))
    with patch("core.teleocr_cloud.requests.post",
               side_effect=[quota, ok_submit]) as post, \
            patch("core.teleocr_cloud.requests.get", return_value=done) as get:
        res = engine.ocr_document("book.pdf", [11, 12])

    assert post.call_count == 2  # 没 break，第二块继续提交
    assert post.call_args_list[0].kwargs["headers"]["Authorization"] == "Bearer k1"
    assert post.call_args_list[1].kwargs["headers"]["Authorization"] == "Bearer k2"
    assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer k2"
    assert res["ok"] is True
    assert res["pages"] == {12: "第二把的内容"}
    assert "quota_error" in res["errors"][11]  # 失败块诚实记错
    assert engine.available is True
    assert engine.client.api_key == "k2"
    assert not engine._fatal_error and engine._cooldown_until == 0


def test_engine_cooldown_only_when_pool_exhausted(monkeypatch):
    """一把坏、另一把活 → 不冷却；全池耗尽才冷却到次日零点。"""
    clock = _Clock()
    monkeypatch.setattr("core.teleocr_cloud.time", clock)
    engine = TeleOCRParseEngine(api_keys=["k1", "k2"])

    # key_switched=True：池里还有活 Key，引擎不判死不冷却。
    engine._mark_failure("quota_error", key="k1", key_switched=True)
    assert engine.available is True
    assert engine._cooldown_until == 0

    # key_switched=False：全池耗尽，按原逻辑冷却到次日零点。
    engine._mark_failure("quota_error", key="k2", key_switched=False)
    assert engine.available is False
    clock.now += 24 * 3600 + 60
    assert engine.available is True


def test_pool_exhaustion_marks_engine_unavailable():
    client = TeleOCRClient(api_keys=["k1", "k2"])
    assert client._mark_key_dead("quota_error", "k1") is True
    assert client.available is True
    assert client._mark_key_dead("quota_error", "k2") is False
    assert client.available is False
    engine = TeleOCRParseEngine(api_keys=["k1", "k2"])
    engine.client = client
    assert engine.available is False


def test_exhausted_pool_recovers_after_cooldown_and_keeps_new_failures(monkeypatch):
    """全池耗尽冷却到期后复活 Key；新的一天只死一把时不能被反复检查复活。"""
    clock = _Clock()
    monkeypatch.setattr("core.teleocr_cloud.time", clock)
    engine = TeleOCRParseEngine(api_keys=["k1", "k2"])
    assert engine.client._mark_key_dead("quota_error", "k1") is True
    assert engine.client._mark_key_dead("quota_error", "k2") is False
    engine._mark_failure("quota_error", key="k2", key_switched=False)
    assert engine.available is False
    clock.now += 24 * 3600 + 60
    assert engine.available is True
    assert engine.client.api_keys == ["k1", "k2"]
    assert engine.client.api_key == "k1"

    # 新的一天 k1 又耗尽、切到 k2；反复查 available 不能把 k1 复活。
    assert engine.client._mark_key_dead("quota_error", "k1") is True
    assert engine.client.api_key == "k2"
    assert engine.available is True
    assert 0 in engine.client._dead_keys


def test_rate_limited_does_not_switch_key(monkeypatch, tmp_path):
    """rate_limited/timeout/server_error 不切 Key（服务端问题换 Key 无意义）。"""
    chunk = tmp_path / "chunk.pdf"
    chunk.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setattr("core.teleocr_cloud._build_chunk_pdf",
                        lambda path, pages: str(chunk))
    monkeypatch.setattr("core.teleocr_cloud._safe_remove", lambda path: None)

    engine = TeleOCRParseEngine(api_keys=["k1", "k2"],
                                base_url="http://tele.test/aipaas",
                                chunk_pages=1, poll_interval=0, qps=100)
    limited = _Resp({"code": 10000, "message": "too many requests"}, status=429)
    with patch("core.teleocr_cloud.requests.post", return_value=limited):
        res = engine.ocr_document("book.pdf", [11])
    assert res["ok"] is False
    assert "rate_limited" in res["errors"][11]
    assert engine.client.api_key == "k1"  # 没切
    assert engine.client.available is True
