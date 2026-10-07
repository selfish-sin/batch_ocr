"""Local model adapter tests: no real server, subprocess or GPU required."""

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
