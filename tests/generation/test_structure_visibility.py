"""结构恢复可见性：[STATUS] llm 事件带生效层与来源，缓存命中/未配置都能区分。"""

import os
import tempfile
import unittest
from unittest import mock

from core.generation import pipeline
from core.generation.providers import LLMLayer


def _pages():
    return [
        {"page_num": 1, "ocr_status": "done",
         "ocr_md_text": "目录\n第一章 绪论 ...... 1", "ocr_text": "",
         "ocr_engine": "pdf_text"},
        {"page_num": 2, "ocr_status": "done",
         "ocr_md_text": "第一章 绪论\n正文内容。", "ocr_text": "",
         "ocr_engine": "xiaomi"},
    ]


def _layer():
    return LLMLayer(base_url="https://api.example.com/v1", api_key="SECRET",
                    model="model-a", name="我的模型")


class TestStructureVisibility(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.cache_dir = os.path.join(self.td.name, "cache")

    def _run(self, layers, *, cache=False, structure="llm", calls=None):
        events = []
        cb = lambda d: events.append(dict(d))  # noqa: E731
        if calls is None:
            calls = [{"layer": l.name, "model": l.model, "ok": True} for l in layers]
        opts = pipeline.GenerateOptions(
            file_path="books/a.pdf", cache_dir=self.cache_dir, structure=structure,
            epub=False)
        with mock.patch.object(pipeline, "load_struct_layers", return_value=layers), \
             mock.patch.object(pipeline, "recover_structure", return_value={
                 "ok": True, "outline": [{"title": "第一章 绪论", "level": 1,
                                          "page": 2}],
                 "toc_pages": [1], "llm_calls": calls, "book_title": "a"}):
            # 造缓存命中：先跑一遍写入
            if cache:
                pipeline.generate(self.td.name, "a.pdf", _pages(), opts, None)
            report = pipeline.generate(self.td.name, "a.pdf", _pages(), opts, cb)
        llm_events = [e for e in events
                      if e.get("type") == "stage" and e.get("stage") == "llm"]
        return report["report"], llm_events[-1] if llm_events else {}

    def test_llm_source_and_active_models(self):
        report, ev = self._run([_layer()])
        self.assertEqual(report["structure_source"], "llm")
        self.assertEqual(report["active_models"], ["我的模型(model-a)"])
        self.assertEqual(ev["structure_source"], "llm")
        self.assertEqual(ev["active_models"], ["我的模型(model-a)"])
        self.assertNotIn("SECRET", str(ev))

    def test_only_actually_called_layer_listed(self):
        """配置了后备层但没触发：生效层只列真正调用的那层。"""
        spare = LLMLayer(base_url="https://api.example.com/v1", api_key="x",
                         model="model-b", name="备用层")
        report, ev = self._run(
            [_layer(), spare],
            calls=[{"layer": "我的模型", "model": "model-a", "ok": True}])
        self.assertEqual(report["active_models"], ["我的模型(model-a)"])
        self.assertNotIn("备用层", str(ev))

    def test_failed_layer_marked(self):
        report, _ = self._run(
            [_layer()],
            calls=[{"layer": "我的模型", "model": "model-a", "ok": False}])
        self.assertEqual(report["active_models"], ["我的模型(model-a)·失败"])

    def test_cache_source(self):
        report, ev = self._run([_layer()], cache=True)
        self.assertEqual(ev["structure_source"], "cache")
        self.assertTrue(ev["cache_hit"])
        self.assertNotIn("generation_budget", report,
                         "缓存命中不发预算事件、不写预算报告")

    def test_generation_budget_reported(self):
        events = []
        calls = [{"layer": "我的模型", "model": "model-a", "ok": False,
                  "error_type": "generation_budget_exceeded"}]
        opts = pipeline.GenerateOptions(
            file_path="books/a.pdf", cache_dir=self.cache_dir, structure="llm",
            epub=False, generation_budget_sec=300)
        with mock.patch.object(pipeline, "load_struct_layers", return_value=[_layer()]), \
             mock.patch.object(pipeline, "recover_structure", return_value={
                 "ok": False, "outline": [], "toc_pages": [], "llm_calls": calls,
                 "error": "generation_budget_exceeded", "book_title": None}):
            result = pipeline.generate(self.td.name, "a.pdf", _pages(), opts,
                                       lambda d: events.append(dict(d)))
        budget = result["report"]["generation_budget"]
        self.assertEqual(budget["limit_sec"], 300)
        self.assertTrue(budget["exhausted"])
        self.assertTrue(any(e.get("event") == "llm_budget"
                            and e.get("phase") == "start" for e in events))

    def test_no_layers_source(self):
        report, ev = self._run([])
        self.assertEqual(report["structure_source"], "none")
        self.assertEqual(report["active_models"], [])
        self.assertEqual(ev["structure_source"], "none")

    def test_structure_none_skips(self):
        report, ev = self._run([_layer()], structure="none")
        self.assertEqual(report["structure_source"], "none")
        self.assertEqual(ev["structure_source"], "none")


if __name__ == "__main__":
    unittest.main()
