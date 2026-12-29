"""卡片接口协议判定（纯函数，不联网）。

回归重点：判不出来时必须是 ``unknown``，不能兜底 ``layout_parsing``——
2026-12-08 的连接测试 405 就是兜底造成的（PaddleOCR-VL / SoMark 都是异步任务接口）。
"""

import pytest

from core.engine_lanes import PROTOCOLS, card_api_protocol, url_host


def _card(**kw):
    return dict(kw)


# 与 model_cards.json 现状一致的 9 张视觉卡
BUILTIN_CARDS = [
    (_card(id="auto-ocr", type="visual", builtin=True), "orchestrator"),
    (_card(id="xiaomi-ocr", is_local=True), "local"),
    (_card(id="rapid-ocr", is_local=True), "local"),
    (_card(id="mineru-ocr", base_url="https://mineru.net"), "doc_async"),
    (_card(id="xf-ocr", extra={"base_url": "https://maas-api.cn-huabei-1.xf-yun.com/v2/chat/completions"}),
     "openai_chat"),
    (_card(id="paddleocr-vl-1.8",
           base_url="https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"), "doc_async"),
    (_card(id="somark-ocr", base_url="https://somark.cn/api/v1"), "doc_async"),
    (_card(id="teleocr-parse", base_url="https://api-maas.teleai.com.cn/aipaas"),
     "doc_async"),
    (_card(id="custom_1796122902", base_url="https://maas-api.unisound.com/v1"), "doc_async"),
]


@pytest.mark.parametrize("card,expected", BUILTIN_CARDS)
def test_builtin_cards(card, expected):
    assert card_api_protocol(card) == expected


def test_unknown_is_not_layout_parsing():
    """无 id、无地址的卡必须判不出来，而不是假装是同步 layout_parsing 接口。"""
    assert card_api_protocol(_card(name="某张新卡")) == "unknown"
    assert card_api_protocol({}) == "unknown"
    assert card_api_protocol(None) == "unknown"


def test_explicit_declaration_wins():
    card = _card(id="paddleocr-vl-1.8", extra={"api_protocol": "layout_parsing"})
    assert card_api_protocol(card) == "layout_parsing"


def test_explicit_unknown_is_ignored():
    """声明成 unknown 等于没声明，继续按形态推断。"""
    card = _card(id="somark-ocr", base_url="https://somark.cn/api/v1",
                 extra={"api_protocol": "unknown"})
    assert card_api_protocol(card) == "doc_async"


def test_unknown_protocol_value_falls_through():
    card = _card(id="somark-ocr", extra={"api_protocol": "grpc"})
    assert card_api_protocol(card) == "doc_async"


def test_custom_card_inferred_by_host():
    """自建卡 id 是 custom_<ts>，只能按主机/路径推断。"""
    assert card_api_protocol(_card(id="custom_1", base_url="https://somark.cn/api/v1")) == "doc_async"
    assert card_api_protocol(_card(id="custom_2", base_url="https://paddleocr.aistudio-app.com/api/v2/ocr/jobs")) == "doc_async"
    assert card_api_protocol(_card(id="custom_3", base_url="https://api.example.com/v1/chat/completions")) == "openai_chat"
    assert card_api_protocol(_card(id="custom_4", extra={"base_url": "https://api.example.com/v1"})) == "unknown"
    # 自建卡指向星辰 MaaS 时按主机判成 doc_async，不能落回 layout_parsing
    assert card_api_protocol(_card(
        id="custom_tele", base_url="https://api-maas.teleai.com.cn/aipaas")) == "doc_async"


def test_local_flag_beats_everything_except_explicit():
    assert card_api_protocol(_card(id="whatever", is_local=True)) == "local"
    assert card_api_protocol(
        _card(id="whatever", is_local=True, extra={"api_protocol": "doc_async"})) == "doc_async"


def test_protocols_enumeration_is_closed():
    assert "unknown" in PROTOCOLS
    assert "layout_parsing" in PROTOCOLS


def test_url_host():
    assert url_host("https://somark.cn/api/v1") == "somark.cn"
    assert url_host("somark.cn/api/v1") == "somark.cn"
    assert url_host("") == ""
    assert url_host(None) == ""


def test_legacy_paddle_vl_card_still_doc_async():
    """旧卡片 id paddleocr-vl-1.6 归一后仍是 doc_async，不能掉回 unknown。"""
    from core.engine_lanes import canonical_card_id
    assert canonical_card_id("paddleocr-vl-1.6") == "paddleocr-vl-1.8"
    assert card_api_protocol(_card(
        id="paddleocr-vl-1.6",
        base_url="https://paddleocr.aistudio-app.com/api/v2/ocr/jobs")) == "doc_async"
