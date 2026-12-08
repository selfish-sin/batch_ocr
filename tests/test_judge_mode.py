"""判分协议与模型能力的自洽（纯函数 + 客户端构建，不联网）。"""

import logging

from core.ocr_judge import (
    JevJudgeClient,
    build_judge_client,
    judge_settings,
    resolve_judge_mode,
)


def _cards(model, mode=None, base_url="https://developer.amd.com.cn/radeon/api/v1"):
    extra = {"mode": mode} if mode else {}
    return {"judge_cards": [{
        "id": "jev-judge", "type": "judge", "enabled": True,
        "model_id": model, "base_url": base_url,
        "api_key_env": "STRUCT_LLM_KEY_AMD", "extra": extra,
    }]}


def test_native_jev_model_keeps_jev():
    assert resolve_judge_mode("MiniCPM-OCR-Jev", "jev") == ("jev", "explicit")
    assert resolve_judge_mode("MiniCPM-OCR-Jev") == ("jev", "native_default")
    assert resolve_judge_mode("minicpm-ocr-jev", None)[0] == "jev"


def test_generic_vlm_declared_jev_is_downgraded():
    """2026-12-08 事故面：Hy4-flash + mode=jev → 自由文本 → invalid_response。"""
    assert resolve_judge_mode("Hy4-flash", "jev") == ("generic", "auto_downgrade")


def test_generic_vlm_without_mode_defaults_generic():
    assert resolve_judge_mode("Hy4-flash", None) == ("generic", "auto")
    assert resolve_judge_mode("step-5", "") == ("generic", "auto")


def test_explicit_generic_always_wins():
    assert resolve_judge_mode("MiniCPM-OCR-Jev", "generic") == ("generic", "explicit")


def test_empty_model_defaults_generic():
    assert resolve_judge_mode("", None) == ("generic", "auto")


def test_judge_settings_exposes_mode_source():
    out = judge_settings(_cards("Hy4-flash", "jev"))
    assert out["mode"] == "generic"
    assert out["mode_source"] == "auto_downgrade"


def test_build_judge_client_downgrades_and_warns(caplog):
    with caplog.at_level(logging.WARNING, logger="core.ocr_judge"):
        client = build_judge_client(_cards("Hy4-flash", "jev"))
    assert isinstance(client, JevJudgeClient)
    assert client.mode == "generic"
    assert any("generic" in r.message for r in caplog.records)


def test_build_judge_client_keeps_native_jev():
    client = build_judge_client(_cards("MiniCPM-OCR-Jev", "jev"))
    assert client.mode == "jev"


def test_old_card_without_model_still_jev():
    """旧卡没有 model_id：按默认模型 MiniCPM-OCR-Jev 走 jev，不破坏既有行为。"""
    assert build_judge_client({"judge_cards": [{"id": "jev-judge", "enabled": True}]}).mode == "jev"
