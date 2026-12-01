"""自动分发池面板的 config 读写测试（不启动 Tk，不碰真配置）。"""

import gui

SAMPLE = """ocr:
  engines:
    paddleocr:
      enabled: true
    auto_dispatch:
      # 云端文档级顺位
      document_order: ["mineru-ocr"]
      lane_order: ["mineru-ocr", "xf-ocr"]
      max_lanes: 4
output:
  cover:
    ai: true
"""


def _write(tmp_path, text):
    p = tmp_path / "config.yaml"
    p.write_text(text, encoding="utf-8")
    return p


def test_save_and_load_roundtrip(tmp_path, monkeypatch):
    p = _write(tmp_path, SAMPLE)
    monkeypatch.setattr(gui, "_GUI_CONFIG_FILE", str(p))

    assert gui._load_auto_dispatch() == (["mineru-ocr", "xf-ocr"], 4)

    err = gui._save_auto_dispatch(["mineru-ocr", "deepseek-ocr", "xf-ocr"], 2)
    assert err is None
    assert gui._load_auto_dispatch() == (["mineru-ocr", "deepseek-ocr", "xf-ocr"], 2)


def test_save_preserves_other_config(tmp_path, monkeypatch):
    """只改两行，其余键与注释必须原样保留。"""
    p = _write(tmp_path, SAMPLE)
    monkeypatch.setattr(gui, "_GUI_CONFIG_FILE", str(p))

    gui._save_auto_dispatch(["deepseek-ocr"], 1)
    text = p.read_text(encoding="utf-8")

    assert "# 云端文档级顺位" in text
    assert 'document_order: ["mineru-ocr"]' in text
    assert "paddleocr:" in text
    assert "ai: true" in text


def test_save_reports_missing_keys(tmp_path, monkeypatch):
    """配置里没有 auto_dispatch 段时应返回错误，而不是静默成功。"""
    p = _write(tmp_path, "ocr:\n  engines:\n    paddleocr:\n      enabled: true\n")
    monkeypatch.setattr(gui, "_GUI_CONFIG_FILE", str(p))

    err = gui._save_auto_dispatch(["mineru-ocr"], 2)
    assert err


def test_auto_dispatch_active_splits_stale_ids():
    """没有适配器或已退出自动池的卡都必须被拆出去。

    这类卡写进 lane_order 后 main.py 查不到可用适配器，会静默退回本地 PaddleOCR，
    还顶着那张卡的名字记账——界面必须显式标成无效项。
    2026-12-01 起 DeepSeek 也退出自动池（卡片保留手动可选），算无效项。
    """
    active, inert = gui._auto_dispatch_active(
        ["mineru-ocr", "custom_1795848732", "deepseek-ocr", "paddle-cloud"])
    assert active == ["mineru-ocr"]
    assert inert == ["custom_1795848732", "deepseek-ocr", "paddle-cloud"]


def test_auto_lane_count_ignores_stale_entries(tmp_path, monkeypatch):
    """lane_order 里只剩一家有效引擎时，并发必须回 0（单卡模式）。

    否则界面按 2 条 lane 传 --auto-lanes，main 却发现池里只有一家，
    用户会觉得「调了并发没反应」。
    """
    p = _write(tmp_path, SAMPLE.replace(
        'lane_order: ["mineru-ocr", "xf-ocr"]',
        'lane_order: ["mineru-ocr", "custom_1795848732"]'))
    monkeypatch.setattr(gui, "_GUI_CONFIG_FILE", str(p))

    assert gui._auto_lane_count() == 0


def test_auto_lane_count_with_two_real_engines(tmp_path, monkeypatch):
    p = _write(tmp_path, SAMPLE)
    monkeypatch.setattr(gui, "_GUI_CONFIG_FILE", str(p))

    assert gui._auto_lane_count() == 4


def test_auto_dispatch_candidates_include_new_cloud_cards():
    """模型页编辑分发池时，新加的云卡必须出现在可勾选列表里。"""
    cards = {"visual_cards": [
        {"id": "mineru-ocr"}, {"id": "xf-ocr"},
        {"id": "paddleocr-vl-1.6"}, {"id": "somark-ocr"},
    ]}
    adapters = gui._auto_pool_adapters(cards)
    assert "paddleocr-vl-1.6" in adapters
    assert "somark-ocr" in adapters

    active, inert = gui._auto_dispatch_active(
        ["mineru-ocr", "somark-ocr"], cards)
    assert active == ["mineru-ocr", "somark-ocr"]
    assert inert == []
