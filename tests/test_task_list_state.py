"""任务清单状态纯函数测试（task_breakdown / should_autoclear_import）。

两个函数定义在 gui.py 模块级、不依赖 tkinter 实例，可离线单测。
"""
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gui import (completed_db_paths, needs_force_flag, rerun_plan,  # noqa: E402
                 should_autoclear_import, split_completed_paths, task_breakdown)


def test_task_breakdown_mixed():
    statuses = ["pending", "running", "done", "done", "error", "skipped", "running"]
    assert task_breakdown(statuses) == (2, 1, 1, 3)


def test_task_breakdown_all_done():
    assert task_breakdown(["done", "done"]) == (2, 0, 0, 0)


def test_task_breakdown_empty():
    assert task_breakdown([]) == (0, 0, 0, 0)


def test_task_breakdown_running_and_pending_count_as_remain():
    assert task_breakdown(["running", "pending"]) == (0, 0, 0, 2)


def test_task_breakdown_unknown_status_counts_as_remain():
    assert task_breakdown(["weird"]) == (0, 0, 0, 1)


def test_should_autoclear_all_success():
    assert should_autoclear_import(0, 0) is True


def test_should_autoclear_with_error():
    assert should_autoclear_import(1, 0) is False


def test_should_autoclear_with_skipped():
    assert should_autoclear_import(0, 2) is False


def test_should_autoclear_with_both():
    assert should_autoclear_import(1, 1) is False


# ── 开始前跳过已完成的书（11-14 整目录搬走后重导的真实场景）─────────────
def _done_rows(*paths):
    return {os.path.normcase(os.path.normpath(p)): (p, os.path.basename(p))
            for p in paths}


def test_exact_path_is_skipped():
    old = os.path.normpath("D:/books/a.pdf")
    kept, skipped = split_completed_paths([old], _done_rows(old))
    assert kept == []
    assert skipped == [(old, "exact", old)]


def test_moved_same_name_is_skipped_when_old_path_gone(tmp_path):
    """目录被挪走 → 旧路径失效、同名已完成记录唯一 → 按同名跳过。"""
    old = str(tmp_path / "gone" / "中医内科学习题集.pdf")
    new = str(tmp_path / "newplace" / "中医内科学习题集.pdf")
    kept, skipped = split_completed_paths([new], _done_rows(old))
    assert kept == []
    assert len(skipped) == 1 and skipped[0][1] == "moved"


def test_same_name_not_skipped_when_old_path_still_exists(tmp_path):
    """旧文件还在盘上 = 可能是另一本同名的书，不许按名字跳过。"""
    old_dir = tmp_path / "old"
    old_dir.mkdir()
    old = str(old_dir / "a.pdf")
    with open(old, "wb") as f:
        f.write(b"x")
    new = str(tmp_path / "new" / "a.pdf")
    kept, skipped = split_completed_paths([new], _done_rows(old))
    assert kept == [new] and skipped == []


def test_ambiguous_same_name_not_skipped(tmp_path):
    """同名已完成记录不止一条 → 不猜，照常处理。"""
    old1 = str(tmp_path / "gone1" / "a.pdf")
    old2 = str(tmp_path / "gone2" / "a.pdf")
    new = str(tmp_path / "new" / "a.pdf")
    kept, skipped = split_completed_paths([new], _done_rows(old1, old2))
    assert kept == [new] and skipped == []


def test_directory_is_expanded_and_only_unfinished_kept(tmp_path):
    new_dir = tmp_path / "new"
    new_dir.mkdir()
    done_file = str(new_dir / "a.pdf")
    todo_file = str(new_dir / "b.pdf")
    old = str(tmp_path / "gone" / "a.pdf")
    kept, skipped = split_completed_paths(
        [str(new_dir)], _done_rows(old),
        expand_dirs=lambda _p: [done_file, todo_file])
    assert kept == [todo_file]
    assert len(skipped) == 1 and skipped[0][1] == "moved"


def test_expand_failure_keeps_original_path(tmp_path):
    def boom(_p):
        raise OSError("scan failed")
    kept, skipped = split_completed_paths([str(tmp_path)], {}, expand_dirs=boom)
    assert kept == [str(tmp_path)] and skipped == []


def _make_db(path):
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE files (path TEXT, filename TEXT, status TEXT, "
                "stage_status TEXT)")
    con.executemany("INSERT INTO files VALUES (?,?,?,?)", [
        ("D:/x/a.pdf", "a.pdf", "done", '{"output":"done","recognize":"done"}'),
        ("D:/x/b.pdf", "b.pdf", "done", '{"output":"pending","recognize":"done"}'),
        ("D:/x/c.pdf", "c.pdf", "error", '{"output":"error","recognize":"done"}'),
        ("D:/x/d.pdf", "d.pdf", "done", "{}"),
    ])
    con.commit()
    con.close()


def test_completed_db_paths_requires_both_stages_done(tmp_path):
    """识别完成但出书未完成的不能算「已完成」，否则坏书会被悄悄跳过。"""
    db = tmp_path / "batch_ocr.db"
    _make_db(db)
    rows = completed_db_paths(str(db))
    assert [os.path.basename(v[0]) for v in rows.values()] == ["a.pdf"]


def test_completed_db_paths_accepts_output_dir(tmp_path):
    _make_db(tmp_path / "batch_ocr.db")
    assert len(completed_db_paths(str(tmp_path))) == 1


def test_completed_db_paths_missing_db_is_empty(tmp_path):
    assert completed_db_paths(str(tmp_path / "nope.db")) == {}


# ── 重跑开关 → --force 的实际下发规则 ────────────────────────────────
def test_force_flag_follows_checkbox():
    assert needs_force_flag(["recognize", "output"], True) is True
    assert needs_force_flag(["recognize"], True) is True
    assert needs_force_flag(["recognize", "output"], False) is False
    assert needs_force_flag(["recognize"], False) is False


def test_output_only_implies_force():
    """只跑文档生成必须带 --force：否则输出缓存必然命中，一个文件都不生成。

    旧版这里静默返回 skipped，用户以为重排版过而实际什么都没发生。
    """
    assert needs_force_flag(["output"], False) is True


def test_no_stage_never_forces():
    assert needs_force_flag([], False) is False


def test_rerun_plan_warns_without_any_stage():
    text, level = rerun_plan(False, False, False, False)
    assert level == "warn" and "未勾选任何环节" in text


def test_rerun_plan_output_only_says_always_regenerated():
    for force in (False, True):
        text, level = rerun_plan(False, True, force, False)
        assert level == "info"
        assert "只重出成品" in text and "必然重新生成" in text
        # 清洗规则版本要露出来：缓存指纹随版本失效，用户才知道旧成品会被重写
        assert "清洗规则 v" in text


def test_rerun_plan_recognize_only_variants():
    assert "只补未完成" in rerun_plan(True, False, False, False)[0]
    assert "全部重识别" in rerun_plan(True, False, True, False)[0]
    assert "强制走 OCR" in rerun_plan(True, False, False, True)[0]
    # 只识别不出书时三种措辞都必须点明「不产出成品」
    for force, focr in ((False, False), (True, False), (False, True)):
        assert "不产出成品" in rerun_plan(True, False, force, focr)[0]


def test_rerun_plan_full_pipeline_variants():
    assert "补跑" in rerun_plan(True, True, False, False)[0]
    assert "全部重识别" in rerun_plan(True, True, True, False)[0]
    assert "强制走 OCR" in rerun_plan(True, True, False, True)[0]


def test_rerun_plan_force_ocr_ignored_when_output_only():
    """只跑文档生成时强制 OCR 不生效，预告里不能出现它。"""
    text, level = rerun_plan(False, True, False, True)
    assert level == "info" and "OCR" not in text
