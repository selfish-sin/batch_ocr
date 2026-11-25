"""额外云引擎适配器测试：全离线，不真实调用网络。"""

from unittest.mock import Mock, patch

from PIL import Image

from core.extra_engines import build_extra_engines
from core.modelbest_ocr import ModelBestOCREngine
from core.openai_compat_ocr import OpenAICompatOCREngine, _shared_gate


def _img():
    return Image.new("RGB", (32, 32), "white")


def _resp(status=200, payload=None, text=""):
    r = Mock(status_code=status, text=text)
    r.json.return_value = payload or {}
    return r


def test_build_skips_when_keys_missing(monkeypatch):
    monkeypatch.delenv("SILICONFLOW_API_KEY", raising=False)
    monkeypatch.delenv("MODELBEST_API_KEY", raising=False)
    assert build_extra_engines({}) == {}
    assert build_extra_engines({"ocr": {"engines": {}}}) == {}


def test_build_from_env_and_full_config(monkeypatch):
    monkeypatch.setenv("SILICONFLOW_API_KEY", "k-sf")
    monkeypatch.setenv("MODELBEST_API_KEY", "k-mb")
    cfg = {"ocr": {"engines": {
        "siliconflow": {"enabled": True, "prompt": "OCR:", "rpm": 10},
        "modelbest": {"enabled": True, "model": "MiniCPM-OCR-1.0"},
    }}}
    engines = build_extra_engines(cfg)
    assert set(engines) == {"siliconflow", "modelbest"}
    assert engines["siliconflow"].engine_id == "siliconflow"
    assert engines["siliconflow"].prompt == "OCR:"
    assert engines["siliconflow"].strip_marks is True
    assert engines["modelbest"].engine_id == "modelbest"


def test_disabled_engine_not_built(monkeypatch):
    monkeypatch.setenv("SILICONFLOW_API_KEY", "k-sf")
    engines = build_extra_engines(
        {"siliconflow": {"enabled": False}})
    assert "siliconflow" not in engines


def test_shared_rpm_gate_per_engine():
    assert _shared_gate("unit-engine", 60) is _shared_gate("unit-engine", 999)


def test_siliconflow_strips_vl_marks():
    engine = OpenAICompatOCREngine(engine_id="siliconflow", api_key="k",
                                   base_url="http://x", model="m", rpm=6000)
    resp = _resp(200, {"choices": [{"finish_reason": "stop", "message": {
        "content": "书名<|LOC_193|><|LOC_169|>正文<|LOC_2|>"}}]})
    with patch("requests.post", return_value=resp):
        result = engine.ocr_image(_img())
    assert not result.get("error")
    assert "<|LOC_" not in result["text"]
    assert "正文" in result["text"]
    usage = engine.take_usage()
    assert usage and usage[0]["engine"] == "siliconflow"


def test_siliconflow_rate_limited_semantics():
    engine = OpenAICompatOCREngine(engine_id="siliconflow", api_key="k",
                                   base_url="http://x", model="m", rpm=6000,
                                   transient_cooldown_sec=0)
    with patch("requests.post", return_value=_resp(429, text="too many")):
        result = engine.ocr_image(_img())
    assert result["error_type"] == "rate_limited"
    assert result["text"] == ""


def test_siliconflow_empty_result_is_page_attribute():
    engine = OpenAICompatOCREngine(engine_id="siliconflow", api_key="k",
                                   base_url="http://x", model="m", rpm=6000)
    resp = _resp(200, {"choices": [{"finish_reason": "stop",
                                    "message": {"content": ""}}]})
    with patch("requests.post", return_value=resp):
        result = engine.ocr_image(_img())
    assert result["error_type"] == "empty_result"


def test_modelbest_posts_data_uri_and_returns_markdown():
    engine = ModelBestOCREngine(api_key="k", base_url="http://mb", rpm=6000)
    captured = {}

    def _post(url, headers=None, json=None, **kwargs):
        captured["url"] = url
        captured["body"] = json
        return _resp(200, {"choices": [{"message": {"content": "## 标题\n\n正文"}}]})

    with patch("requests.post", side_effect=_post):
        result = engine.ocr_image(_img())
    assert captured["url"] == "http://mb"
    assert captured["body"]["image"].startswith("data:image/png;base64,")
    assert captured["body"]["upright"] is True
    assert captured["body"]["recognize_seal"] is False
    assert result["text"].startswith("## 标题")
    assert result["md_raw"].startswith("## 标题")
    assert result["engine"] == "modelbest"


def test_unavailable_without_key():
    engine = ModelBestOCREngine(api_key="", api_key_env="NO_SUCH_ENV_XYZ")
    assert engine.available is False
    assert engine.ocr_image(_img())["error_type"] == "engine_unavailable"
