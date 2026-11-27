"""处理历史页台账：纯函数数据契约与只读查询测试。

数据来自 output/batch_ocr.db 的 files 表；本测试只用临时库，绝不碰真实库。
"""
import json
import os
import sqlite3

import pytest

import gui


# ── 夹具 ─────────────────────────────────────────────────
@pytest.fixture
def ledger_db(tmp_path):
    """最小 files/logs 表，模拟 output/batch_ocr.db 的台账相关列。"""
    path = tmp_path / "batch_ocr.db"
    con = sqlite3.connect(str(path))
    con.execute("""CREATE TABLE files (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        path TEXT UNIQUE NOT NULL,
        filename TEXT NOT NULL,
        status TEXT DEFAULT 'pending',
        total_pages INTEGER DEFAULT 0,
        processed_pages INTEGER DEFAULT 0,
        error_msg TEXT,
        stage_status TEXT DEFAULT '{}',
        batch_id TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
    con.execute("""CREATE TABLE logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        file_id INTEGER, level TEXT, message TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
    rows = [
        ("D:\\books\\中医\\伤寒论.pdf", "伤寒论.pdf", "done", 234, 234, None,
         '{"recognize":"done","output":"done"}', "batch-a", "2026-11-20 10:00:00"),
        ("D:\\books\\中医\\金匮要略.pdf", "金匮要略.pdf", "error", 100, 88,
         "OCR 引擎超时", '{"recognize":"done","output":"error"}', "batch-a", "2026-11-20 11:00:00"),
        ("D:\\books\\本草\\本草纲目.pdf", "本草纲目.pdf", "error", 300, 0,
         "PDF 损坏", '{}', None, "2026-11-19 09:00:00"),
        ("D:\\books\\本草\\黄帝内经.pdf", "黄帝内经.pdf", "pending", 120, 0, None,
         '{"recognize":"pending"}', "batch-b", "2026-11-18 08:00:00"),
    ]
    for r in rows:
        con.execute(
            "INSERT INTO files (path,filename,status,total_pages,processed_pages,"
            "error_msg,stage_status,batch_id,updated_at) VALUES (?,?,?,?,?,?,?,?,?)", r)
    con.execute("INSERT INTO logs (file_id,level,message) VALUES (2,'ERROR','识别超时')")
    con.commit()
    con.close()
    return str(path)


def _file_row(**kw):
    base = dict(id=1, path="D:\\books\\中医\\伤寒论.pdf", filename="伤寒论.pdf",
                status="done", total_pages=234, processed_pages=234, error_msg=None,
                stage_status='{"recognize":"done","output":"done"}',
                batch_id="batch-a", updated_at="2026-11-20 10:00:00")
    base.update(kw)
    return base


# ── 状态推导 ─────────────────────────────────────────────
def test_stage_states_both_done():
    assert gui.history_stage_states(_file_row()) == ("done", "done")


def test_stage_states_recognize_done_output_error():
    row = _file_row(status="error", stage_status='{"recognize":"done","output":"error"}')
    assert gui.history_stage_states(row) == ("done", "error")


def test_stage_states_bad_json_falls_back():
    row = _file_row(status="done", stage_status="not-json")
    assert gui.history_stage_states(row) == ("done", "done")


def test_stage_states_error_without_detail_not_blamed_on_output():
    row = _file_row(status="error", stage_status="{}")
    assert gui.history_stage_states(row) == ("error", "—")


def test_stage_states_pending():
    row = _file_row(status="pending", stage_status='{"recognize":"pending"}')
    assert gui.history_stage_states(row) == ("pending", "—")


# ── 行契约 ───────────────────────────────────────────────
def test_row_from_file_eight_columns():
    row = gui.history_row_from_file(_file_row())
    for key in ("title", "source_dir", "recognize_state", "output_state",
                "pages", "batch", "time", "reason"):
        assert key in row
    assert row["title"] == "伤寒论.pdf"
    assert row["source_dir"] == "中医"
    assert row["pages"] == "234/234"
    assert row["file_id"] == 1
    assert row["source_path"] == "D:\\books\\中医\\伤寒论.pdf"


def test_row_from_file_zero_pages_shows_dash():
    row = gui.history_row_from_file(_file_row(total_pages=0, processed_pages=0))
    assert row["pages"] == "—"
    assert row["batch"] == "batch-a"


def test_row_from_file_empty_batch_dash():
    assert gui.history_row_from_file(_file_row(batch_id=None))["batch"] == "—"
    assert gui.history_row_from_file(_file_row(batch_id=""))["batch"] == "—"


# ── 筛选与分页 ───────────────────────────────────────────
@pytest.fixture
def rows():
    return [gui.history_row_from_file(_file_row(id=i, filename=f"书{i}.pdf",
                                                 path=f"D:\\b\\目录{i}\\书{i}.pdf",
                                                 status=s, stage_status=st,
                                                 batch_id=b))
            for i, (s, st, b) in enumerate([
                ("done", '{"recognize":"done","output":"done"}', "b1"),
                ("error", '{}', "b1"),
                ("pending", '{}', "b2"),
            ], start=1)]


def test_filter_by_query(rows):
    out = gui.history_filter(rows, "书1", "全部")
    assert [r["title"] for r in out] == ["书1.pdf"]


def test_filter_by_status(rows):
    assert len(gui.history_filter(rows, "", "失败")) == 1
    assert len(gui.history_filter(rows, "", "待处理")) == 1
    assert len(gui.history_filter(rows, "", "完成")) == 1
    assert len(gui.history_filter(rows, "", "全部")) == 3


def test_filter_by_path(rows):
    assert len(gui.history_filter(rows, "目录2", "全部")) == 1


def test_filter_empty_result(rows):
    assert gui.history_filter(rows, "不存在", "全部") == []


def test_page_boundaries(rows):
    page, total = gui.history_page(rows, 1, page_size=2)
    assert len(page) == 2 and total == 2
    page, _ = gui.history_page(rows, 2, page_size=2)
    assert len(page) == 1
    page, total = gui.history_page([], 1, page_size=2)
    assert page == [] and total == 1


# ── 旧批次兼容 ───────────────────────────────────────────
def test_legacy_rows_old_mode_full_flow():
    entries = [{"time": "2026-11-10 12:00:00", "input": "D:\\books\\旧书.pdf",
                "output": "D:\\out", "stages": None, "pages": 0, "status": "完成"}]
    rows = gui.history_legacy_rows(entries)
    assert rows[0]["recognize_state"] == "识别 + 生成"
    assert rows[0]["title"] == "旧书.pdf"
    assert rows[0]["batch"] == "旧批次"
    assert rows[0]["pages"] == "—"


def test_legacy_rows_empty():
    assert gui.history_legacy_rows([]) == []


# ── 输出索引 ─────────────────────────────────────────────
def test_output_info(tmp_path):
    idx = {"D:\\books\\中医\\伤寒论.pdf": {"stem": "伤寒论", "md": "abc"}}
    p = tmp_path / "index.json"
    p.write_text(json.dumps(idx), encoding="utf-8")
    info = gui.history_output_info(str(p), "D:\\books\\中医\\伤寒论.pdf")
    assert info["output_name"] == "伤寒论"
    assert "md" in info["formats"]


def test_output_info_real_nested_formats(tmp_path):
    """真实索引：{stem, formats: {md: {...}, txt: {...}}} —— formats 是嵌套 dict。"""
    idx = {"D:\\books\\中医\\伤寒论.pdf": {
        "stem": "伤寒论", "formats": {"md": {"sha256": "a"}, "txt": {"sha256": "b"}}}}
    p = tmp_path / "index.json"
    p.write_text(json.dumps(idx), encoding="utf-8")
    info = gui.history_output_info(str(p), "D:\\books\\中医\\伤寒论.pdf")
    assert info["output_name"] == "伤寒论"
    assert info["formats"] == ["md", "txt"]
    assert "formats" not in info["formats"]


def test_output_info_missing_index(tmp_path):
    info = gui.history_output_info(str(tmp_path / "none.json"), "D:\\x.pdf")
    assert info == {"formats": [], "output_name": "", "warning": "输出索引不可用"}


def test_output_info_broken_index(tmp_path):
    p = tmp_path / "index.json"
    p.write_text("not-json", encoding="utf-8")
    info = gui.history_output_info(str(p), "D:\\x.pdf")
    assert info["warning"] == "输出索引不可用"


# ── 只读查询层 ───────────────────────────────────────────
def test_read_ledger_page(ledger_db):
    rows, total = gui.history_read_ledger(ledger_db, page=1, page_size=2)
    assert len(rows) == 2 and total == 4
    # 默认按 updated_at 倒序
    assert rows[0]["title"] == "金匮要略.pdf"


def test_read_ledger_filter(ledger_db):
    rows, total = gui.history_read_ledger(ledger_db, query="本草", status="全部")
    assert total == 2
    rows, total = gui.history_read_ledger(ledger_db, query="", status="失败")
    assert total == 2


def test_read_ledger_logs(ledger_db):
    logs = gui.history_read_logs(ledger_db, 2)
    assert len(logs) == 1 and logs[0]["message"] == "识别超时"


def test_read_ledger_missing_db(tmp_path):
    with pytest.raises(FileNotFoundError):
        gui.history_read_ledger(str(tmp_path / "nope.db"))
