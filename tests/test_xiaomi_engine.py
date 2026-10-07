"""Local model adapter tests: no real server, subprocess or GPU required."""

import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from unittest.mock import Mock, patch

import pytest

from core.ocr_router import OCREngineRouter
from core.xiaomi_ocr_adapter import XiaomiOCREngine


@pytest.fixture
def xiaomi(tmp_path):
    assets = [tmp_path / name for name in ("llama.exe", "model.gguf", "mmproj.gguf")]
    for asset in assets:
        asset.touch()
    engine = XiaomiOCREngine(server_exe=assets[0], model_path=assets[1], mmproj_path=assets[2])
    engine._session.post = Mock()
    with patch.object(engine, "ensure_server", return_value=True):
        yield engine
    engine.close()


def response(engine, reason="stop", content="A complete document paragraph."):
    engine._session.post.return_value = Mock(status_code=200)
    engine._session.post.return_value.json.return_value = {
        "choices": [{"finish_reason": reason, "message": {"content": content}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    }


def test_complete_response_and_token_accounting(xiaomi):
    response(xiaomi)
    result = xiaomi.ocr_image(b"fake image")
    assert result["text"].strip() == "A complete document paragraph."
    assert result["confidence"] == 0.95
    usage = xiaomi.take_usage()
    assert len(usage) == 1
    assert usage[0]["status"] == "ok"
    assert usage[0]["total_tokens"] == 120


@pytest.mark.parametrize("content", ["A valid paragraph cut off mid-document", ""])
def test_length_finish_reason_never_delivers_partial_text(xiaomi, content):
    response(xiaomi, "length", content)
    result = xiaomi.ocr_image(b"fake image")
    assert result["text"] == ""
    assert result["confidence"] == 0
    assert result["error_type"] == "truncated_response"
    usage = xiaomi.take_usage()
    assert usage[0]["status"] == "error"
    assert usage[0]["error_type"] == "truncated_response"
    assert usage[0]["completion_tokens"] == 20
    assert usage[0]["extra"]["finish_reason"] == "length"
    assert xiaomi._session.post.call_count == 1


@pytest.mark.parametrize("reason", [None, "content_filter", "tool_calls", "unknown"])
def test_abnormal_finish_is_structured_error(xiaomi, reason):
    response(xiaomi, reason)
    assert xiaomi.ocr_image(b"fake image")["error_type"] == "invalid_response"
    assert xiaomi.take_usage()[0]["status"] == "error"


def test_empty_normal_response(xiaomi):
    response(xiaomi, content="  ")
    assert xiaomi.ocr_image(b"fake image")["error_type"] == "empty_response"


@pytest.mark.parametrize("data", [[], None, {"choices": []},
                                  {"choices": [{"finish_reason": "stop", "message": {"content": [1]}}]}])
def test_malformed_response_is_not_uncaught_exception(xiaomi, data):
    response(xiaomi)
    xiaomi._session.post.return_value.json.return_value = data
    assert xiaomi.ocr_image(b"fake image")["error_type"] == "invalid_response"
    assert xiaomi.take_usage()[0]["status"] == "error"


def test_invalid_json(xiaomi):
    response(xiaomi)
    xiaomi._session.post.return_value.json.side_effect = ValueError("bad JSON")
    assert xiaomi.ocr_image(b"fake image")["error_type"] == "invalid_response"


def test_router_recovers_truncated_primary_using_next_engine(xiaomi):
    response(xiaomi, "length")
    fallback = Mock(available=True)
    fallback.ocr_image.return_value = {"text": "Complete recovered document", "confidence": 0.8}
    router = OCREngineRouter(primary_engine=xiaomi, primary_engine_id="xiaomi",
                             fallback_engines=[("paddleocr", fallback)], quality_gate_enabled=False)
    result = router.ocr_image(b"fake image")
    assert result["engine"] == "paddleocr"
    assert result["fallback_error_type"] == "truncated_response"
    assert "Complete recovered" in result["text"]
    assert xiaomi._session.post.call_count == 1
    assert xiaomi.take_usage()[0]["status"] == "error"


@pytest.mark.parametrize("fallback_only", [False, True])
def test_cold_fallback_returns_xiaomi_text(xiaomi, fallback_only):
    response(xiaomi)
    primary = Mock(available=True)
    primary.ocr_image.return_value = {"text": "", "error": "down", "error_type": "network_error"}
    router = OCREngineRouter(primary_engine=primary, primary_engine_id="cloud",
                             fallback_engines=[("xiaomi", xiaomi)], quality_gate_enabled=False)
    with patch.object(xiaomi, "_health_check", return_value=False):
        result = (router.ocr_fallback_only if fallback_only else router.ocr_image)(b"fake image")
    assert result["engine"] == "xiaomi"
    assert "complete document" in result["text"]
    xiaomi.ensure_server.assert_called_once()


@pytest.mark.parametrize("reason", ["auto_start_disabled", "missing_exe", "missing_model", "missing_mmproj"])
def test_unstartable_local_engine_is_skipped(xiaomi, reason):
    if reason == "auto_start_disabled":
        xiaomi.auto_start = False
    else:
        getattr(xiaomi, {"missing_exe": "server_exe", "missing_model": "model_path",
                         "missing_mmproj": "mmproj_path"}[reason]).unlink()
    rapid = Mock(available=True)
    rapid.ocr_image.return_value = {"text": "Rapid recovered document", "confidence": 0.8}
    router = OCREngineRouter(primary_engine=Mock(available=False), primary_engine_id="cloud",
                             rapid_engine=rapid, fallback_engines=[("xiaomi", xiaomi)])
    with patch.object(xiaomi, "_health_check", return_value=False):
        result = router.ocr_fallback_only(b"fake image")
    assert result["engine"] == "rapid"
    xiaomi.ensure_server.assert_not_called()
    xiaomi._session.post.assert_not_called()


def test_failed_start_falls_through_to_rapid(xiaomi):
    xiaomi.ensure_server.return_value = False
    rapid = Mock(available=True)
    rapid.ocr_image.return_value = {"text": "Rapid recovered document", "confidence": 0.8}
    router = OCREngineRouter(primary_engine=Mock(available=False), primary_engine_id="cloud",
                             rapid_engine=rapid, fallback_engines=[("xiaomi", xiaomi)])
    with patch.object(xiaomi, "_health_check", return_value=False):
        result = router.ocr_fallback_only(b"fake image")
    assert result["engine"] == "rapid"
    assert result["fallback_error_type"] == "engine_unavailable"
    xiaomi.ensure_server.assert_called_once()
    xiaomi._session.post.assert_not_called()


def test_healthy_server_works_with_auto_start_disabled(xiaomi):
    response(xiaomi)
    xiaomi.auto_start = False
    router = OCREngineRouter(primary_engine=Mock(available=False), primary_engine_id="cloud",
                             fallback_engines=[("xiaomi", xiaomi)], quality_gate_enabled=False)
    with patch.object(xiaomi, "_health_check", return_value=True):
        result = router.ocr_fallback_only(b"fake image")
    assert result["engine"] == "xiaomi"


def test_availability_never_starts_server_and_router_accepts_cold_primary(xiaomi):
    with patch.object(xiaomi, "_health_check", return_value=False):
        assert not xiaomi.available
        assert xiaomi.can_start
        router = OCREngineRouter(primary_engine=xiaomi, primary_engine_id="xiaomi")
        assert router.has_available_engine
        assert not router.primary_available
    xiaomi.ensure_server.assert_not_called()


def test_real_ensure_server_starts_once_and_then_reuses_process(xiaomi, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    process = Mock()
    process.poll.return_value = None
    healthy = False

    def spawn(*args, **kwargs):
        nonlocal healthy
        healthy = True
        return process

    with patch.object(xiaomi, "_health_check", side_effect=lambda **kw: healthy), \
         patch("core.xiaomi_ocr_adapter.subprocess.Popen", side_effect=spawn) as start:
        assert XiaomiOCREngine.ensure_server(xiaomi)
        assert XiaomiOCREngine.ensure_server(xiaomi)
        assert start.call_count == 1
    xiaomi._proc = None  # fake child has no external lifecycle


def test_start_failure_has_cooldown_and_no_immediate_retry(xiaomi, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with patch.object(xiaomi, "_health_check", return_value=False), \
         patch("core.xiaomi_ocr_adapter.subprocess.Popen", side_effect=OSError("launch failed")) as start:
        assert not XiaomiOCREngine.ensure_server(xiaomi)
        assert not xiaomi.can_start
        assert not XiaomiOCREngine.ensure_server(xiaomi)
        assert start.call_count == 1


def test_slow_live_startup_does_not_spawn_second_child(xiaomi, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    xiaomi._proc = Mock()
    xiaomi._proc.poll.return_value = None
    xiaomi.startup_timeout = 0
    with patch.object(xiaomi, "_health_check", return_value=False), \
         patch("core.xiaomi_ocr_adapter.subprocess.Popen") as start:
        assert not XiaomiOCREngine.ensure_server(xiaomi)
        assert not xiaomi.can_start
        start.assert_not_called()
    xiaomi._proc = None


def test_local_inference_is_serial_even_as_cloud_fallback(xiaomi):
    response(xiaomi)
    entered, release = threading.Event(), threading.Event()
    reply = xiaomi._session.post.return_value

    def post(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return reply

    xiaomi._session.post.side_effect = post
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(xiaomi.ocr_image, b"first")
        assert entered.wait(timeout=5)
        second = pool.submit(xiaomi.ocr_image, b"second")
        try:
            with pytest.raises(TimeoutError):
                second.result(timeout=0.1)
            assert xiaomi._session.post.call_count == 1
        finally:
            release.set()
        assert first.result(timeout=5).get("error_type") is None
        assert second.result(timeout=5).get("error_type") is None
    assert len(xiaomi.take_usage()) == 2
