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


def test_review_enabled_config_wins_for_old_users():
    cfg = {"ocr": {"page_review": {"enabled": False}}}
    cards = {"judge_cards": [{"id": "page-review", "enabled": True}]}
    assert review_settings(cfg, cards)["enabled"] is False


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
