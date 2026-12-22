"""额外云引擎适配器测试：全离线，不真实调用网络。"""

from unittest.mock import Mock, patch

import pytest
from PIL import Image

from core.extra_engines import _card_override, build_extra_engines
from core.modelbest_ocr import ModelBestOCREngine
from core.openai_compat_ocr import OpenAICompatOCREngine, _shared_gate


def _img():
    return Image.new("RGB", (32, 32), "white")


def _resp(status=200, payload=None, text=""):
    r = Mock(status_code=status, text=text)
    r.json.return_value = payload or {}
    return r


def test_build_skips_when_keys_missing(monkeypatch):
    monkeypatch.delenv("MODELBEST_API_KEY", raising=False)
    monkeypatch.delenv("U2OCR_API_KEY", raising=False)
    assert build_extra_engines({}) == {}
    assert build_extra_engines({"ocr": {"engines": {}}}) == {}


def test_build_from_env_and_full_config(monkeypatch):
    monkeypatch.delenv("U2OCR_API_KEY", raising=False)
    monkeypatch.setenv("MODELBEST_API_KEY", "k-mb")
    cfg = {"ocr": {"engines": {
        "modelbest": {"enabled": True, "model": "MiniCPM-OCR-1.0"},
    }}}
    engines = build_extra_engines(cfg)
    assert set(engines) == {"modelbest"}
    assert engines["modelbest"].engine_id == "modelbest"


def test_build_paddleocr_vl_and_somark_from_env(monkeypatch):
    monkeypatch.setenv("PADDLE_AISTUDIO_TOKEN", "paddle-token")
    monkeypatch.setenv("SOMARK_API_KEY", "somark-key")
    engines = build_extra_engines({
        "paddleocr_vl": {"enabled": True},
        "somark": {"enabled": True},
    })
    assert engines["paddleocr-vl"].engine_id == "paddleocr-vl"
    assert engines["somark"].engine_id == "somark"
    assert engines["paddleocr-vl"].available is True
    assert engines["somark"].available is True


def test_build_teleocr_parse_from_env(monkeypatch):
    """TeleOCR-Parse 手动卡：Key 只进 .env，1 QPS 由适配器 limiter 落实。"""
    monkeypatch.delenv("TELEOCR_API_KEYS", raising=False)
    monkeypatch.setenv("TELEOCR_API_KEY", "tele-key")
    engines = build_extra_engines({"teleocr": {"enabled": True}})
    eng = engines["teleocr-parse"]
    assert eng.engine_id == "teleocr-parse"
    assert eng.available is True
    assert eng.client.api_key == "tele-key"
    assert eng.client.limiter.interval == pytest.approx(1.0)
    assert eng.document_level is True
    assert eng.per_page_supported is False


def test_build_teleocr_parse_from_key_pool(monkeypatch):
    """池优先：TELEOCR_API_KEYS 逗号拆分进 client.api_keys，仍共用一把 limiter。"""
    monkeypatch.setenv("TELEOCR_API_KEYS", "tk1,tk2")
    monkeypatch.setenv("TELEOCR_API_KEY", "tk-single")
    engines = build_extra_engines({"teleocr": {"enabled": True}})
    eng = engines["teleocr-parse"]
    assert eng.client.api_keys == ["tk1", "tk2"]
    assert eng.client.api_key == "tk1"
    assert eng.client.limiter.interval == pytest.approx(1.0)
    assert eng.available is True


def test_teleocr_skipped_without_key(monkeypatch):
    monkeypatch.delenv("TELEOCR_API_KEY", raising=False)
    monkeypatch.delenv("TELEOCR_API_KEYS", raising=False)
    assert "teleocr-parse" not in build_extra_engines(
        {"teleocr": {"enabled": True}})


def test_new_document_engines_skip_without_keys(monkeypatch):
    monkeypatch.delenv("PADDLE_AISTUDIO_TOKEN", raising=False)
    monkeypatch.delenv("SOMARK_API_KEY", raising=False)
    engines = build_extra_engines({
        "paddleocr_vl": {"enabled": True},
        "somark": {"enabled": True},
    })
    assert "paddleocr-vl" not in engines
    assert "somark" not in engines


def test_unisound_custom_card_endpoint_binding(monkeypatch):
    """后期新增卡没写 extra.engine 也要能构建：端点/模型归一，Key 读卡片 env。"""
    monkeypatch.setenv("CARD_KEY_UNISOUND_PROBE", "k-custom")
    cards = {"visual_cards": [{
        "id": "custom_unisound", "name": "云知声",
        "model_id": "U2-OCR",
        "base_url": "https://maas-api.unisound.com/v1",
        "api_key": "", "api_key_env": "CARD_KEY_UNISOUND_PROBE",
        "extra": {"qpm": 60},
    }]}
    engines = build_extra_engines({}, cards=cards)
    eng = engines["unisound"]
    assert eng.api_key == "k-custom"
    assert eng.api_key_env == "CARD_KEY_UNISOUND_PROBE"
    assert eng.model == "u2-ocr"
    assert eng.client.base_url == "https://maas-api.unisound.com"
    # 卡片里的 QPM 必须真的接到限速器上（别只认 rpm 键名）
    assert eng.limiter.interval == pytest.approx(60.0 / 60)


def test_unisound_card_env_falls_back_to_shared_key(monkeypatch):
    """卡片声明的变量在 .env 里为空时回落 U2OCR_API_KEY，不能静默不构建。"""
    monkeypatch.delenv("CARD_KEY_UNISOUND_EMPTY", raising=False)
    monkeypatch.setenv("U2OCR_API_KEY", "k-shared")
    cards = {"visual_cards": [{
        "id": "custom_unisound2", "model_id": "U2-OCR",
        "base_url": "https://maas-api.unisound.com/v1",
        "api_key": "", "api_key_env": "CARD_KEY_UNISOUND_EMPTY",
        "extra": {},
    }]}
    eng = build_extra_engines({}, cards=cards)["unisound"]
    assert eng.api_key == "k-shared"
    assert eng.api_key_env == "U2OCR_API_KEY"


def test_non_unisound_card_not_inferred_as_unisound(monkeypatch):
    """只有端点/ocr_api 命中才推断 unisound，普通自建卡不能被误绑。"""
    monkeypatch.setenv("CARD_KEY_PLAIN", "k-plain")
    monkeypatch.delenv("U2OCR_API_KEY", raising=False)
    cards = {"visual_cards": [{
        "id": "custom_plain", "model_id": "some-model",
        "base_url": "https://api.example.com/v1",
        "api_key": "", "api_key_env": "CARD_KEY_PLAIN", "extra": {},
    }]}
    # 普通卡不会被当成云知声卡取 Key：共享变量为空时不应构建出 unisound。
    assert "unisound" not in build_extra_engines({}, cards=cards)


def test_disabled_engine_not_built(monkeypatch):
    monkeypatch.setenv("MODELBEST_API_KEY", "k-mb")
    engines = build_extra_engines(
        {"modelbest": {"enabled": False}})
    assert "modelbest" not in engines


def test_siliconflow_retired_not_built(monkeypatch):
    """硅基流动 2026-11-26 下线：配了 Key 也不该再被构建出来。"""
    monkeypatch.setenv("SILICONFLOW_API_KEY", "k-sf")
    engines = build_extra_engines({"siliconflow": {"enabled": True}})
    assert "siliconflow" not in engines


def test_shared_rpm_gate_per_engine():
    assert _shared_gate("unit-engine", 60) is _shared_gate("unit-engine", 999)


def test_compat_adapter_strips_vl_marks():
    engine = OpenAICompatOCREngine(engine_id="unit-compat", api_key="k",
                                   base_url="http://x", model="m", rpm=6000)
    resp = _resp(200, {"choices": [{"finish_reason": "stop", "message": {
        "content": "书名<|LOC_193|><|LOC_169|>正文<|LOC_2|>"}}]})
    with patch("requests.post", return_value=resp):
        result = engine.ocr_image(_img())
    assert not result.get("error")
    assert "<|LOC_" not in result["text"]
    assert "正文" in result["text"]
    usage = engine.take_usage()
    assert usage and usage[0]["engine"] == "unit-compat"


def test_compat_adapter_rate_limited_semantics():
    engine = OpenAICompatOCREngine(engine_id="unit-compat", api_key="k",
                                   base_url="http://x", model="m", rpm=6000,
                                   transient_cooldown_sec=0)
    with patch("requests.post", return_value=_resp(429, text="too many")):
        result = engine.ocr_image(_img())
    assert result["error_type"] == "rate_limited"
    assert result["text"] == ""


def test_compat_adapter_empty_result_is_page_attribute():
    engine = OpenAICompatOCREngine(engine_id="unit-compat", api_key="k",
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


# ── 卡片优先：界面「编辑模型」里改的 prompt/model/base_url 要真正生效 ──
def test_deepseek_card_overrides_config(monkeypatch):
    """卡片 extra.prompt / model_id / base_url 覆盖 config 缺省。"""
    monkeypatch.setenv("SILICONFLOW_EVAL_KEY", "sk-test-key")
    cfg = {"deepseek": {
        "enabled": True, "api_key_env": "SILICONFLOW_EVAL_KEY",
        "base_url": "https://cfg.example/v1", "model": "cfg-model",
        "prompt": "CFG-PROMPT",
    }}
    cards = {"visual_cards": [{
        "id": "deepseek-ocr", "model_id": "card-model",
        "base_url": "https://card.example/v1",
        "extra": {"prompt": "CARD-PROMPT", "rpm": 30},
    }]}
    eng = build_extra_engines(cfg, cards=cards)["deepseek"]
    assert eng.model == "card-model"
    assert eng.base_url == "https://card.example/v1"
    assert eng.prompt == "CARD-PROMPT"


def test_deepseek_falls_back_to_config_without_card(monkeypatch):
    """没有卡片（或卡字段为空）时退回 config，不因缺卡片而崩。"""
    monkeypatch.setenv("SILICONFLOW_EVAL_KEY", "sk-test-key")
    cfg = {"deepseek": {
        "enabled": True, "api_key_env": "SILICONFLOW_EVAL_KEY",
        "base_url": "https://cfg.example/v1", "model": "cfg-model",
        "prompt": "CFG-PROMPT",
    }}
    eng = build_extra_engines(cfg, cards=None)["deepseek"]
    assert eng.model == "cfg-model"
    assert eng.prompt == "CFG-PROMPT"

    empty_cards = {"visual_cards": [{"id": "deepseek-ocr", "model_id": "",
                                     "base_url": "", "extra": {}}]}
    eng2 = build_extra_engines(cfg, cards=empty_cards)["deepseek"]
    assert eng2.model == "cfg-model"
    assert eng2.prompt == "CFG-PROMPT"


# ── 卡片可编辑参数 → 适配器参数（键名/布尔值都要对得上）──
def test_card_override_maps_qpm_to_rpm():
    """界面限速字段写的是 qpm，适配器要的是 rpm：同一单位必须互相认。"""
    cards = {"visual_cards": [{"id": "deepseek-ocr", "extra": {"qpm": 25}}]}
    assert _card_override(cards, "deepseek-ocr")["rpm"] == 25

    cards = {"visual_cards": [{"id": "deepseek-ocr",
                              "extra": {"rpm": 40, "qpm": 25}}]}
    assert _card_override(cards, "deepseek-ocr")["rpm"] == 40


def test_card_override_keeps_false_and_skips_empty():
    """strip_marks=False 要保留；空值不覆盖 config 缺省。"""
    cards = {"visual_cards": [{"id": "deepseek-ocr", "model_id": "",
                              "extra": {"strip_marks": False, "prompt": ""}}]}
    ov = _card_override(cards, "deepseek-ocr")
    assert ov["strip_marks"] is False
    assert "prompt" not in ov
    assert "model" not in ov


def test_card_override_missing_card_is_empty():
    assert _card_override(None, "deepseek-ocr") == {}
    assert _card_override({"visual_cards": []}, "deepseek-ocr") == {}


def test_build_failures_recorded_on_constructor_error(monkeypatch):
    """Key 与协议齐全但构造抛异常时，失败原因进入 build_failures() 而非静默消失。"""
    import core.extra_engines as ee

    class _Boom:
        def __init__(self, **kwargs):
            raise RuntimeError("bad dependency")

    monkeypatch.setenv("MODELBEST_API_KEY", "k")
    monkeypatch.setattr(ee, "ModelBestOCREngine", _Boom)
    cfg = {"ocr": {"engines": {"modelbest": {"enabled": True}}}}
    engines = ee.build_extra_engines(cfg)
    assert "modelbest" not in engines
    failures = ee.build_failures()
    assert len(failures) == 1
    assert failures[0]["engine"] == "modelbest"
    assert "bad dependency" in failures[0]["error"]
    # 下一次构建清空旧失败记录
    ee.build_extra_engines({"ocr": {"engines": {"modelbest": {"enabled": False}}}})
    assert ee.build_failures() == []
