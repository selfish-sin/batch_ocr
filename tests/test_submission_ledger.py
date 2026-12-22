"""云端提交账本 + 租约/心跳 + 重启恢复（2026-11-26 P1）。

只测本地逻辑：不打网络、不上传文档。覆盖三件事：
1. 账本本身幂等（同一次提交重复上报只更新不新增，已收口状态不回退）；
2. 客户端/适配器把「提交记录」带出来（含没拿到任务 ID 的尝试）；
3. 重跑时先按任务 ID 取结果（不重新上传），取不到才交原链路。
"""
import gc
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import main
from core.database import Database
from core.mineru_api import RECOVERY_POLL_TIMEOUT_SEC, MinerUClient
from core.ocr_router import OCREngineRouter


def _rec(key="k1", sid="", pages=(1, 2, 3), engine="mineru", file_id=None, **extra):
    rec = {
        "idempotency_key": key,
        "submission_id": sid,
        "file_id": file_id,
        "engine": engine,
        "pages": list(pages),
        "status": "submitted" if sid else "unknown",
        "billing_units": 1 if sid else 0,
    }
    rec.update(extra)
    return rec


class SubmissionLedgerDbTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))
        self.db.add_file(os.path.join(self.tmp, "book.pdf"), 3)
        self.fid = self.db.get_file_by_path(os.path.join(self.tmp, "book.pdf"))["id"]

    def test_same_key_can_reserve_again_for_retry(self):
        """同一个 attempt 的原地重试不被自己的预写行挡住；换 key 仍然互斥。"""
        self.assertEqual(self.db.reserve_submission_attempt(
            _rec(file_id=self.fid, key="k1", sid="")), [1, 2, 3])
        self.assertEqual(self.db.reserve_submission_attempt(
            _rec(file_id=self.fid, key="k1", sid="")), [1, 2, 3])
        self.assertEqual(len(self.db.list_submissions(file_id=self.fid)), 1)
        self.assertEqual(self.db.get_unreserved_submission_pages(
            self.fid, "mineru", [1], exclude_key="k1"), [1])
        self.assertEqual(self.db.reserve_submission_attempt(
            _rec(file_id=self.fid, key="k2", sid="")), [])

    def test_final_record_without_remote_id_is_terminal(self):
        """同步引擎（无 task_id）结果终局：缺页释放为 lost，全页 resolved。"""
        self.db.record_submission(_rec(file_id=self.fid, key="k1", sid=""))
        main._finalize_submission_records(self.db, {
            "submission_records": [{"ledger_key": "k1", "pages": [1, 2, 3],
                                    "final": True}],
            "pages": {1: "a"},
        })
        self.assertEqual(self.db.list_submissions(file_id=self.fid)[0]["status"], "lost")
        self.assertEqual(self.db.get_unreserved_submission_pages(
            self.fid, "mineru", [1, 2, 3]), [1, 2, 3])

        self.db.record_submission(_rec(file_id=self.fid, key="k2", sid=""))
        main._finalize_submission_records(self.db, {
            "submission_records": [{"ledger_key": "k2", "pages": [4],
                                    "final": True}],
            "pages": {4: "b"},
        })
        rows = {r["idempotency_key"]: r["status"]
                for r in self.db.list_submissions(file_id=self.fid)}
        self.assertEqual(rows["k2"], "resolved")

    def test_same_key_updates_instead_of_duplicating(self):
        """先「尝试已发出」后「拿到任务 ID」是两次上报，必须落到同一行。"""
        self.assertTrue(self.db.record_submission(_rec(file_id=self.fid, key="k1", sid="")))
        self.assertTrue(self.db.record_submission(_rec(file_id=self.fid, key="k1", sid="batch-1")))
        rows = self.db.list_submissions(file_id=self.fid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["submission_id"], "batch-1")
        self.assertEqual(rows[0]["status"], "submitted")

    def test_closed_status_is_not_regressed(self):
        self.db.record_submission(_rec(file_id=self.fid, key="k1", sid="batch-1"))
        self.db.finish_submission_by_key("k1", "resolved")
        self.db.record_submission(_rec(file_id=self.fid, key="k1", sid="batch-1"))
        self.assertEqual(self.db.list_submissions(file_id=self.fid)[0]["status"], "resolved")

    def test_billing_units_keeps_max(self):
        self.db.record_submission(_rec(file_id=self.fid, key="k1", sid="batch-1", billing_units=2))
        self.db.record_submission(_rec(file_id=self.fid, key="k1", sid="batch-1", billing_units=1))
        self.assertEqual(self.db.list_submissions(file_id=self.fid)[0]["billing_units"], 2)

    def test_recoverable_skips_live_lease(self):
        self.db.record_submission(_rec(file_id=self.fid, key="k1", sid="batch-1",
                                       lease_until=time.time() + 600))
        self.assertEqual(self.db.get_recoverable_submissions(self.fid), [])
        self.db.record_submission(_rec(file_id=self.fid, key="k1", sid="batch-1",
                                       lease_until=time.time() - 1))
        rows = self.db.get_recoverable_submissions(self.fid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pages"], [1, 2, 3])

    def test_claim_blocks_second_poller_until_finished(self):
        self.db.record_submission(_rec(file_id=self.fid, key="k1", sid="batch-1", lease_until=None))
        row = self.db.list_submissions(file_id=self.fid)[0]
        self.assertTrue(self.db.claim_submission(row["id"], "a", lease_sec=600))
        self.assertFalse(self.db.claim_submission(row["id"], "b", lease_sec=600))
        self.db.finish_submission(row["id"], "submitted")
        self.assertTrue(self.db.claim_submission(row["id"], "b", lease_sec=600))

    def test_heartbeat_does_not_change_status_or_attempts(self):
        self.db.record_submission(_rec(file_id=self.fid, key="k1", sid="batch-1", lease_until=time.time() - 1))
        self.db.heartbeat_submission("k1", owner="a", lease_sec=600)
        row = self.db.list_submissions(file_id=self.fid)[0]
        self.assertEqual(row["status"], "submitted")
        self.assertEqual(row["poll_attempts"], 0)
        self.assertEqual(row["owner"], "a")
        self.assertGreater(row["lease_until"], time.time())

    def test_unknown_without_remote_id_is_suppression_only(self):
        self.db.record_submission(_rec(file_id=self.fid, key="k1", sid=""))

        self.assertEqual(self.db.get_recoverable_submissions(self.fid), [])
        self.assertEqual(self.db.get_unreserved_submission_pages(
            self.fid, "mineru", [1, 2, 3]), [])

    def test_overlapping_reservation_is_rejected_and_free_pages_remain_available(self):
        self.assertEqual(self.db.reserve_submission_attempt(_rec(
            file_id=self.fid, key="k1", sid="")), [1, 2, 3])

        self.assertEqual(self.db.get_unreserved_submission_pages(
            self.fid, "mineru", [2, 3, 4]), [4])
        self.assertEqual(self.db.reserve_submission_attempt(_rec(
            file_id=self.fid, key="k2", pages=(3, 4), sid="")), [])
        self.assertEqual(self.db.reserve_submission_attempt(_rec(
            file_id=self.fid, key="k3", pages=(4,), sid="")), [4])

    def test_two_connections_cannot_reserve_the_same_pages(self):
        db2 = Database(self.db.db_path)
        self.addCleanup(db2.close)
        gate = threading.Barrier(2)

        def reserve(db, key):
            gate.wait(timeout=5)
            return db.reserve_submission_attempt(_rec(
                file_id=self.fid, key=key, sid=""))

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda pair: reserve(*pair),
                                    [(self.db, "k1"), (db2, "k2")]))

        self.assertEqual(sorted(len(pages) for pages in results), [0, 3])
        self.assertEqual(len(self.db.list_submissions(file_id=self.fid)), 1)


class FetchSubmissionTests(unittest.TestCase):
    """恢复取回必须按**当初提交的页序**映射（云端 0 基 idx = 块内顺序）。"""

    def test_mineru_fetch_submission_keeps_chunk_order(self):
        c = MinerUClient(api_key="k")
        # 归属 key 探测走真实网络，这里单独测页序映射，直接钉住归属
        c._resolve_batch_key = MagicMock(return_value="k")
        c._poll_batch = MagicMock(return_value={"full_zip_url": "https://z/1"})
        c._download_zip = MagicMock(return_value=b"zip")
        with patch("core.mineru_api._parse_zip_with_images",
                   return_value=({0: "甲", 1: "乙"}, {})):
            pages = c.fetch_submission("batch-1", [7, 9])

        self.assertEqual(pages, {7: "甲", 9: "乙"})
        self.assertEqual(c._poll_batch.call_args.kwargs.get("timeout_sec"),
                         RECOVERY_POLL_TIMEOUT_SEC,
                         "恢复轮询要用短上限，别拿 1200s 把启动钉住")

class LedgerDocEngine:
    """文档级引擎替身：按预置记录回调账本，并可模拟「按任务 ID 取回结果」。"""

    document_level = True
    available = True
    requires_single_worker = False

    def __init__(self, engine_id="mineru", result=None, records=(),
                 recover_pages=None, recover_error=None):
        self.engine_id = engine_id
        self.result = result or {"ok": False, "pages": {}, "errors": {},
                                 "engine": engine_id}
        self.records = list(records)
        self.recover_pages = recover_pages
        self.recover_error = recover_error
        self.sink = None
        self.ocr_document_calls = 0
        self.recover_calls = []

    def set_submission_sink(self, sink):
        self.sink = sink

    def take_usage(self):
        return []

    def ocr_document(self, filepath, page_nums, assets_dir=None):
        self.ocr_document_calls += 1
        emitted = []
        for tpl in self.records:
            rec = dict(tpl)
            if self.sink:
                self.sink(rec)          # 发请求前落库
                if rec.get("submission_id"):
                    self.sink(rec)      # 拿到任务 ID 后再更新一次
            emitted.append(rec)
        res = dict(self.result)
        res["submission_records"] = emitted
        if emitted:
            res.setdefault("submitted", True)
            res.setdefault("submission_ids",
                           [r["submission_id"] for r in emitted if r.get("submission_id")])
        return res

    def recover_document_submission(self, submission_id, page_nums, assets_dir=None):
        self.recover_calls.append((submission_id, list(page_nums)))
        if self.recover_error:
            return {"ok": False, "pages": {}, "errors": {},
                    "error": self.recover_error, "error_type": self.recover_error}
        return {"ok": True,
                "pages": {p: (self.recover_pages or {}).get(p) or "" for p in page_nums},
                "errors": {}, "engine": self.engine_id}


def _router(primary):
    class _Router:
        document_fallbacks = []
    _Router.primary = primary
    return _Router()


class DocumentSubmissionLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))
        self.pdf = os.path.join(self.tmp, "book.pdf")
        self.db.add_file(self.pdf, 2)
        self.fid = self.db.get_file_by_path(self.pdf)["id"]

    def _doc_pages(self, engine, pnums=(1, 2), outcome=None):
        return main._document_ocr_pages(
            self.db, engine, self.fid, self.pdf, list(pnums), {},
            render_dpi=200, total_pages=2, filename="book.pdf",
            output_dir=None, outcome=outcome)

    def test_successful_call_records_and_resolves(self):
        engine = LedgerDocEngine(
            result={"ok": True, "pages": {1: "正文一", 2: "正文二"},
                    "errors": {}, "engine": "mineru"},
            records=[{"submission_id": "batch-1", "pages": [1, 2]}])
        written = self._doc_pages(engine)

        self.assertEqual(written, {1, 2})
        rows = self.db.list_submissions(file_id=self.fid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["submission_id"], "batch-1")
        self.assertEqual(rows[0]["status"], "resolved")
        self.assertEqual(rows[0]["engine"], "mineru")
        self.assertEqual(rows[0]["billing_units"], 1, "MinerU 按份计费，一次提交 = 1 份")

    def test_uncertain_result_stays_recoverable(self):
        """回归 2026-11-26：云端已接单但 0 产出 → 账本要保持可恢复，而不是当没提交。"""
        engine = LedgerDocEngine(
            result={"ok": False, "pages": {}, "errors": {}, "engine": "mineru",
                    "error_type": "timeout"},
            records=[{"submission_id": "batch-9", "pages": [1, 2]}])
        outcome = {}
        written = self._doc_pages(engine, outcome=outcome)

        self.assertEqual(written, set())
        self.assertEqual(outcome.get("submission_state"), "submitted_result_unknown")
        rows = self.db.list_submissions(file_id=self.fid)
        self.assertEqual(rows[0]["status"], "submitted")
        self.assertEqual(len(self.db.get_recoverable_submissions(self.fid)), 1)

    def test_cancelled_call_marks_cancelled(self):
        engine = LedgerDocEngine(
            result={"ok": False, "pages": {}, "errors": {1: "cancelled: 用户停止"},
                    "engine": "mineru", "error_type": "cancelled"},
            records=[{"submission_id": "batch-2", "pages": [1, 2]}])
        self._doc_pages(engine)
        rows = self.db.list_submissions(file_id=self.fid)
        self.assertEqual(rows[0]["status"], "cancelled")
        self.assertEqual(self.db.get_recoverable_submissions(self.fid), [],
                         "用户已明确不要结果，别再挂账恢复")


class CloudRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))
        self.pdf = os.path.join(self.tmp, "book.pdf")
        self.db.add_file(self.pdf, 2)
        self.fid = self.db.get_file_by_path(self.pdf)["id"]
        self.db.add_page(self.fid, 1)
        self.db.add_page(self.fid, 2)

    def _pending(self, engine="mineru", sid="batch-1", pages=(1, 2),
                 lease_until=None, poll_attempts=0, key="k1"):
        self.db.record_submission({
            "idempotency_key": key, "submission_id": sid, "file_id": self.fid,
            "engine": engine, "pages": list(pages), "status": "submitted",
            "billing_units": 1, "lease_until": lease_until,
        })
        if poll_attempts:
            row = self.db.list_submissions(file_id=self.fid)[0]
            self.db.finish_submission(row["id"], "submitted",
                                      poll_attempts_inc=poll_attempts)

    def _recover(self, engine, pnums=None):
        results = {}
        left, used = main._recover_cloud_submissions(
            self.db, _router(engine), self.fid,
            set(pnums if pnums is not None else (1, 2)),
            results, 2, "book.pdf", "unknown", output_dir=None)
        return left, used, results

    def test_recovers_pages_without_reupload(self):
        self._pending(engine="mineru", sid="job-7")
        engine = LedgerDocEngine(engine_id="mineru",
                                 recover_pages={1: "正文一", 2: "正文二"})
        left, used, results = self._recover(engine)

        self.assertEqual(left, set())
        self.assertEqual(used, "mineru")
        self.assertEqual(engine.recover_calls, [("job-7", [1, 2])])
        self.assertEqual(engine.ocr_document_calls, 0, "恢复路径绝不能再上传一次")
        self.assertEqual(self.db.get_page(self.fid, 1)["ocr_text"], "正文一")
        self.assertEqual(self.db.list_submissions(file_id=self.fid)[0]["status"],
                         "resolved")
        self.assertIn(1, results)

    def test_result_unknown_keeps_row_for_next_try(self):
        """取回失败（超时/网络抖动）要挂账给下次，不能当失败收口。"""
        self._pending()
        engine = LedgerDocEngine(recover_error="timeout")
        left, _used, _results = self._recover(engine)

        self.assertEqual(left, {1, 2})
        row = self.db.list_submissions(file_id=self.fid)[0]
        self.assertEqual(row["status"], "submitted")
        self.assertEqual(row["poll_attempts"], 1)
        self.assertIsNone(row["lease_until"], "取回失败要释放租约，别把任务锁死")

    def test_attempts_exhausted_marks_lost(self):
        self._pending(poll_attempts=3)
        engine = LedgerDocEngine(recover_pages={1: "x", 2: "y"})
        self._recover(engine)
        self.assertEqual(engine.recover_calls, [])
        self.assertEqual(self.db.list_submissions(file_id=self.fid)[0]["status"], "unknown")
        self.assertEqual(self.db.get_recoverable_submissions(self.fid), [])

    def test_live_lease_is_not_stolen(self):
        self._pending(lease_until=time.time() + 600)
        engine = LedgerDocEngine(recover_pages={1: "x", 2: "y"})
        self._recover(engine)
        self.assertEqual(engine.recover_calls, [])
        self.assertEqual(self.db.list_submissions(file_id=self.fid)[0]["status"],
                         "submitted")

    def test_missing_engine_closes_row_as_lost(self):
        self._pending(engine="mineru")
        other = LedgerDocEngine(engine_id="backup-ocr", recover_pages={1: "x"})
        self._recover(other)
        self.assertEqual(other.recover_calls, [])
        self.assertEqual(self.db.list_submissions(file_id=self.fid)[0]["status"], "lost")

    def test_pages_already_done_close_row(self):
        """页已被本地链补齐 → 远端结果不再需要，别把它当待恢复。"""
        self._pending(pages=(1, 2))
        engine = LedgerDocEngine(recover_pages={})
        left, _used, _results = self._recover(engine, pnums=())
        self.assertEqual(engine.recover_calls, [])
        self.assertEqual(left, set())
        self.assertEqual(self.db.list_submissions(file_id=self.fid)[0]["status"],
                         "resolved")

    def test_third_party_error_is_lost(self):
        """远端任务已被删除/参数错 → 立刻收口，不再每次启动都白轮询。"""
        self._pending()
        engine = LedgerDocEngine(recover_error="bad_request")
        self._recover(engine)
        self.assertEqual(self.db.list_submissions(file_id=self.fid)[0]["status"], "lost")


class RecognizeRecoveryIntegrationTests(unittest.TestCase):
    """run_recognize 必须先取回已提交任务，取回后不再整本重传。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))
        self.pdf = os.path.join(self.tmp, "book.pdf")
        self.db.add_file(self.pdf, 2)
        self.fid = self.db.get_file_by_path(self.pdf)["id"]
        self.db.add_page(self.fid, 1)
        self.db.add_page(self.fid, 2)

    def test_run_recognize_uses_recovered_pages_instead_of_reupload(self):
        self.db.record_submission({
            "idempotency_key": "k1", "submission_id": "batch-1",
            "file_id": self.fid, "engine": "mineru", "pages": [1, 2],
            "status": "submitted", "billing_units": 1,
        })
        engine = LedgerDocEngine(recover_pages={1: "正文一", 2: "正文二"},
                                 result={"ok": True, "pages": {1: "重传页"},
                                         "errors": {}, "engine": "mineru"})
        router = OCREngineRouter(rapid_engine=None, primary_engine=engine,
                                 primary_engine_id="mineru", fallback_engines=[])
        with patch("main.get_file_type", return_value="pdf"), \
             patch("main.get_pdf_page_count", return_value=2), \
             patch("main._classify_pdf_pages",
                   return_value=({}, {1, 2}, "scanned_or_image_pdf", 0.0, {})), \
             patch("main.pdf_to_images", return_value=iter([])):
            main.run_recognize(self.db, router, self.pdf, self.tmp, max_retries=0)

        self.assertEqual(engine.ocr_document_calls, 0, "已提交的任务不该再上传一遍")
        self.assertEqual(self.db.get_page(self.fid, 1)["ocr_text"], "正文一")
        self.assertEqual(self.db.list_submissions(file_id=self.fid)[0]["status"],
                         "resolved")


def test_document_ocr_exception_finalizes_reserved_rows_and_restores_sink():
    """适配器异常穿出时补收口已预留行，并恢复原 sink（防跨书串 file_id）。"""
    tmp = tempfile.mkdtemp()
    db = Database(os.path.join(tmp, "t.db"))
    book = os.path.join(tmp, "book.pdf")
    db.add_file(book, 2)
    fid = db.get_file_by_path(book)["id"]

    class BoomEngine:
        engine_id = "boom-cloud"

        def __init__(self):
            self.submission_sink = None

        def set_submission_sink(self, sink):
            self.submission_sink = sink

        def ocr_document(self, filepath, page_nums, assets_dir=None):
            self.submission_sink({"pages": list(page_nums)})
            raise OSError("network died")

        def take_usage(self):
            return []

    eng = BoomEngine()
    original = object()
    eng.submission_sink = original
    with patch("main._status"):
        main._document_ocr_pages(db, eng, fid, book, [1, 2], {}, 150, 2, "book.pdf")

    assert eng.submission_sink is original
    rows = db.list_submissions(file_id=fid)
    assert len(rows) == 1 and rows[0]["status"] == "unknown"
    assert db.get_unreserved_submission_pages(fid, "boom-cloud", [1, 2]) == []


def test_thread_local_sink_isolates_shared_engine_instances():
    """共享引擎实例的 submission_sink 按线程隔离，跨书注入不串 file_id。"""
    from core.mineru_api import ThreadLocalSinkMixin

    class SharedEngine(ThreadLocalSinkMixin):
        pass

    eng = SharedEngine()
    seen = {}

    def worker(tag):
        eng.submission_sink = lambda rec, _tag=tag: _tag
        seen[tag] = eng.submission_sink({})

    t1 = threading.Thread(target=worker, args=("book-1",))
    t2 = threading.Thread(target=worker, args=("book-2",))
    t1.start(); t2.start(); t1.join(); t2.join()
    assert seen == {"book-1": "book-1", "book-2": "book-2"}


def test_thread_local_sink_lazy_init_is_atomic(monkeypatch):
    """首次并发访问只能保留一份 threading.local，避免先注入的 sink 被覆盖丢失。"""
    import core.mineru_api as ma

    real_local = threading.local
    barrier = threading.Barrier(2)

    def slow_local():
        barrier.wait(timeout=2)
        return real_local()

    monkeypatch.setattr(ma.threading, "local", slow_local)

    class SharedEngine(ma.ThreadLocalSinkMixin):
        pass

    eng = SharedEngine()
    seen_ids = []

    def worker():
        seen_ids.append(id(eng._sink_local))

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start(); t2.start(); t1.join(); t2.join()
    assert len(seen_ids) == 2 and len(set(seen_ids)) == 1
    assert set(seen_ids) == {id(eng._sink_local)}


def test_engine_sink_lock_is_shared_for_non_weakrefable_engine():
    """不可 weakref 的引擎不能每次新建锁（那样等于零互斥），应回退到同一把锁。"""
    class SlotEngine:
        __slots__ = ()

    eng = SlotEngine()
    assert main._engine_sink_lock(eng) is main._engine_sink_lock(eng)


def test_engine_sink_lock_prunes_dead_engine_slots():
    """已回收引擎的锁槽位要清掉，长驻服务每 job 建新引擎不能无限累积。"""
    class Dummy:
        pass

    e1 = Dummy()
    main._engine_sink_lock(e1)
    stale_key = id(e1)
    e2 = Dummy()  # 在 e1 存活时创建，保证 id 不同
    del e1
    gc.collect()
    main._engine_sink_lock(e2)
    assert stale_key not in main._SUBMISSION_SINK_ENGINE_LOCKS


if __name__ == "__main__":
    unittest.main()
