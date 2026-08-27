"""降级结果缓存集成测试：LLM 全败的兜底产出（single_chapter 等）也进缓存。

之前只有 rec_struct.ok 的结果落缓存——质检用尽/瞬时故障的书每次重输出
都重跑 3 轮×N 层 LLM 调用。现在降级条目同样缓存但受 DEGRADED_CACHE_TTL_SEC
约束：TTL 内复用零调用，过期当 miss 给恢复后的 LLM 重试机会。
"""

import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from core.generation import pipeline
from core.generation.polish import DEGRADED_CACHE_TTL_SEC
from core.generation.pipeline import GenerateOptions, generate

_BAD_TITLE = "第一章 完全不存在的章节标题"  # 在任何页里都命中不了 → 必挂质检门


def _pages(n=6):
    return [{
        "page_num": i,
        "ocr_status": "done",
        "ocr_md_text": f"第{i}页正文内容，没有章节标记也没有目录证据。",
        "ocr_text": "",
        "ocr_engine": "paddleocr",
    } for i in range(1, n + 1)]


class DegradedCacheTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        state = self.state = {"instances": 0, "chat": 0}

        class _FailingGateCascade:
            layers = [object()]

            def __init__(self, layers=None, **kw):
                self.layers = list(layers or [])
                state["instances"] += 1

            def chat_json(self, system, user, *, max_retries=1,
                          retry_feedback=None, prefer_layer=0):
                state["chat"] += 1
                return {"outline": [{"title": _BAD_TITLE, "level": 2, "page_hint": 1}],
                        "toc_pages": [],
                        "front_matter_end_hint": None,
                        "back_matter_start_hint": None}

            def take_usage(self):
                return []

        p1 = patch.object(pipeline, "LLMCascade", _FailingGateCascade)
        p2 = patch.object(pipeline, "load_struct_layers", lambda p=None: [object()])
        for p in (p1, p2):
            p.start()
            self.addCleanup(p.stop)

    def _run(self):
        opts = GenerateOptions(file_path="books/x.pdf", cache_dir=self.td.name,
                               epub=False)
        out = generate(self.td.name, "x", _pages(), options=opts)
        return out

    def _reset_counters(self):
        self.state["instances"] = 0
        self.state["chat"] = 0

    def test_first_run_degrades_and_writes_flagged_cache(self):
        r1 = self._run()
        rep = r1["report"]
        self.assertEqual(rep["structure_mode"], "single_chapter")
        self.assertEqual(rep["degradation"], "single_chapter")
        self.assertFalse(rep["cache_hit"])
        # 一轮 generate = 3 次 gate 重试
        self.assertEqual(self.state["chat"], 3)

        files = os.listdir(self.td.name)
        self.assertEqual(len(files), 1)
        data = json.loads(
            open(os.path.join(self.td.name, files[0]), encoding="utf-8").read())
        self.assertTrue(data["degraded"], "降级条目必须带 degraded 标记")
        self.assertEqual(data["structure_mode"], "single_chapter")
        self.assertIn("saved_epoch", data)

    def test_second_run_within_ttl_skips_llm(self):
        self._run()
        self._reset_counters()

        r2 = self._run()
        rep = r2["report"]
        self.assertTrue(rep["cache_hit"])
        self.assertEqual(self.state["chat"], 0, "TTL 内重输出不该再烧 LLM")
        self.assertEqual(rep["structure_mode"], "single_chapter")
        self.assertEqual(rep["degradation"], "single_chapter",
                         "命中降级缓存也要保留降级口径（review 提示不丢）")

    def test_expired_degraded_cache_triggers_fresh_llm_retry(self):
        self._run()
        path = next(iter(os.listdir(self.td.name)))
        full = os.path.join(self.td.name, path)
        data = json.loads(open(full, encoding="utf-8").read())
        data["saved_epoch"] = time.time() - (DEGRADED_CACHE_TTL_SEC + 60)
        with open(full, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        self._reset_counters()

        r3 = self._run()
        self.assertFalse(r3["report"]["cache_hit"], "过期降级条目应视同 miss")
        self.assertEqual(self.state["chat"], 3, "过期后重新尝试 LLM 结构恢复")


if __name__ == "__main__":
    unittest.main()
