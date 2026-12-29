"""文档级上传窗口 / 书级暂停 / 按书选模型 基元测试（不联网）。"""

import json
import os
import tempfile
import threading
import time
import unittest

from core.engine_lanes import (ADAPTER_CARDS, ADAPTER_ENGINES, AUTO_LANE_PAGE_CAP,
                               AUTO_POOL_ORDER,
                               AutoBookQueue, DocumentWindow,
                               OutputPool, PauseController, WindowRegistry,
                               WindowStopped, assign_books_to_engines,
                               auto_card_ready, auto_is_document_level,
                               auto_lane_page_cap, auto_pool_cards,
                               canonical_card_id, card_api_protocol, card_engine_id,
                               card_has_adapter, group_files_by_card,
                               norm_file_key, primary_card_problem,
                               read_engine_manifest, read_engine_manifest_ex,
                               ready_auto_pool, resolve_card_for)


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
        a = WindowRegistry.get("doc-main", 2, "barrier")
        b = WindowRegistry.get("doc-main", 2, "barrier")
        self.assertIs(a, b)


class ManifestTests(unittest.TestCase):
    def test_manifest_resolution(self):
        with tempfile.TemporaryDirectory() as td:
            mf = os.path.join(td, "m.json")
            with open(mf, "w", encoding="utf-8") as fh:
                fh.write('{"version":1,"default":"xf-ocr","files":'
                         '{"a.pdf":"mineru-ocr"}}')
            default, mapping = read_engine_manifest(mf)
            self.assertEqual(default, "xf-ocr")
            self.assertEqual(mapping[norm_file_key(os.path.join(td, "a.pdf"))],
                             "mineru-ocr")

            self.assertEqual(resolve_card_for(os.path.join(td, "a.pdf"), mapping,
                                              None, default), "mineru-ocr")
            self.assertEqual(resolve_card_for(os.path.join(td, "b.pdf"), mapping,
                                              None, default), "xf-ocr")
            self.assertEqual(resolve_card_for(os.path.join(td, "b.pdf"), mapping,
                                              "xiaomi-ocr", default), "xiaomi-ocr")

    def test_manifest_explicit_default_overrides_db_card(self):
        """用户显式选了本批模型：压过 files.ocr_card（上次实际跑到的卡）。"""
        with tempfile.TemporaryDirectory() as td:
            mf = os.path.join(td, "m.json")
            with open(mf, "w", encoding="utf-8") as fh:
                fh.write('{"version":1,"default":"xf-ocr",'
                         '"default_explicit":true,"files":{}}')
            default, mapping, explicit = read_engine_manifest_ex(mf)
            self.assertEqual((default, explicit), ("xf-ocr", True))
            self.assertEqual(
                resolve_card_for(os.path.join(td, "b.pdf"), mapping,
                                 "mineru-ocr", default, default_wins=explicit),
                "xf-ocr")
            # 未显式选定（跟随本批）时仍沿用上次的卡
            self.assertEqual(
                resolve_card_for(os.path.join(td, "b.pdf"), mapping,
                                 "mineru-ocr", default),
                "mineru-ocr")

    def test_manifest_bad_json(self):
        with tempfile.TemporaryDirectory() as td:
            mf = os.path.join(td, "bad.json")
            with open(mf, "w", encoding="utf-8") as fh:
                fh.write("{not json")
            with self.assertRaises(ValueError):
                read_engine_manifest(mf)

    def test_group_files_by_card_keeps_order(self):
        groups = group_files_by_card(
            [("a", None), ("b", "mineru-ocr"), ("c", None), ("d", "mineru-ocr")],
            default_card="xf-ocr")
        self.assertEqual(groups["xf-ocr"], ["a", "c"])
        self.assertEqual(groups["mineru-ocr"], ["b", "d"])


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
                db.set_file_engine(fid, "mineru-ocr")
                self.assertEqual(db.get_file_engine(fid), "mineru-ocr")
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
        {"id": "mineru-ocr", "is_local": False},
        {"id": "xf-ocr", "is_local": False},
        {"id": "modelbest-ocr", "is_local": False},
        {"id": "siliconflow-ocr", "is_local": False},
        {"id": "xiaomi-ocr", "is_local": True,
         "extra": {"local_server": True}},
        {"id": "paddleocr", "is_local": True},
    ]}

    def test_book_per_engine_not_page(self):
        """3 本书 → 3 张不同卡：这就是「3 本同时跑」的分配。"""
        files = ["a.pdf", "b.pdf", "c.pdf"]
        pool = ["mineru-ocr", "xf-ocr", "xiaomi-ocr"]
        mapping = assign_books_to_engines(
            files, pool, {"a.pdf": 400, "b.pdf": 300, "c.pdf": 200})
        self.assertEqual(sorted(mapping.values()), sorted(pool),
                         "3 本应各占一条 lane")

    def test_large_book_goes_to_fast_engine(self):
        mapping = assign_books_to_engines(
            ["big.pdf", "small.pdf"], ["mineru-ocr", "xiaomi-ocr"],
            {"big.pdf": 600, "small.pdf": 50})
        self.assertEqual(mapping[norm_file_key("big.pdf")], "mineru-ocr")
        self.assertEqual(mapping[norm_file_key("small.pdf")], "xiaomi-ocr")

    def test_load_weight_keeps_lanes_balanced(self):
        """300/200/100 三本、两条 lane：大书不能全压在快引擎上。"""
        mapping = assign_books_to_engines(
            ["a.pdf", "b.pdf", "c.pdf"], ["mineru-ocr", "xf-ocr"],
            {"a.pdf": 300, "b.pdf": 200, "c.pdf": 100})
        self.assertEqual(mapping[norm_file_key("a.pdf")], "mineru-ocr")
        self.assertEqual(mapping[norm_file_key("b.pdf")], "xf-ocr")
        self.assertEqual(mapping[norm_file_key("c.pdf")], "mineru-ocr")

    def test_pool_truncates_to_max_lanes(self):
        self.assertEqual(auto_pool_cards(max_lanes=2),
                         ["mineru-ocr", "paddleocr-vl-1.8"])
        self.assertEqual(len(auto_pool_cards(max_lanes=0)), 1,
                         "max_lanes 非法/0 时至少保留一条")

    def test_card_ready_requires_key_for_cloud(self):
        self.assertTrue(auto_card_ready("xiaomi-ocr", self.CARDS, env={}))
        self.assertFalse(auto_card_ready("mineru-ocr", self.CARDS, env={}))
        self.assertTrue(auto_card_ready("mineru-ocr", self.CARDS,
                                        env={"MINERU_API_KEYS": "k1,k2"}))
        self.assertFalse(auto_card_ready("xf-ocr", self.CARDS, env={}))
        self.assertTrue(auto_card_ready("xf-ocr", self.CARDS,
                                        env={"XF_MAAS_API_KEY": "k"}))
        self.assertFalse(auto_card_ready("no-such-card", self.CARDS, env={}))

    def test_new_cloud_cards_use_their_own_key_env(self):
        """新增云卡进池时按各自 .env 变量判可用性，不能靠猜。"""
        cards = {"visual_cards": [
            {"id": "paddleocr-vl-1.8"}, {"id": "somark-ocr"}]}
        self.assertFalse(auto_card_ready("paddleocr-vl-1.8", cards, env={}))
        self.assertTrue(auto_card_ready(
            "paddleocr-vl-1.8", cards, env={"PADDLE_AISTUDIO_TOKEN": "k"}))
        self.assertFalse(auto_card_ready("somark-ocr", cards, env={}))
        self.assertTrue(auto_card_ready(
            "somark-ocr", cards, env={"SOMARK_API_KEY": "k"}))

    def test_ready_pool_keeps_quality_order(self):
        """有 Key 的卡按质量顺位保留：缺 Key 的直接跳过。"""
        self.assertEqual(
            ready_auto_pool(max_lanes=7, cards=self.CARDS,
                            env={"XF_MAAS_API_KEY": "k"}),
            ["xf-ocr"])
        self.assertEqual(
            ready_auto_pool(max_lanes=7, cards=self.CARDS,
                            env={"MINERU_API_KEYS": "k"}),
            ["mineru-ocr"])
        self.assertEqual(
            ready_auto_pool(max_lanes=7, cards=self.CARDS,
                            env={"MINERU_API_KEYS": "k",
                                 "XF_MAAS_API_KEY": "k",
                                 "MODELBEST_API_KEY": "k"}),
            ["mineru-ocr", "xf-ocr"],
            "顺位必须是 MinerU → 讯飞；ModelBest 已从池中剔除")

    def test_default_pool_order_is_quality_first(self):
        """2026-12-01 用户追加：新云端模型也进池，文档级排在逐页讯飞之前。"""
        self.assertEqual(
            auto_pool_cards(max_lanes=10),
            ["mineru-ocr", "paddleocr-vl-1.8", "somark-ocr", "xf-ocr"])

    def test_retired_siliconflow_never_enters_pool(self):
        """硅基流动已下线：即使旧配置/旧卡片还在，也不能再进 lane 池。"""
        self.assertNotIn("siliconflow-ocr", auto_pool_cards(max_lanes=10))
        self.assertFalse(auto_card_ready("siliconflow-ocr", self.CARDS,
                                         env={"SILICONFLOW_API_KEY": "k"}))

    def test_modelbest_and_deepseek_never_enter_auto_pool(self):
        """旧 lane_order 里残留这两家也必须被 RETIRED_CARDS 过滤。"""
        self.assertEqual(
            auto_pool_cards(
                order=["mineru-ocr", "xf-ocr", "modelbest-ocr", "deepseek-ocr"],
                max_lanes=10),
            ["mineru-ocr", "xf-ocr"])
        self.assertFalse(auto_card_ready("modelbest-ocr", self.CARDS,
                                         env={"MODELBEST_API_KEY": "k"}))
        self.assertFalse(auto_card_ready("deepseek-ocr", self.CARDS,
                                         env={"SILICONFLOW_EVAL_KEY": "k"}))

    def test_page_cap_only_for_per_page_clouds(self):
        self.assertEqual(auto_lane_page_cap("mineru-ocr"), 0,
                         "文档级云不限页数")
        for cid in ("xf-ocr", "modelbest-ocr"):
            self.assertEqual(auto_lane_page_cap(cid), AUTO_LANE_PAGE_CAP)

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


class CardAdapterTests(unittest.TestCase):
    """卡片有没有适配器：细分「静默退回本地」与「缺 Key 降级」两种情形。"""

    def test_pool_cards_all_have_adapters(self):
        self.assertTrue(set(AUTO_POOL_ORDER) <= ADAPTER_CARDS,
                        "自动分发池里的卡必须有适配器，否则会静默跑本地")

    def test_new_document_cards_can_enter_auto_pool(self):
        """2026-12-01 用户改口：PaddleOCR-VL / SoMark 也可参与自动分发。"""
        for cid in ("paddleocr-vl-1.8", "somark-ocr"):
            self.assertTrue(card_has_adapter(cid))
            self.assertIn(cid, AUTO_POOL_ORDER)
            self.assertIn(cid, auto_pool_cards(max_lanes=10))

    def test_dynamic_candidates_include_bound_cloud_cards(self):
        """GUI 新增的云卡按 extra.engine 绑定后应出现在自动分发候选里。"""
        cards = {"visual_cards": [
            {"id": "custom_cloud", "extra": {"engine": "somark"}},
            {"id": "custom_local", "is_local": True,
             "extra": {"engine": "rapid"}},
            {"id": "custom_bogus", "extra": {"engine": "no-such-engine"}},
        ]}
        pool = auto_pool_cards(max_lanes=10, cards=cards)
        self.assertIn("custom_cloud", pool)
        self.assertNotIn("custom_local", pool)
        self.assertNotIn("custom_bogus", pool)

    def test_custom_card_adapter_binding(self):
        """自建卡靠 ``extra.engine`` 绑定；没绑定就算没适配器（2026-11-29 u2-ocr）。"""
        self.assertFalse(card_has_adapter("custom_1795848732"))
        bound = {"id": "custom_1795848732", "extra": {"engine": "unisound"}}
        self.assertTrue(card_has_adapter("custom_1795848732", bound))
        bogus = {"id": "custom_1", "extra": {"engine": "no-such-engine"}}
        self.assertFalse(card_has_adapter("custom_1", bogus))
        # 2026-12-01：GUI 后期新增的云知声卡没写 extra.engine，按端点推断也要能进池。
        us_card = {"id": "custom_1796122902", "model_id": "U2-OCR",
                   "base_url": "https://maas-api.unisound.com/v1",
                   "extra": {"qpm": 60}}
        self.assertEqual(card_engine_id(us_card), "unisound")
        self.assertTrue(card_has_adapter("custom_1796122902", us_card))
        pool = auto_pool_cards(max_lanes=10, cards={"visual_cards": [us_card]})
        self.assertIn("custom_1796122902", pool)
        self.assertTrue(card_has_adapter("u2-ocr"))
        self.assertTrue(card_has_adapter("deepseek-ocr"))
        self.assertTrue(card_has_adapter("auto-ocr"))
        # 端点判定按主机名，不做子串匹配：别家网关/相似域名不能被误判。
        self.assertEqual(card_engine_id(
            {"base_url": "https://unisound.com.example/v1"}), "")
        self.assertEqual(card_engine_id(
            {"base_url": "https://gw.corp/unisound.com/v1"}), "")
        self.assertEqual(card_engine_id(
            {"base_url": "https://maas-api.unisound.com.cn/v1"}), "")
        # 两张云知声卡共用同一个引擎实例：池里只留第一张，避免按错账号计费。
        second = {"id": "custom_second", "model_id": "u2-med",
                  "base_url": "https://maas-api.unisound.com/v1", "extra": {}}
        dedup = auto_pool_cards(
            max_lanes=10, cards={"visual_cards": [us_card, second]})
        self.assertIn("custom_1796122902", dedup)
        self.assertNotIn("custom_second", dedup)

    def test_auto_lane_page_cap_knows_document_engines(self):
        """云知声与自建云知声卡都是文档级：不吃逐页 300 页上限。"""
        us_card = {"id": "custom_1796122902",
                   "base_url": "https://maas-api.unisound.com/v1", "extra": {}}

        class _Eng:
            document_level = True

        self.assertEqual(auto_lane_page_cap("u2-ocr"), 0)
        self.assertEqual(auto_lane_page_cap("custom_1796122902", us_card), 0)
        # 路由层已构建的引擎实例同样能判（新文档级引擎不用回来改静态表）
        self.assertEqual(auto_lane_page_cap("custom_new", engine=_Eng()), 0)
        self.assertEqual(auto_lane_page_cap("xf-ocr"), AUTO_LANE_PAGE_CAP)

    def test_primary_problem_distinguishes_causes(self):
        built = ["mineru-ocr", "deepseek-ocr"]
        self.assertEqual(primary_card_problem("custom_1795848732", built)[0],
                         "no_adapter")
        # 有实现但这次没构建成功（缺 Key）：降级但不报错
        self.assertEqual(primary_card_problem("xf-ocr", built)[0], "not_built")
        self.assertEqual(primary_card_problem("mineru-ocr", built), ("", ""))
        # 编排层不靠 engine_map 注册
        self.assertEqual(primary_card_problem("auto-ocr", built), ("", ""))
        # 端点绑定卡（缺 Key 尚未构建）：属 not_built，不能误报 no_adapter
        us_card = {"id": "custom_1796122902",
                   "base_url": "https://maas-api.unisound.com/v1", "extra": {}}
        self.assertEqual(primary_card_problem("custom_1796122902", [], us_card)[0],
                         "not_built")


class AutoBookQueueTests(unittest.TestCase):
    """动态取书：跑完一本领下一本；逐页云只领小额书。"""

    def test_takes_biggest_first(self):
        q = AutoBookQueue(["a.pdf", "b.pdf", "c.pdf"],
                          {"a.pdf": 50, "b.pdf": 900, "c.pdf": 300})
        self.assertEqual(q.take("mineru-ocr"), "b.pdf")
        self.assertEqual(q.take("mineru-ocr"), "c.pdf")
        self.assertEqual(q.take("mineru-ocr"), "a.pdf")
        self.assertIsNone(q.take("mineru-ocr"))
        self.assertEqual(q.total, 3)

    def test_page_engine_prefers_small_books(self):
        q = AutoBookQueue(["big.pdf", "small.pdf"],
                          {"big.pdf": AUTO_LANE_PAGE_CAP + 1, "small.pdf": 40})
        self.assertEqual(q.take("xf-ocr"), "small.pdf",
                         "逐页云优先领不超限的小书")

    def test_page_engine_falls_back_to_big_book(self):
        """只剩大书时兜底领，不让 lane 空转（4 本书 3 本超限的实战）。"""
        q = AutoBookQueue(["big.pdf"],
                          {"big.pdf": AUTO_LANE_PAGE_CAP + 1})
        self.assertEqual(q.take("modelbest-ocr"), "big.pdf")
        self.assertIsNone(q.take("modelbest-ocr"), "领完就收工")

    def test_put_back_restores_book_with_pages(self):
        """引擎临时不可用：放回去的书必须还能被别人领，且页数不丢。"""
        q = AutoBookQueue(["a.pdf"], {"a.pdf": 200})
        assert q.take("xf-ocr") == "a.pdf"
        q.put_back("a.pdf")
        assert q.take("mineru-ocr") == "a.pdf"

    def test_cap_boundary_is_inclusive(self):
        q = AutoBookQueue(["edge.pdf"], {"edge.pdf": AUTO_LANE_PAGE_CAP})
        self.assertEqual(q.take("modelbest-ocr"), "edge.pdf")

    def test_two_lanes_never_take_same_book(self):
        files = [f"book{i}.pdf" for i in range(20)]
        q = AutoBookQueue(files, {p: 10 for p in files})
        got, lock = [], threading.Lock()

        def _worker():
            while True:
                book = q.take("mineru-ocr")
                if book is None:
                    return
                with lock:
                    got.append(book)

        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(got), len(files))
        self.assertEqual(len(set(got)), len(files), "同一本书不能派给两条 lane")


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

    def test_pending_drains_after_success_and_failure(self):
        pool = OutputPool(max_workers=2)
        started = threading.Event()
        release = threading.Event()

        def job():
            started.set()
            release.wait(timeout=2)
            return "done"

        f1 = pool.submit(job)
        self.assertTrue(started.wait(timeout=1))
        f2 = pool.submit(lambda: (release.wait(timeout=2), 1 / 0)[1])
        self.assertEqual(pool.pending, 2, "排队 + 在跑都计入 pending")
        release.set()
        pool.shutdown(wait=True)
        self.assertEqual(f1.result(), "done")
        with self.assertRaises(ZeroDivisionError):
            f2.result()
        self.assertEqual(pool.pending, 0, "成功/异常都要归还 pending 计数")

    def test_pending_rolls_back_when_pool_closed(self):
        pool = OutputPool(max_workers=1)
        pool.shutdown(wait=True)
        with self.assertRaises(RuntimeError):
            pool.submit(lambda: 1)
        self.assertEqual(pool.pending, 0)


def test_teleocr_registered_as_manual_doc_async_card():
    """TeleOCR-Parse 可手动选、可探测，但明确不进默认自动池。"""
    assert "teleocr-parse" in ADAPTER_CARDS
    assert "teleocr-parse" in ADAPTER_ENGINES
    assert "teleocr-parse" not in AUTO_POOL_ORDER
    card = {"id": "teleocr-parse", "extra": {"api_protocol": "doc_async"}}
    assert card_api_protocol(card) == "doc_async"
    assert card_has_adapter("teleocr-parse")
    cards = {"visual_cards": [card]}
    assert not auto_card_ready("teleocr-parse", cards, env={})
    assert auto_card_ready("teleocr-parse", cards,
                           env={"TELEOCR_API_KEY": "k"})
    # 双 Key 池变量同样算「已配置」（池优先，与 MinerU 同口径）。
    assert auto_card_ready("teleocr-parse", cards,
                           env={"TELEOCR_API_KEYS": "k1,k2"})


def test_unregistered_custom_card_requires_key_env():
    """自建云卡（云知声）未配置 Key 时不得被判为就绪、白占一条 lane。"""
    cards = {"visual_cards": [{"id": "custom_1796122902",
                               "api_key": "", "api_key_env": "CARD_KEY_CUSTOM_1796122902"}]}
    assert not auto_card_ready("custom_1796122902", cards, env={})
    assert auto_card_ready("custom_1796122902", cards,
                           env={"CARD_KEY_CUSTOM_1796122902": "k"})
    assert auto_card_ready("custom_1796122902", cards, env={"U2OCR_API_KEY": "k"})
    # 声明了 api_key_env 但环境里没有：不放行
    assert not auto_card_ready("custom_1796122902", cards,
                               env={"OTHER_KEY": "k"})
    # 已登记卡改了 api_key_env：新变量名有值也算就绪
    renamed = {"visual_cards": [{"id": "custom_1796122902", "api_key": "",
                                 "api_key_env": "MY_UNISOUND_KEY"}]}
    assert auto_card_ready("custom_1796122902", renamed,
                           env={"MY_UNISOUND_KEY": "k"})
    # 完全未登记的自建卡走卡片 api_key_env 分支
    other = {"visual_cards": [{"id": "custom_42", "api_key": "",
                               "api_key_env": "CARD_KEY_CUSTOM_42"}]}
    assert not auto_card_ready("custom_42", other, env={})
    assert auto_card_ready("custom_42", other, env={"CARD_KEY_CUSTOM_42": "k"})
    assert not auto_card_ready("custom_42", other, env={"OTHER_KEY": "k"})


def test_legacy_paddle_vl_id_compat():
    """旧卡片 id 在白名单/Key 判定/自动池里都归一到 1.8，且不重复建 lane。"""
    assert "paddleocr-vl-1.8" in AUTO_POOL_ORDER
    assert "paddleocr-vl-1.8" in ADAPTER_CARDS
    assert canonical_card_id("paddleocr-vl-1.6") == "paddleocr-vl-1.8"
    assert canonical_card_id("paddleocr-vl-1.8") == "paddleocr-vl-1.8"
    assert canonical_card_id("mineru-ocr") == "mineru-ocr"
    assert card_has_adapter("paddleocr-vl-1.6")
    assert auto_is_document_level("paddleocr-vl-1.6")
    assert auto_is_document_level("paddleocr-vl-1.8")

    cards = {"visual_cards": [{"id": "paddleocr-vl-1.8", "api_key": "",
                               "api_key_env": "PADDLE_AISTUDIO_TOKEN"}]}
    assert not auto_card_ready("paddleocr-vl-1.6", cards, env={})
    assert auto_card_ready("paddleocr-vl-1.6", cards,
                           env={"PADDLE_AISTUDIO_TOKEN": "k"})
    # 旧+新同现在 lane_order 里只算一条 lane
    assert auto_pool_cards(["mineru-ocr", "paddleocr-vl-1.6",
                            "paddleocr-vl-1.8"], max_lanes=4, cards=cards) == [
        "mineru-ocr", "paddleocr-vl-1.8"]
    # 旧卡留在 model_cards.json 里也不重复进动态候选池
    legacy_cards = {"visual_cards": [{"id": "paddleocr-vl-1.6"},
                                     {"id": "paddleocr-vl-1.8"}]}
    assert auto_pool_cards(max_lanes=4, cards=legacy_cards).count(
        "paddleocr-vl-1.8") == 1


if __name__ == "__main__":
    unittest.main()
