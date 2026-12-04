"""MiniCPM-OCR-Jev 块级判分（离线 mock）。"""

import io
import json
from unittest.mock import Mock, patch

from PIL import Image

from core.ocr_judge import (
    JevInputError,
    JevJudgeClient,
    build_judge_client,
    chat_completions_url,
    judge_settings,
)


def _png(width=1000, height=300):
    buf = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buf, format="PNG")
    return buf.getvalue()


def _resp(payload):
    resp = Mock(status_code=200, text="")
    resp.json.return_value = {
        "choices": [{"message": {"content": json.dumps(payload)}}],
        "usage": {"prompt_tokens": 300, "completion_tokens": 0, "total_tokens": 300},
    }
    return resp


def test_score_parses_prob_yes():
    client = JevJudgeClient(api_key="k")
    payload = {"results": [{"case_id": "0", "verdict": "scored",
                            "prob_yes": 0.996, "prob_no": 0.004}]}
    with patch("core.ocr_judge.requests.post", return_value=_resp(payload)):
        out = client.score(_png(), "价值哲学对犯罪论的影响")
    assert out["prob_yes"] == 0.996
    assert out["verdict"] == "scored"
    assert client.take_usage()[0]["engine"] == "modelbest-jev"


def test_full_page_request_is_rejected_before_network():
    client = JevJudgeClient(api_key="k")
    with patch("core.ocr_judge.requests.post") as post:
        try:
            client.score(_png(2200, 3000), "}}}" * 1000)
        except JevInputError as exc:
            assert "接近整页" in str(exc)
        else:
            raise AssertionError("整页请求必须被拒绝")
    post.assert_not_called()


def test_long_text_is_rejected():
    client = JevJudgeClient(api_key="k")
    try:
        client.score(_png(), "正文" * 4000)
    except JevInputError as exc:
        assert "块级上限" in str(exc)
    else:
        raise AssertionError("超长文本必须被拒绝")


def test_score_best_picks_highest_probability():
    client = JevJudgeClient(api_key="k")
    payload = {
        "results": [{"prob_yes": 0.001}, {"prob_yes": 0.88}],
        "verdicts": ["reject", "pass"],
    }
    with patch("core.ocr_judge.requests.post", return_value=_resp(payload)):
        out = client.score_best(_png(), ["错误文本", "正确文本"])
    assert out["best_index"] == 1
    assert out["scores"] == [0.001, 0.88]


def test_judge_settings_reads_managed_card(monkeypatch):
    cards = {"judge_cards": [{
        "id": "jev-judge", "enabled": True,
        "base_url": "https://judge.example/v1",
        "model_id": "judge-model",
        "api_key_env": "JUDGE_TEST_KEY",
        "extra": {"threshold": 0.72, "category": "table"},
    }]}
    monkeypatch.setenv("JUDGE_TEST_KEY", "k")
    settings = judge_settings(cards)
    assert settings["enabled"] is True
    assert settings["base_url"] == "https://judge.example/v1"
    assert settings["model"] == "judge-model"
    assert settings["threshold"] == 0.72
    client = build_judge_client(cards)
    assert client.available is True
    assert client.threshold == 0.72


def test_missing_key_is_explicit(monkeypatch):
    monkeypatch.delenv("NO_SUCH_JEV_KEY", raising=False)
    client = JevJudgeClient(api_key="", api_key_env="NO_SUCH_JEV_KEY")
    assert client.available is False


def test_chat_endpoint_normalized():
    """判分卡 base_url 只给到 /v1 时同样要补全，否则 POST 根路径 404。"""
    assert chat_completions_url("https://api.modelbest.cn/v1") == (
        "https://api.modelbest.cn/v1/chat/completions")
    client = JevJudgeClient(api_key="k", base_url="https://api.modelbest.cn/v1")
    assert client.base_url == "https://api.modelbest.cn/v1/chat/completions"
