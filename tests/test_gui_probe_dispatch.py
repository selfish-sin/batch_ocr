"""连接测试的探针分派（纯函数，不联网）。

回归重点：PaddleOCR-VL / SoMark 是异步任务接口，**不能**套同步 layout_parsing
探针（2026-12-08 实测分别 405 / 404）。
"""

import pytest

import gui


def _card(**kw):
    base = {"type": "visual", "name": "测试卡"}
    base.update(kw)
    return base


PADDLE = _card(
    id="paddleocr-vl-1.8", model_id="PaddleOCR-VL-1.8",
    base_url="https://paddleocr.aistudio-app.com/api/v2/ocr/jobs")
SOMARK = _card(id="somark-ocr", model_id="document-parse",
               base_url="https://somark.cn/api/v1")
MINERU = _card(id="mineru-ocr", model_id="vlm", base_url="https://mineru.net")
AUTO = _card(id="auto-ocr", builtin=True)
XIAOMI = _card(id="xiaomi-ocr", is_local=True)
XF = _card(id="xf-ocr", model_id="xoppaddleocrv16",
           extra={"base_url": "https://maas-api.cn-huabei-1.xf-yun.com/v2/chat/completions"})
UNISOUND = _card(id="custom_1796122902", model_id="U2-OCR",
                 base_url="https://maas-api.unisound.com/v1")
TELEOCR = _card(id="teleocr-parse", model_id="8000400022",
                base_url="https://api-maas.teleai.com.cn/aipaas",
                extra={"api_protocol": "doc_async"})


@pytest.mark.parametrize("card,kind", [
    (PADDLE, "paddle"),
    (SOMARK, "somark"),
    (MINERU, "mineru"),
    (AUTO, "orchestrator"),
    (XIAOMI, "local"),
    (XF, "openai_chat"),
    (UNISOUND, "unisound"),
])
def test_probe_kind(card, kind):
    got, _endpoint, _note = gui.card_probe_plan(card)
    assert got == kind


def test_paddle_never_gets_layout_parsing():
    """就是这条：旧代码把这张卡拼成 /jobs/layout_parsing → 405。"""
    _kind, endpoint, _note = gui.card_probe_plan(PADDLE)
    assert endpoint == "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
    assert "layout_parsing" not in endpoint


def test_somark_never_gets_layout_parsing():
    _kind, endpoint, _note = gui.card_probe_plan(SOMARK)
    assert endpoint == "https://somark.cn/api/v1"


def test_teleocr_doc_async_is_not_layout_parsing():
    """星辰 MaaS 没有同步 layout_parsing 探针，判成 doc_async 后明确提示即可。"""
    from core.engine_lanes import card_api_protocol
    assert card_api_protocol(TELEOCR) == "doc_async"
    kind, _endpoint, note = gui.card_probe_plan(TELEOCR)
    assert kind != "layout_parsing"
    assert "文档级" in note


def test_openai_chat_endpoint_completed():
    card = _card(id="custom_x", base_url="https://api.example.com/v1")
    # 没有 /chat/completions 的自建卡判不出协议 → unknown，不瞎猜
    assert gui.card_probe_plan(card)[0] == "unknown"
    card["extra"] = {"api_protocol": "openai_chat"}
    kind, endpoint, _ = gui.card_probe_plan(card)
    assert kind == "openai_chat"
    assert endpoint == "https://api.example.com/v1/chat/completions"


def test_layout_parsing_only_when_declared():
    card = _card(id="legacy", base_url="https://api.example.com/v1",
                 extra={"api_protocol": "layout_parsing"})
    kind, endpoint, _ = gui.card_probe_plan(card)
    assert kind == "layout_parsing"
    assert endpoint.endswith("/layout_parsing")


def test_unknown_card_gets_actionable_note():
    kind, _endpoint, _note = gui.card_probe_plan(_card(id="brand-new"))
    assert kind == "unknown"
    # 注意：不能退回 layout_parsing
    assert kind != "layout_parsing"


def test_auto_lane_order_reads_config():
    lanes = gui._auto_lane_order()
    assert isinstance(lanes, list)
    assert "mineru-ocr" in lanes


def test_legacy_paddle_card_probe_and_lane_order():
    legacy = _card(id="paddleocr-vl-1.6", model_id="PaddleOCR-VL-1.6",
                   base_url="https://paddleocr.aistudio-app.com/api/v2/ocr/jobs")
    assert gui.card_probe_plan(legacy)[0] == "paddle"
    active, _inert = gui._auto_dispatch_active(["paddleocr-vl-1.6"])
    assert active == ["paddleocr-vl-1.8"]
