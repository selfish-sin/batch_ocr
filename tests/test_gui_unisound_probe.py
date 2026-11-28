"""云知声 u2-ocr 连接测试的端点判定与错误码翻译（纯函数，不联网）。"""

import gui


def test_endpoint_detection_by_host_and_flag():
    """自建卡 id 是 custom_<ts>，只能按地址/显式标记判定接口类型。"""
    assert gui._is_unisound_async_endpoint("https://maas-api.unisound.com/v1")
    assert gui._is_unisound_async_endpoint(
        "https://example.com/v1",
        {"extra": {"ocr_api": "unisound_async"}})
    assert not gui._is_unisound_async_endpoint("https://api.siliconflow.cn/v1")
    assert not gui._is_unisound_async_endpoint("")
    assert not gui._is_unisound_async_endpoint(None)


def test_verdict_ok():
    ok, title, hint = gui._unisound_probe_verdict(
        {"base_resp": {"status_code": 0, "status_msg": "success"}})
    assert ok and "可用" in title and hint == ""


def test_verdict_model_not_enabled():
    """2026-11-29 实测：上传成功、建任务 404，真实原因是模型没开通。"""
    ok, title, hint = gui._unisound_probe_verdict({"base_resp": {
        "status_code": 100105,
        "status_msg": "model error: no model u2-ocr permission"}})
    assert not ok
    assert "100105" in title and "未开通" in title
    assert "开通" in hint, "必须给出可执行建议，而不是只说失败"


def test_verdict_path_error_points_at_base_url():
    ok, title, hint = gui._unisound_probe_verdict({"base_resp": {
        "status_code": 100301,
        "status_msg": "path error: /v1/layout_parsing"}})
    assert not ok
    assert "100301" in title
    assert "maas-api.unisound.com/v1" in hint


def test_verdict_rate_limited_still_usable():
    """限流说明 Key 有效，不能报成"连不上"。"""
    ok, title, _hint = gui._unisound_probe_verdict(
        {"base_resp": {"status_code": 100501}})
    assert ok and "限流" in title


def test_verdict_unknown_code_keeps_server_message():
    ok, title, hint = gui._unisound_probe_verdict(
        {"base_resp": {"status_code": 42, "status_msg": "weird"}})
    assert not ok
    assert "42" in title and "weird" in hint


def test_verdict_handles_empty_payload():
    ok, title, _hint = gui._unisound_probe_verdict({})
    assert not ok and "None" in title
