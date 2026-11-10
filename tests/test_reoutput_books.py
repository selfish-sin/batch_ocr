"""「从缓存重输出」修复脚本的计划逻辑回归（不跑真管线、不碰生产 output）。

锁三种形态（2026-11-10 体检盘点的实际构成）：
  1. 无归属独立旧书：归档旧成品 → 重生成拿回原名（不产出第三份哈希副本）
  2. 归属成品本身被标记：原地重生成，不归档
  3. 新旧副本对（旧无归属被标记、归属成品是哈希名且没被标记）：只归档旧副本，
     不浪费一次重生成
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("reoutput_books", ROOT / "scripts" / "reoutput_books.py")
rb = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = rb
assert _spec.loader is not None
_spec.loader.exec_module(rb)

from core.database import Database  # noqa: E402


def _finding(name, **kw):
    return {"name": name, "severity": "review", "residues": kw.get("residues", {}),
            "dead_image_refs": kw.get("dead_image_refs", 0),
            "incomplete_marks": kw.get("incomplete_marks", 0),
            "repeated_blocks": kw.get("repeated_blocks", 0)}


class SelectionTests(unittest.TestCase):
    def test_picks_residues_and_dead_links(self):
        picked, skipped = rb.select_fixable([
            _finding("html旧书", residues={"html_table": 5}),
            _finding("死链书", dead_image_refs=3),
            _finding("裸路径", residues={"bare_image_path": 2}),
        ])
        self.assertEqual([f["name"] for f in picked], ["html旧书", "死链书", "裸路径"])
        self.assertEqual(skipped, [])

    def test_incomplete_marks_are_skipped_with_reason(self):
        picked, skipped = rb.select_fixable([
            _finding("缺页书", residues={"html_table": 5}, incomplete_marks=2)])
        self.assertEqual(picked, [])
        self.assertIn("识别未完整", skipped[0][1])

    def test_repeat_only_not_selected(self):
        """重复块留给坑点 51 判据修复，本脚本不碰也不刷屏。"""
        picked, skipped = rb.select_fixable([_finding("重复书", repeated_blocks=404)])
        self.assertEqual(picked, [])
        self.assertEqual(skipped, [])


class _Env:
    """临时 output 根 + 真 Database + 可控归属索引。"""

    def __init__(self, owned: dict | None = None):
        self.tmp = tempfile.mkdtemp()
        self.root = Path(self.tmp)
        self.db = Database(str(self.root / "batch_ocr.db"))
        (self.root / ".output-ownership").mkdir(parents=True, exist_ok=True)
        (self.root / ".output-ownership" / "index.json").write_text(
            json.dumps(owned or {}), encoding="utf-8")

    def add_file(self, path, statuses=("done", "done")):
        self.db._exec(
            "INSERT INTO files (path, filename, status, total_pages, processed_pages,"
            " stage_status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (str(path), Path(path).name, "done", len(statuses), len(statuses),
             "{}", "2026-01-01 00:00:00", "2026-01-01 00:00:00"))
        fid = self.db._exec("SELECT id FROM files ORDER BY id DESC LIMIT 1").fetchone()["id"]
        for pn, st in enumerate(statuses, 1):
            self.db.add_page(fid, pn)
            if st == "done":
                self.db.update_page_ocr(fid, pn, "done", text="t", confidence=1.0)
            else:
                self.db._exec("UPDATE pages SET ocr_status=? WHERE file_id=? AND page_num=?",
                              (st, fid, pn))
        return fid

    def make_product(self, stem, fmt="md", text="old"):
        sub = {"md": "markdown", "txt": "txt", "epub": "epub"}[fmt]
        d = self.root / "books" / sub
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{stem}.{fmt}"
        p.write_text(text, encoding="utf-8")
        return p


class PlanTests(unittest.TestCase):
    def test_unowned_standalone_archives_then_regenerates(self):
        env = _Env()
        src = env.root / "gone" / "书A.pdf"
        env.add_file(src)
        env.make_product("书A", "md")
        env.make_product("书A", "epub")

        (plan,) = rb.build_plans([_finding("书A", residues={"html_table": 9})],
                                 env.db, env.root)

        self.assertTrue(plan.regenerate)
        self.assertEqual(sorted(Path(a).name for a in plan.archive),
                         ["书A.epub", "书A.md"])

    def test_owned_flagged_regenerates_in_place(self):
        tmp = Path(tempfile.mkdtemp())
        src = tmp / "书B.pdf"
        key = os.path.normcase(str(src.resolve()))
        env = _Env(owned={key: {"stem": "书B"}})
        env.add_file(src)
        env.make_product("书B", "md")

        (plan,) = rb.build_plans([_finding("书B", residues={"html_table": 3})],
                                 env.db, env.root)

        self.assertEqual(plan.owned_stem, "书B")
        self.assertEqual(plan.archive, [])   # 归属成品原地覆盖，不归档
        self.assertTrue(plan.regenerate)

    def test_owned_hash_sibling_archive_only(self):
        """新旧副本对：归属成品是哈希名且未被标记 → 只归档旧副本，不重生成。"""
        tmp = Path(tempfile.mkdtemp())
        src = tmp / "书C.pdf"
        key = os.path.normcase(str(src.resolve()))
        env = _Env(owned={key: {"stem": "书C_abc123def456"}})
        env.add_file(src)
        env.make_product("书C", "md")

        (plan,) = rb.build_plans([_finding("书C", residues={"html_table": 7})],
                                 env.db, env.root)

        self.assertFalse(plan.regenerate)
        self.assertEqual([Path(a).name for a in plan.archive], ["书C.md"])
        self.assertIn("书C_abc123def456", plan.note)

    def test_same_source_old_and_owned_plans_merge(self):
        """新旧两份成品同源：旧副本（归档）+ 归属成品（重生成）合成一条计划。

        针灸治疗学实测：无后缀旧副本与 _hash 归属成品都有 404 个重复块，
        两条计划合并后 = 归档旧副本 + 重生成归属成品，不会跑两遍。
        """
        tmp = Path(tempfile.mkdtemp())
        src = tmp / "针灸治疗学.pdf"
        key = os.path.normcase(str(src.resolve()))
        env = _Env(owned={key: {"stem": "针灸治疗学_5f067a2615f2"}})
        env.add_file(src)
        env.make_product("针灸治疗学", "md")            # 旧副本（无归属）
        findings = [
            _finding("针灸治疗学", residues={"html_table": 3}),
            _finding("针灸治疗学_5f067a2615f2", repeated_blocks=404),
        ]
        picked, _ = rb.select_fixable(findings, include_repeats=True)
        plans = rb.build_plans(picked, env.db, env.root)

        self.assertEqual(len(plans), 1)  # 按源合并
        plan = plans[0]
        self.assertEqual([Path(a).name for a in plan.archive], ["针灸治疗学.md"])
        self.assertTrue(plan.regenerate)
        self.assertEqual(plan.owned_stem, "针灸治疗学_5f067a2615f2")

    def test_orphan_hash_copy_is_archived_not_left_behind(self):
        """早期哈希命名的孤儿副本：归属索引指向另一份，自身要被归档而非空转。

        中药学实测：_790471519c0d（10-10 旧副本）与 _175c0c48e830（归属成品）
        并存，前者被标记，计划打印「只归档旧副本」却没归档任何文件。
        """
        tmp = Path(tempfile.mkdtemp())
        src = tmp / "中药学.pdf"
        key = os.path.normcase(str(src.resolve()))
        env = _Env(owned={key: {"stem": "中药学_175c0c48e830"}})
        env.add_file(src)
        env.make_product("中药学_790471519c0d", "md")
        env.make_product("中药学_175c0c48e830", "md")

        (plan,) = rb.build_plans([_finding("中药学_790471519c0d")], env.db, env.root)

        self.assertFalse(plan.regenerate)
        self.assertEqual([Path(a).name for a in plan.archive],
                         ["中药学_790471519c0d.md"])

    def test_include_repeats_off_by_default(self):
        """重复块类默认不进计划（要显式 --include-repeats）。"""
        picked, skipped = rb.select_fixable([_finding("重复书", repeated_blocks=404)])
        self.assertEqual(picked, [])

    def test_include_repeats_on(self):
        picked, _ = rb.select_fixable(
            [_finding("重复书", repeated_blocks=404)], include_repeats=True)
        self.assertEqual([f["name"] for f in picked], ["重复书"])

    def test_incomplete_pages_skipped(self):
        env = _Env()
        src = env.root / "书D.pdf"
        env.add_file(src, statuses=("done", "error"))
        env.make_product("书D", "md")

        plans = rb.build_plans([_finding("书D", residues={"html_table": 4})],
                               env.db, env.root)
        self.assertEqual(plans, [])

    def test_stem_claimed_by_other_source_keeps_file(self):
        """原名已被别的源登记占用：旧文件不动（避免搬走别人的归属成品），
        重生成交给归属体系自己加后缀。"""
        tmp = Path(tempfile.mkdtemp())
        src = tmp / "书E.pdf"
        env = _Env(owned={"other": {"stem": "书E"}})  # 另一个源占了「书E」这个名字
        env.add_file(src)
        env.make_product("书E", "md")

        (plan,) = rb.build_plans([_finding("书E", residues={"html_table": 4})],
                                 env.db, env.root)

        self.assertEqual(plan.archive, [])
        self.assertIn("已被其他源登记", plan.note)
        self.assertTrue(plan.regenerate)


class ErrorRecoverableTests(unittest.TestCase):
    def test_only_complete_error_files_picked(self):
        env = _Env()
        a = env.root / "a.pdf"
        env.db._exec(
            "INSERT INTO files (path, filename, status, total_pages, processed_pages,"
            " stage_status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (str(a), "a.pdf", "error", 2, 2, "{}", "2026-01-01 00:00:00",
             "2026-01-01 00:00:00"))
        fid_a = env.db._exec("SELECT id FROM files WHERE filename='a.pdf'").fetchone()["id"]
        for pn in (1, 2):
            env.db.add_page(fid_a, pn)
            env.db.update_page_ocr(fid_a, pn, "done", text="t", confidence=1.0)
        b = env.root / "b.pdf"
        env.db._exec(
            "INSERT INTO files (path, filename, status, total_pages, processed_pages,"
            " stage_status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (str(b), "b.pdf", "error", 2, 1, "{}", "2026-01-01 00:00:00",
             "2026-01-01 00:00:00"))
        fid_b = env.db._exec("SELECT id FROM files WHERE filename='b.pdf'").fetchone()["id"]
        env.db.add_page(fid_b, 1)
        env.db.update_page_ocr(fid_b, 1, "done", text="t", confidence=1.0)

        plans = rb.error_recoverable_plans(env.db, env.root)

        self.assertEqual([p.audit_name for p in plans], ["a"])  # b 有 1 页没落库 → 不完整


class ArchiveTests(unittest.TestCase):
    def test_files_moved_with_manifest_and_collision_suffix(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src1 = root / "a.md"
            src1.write_text("1", encoding="utf-8")
            src2 = root / "b.md"
            src2.write_text("2", encoding="utf-8")
            archive = root / "arch"
            archive.mkdir()
            (archive / "a.md").write_text("已存在", encoding="utf-8")  # 预置同名 → 撞名

            moved = rb.archive_files([str(src1), str(src2)], archive)

            self.assertEqual(len(moved), 2)
            self.assertEqual((archive / "a_1.md").read_text(encoding="utf-8"), "1")
            self.assertEqual((archive / "b.md").read_text(encoding="utf-8"), "2")
            manifest = (archive / "MANIFEST.txt").read_text(encoding="utf-8")
            self.assertIn("->", manifest)
            self.assertEqual(2, len(manifest.strip().splitlines()))

    def test_missing_source_is_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            moved = rb.archive_files([str(Path(td) / "none.md")], Path(td) / "arch")
        self.assertEqual(moved, [])


if __name__ == "__main__":
    unittest.main()
