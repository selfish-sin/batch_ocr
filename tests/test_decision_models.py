"""决策模型前台化：模型列表、generic 判分、卡片优先级（离线 mock）。"""

import io
import json
from unittest.mock import Mock, patch

from PIL import Image

from core.ocr_judge import (
    JevError,
    build_judge_client,
    judge_settings,
    list_models,
    models_url,
)
from core.page_review import review_settings


def _raw_resp(payload, status=200):
    resp = Mock(status_code=status, text="")
    resp.json.return_value = payload
    return resp


def _resp(payload, status=200):
    """OpenAI chat.completions 形态：正文是 JSON 字符串。"""
    return _raw_resp({
        "choices": [{"message": {"content": json.dumps(payload)}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
    }, status)


def _png(width=100, height=30):
    buf = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buf, format="PNG")
    return buf.getvalue()


def test_models_url_from_chat_endpoint():
    assert models_url("https://api.example.cn/v1/chat/completions") == \
        "https://api.example.cn/v1/models"
    assert models_url("https://api.example.cn/v1") == \
        "https://api.example.cn/v1/models"
    assert models_url("https://api.example.cn") == \
        "https://api.example.cn/v1/models"


def test_list_models_parses_ids():
    payload = {"object": "list", "data": [
        {"id": "model-b"}, {"id": "model-a"}, {"bad": "skip"}, {"id": "model-a"}]}
    with patch("core.ocr_judge.requests.get",
               return_value=_raw_resp(payload)) as get:
        assert list_models("https://api.example.cn/v1/chat/completions",
                           api_key="k") == ["model-a", "model-b"]
    assert get.call_args.args[0] == "https://api.example.cn/v1/models"
    assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer k"


def test_list_models_empty_and_bad_response():
    with patch("core.ocr_judge.requests.get",
               return_value=_raw_resp({"data": []})):
        assert list_models("https://x/v1", api_key="k") == []
    with patch("core.ocr_judge.requests.get", return_value=_raw_resp({"nope": 1})):
        try:
            list_models("https://x/v1", api_key="k")
        except JevError as exc:
            assert exc.error_type == "invalid_response"
        else:
            raise AssertionError("坏响应必须抛 JevError")


def test_list_models_requires_key():
    with patch("core.ocr_judge.requests.get") as get:
        try:
            list_models("https://x/v1", api_key_env="NO_SUCH_KEY")
        except JevError as exc:
            assert exc.error_type == "missing_api_key"
        else:
            raise AssertionError("缺 Key 必须抛错")
    get.assert_not_called()


def test_judge_card_skips_page_review_card():
    cards = {"judge_cards": [
        {"id": "page-review", "enabled": True, "model_id": "vlm"},
        {"id": "jev-judge", "enabled": True, "model_id": "jev",
         "extra": {"mode": "generic", "threshold": 0.7}},
    ]}
    settings = judge_settings(cards)
    assert settings["model"] == "jev"
    assert settings["mode"] == "generic"
    assert settings["threshold"] == 0.7
    assert build_judge_client(cards).mode == "generic"


def test_build_judge_client_defaults_to_jev_for_old_cards():
    cards = {"judge_cards": [{"id": "jev-judge", "enabled": True}]}
    assert build_judge_client(cards).mode == "jev"


def test_review_settings_card_overrides_config():
    cfg = {"ocr": {"page_review": {"model": "old", "pages": 3,
                                   "api_key_env": "OLD_ENV"}}}
    cards = {"judge_cards": [{"id": "page-review", "enabled": False,
                              "model_id": "new", "api_key_env": "NEW_ENV",
                              "base_url": "https://new/v1/chat/completions",
                              "extra": {"pages": 7, "threshold": 0.8}}]}
    out = review_settings(cfg, cards)
    assert out["model"] == "new"
    assert out["api_key_env"] == "NEW_ENV"
    assert out["pages"] == 7
    assert out["threshold"] == 0.8
    assert out["enabled"] is False


def test_review_card_enabled_wins_over_config():
    """单源开关：卡片 enabled 唯一生效，config.yaml 不再压过界面（2026-12-08）。"""
    cfg = {"ocr": {"page_review": {"enabled": False}}}
    cards = {"judge_cards": [{"id": "page-review", "enabled": True}]}
    assert review_settings(cfg, cards)["enabled"] is True


def test_review_missing_card_falls_back_to_config():
    cfg = {"ocr": {"page_review": {"enabled": True}}}
    assert review_settings(cfg, {"judge_cards": []})["enabled"] is True


def test_review_missing_everywhere_off():
    """fail-closed：卡片与 config 都没有该键时必须关闭。"""
    assert review_settings({}, {"judge_cards": []})["enabled"] is False


def test_review_settings_falls_back_without_cards():
    cfg = {"ocr": {"page_review": {"model": "old", "pages": 3}}}
    out = review_settings(cfg)
    assert out["model"] == "old"
    assert out["pages"] == 3
    assert review_settings(cfg, {"judge_cards": []}) == out


def test_generic_score_uses_top_level_prob_yes():
    from core.ocr_judge import JevJudgeClient

    client = JevJudgeClient(api_key="k", mode="generic")
    payload = {"prob_yes": 0.42}
    with patch("core.ocr_judge.requests.post",
               return_value=_resp(payload)) as post:
        out = client.score(_png(100, 30), "hello")
    assert out["prob_yes"] == 0.42
    sent = post.call_args.kwargs["json"]
    assert "minicpm_ocr_jev" not in sent
    assert "prob_yes" in sent["messages"][0]["content"][1]["text"]


def test_generic_score_rejects_missing_prob():
    from core.ocr_judge import JevJudgeClient

    client = JevJudgeClient(api_key="k", mode="generic")
    with patch("core.ocr_judge.requests.post", return_value=_resp({})):
        try:
            client.score(_png(100, 30), "hello")
        except JevError as exc:
            assert exc.error_type == "invalid_response"
        else:
            raise AssertionError("缺 prob_yes 不能静默当 0 分")


def test_init_page_review_uses_cards(monkeypatch):
    import main

    cfg = {"ocr": {"page_review": {}}}
    cards = {"judge_cards": [{"id": "page-review", "enabled": True,
                              "model_id": "from-card",
                              "extra": {"pages": 4}}]}
    monkeypatch.setattr(main, "_PAGE_REVIEW_CLIENT", None)
    main._init_page_review(cfg, cards)
    assert main._PAGE_REVIEW_CFG["model"] == "from-card"
    assert main._PAGE_REVIEW_CFG["pages"] == 4


# ── 显式引用结构层卡（2026-12-04 决策模型并入模型页）──────────────
def _cards_with_ref(ref="llm-a1b2", layer_extra=None):
    layer = {
        "id": "llm-a1b2", "name": "池模型", "enabled": True,
        "base_url": "https://pool.example/v1/chat/completions",
        "model": "pool-vlm", "api_key_env": "POOL_KEY",
        # Key 红线：引用解析绝不能把明文 Key 带进判分卡
        "api_key": "sk-SHOULD-NEVER-LEAK",
    }
    if layer_extra:
        layer.update(layer_extra)
    return {
        "struct_cards": {"layers": [layer]},
        "judge_cards": [{
            "id": "jev-judge", "enabled": True, "ref": ref,
            "extra": {"mode": "generic", "threshold": 0.7},
        }],
    }


def test_ref_uses_pool_connection_and_own_usage_params():
    cards = _cards_with_ref()
    settings = judge_settings(cards)
    assert settings["base_url"] == "https://pool.example/v1/chat/completions"
    assert settings["model"] == "pool-vlm"
    assert settings["api_key_env"] == "POOL_KEY"
    # 用途参数仍来自判分卡本身
    assert settings["mode"] == "generic"
    assert settings["threshold"] == 0.7
    client = build_judge_client(cards)
    assert client.base_url == settings["base_url"]
    assert client.model == "pool-vlm"
    # 明文 Key 不得从结构层流入判分卡
    assert "api_key" not in cards["judge_cards"][0]


def test_card_explicit_fields_override_ref():
    cards = _cards_with_ref()
    cards["judge_cards"][0].update({
        "base_url": "https://manual.example/v1/chat/completions",
        "model_id": "manual-vlm", "api_key_env": "MANUAL_KEY",
    })
    settings = judge_settings(cards)
    assert settings["base_url"] == "https://manual.example/v1/chat/completions"
    assert settings["model"] == "manual-vlm"
    assert settings["api_key_env"] == "MANUAL_KEY"


def test_ref_failure_falls_back_to_card_fields():
    for bad_ref, layer_extra in (("missing-id", None),
                                 ("llm-a1b2", {"enabled": False})):
        cards = _cards_with_ref(ref=bad_ref, layer_extra=layer_extra)
        cards["judge_cards"][0].update({
            "base_url": "https://fallback.example/v1/chat/completions",
            "model_id": "fallback-vlm", "api_key_env": "FALLBACK_KEY",
        })
        settings = judge_settings(cards)
        assert settings["base_url"] == "https://fallback.example/v1/chat/completions"
        assert settings["model"] == "fallback-vlm"
        assert settings["api_key_env"] == "FALLBACK_KEY"


def test_review_settings_follows_ref():
    cfg = {"ocr": {"page_review": {}}}
    cards = _cards_with_ref()
    cards["judge_cards"] = [{
        "id": "page-review", "enabled": True, "ref": "llm-a1b2",
        "extra": {"pages": 6},
    }]
    out = review_settings(cfg, cards)
    assert out["model"] == "pool-vlm"
    assert out["base_url"] == "https://pool.example/v1/chat/completions"
    assert out["api_key_env"] == "POOL_KEY"
    assert out["pages"] == 6


def test_judge_config_card_is_single_source():
    """Jev 卡「启用」必须真正生效（2026-12-08 假按钮修复）。"""
    from core.jev_sampling import judge_config
    cfg = {"ocr": {"judge": {"enabled": True}}}
    cards = {"judge_cards": [{"id": "jev-judge", "enabled": False}]}
    assert judge_config(cfg, cards)["enabled"] is False
    cards["judge_cards"][0]["enabled"] = True
    assert judge_config(cfg, cards)["enabled"] is True
    assert judge_config(cfg, {"judge_cards": []})["enabled"] is False
    assert judge_config(cfg)["enabled"] is True  # CLI 无卡片时回落 config
