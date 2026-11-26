"""文档级上传窗口 / 书级暂停 / 按书选模型 基元测试（不联网）。"""

import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from core.engine_lanes import (DocumentWindow, OutputPool, PauseController,
                               WindowRegistry, WindowStopped, assign_books_to_engines,
                               auto_card_ready, auto_pool_cards,
                               group_files_by_card, norm_file_key,
                               read_engine_manifest, ready_auto_pool,
                               resolve_card_for)
from core.paddleocr_api import PaddleApiError, PaddleOCRClient


class DocumentWindowTests(unittest.TestCase):
    def setUp(self):
        WindowRegistry.reset()

    def tearDown(self):
        WindowRegistry.reset()

    def test_barrier_waits_group_before_next(self):
        """3 块、窗口 2：第 3 块必须等前 2 块都完成后再开始。"""
        win = DocumentWindow("acc", max_inflight=2, mode="barrier")
        lock = threading.Lock()
        running = {"now": 0, "peak": 0}
        spans = {}

        def fn(chunk):
            with lock:
                running["now"] += 1
                running["peak"] = max(running["peak"], running["now"])
                spans.setdefault(chunk, {})["start"] = time.time()
            time.sleep(0.08)
            with lock:
                running["now"] -= 1
                spans[chunk]["end"] = time.time()
            return chunk

        with win.book():
            results, stopped = win.map([1, 2, 3], fn)

        self.assertIsNone(stopped)
        self.assertEqual([r[0] for r in results], [1, 2, 3])
        self.assertLessEqual(running["peak"], 2, "在飞块数不得超过窗口宽度")
        first_group_end = max(spans[1]["end"], spans[2]["end"])
        self.assertGreaterEqual(spans[3]["start"], first_group_end,
                                "第 3 块必须在第 1/2 块都返回后才提交")

    def test_book_is_atomic(self):
        """书 A 未释放 book() 时，书 B 的 book() 必须阻塞。"""
        win = DocumentWindow("acc", max_inflight=2, mode="barrier")
        held = threading.Event()
        release = threading.Event()
        entered_b = threading.Event()

        def holder():
            with win.book():
                held.set()
                release.wait(timeout=2)

        t1 = threading.Thread(target=holder, daemon=True)
        t1.start()
        self.assertTrue(held.wait(timeout=1))

        def second():
            with win.book():
                entered_b.set()

        t2 = threading.Thread(target=second, daemon=True)
        t2.start()
        self.assertFalse(entered_b.wait(timeout=0.2), "书 B 不得与书 A 并行")
        release.set()
        self.assertTrue(entered_b.wait(timeout=1))
        t1.join(timeout=1)
        t2.join(timeout=1)

    def test_registry_reuses_same_window(self):
        a = WindowRegistry.get("paddle-main", 2, "barrier")
        b = WindowRegistry.get("paddle-main", 2, "barrier")
        self.assertIs(a, b)


class PaddleWindowTests(unittest.TestCase):
    @staticmethod
    def _client(**kw):
        kw.setdefault("max_inflight_jobs", 2)
        return PaddleOCRClient(token="t", chunk_pages=1, poll_interval=1,
                               task_timeout=30, window_mode="barrier", **kw)

    def test_quota_stops_remaining(self):
        """第 1 组撞 429 后，剩余块不再提交，全部记 quota_error。"""
        c = self._client()
        calls = []

        def fake(pdf_path, chunk, assets):
            calls.append(chunk[0])
            raise PaddleApiError("当日额度已用尽", "quota_error")

        c._parse_chunk = fake
        pages, errors = c.parse_pdf("x.pdf", [1, 2, 3, 4, 5], assets_dir=None)

        self.assertEqual(pages, {})
        self.assertEqual(len(calls), 2, "窗口 2：只应提交第一组两块")
        self.assertEqual(set(errors), {1, 2, 3, 4, 5})
        for pn in (3, 4, 5):
            self.assertTrue(errors[pn].startswith("quota_error:"),
                            errors[pn])

    def test_timeout_stops_remaining(self):
        c = self._client()
        calls = []

        def fake(pdf_path, chunk, assets):
            calls.append(chunk[0])
            raise PaddleApiError("轮询超时", "timeout")

        c._parse_chunk = fake
        _, errors = c.parse_pdf("x.pdf", [1, 2, 3], assets_dir=None)

        self.assertEqual(len(calls), 2)
        self.assertTrue(all(v.startswith("timeout:") for v in errors.values()))

    def test_stop_check_blocks_before_any_submit(self):
        c = self._client(stop_check=lambda: "quota_error")
        calls = []
        c._parse_chunk = lambda pdf_path, chunk, assets: calls.append(chunk) or {}
        _, errors = c.parse_pdf("x.pdf", [1, 2, 3], assets_dir=None)
        self.assertEqual(calls, [])
        self.assertTrue(all(v.startswith("quota_error:") for v in errors.values()))

    def test_missing_token_raises(self):
        with mock.patch.dict("os.environ", {"PADDLEOCR_API_TOKEN": ""},
                             clear=False):
            c = PaddleOCRClient(token="", max_inflight_jobs=2)
        with self.assertRaises(PaddleApiError) as ctx:
            c.parse_pdf("x.pdf", [1])
        self.assertEqual(ctx.exception.error_type, "missing_api_key")


class ManifestTests(unittest.TestCase):
    def test_manifest_resolution(self):
        with tempfile.TemporaryDirectory() as td:
            mf = os.path.join(td, "m.json")
            with open(mf, "w", encoding="utf-8") as fh:
                fh.write('{"version":1,"default":"xf-ocr","files":'
                         '{"a.pdf":"paddle-cloud"}}')
            default, mapping = read_engine_manifest(mf)
            self.assertEqual(default, "xf-ocr")
            self.assertEqual(mapping[norm_file_key(os.path.join(td, "a.pdf"))],
                             "paddle-cloud")

            self.assertEqual(resolve_card_for(os.path.join(td, "a.pdf"), mapping,
                                              None, default), "paddle-cloud")
            self.assertEqual(resolve_card_for(os.path.join(td, "b.pdf"), mapping,
                                              None, default), "xf-ocr")
            self.assertEqual(resolve_card_for(os.path.join(td, "b.pdf"), mapping,
                                              "xiaomi-ocr", default), "xiaomi-ocr")

    def test_manifest_bad_json(self):
        with tempfile.TemporaryDirectory() as td:
            mf = os.path.join(td, "bad.json")
            with open(mf, "w", encoding="utf-8") as fh:
                fh.write("{not json")
            with self.assertRaises(ValueError):
                read_engine_manifest(mf)

    def test_group_files_by_card_keeps_order(self):
        groups = group_files_by_card(
            [("a", None), ("b", "paddle-cloud"), ("c", None), ("d", "paddle-cloud")],
            default_card="xf-ocr")
        self.assertEqual(groups["xf-ocr"], ["a", "c"])
        self.assertEqual(groups["paddle-cloud"], ["b", "d"])


class DatabaseEngineColumnTests(unittest.TestCase):
    def test_file_engine_roundtrip(self):
        from core.database import Database

        with tempfile.TemporaryDirectory() as td:
            book = os.path.join(td, "book.pdf")
            with open(book, "wb") as fh:
                fh.write(b"%PDF-1.4 test")
            db = Database(os.path.join(td, "batch_ocr.db"))
            try:
                fid = db.add_file(book)["id"]
                self.assertIsNone(db.get_file_engine(fid))
                db.set_file_engine(fid, "paddle-cloud")
                self.assertEqual(db.get_file_engine(fid), "paddle-cloud")
                db.set_file_engine(fid, "")
                self.assertIsNone(db.get_file_engine(fid))
            finally:
                db.close()


class PauseControllerTests(unittest.TestCase):
    def test_pause_book_boundary(self):
        with tempfile.TemporaryDirectory() as td:
            sig = os.path.join(td, ".pause_signal")
            stages = []
            pc = PauseController(sig, poll_interval=0.02,
                                 status_cb=lambda stage, **kw: stages.append(stage))
            pc.request()
            out = {}

            def worker():
                out["paused"] = pc.wait_if_paused(file="a.pdf")

            t = threading.Thread(target=worker, daemon=True)
            t.start()
            time.sleep(0.1)
            self.assertTrue(t.is_alive(), "暂停中不得越过书边界")
            self.assertIn("暂停中", stages)
            self.assertIn("暂停", stages)
            pc.resume()
            t.join(timeout=1)
            self.assertFalse(t.is_alive())
            self.assertTrue(out.get("paused"))
            self.assertIn("继续", stages)

    def test_no_pause_returns_false(self):
        with tempfile.TemporaryDirectory() as td:
            sig = os.path.join(td, ".pause_signal")
            pc = PauseController(sig, poll_interval=0.01)
            self.assertFalse(pc.wait_if_paused())

    def test_clear_stale(self):
        with tempfile.TemporaryDirectory() as td:
            sig = os.path.join(td, ".pause_signal")
            with open(sig, "w", encoding="utf-8") as fh:
                fh.write("1")
            PauseController.clear_stale(sig)
            self.assertFalse(os.path.exists(sig))


class LaneWiringTests(unittest.TestCase):
    def test_document_lane_single_book_page_lane_parallel(self):
        """文档级 lane 恒 1 本；逐页 lane 用 --workers；共享同一个输出池。"""
        import types
        import main

        calls = []

        def fake_run_workflow(db, ocr, files, out, **kw):
            calls.append((ocr.engine_id, list(files), kw.get("workers"),
                          kw.get("output_pool")))
            return [{"file": f} for f in files]

        doc_router = types.SimpleNamespace(document_level=True, engine_id="doc")
        page_router = types.SimpleNamespace(document_level=False, engine_id="page")
        orig = main.run_workflow
        main.run_workflow = fake_run_workflow
        try:
            results = main.run_workflow_lanes(
                None, {"doc": doc_router, "page": page_router},
                {"doc": ["a.pdf", "b.pdf"], "page": ["c.pdf"]},
                "out", default_router=None, stages=["recognize"], workers=4,
                output_pool="POOL")
        finally:
            main.run_workflow = orig

        by_engine = {c[0]: c for c in calls}
        self.assertEqual(len(calls), 2)
        self.assertEqual(by_engine["doc"][2], 1, "文档 lane 必须一次一本书")
        self.assertEqual(by_engine["page"][2], 4, "逐页 lane 用 --workers")
        self.assertTrue(all(c[3] == "POOL" for c in calls), "共享输出池")
        self.assertEqual(len(results), 3)


class AutoDispatchTests(unittest.TestCase):
    """自动分发：大书先分、给最轻的引擎；没 Key 的卡不进池。"""

    CARDS = {"visual_cards": [
        {"id": "paddle-cloud", "is_local": False},
        {"id": "mineru-ocr", "is_local": False},
        {"id": "xf-ocr", "is_local": False},
        {"id": "xiaomi-ocr", "is_local": True,
         "extra": {"local_server": True}},
        {"id": "paddleocr", "is_local": True},
    ]}

    def test_book_per_engine_not_page(self):
        """4 本书 → 4 张不同卡：这就是「4 本同时跑」的分配。"""
        files = ["a.pdf", "b.pdf", "c.pdf", "d.pdf"]
        pool = ["paddle-cloud", "mineru-ocr", "xf-ocr", "xiaomi-ocr"]
        mapping = assign_books_to_engines(
            files, pool, {"a.pdf": 400, "b.pdf": 300, "c.pdf": 200, "d.pdf": 100})
        self.assertEqual(sorted(mapping.values()), sorted(pool),
                         "4 本应各占一条 lane")

    def test_large_book_goes_to_fast_engine(self):
        mapping = assign_books_to_engines(
            ["big.pdf", "small.pdf"], ["paddle-cloud", "xiaomi-ocr"],
            {"big.pdf": 600, "small.pdf": 50})
        self.assertEqual(mapping[norm_file_key("big.pdf")], "paddle-cloud")
        self.assertEqual(mapping[norm_file_key("small.pdf")], "xiaomi-ocr")

    def test_load_weight_keeps_lanes_balanced(self):
        """300/200/100 三本、两条 lane：大书不能全压在快引擎上。"""
        mapping = assign_books_to_engines(
            ["a.pdf", "b.pdf", "c.pdf"], ["paddle-cloud", "xf-ocr"],
            {"a.pdf": 300, "b.pdf": 200, "c.pdf": 100})
        self.assertEqual(mapping[norm_file_key("a.pdf")], "paddle-cloud")
        self.assertEqual(mapping[norm_file_key("b.pdf")], "xf-ocr")
        self.assertEqual(mapping[norm_file_key("c.pdf")], "paddle-cloud")

    def test_pool_truncates_to_max_lanes(self):
        self.assertEqual(auto_pool_cards(max_lanes=2),
                         ["paddle-cloud", "mineru-ocr"])
        self.assertEqual(len(auto_pool_cards(max_lanes=0)), 1,
                         "max_lanes 非法/0 时至少保留一条")

    def test_card_ready_requires_key_for_cloud(self):
        self.assertTrue(auto_card_ready("xiaomi-ocr", self.CARDS, env={}))
        self.assertFalse(auto_card_ready("paddle-cloud", self.CARDS, env={}))
        self.assertTrue(auto_card_ready("paddle-cloud", self.CARDS,
                                        env={"PADDLEOCR_API_TOKEN": "k"}))
        self.assertTrue(auto_card_ready("mineru-ocr", self.CARDS,
                                        env={"MINERU_API_KEYS": "k1,k2"}))
        self.assertFalse(auto_card_ready("no-such-card", self.CARDS, env={}))

    def test_ready_pool_drops_keyless_cards(self):
        """默认池只有文档级云端：只给逐页云的 Key 时不会凭空多出 lane。"""
        self.assertEqual(
            ready_auto_pool(max_lanes=7, cards=self.CARDS,
                            env={"XF_MAAS_API_KEY": "k"}),
            [])
        self.assertEqual(
            ready_auto_pool(max_lanes=7, cards=self.CARDS,
                            env={"MINERU_API_KEYS": "k"}),
            ["mineru-ocr"])

    def test_default_pool_is_document_level_only(self):
        """书级分派只给文档级云端。

        逐页卡进池的代价（2026-11-26 实测）：一本千页书按逐页 2~3s/页要 45 分钟，
        且请求挂住时整条 lane 被一个超时钉死——4 本分 4 家、2 家 40 分钟零产出。
        """
        pool = auto_pool_cards(max_lanes=10)
        self.assertEqual(pool, ["paddle-cloud", "mineru-ocr"])
        for cid in ("xf-ocr", "xiaomi-ocr", "siliconflow-ocr",
                    "modelbest-ocr", "paddleocr", "rapid-ocr"):
            self.assertNotIn(cid, pool)

    def test_lane_order_override_still_accepts_page_engines(self):
        """config lane_order 覆盖仍生效：临时救急可以把某张逐页卡塞回来。"""
        self.assertEqual(
            auto_pool_cards(order=["mineru-ocr", "xf-ocr"], max_lanes=4),
            ["mineru-ocr", "xf-ocr"])

    def test_overridden_page_engine_only_gets_small_books(self):
        """被塞进池的逐页卡按真实速度权重分书，大书仍归文档级云端。"""
        mapping = assign_books_to_engines(
            ["big.pdf", "small.pdf"], ["mineru-ocr", "xf-ocr"],
            {"big.pdf": 900, "small.pdf": 40})
        self.assertEqual(mapping[norm_file_key("big.pdf")], "mineru-ocr")
        self.assertEqual(mapping[norm_file_key("small.pdf")], "xf-ocr")


class CancelSignalTests(unittest.TestCase):
    """单独取消某一本：精确名单只命中目标，其他书（其他 lane）照跑。"""

    def setUp(self):
        import main

        self.main = main
        self._td = tempfile.TemporaryDirectory()
        self.sig = os.path.join(self._td.name, ".skip_signal")
        self._orig = main.SKIP_SIGNAL_FILE
        main.SKIP_SIGNAL_FILE = self.sig
        main._TLS.file = ""

    def tearDown(self):
        self.main.SKIP_SIGNAL_FILE = self._orig
        self.main._TLS.file = ""
        self._td.cleanup()

    def _write_targets(self, *paths):
        with open(self.sig, "w", encoding="utf-8") as fh:
            json.dump({"files": [os.path.abspath(p) for p in paths]}, fh)

    def test_no_signal_does_nothing(self):
        self.assertFalse(self.main._skip_requested("a.pdf"))

    def test_legacy_signal_still_skips_current(self):
        """旧格式（时间戳文本）保持「跳过当前」语义，不因升级丢功能。"""
        with open(self.sig, "w", encoding="utf-8") as fh:
            fh.write(str(int(time.time())))
        self.assertTrue(self.main._skip_requested("a.pdf"))

    def test_legacy_signal_only_skips_one_lane(self):
        """多 lane 并发时「跳过当前」只能跳一本，不能 4 条 lane 全跳。"""
        with open(self.sig, "w", encoding="utf-8") as fh:
            fh.write("")
        results = []
        lock = threading.Lock()

        def worker():
            hit = self.main._skip_requested("a.pdf")
            with lock:
                results.append(hit)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=2)
        self.assertEqual(sum(1 for r in results if r), 1,
                         "空信号是一次性令牌，只有先删到文件的 lane 能跳")

    def test_exact_target_only_skips_that_book(self):
        self._write_targets("a.pdf")
        self.assertTrue(self.main._skip_requested("a.pdf"))
        self.assertFalse(self.main._skip_requested("b.pdf"),
                         "名单外的书不能被误跳（这就是「单独取消」）")

    def test_thread_local_current_book(self):
        self._write_targets("a.pdf")
        self.main._TLS.file = norm_file_key("a.pdf")
        self.assertTrue(self.main._skip_requested(),
                        "无参 cancel_check 靠 thread-local 认书")

    def test_consume_keeps_other_targets(self):
        self._write_targets("a.pdf", "b.pdf")
        self.main._TLS.file = norm_file_key("a.pdf")
        self.main._consume_cancel()
        self.assertTrue(os.path.exists(self.sig), "b 还没取消，名单不能删")
        self.assertFalse(self.main._skip_requested())
        self.main._consume_cancel("b.pdf")
        self.assertFalse(os.path.exists(self.sig), "最后一本消费完才清文件")


class OutputPoolTests(unittest.TestCase):
    def test_submit_is_async_and_collectable(self):
        pool = OutputPool(max_workers=1)
        t0 = time.time()
        fut = pool.submit(lambda: (time.sleep(0.15), "done")[1])
        self.assertLess(time.time() - t0, 0.1, "submit 不得阻塞识别 lane")
        pool.shutdown(wait=True)
        self.assertEqual(fut.result(), "done")


if __name__ == "__main__":
    unittest.main()
