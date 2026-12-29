"""core.ocr_chains 的单元测试（2026-12-09）。

锁住：ChainConfig/ResolvedChains 两层、四段链顺序、xf-ocr inert、
max_lanes=0 不截断 dispatch、写盘失败不留半截、不写 model_cards.json。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.ocr_chains import (
    DEFAULT_FALLBACK_ORDER,
    ENABLED_ENGINE_KEYS,
    RECOVERABLE_SUBMISSION_ENGINES,
    ChainConfig,
    ChainPolicy,
    _chain_config_from_data,
    load_chain_config,
    local_page_card_ids,
    resolve_chains,
    save_chain_config,
)

CONFIG = """# config.yaml - OCR 链配置片段
ocr:
  engines:
    mineru:
      enabled: true
      fallback: true  # 后置兜底
    somark:
      enabled: true
    xiaomi:
      enabled: true
    rapid:
      enabled: true
    fallback_order: ["somark-ocr", "xiaomi-ocr", "rapid-ocr"]
    auto_dispatch:
      document_order: ["mineru-ocr"]
      lane_order: ["mineru-ocr", "custom_1796122902", "xf-ocr", "paddleocr-vl-1.8"]
      max_lanes: 4
  circuit_breaker:
    failure_threshold: 5
    cooldown_seconds: 30
    max_cooldown_seconds: 300
  document_fallback_wait_seconds: 120
  document_fallback_min_pages: 50
  quality_gate:
    enabled: true
"""


def engine(document_level: bool, eid: str = "mock"):
    return SimpleNamespace(document_level=document_level, engine_id=eid)


class TestOcrChains(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg_path = self.root / "config.yaml"
        self.cfg_path.write_text(CONFIG, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    # ── 加载 ────────────────────────────────────────────────────────────
    def test_load_config_fields(self):
        cfg = load_chain_config(self.cfg_path)
        self.assertEqual(cfg.fallback_order, DEFAULT_FALLBACK_ORDER)
        self.assertEqual(
            cfg.dispatch_order,
            ("mineru-ocr", "custom_1796122902", "xf-ocr", "paddleocr-vl-1.8"),
        )
        self.assertEqual(cfg.max_lanes, 4)
        self.assertTrue(cfg.mineru_fallback)
        self.assertEqual(cfg.enabled["somark"], True)
        self.assertEqual(cfg.policy.failure_threshold, 5)
        self.assertEqual(cfg.policy.document_fallback_wait_seconds, 120.0)
        self.assertEqual(cfg.diagnostics, ())

    def test_load_invalid_fallback_falls_back(self):
        self.cfg_path.write_text(
            CONFIG.replace('fallback_order: ["somark-ocr", "xiaomi-ocr", "rapid-ocr"]',
                           "fallback_order: not-a-list"),
            encoding="utf-8",
        )
        cfg = load_chain_config(self.cfg_path)
        self.assertEqual(cfg.fallback_order, DEFAULT_FALLBACK_ORDER)
        self.assertTrue(any(d.code == "invalid_fallback_order" for d in cfg.diagnostics))

    def test_load_alias_and_duplicate(self):
        self.cfg_path.write_text(
            CONFIG.replace('fallback_order: ["somark-ocr", "xiaomi-ocr", "rapid-ocr"]',
                           'fallback_order: ["somark", "xiaomi", "somark-ocr"]'),
            encoding="utf-8",
        )
        cfg = load_chain_config(self.cfg_path)
        self.assertEqual(cfg.fallback_order,
                         ("somark-ocr", "xiaomi-ocr", "somark-ocr"))
        self.assertTrue(any(d.code == "duplicate_card" for d in cfg.diagnostics))

    # ── 解析 ────────────────────────────────────────────────────────────
    def test_resolve_four_chains_and_inert(self):
        cfg = load_chain_config(self.cfg_path)
        engine_map = {
            "mineru-ocr": ("mineru", engine(True, "mineru")),
            "paddleocr-vl-1.8": ("paddleocr-vl", engine(True, "paddleocr-vl")),
            "somark-ocr": ("somark", engine(True, "somark")),
            "xiaomi-ocr": ("xiaomi", engine(False, "xiaomi")),
            "rapid-ocr": ("rapid", engine(False, "rapid")),
            "xf-ocr": ("xf-ocr", engine(False, "xf-ocr")),
        }
        primary = engine(False, "xiaomi")
        resolved = resolve_chains(
            cfg, primary_card_id="xiaomi-ocr", primary_engine=primary,
            engine_map=engine_map, cards=None,
        )
        # ids() 按设计返回卡片 id；engine_id 单独断言，避免两种口径混用。
        self.assertEqual(resolved.ids("early_document"), ("somark-ocr",))
        self.assertEqual([e.engine_id for e in resolved.early_document], ["somark"])
        # 主引擎=Xiaomi 时，main.py:3684 会跳过它自己，逐页链只剩 Rapid。
        self.assertEqual(resolved.ids("local_page"), ("rapid-ocr",))
        self.assertEqual([e.engine_id for e in resolved.local_page], ["rapid"])
        # dispatch 保留完整候选（xf-ocr 被过滤，但 paddleocr-vl 仍保留）
        self.assertEqual(resolved.ids("dispatch"),
                         ("mineru-ocr", "paddleocr-vl-1.8"))
        inert = {item.card_id: item.reason for item in resolved.inert}
        self.assertIn("xf-ocr", inert)
        self.assertIn("逐页", inert["xf-ocr"])
        self.assertIn("xiaomi-ocr", inert)
        self.assertIn("主引擎自身", inert["xiaomi-ocr"])
        # primary 是非文档级 → 后置挂 MinerU
        self.assertEqual(resolved.ids("post_document"), ("mineru-ocr",))
        self.assertEqual([e.engine_id for e in resolved.post_document], ["mineru"])

    def test_resolve_post_empty_for_document_primary(self):
        cfg = load_chain_config(self.cfg_path)
        resolved = resolve_chains(
            cfg, primary_card_id="mineru-ocr",
            primary_engine=engine(True, "mineru"), engine_map={}, cards=None,
        )
        self.assertEqual(resolved.post_document, ())

    def test_max_lanes_zero_does_not_truncate_dispatch(self):
        cfg = ChainConfig(
            fallback_order=("somark-ocr", "xiaomi-ocr", "rapid-ocr"),
            dispatch_order=("mineru-ocr", "paddleocr-vl-1.8", "somark-ocr"),
            max_lanes=0,
        )
        engine_map = {
            "mineru-ocr": ("mineru", engine(True)),
            "paddleocr-vl-1.8": ("paddleocr-vl", engine(True)),
            "somark-ocr": ("somark", engine(True)),
        }
        resolved = resolve_chains(cfg, engine_map=engine_map)
        self.assertEqual(len(resolved.dispatch), 3)

    def test_preview_marks_xf_inert(self):
        cfg = load_chain_config(self.cfg_path)
        resolved = resolve_chains(cfg)  # engine_map=None → 预览
        inert = {i.card_id for i in resolved.inert}
        self.assertIn("xf-ocr", inert)
        self.assertTrue(any(d.code == "preview_mode" for d in resolved.diagnostics))
        self.assertEqual(local_page_card_ids(cfg), ("xiaomi-ocr", "rapid-ocr"))

    # ── 写入 ────────────────────────────────────────────────────────────
    def test_save_preserves_comments_and_backs_up(self):
        cfg = load_chain_config(self.cfg_path)
        new = ChainConfig(
            fallback_order=("rapid-ocr", "somark-ocr"),
            dispatch_order=cfg.dispatch_order,
            max_lanes=2,
            enabled={**cfg.enabled, "rapid": False},
            mineru_fallback=cfg.mineru_fallback,
            policy=ChainPolicy(),
        )
        result = save_chain_config(new, self.cfg_path)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.backup_path)
        text = self.cfg_path.read_text(encoding="utf-8")
        self.assertIn("fallback_order: [\"rapid-ocr\", \"somark-ocr\"]", text)
        self.assertIn("max_lanes: 2", text)
        self.assertIn("enabled: false", text)
        self.assertIn("# 后置兜底", text)
        reloaded = load_chain_config(self.cfg_path)
        self.assertEqual(reloaded.fallback_order, ("rapid-ocr", "somark-ocr"))
        self.assertEqual(reloaded.max_lanes, 2)
        self.assertFalse(reloaded.enabled["rapid"])

    def test_save_failure_leaves_file_unchanged(self):
        bad = self.cfg_path.read_text(encoding="utf-8").replace(
            "      max_lanes: 4\n", "")
        self.cfg_path.write_text(bad, encoding="utf-8")
        before = self.cfg_path.read_bytes()
        cfg = load_chain_config(self.cfg_path)
        new = ChainConfig(
            fallback_order=cfg.fallback_order,
            dispatch_order=cfg.dispatch_order,
            max_lanes=3,
            enabled=cfg.enabled,
            mineru_fallback=cfg.mineru_fallback,
            policy=cfg.policy,
        )
        result = save_chain_config(new, self.cfg_path)
        self.assertFalse(result.ok)
        self.assertIn("max_lanes", result.message)
        self.assertEqual(self.cfg_path.read_bytes(), before)

    def test_save_does_not_touch_model_cards(self):
        cards = self.root / "model_cards.json"
        cards.write_text('{"visual_cards": []}', encoding="utf-8")
        cfg = load_chain_config(self.cfg_path)
        new = ChainConfig(
            fallback_order=("rapid-ocr",), dispatch_order=cfg.dispatch_order,
            max_lanes=cfg.max_lanes, enabled=cfg.enabled,
            mineru_fallback=cfg.mineru_fallback, policy=cfg.policy,
        )
        result = save_chain_config(new, self.cfg_path)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(json.loads(cards.read_text(encoding="utf-8")),
                         {"visual_cards": []})
        self.assertTrue(os.path.exists(self.cfg_path))


def test_cloud_engine_whitelists_cover_teleocr():
    """恢复白名单与 enabled 写回白名单覆盖现行五家云，不再漏 teleocr-parse。"""
    assert "teleocr-parse" in RECOVERABLE_SUBMISSION_ENGINES
    assert {"mineru", "somark", "paddleocr-vl", "unisound", "teleocr-parse"} <= \
        RECOVERABLE_SUBMISSION_ENGINES
    # enabled 键名必须与 main._create_ocr_router 读取的配置段名一致（讯飞是 xf_ocr）
    assert {"teleocr", "unisound", "xf_ocr"} <= set(ENABLED_ENGINE_KEYS)
    assert "xf" not in ENABLED_ENGINE_KEYS


def test_legacy_paddle_vl_id_normalized_in_chains():
    """旧 lane_order / 主引擎 id 归一到 1.8，旧+新同现报重复而非双 lane。"""
    cfg = _chain_config_from_data(
        {"auto_dispatch": {"lane_order": ["mineru-ocr", "paddleocr-vl-1.6"]}},
        {},
    )
    assert cfg.dispatch_order == ("mineru-ocr", "paddleocr-vl-1.8")
    dup = _chain_config_from_data(
        {"auto_dispatch": {"lane_order": [
            "paddleocr-vl-1.6", "paddleocr-vl-1.8"]}},
        {},
    )
    # 链配置保留重复项并报诊断去重提示，实际解析由 _append_unique 收敛为一条
    assert dup.dispatch_order == ("paddleocr-vl-1.8", "paddleocr-vl-1.8")
    assert any(d.code == "duplicate_card" for d in dup.diagnostics)

    engine = SimpleNamespace(document_level=True)
    resolved = resolve_chains(
        cfg, primary_card_id="paddleocr-vl-1.6", primary_engine=engine,
        engine_map={"paddleocr-vl-1.8": ("paddleocr-vl", engine)},
        cards={"visual_cards": [{"id": "paddleocr-vl-1.8"}]},
    )
    assert [e.card_id for e in resolved.dispatch] == ["paddleocr-vl-1.8"]


if __name__ == "__main__":
    unittest.main()
