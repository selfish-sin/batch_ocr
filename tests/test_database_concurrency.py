"""Tests for Database thread-safe lock-enclosed queries and cursor lifecycle."""

from __future__ import annotations

import ast
import pathlib
import threading

from core.database import Database


def test_database_has_no_unlocked_exec_fetch():
    """核心查询方法不得在锁外对 _exec() 返回的游标调 fetchone/fetchall。"""
    src = pathlib.Path("core/database.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        if node.name in ("_query_one", "_query_all", "_exec_write"):
            continue
        has_exec = False
        has_fetch = False
        for sub in ast.walk(node):
            if isinstance(sub, ast.Attribute) and sub.attr == "_exec":
                has_exec = True
            if isinstance(sub, ast.Attribute) and sub.attr in (
                "fetchone", "fetchall", "fetchmany",
            ):
                has_fetch = True
        if has_exec and has_fetch:
            offenders.append(f"{node.name}:{node.lineno}")
    assert offenders == [], f"Found unlocked _exec().fetch* methods: {offenders}"


def test_concurrent_reads_and_writes_no_cursor_race(tmp_path):
    """多线程并发读写文件/页面/阶段/账本，无游标竞态、无丢失、无孤儿页。"""
    db = Database(str(tmp_path / "concurrent.db"))
    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def worker(idx: int) -> None:
        try:
            barrier.wait(timeout=5)
            path = f"C:/books/book_{idx}.pdf"
            fr = db.add_file(path, total_pages=15)
            fid = fr["id"]
            assert isinstance(fid, int) and fid > 0
            for pn in range(1, 16):
                db.add_page(fid, pn)
                db.update_page_ocr(
                    fid, pn, "done", text=f"t{idx}-{pn}", md_text=f"t{idx}-{pn}",
                    confidence=0.95, engine="mineru", words=[],
                )
                db.increment_processed(fid)
                row = db.get_page(fid, pn)
                assert row is not None and row["ocr_status"] == "done"
                if pn % 5 == 0:
                    _ = db.get_pending_pages(fid)
                    _ = db.get_done_pages(fid)
                    _ = db.get_stats()
            db.mark_stage(fid, "recognize", "done")
            db.update_file_status(fid, "done")
            assert db.is_stage_done(fid, "recognize") is True
        except BaseException as exc:  # noqa: BLE001 — test collector
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    try:
        assert not errors, f"Concurrent DB errors: {errors}"
        assert db.orphan_page_count() == 0
        stats = db.get_stats()
        assert stats["total_files"] == 8
        assert stats["done_files"] == 8
        assert stats["done_pages"] == 8 * 15
    finally:
        db.close()


def test_resolve_done_file_submissions(tmp_path):
    """全书完成收口应只把该书残留 submitted 置 resolved，不动 unknown 或其他书。"""
    db = Database(str(tmp_path / "sub.db"))
    try:
        f1 = db.add_file("C:/books/a.pdf", total_pages=10)["id"]
        f2 = db.add_file("C:/books/b.pdf", total_pages=10)["id"]
        assert db.record_submission({
            "idempotency_key": "k-sub-1",
            "submission_id": "sid-1",
            "file_id": f1,
            "engine": "unisound",
            "pages": [1, 2, 3],
            "status": "submitted",
            "billing_units": 1,
        })
        assert db.record_submission({
            "idempotency_key": "k-unk-1",
            "file_id": f1,
            "engine": "somark",
            "pages": [4],
            "status": "unknown",
            "billing_units": 0,
        })
        assert db.record_submission({
            "idempotency_key": "k-sub-2",
            "submission_id": "sid-2",
            "file_id": f2,
            "engine": "mineru",
            "pages": [1, 2],
            "status": "submitted",
            "billing_units": 1,
        })

        resolved = db.resolve_done_file_submissions(f1)
        assert resolved == 1
        by_key = {r["idempotency_key"]: r["status"] for r in db.list_submissions()}
        assert by_key["k-sub-1"] == "resolved"
        assert by_key["k-unk-1"] == "unknown"
        assert by_key["k-sub-2"] == "submitted"
    finally:
        db.close()
