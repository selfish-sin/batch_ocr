"""处理历史页台账：纯函数数据契约与只读查询测试。

数据来自 output/batch_ocr.db 的 files 表；本测试只用临时库，绝不碰真实库。
"""
import csv
import io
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


def test_output_info_book_not_found(tmp_path):
    """索引可用但书中没有产出记录 → 明确「未找到产出记录」，不能误报索引不可用。"""
    p = tmp_path / "index.json"
    p.write_text(json.dumps({"D:\\other.pdf": {"stem": "other"}}), encoding="utf-8")
    info = gui.history_output_info(str(p), "D:\\books\\中医\\伤寒论.pdf")
    assert info["warning"] == "未找到产出记录"


def test_output_paths_use_full_subdir_name():
    """回归：md 的子目录是 books/markdown，不是 books/md（曾导致打开目录失效）。"""
    md = gui.history_output_paths("D:\\out", "伤寒论", ["md", "txt"])
    assert md[0] == os.path.join("D:\\out", "books", "markdown", "伤寒论.md")
    epub = gui.history_output_paths("D:\\out", "伤寒论", ["epub"])
    assert epub[0] == os.path.join("D:\\out", "books", "epub", "伤寒论.epub")
    txt = gui.history_output_paths("D:\\out", "伤寒论", ["txt"])
    assert txt[0] == os.path.join("D:\\out", "books", "txt", "伤寒论.txt")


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
    rows, matched, total_all = gui.history_read_ledger(ledger_db, page=1, page_size=2)
    assert len(rows) == 2 and matched == 4 and total_all == 4
    # 默认按 updated_at 倒序
    assert rows[0]["title"] == "金匮要略.pdf"


def test_read_ledger_filter(ledger_db):
    rows, matched, total_all = gui.history_read_ledger(
        ledger_db, query="本草", status="全部")
    assert matched == 2 and total_all == 4
    rows, matched, total_all = gui.history_read_ledger(
        ledger_db, query="", status="失败")
    assert matched == 2 and total_all == 4


def test_read_ledger_hit_vs_total(ledger_db):
    """「命中 X / 共 Y」：X=筛选命中，Y=全库总数，不能把当前页行数当 X。"""
    rows, matched, total_all = gui.history_read_ledger(
        ledger_db, query="伤寒", status="全部", page=1, page_size=1)
    assert matched == 1 and total_all == 4


def test_read_ledger_logs(ledger_db):
    logs = gui.history_read_logs(ledger_db, 2)
    assert len(logs) == 1 and logs[0]["message"] == "识别超时"


def test_read_ledger_missing_db(tmp_path):
    with pytest.raises(FileNotFoundError):
        gui.history_read_ledger(str(tmp_path / "nope.db"))


def test_state_labels_chinese():
    assert gui._history_state_label("done") == "完成"
    assert gui._history_state_label("error") == "失败"
    assert gui._history_state_label("—") == "—"
    assert gui._history_state_label("识别 + 生成") == "识别 + 生成"


# ── CSV 导出（只读全量行 + 契约）─────────────────────────
def test_export_header_nine_columns():
    assert len(gui.HISTORY_EXPORT_HEADER) == 9
    assert gui.HISTORY_EXPORT_HEADER[0] == "书名"
    assert gui.HISTORY_EXPORT_HEADER[-1] == "失败原因"


def test_export_row_keeps_full_reason(tmp_path):
    long_reason = "云端解析失败：" + "细节" * 60
    row = gui.history_export_row(
        _file_row(error_msg=long_reason), str(tmp_path),
        str(tmp_path / "none-index.json"))
    assert row[8] == long_reason
    assert len(row) == len(gui.HISTORY_EXPORT_HEADER)
    assert row[0] == "伤寒论.pdf"
    assert row[1] == "D:\\books\\中医\\伤寒论.pdf"
    assert row[2] == ""              # 索引缺失 → 产出列留空，不能编路径
    assert row[3:5] == ["完成", "完成"]


def test_export_row_resolves_output_from_ownership_index(tmp_path):
    src = "D:\\books\\中医\\伤寒论.pdf"
    index = tmp_path / ".output-ownership" / "index.json"
    index.parent.mkdir(parents=True)
    index.write_text(json.dumps({src: {"stem": "伤寒论",
                                       "formats": {"md": {}, "txt": {}}}}),
                     encoding="utf-8")
    md = tmp_path / "books" / "markdown" / "伤寒论.md"
    md.parent.mkdir(parents=True)
    md.write_text("正文", encoding="utf-8")
    row = gui.history_export_row(
        _file_row(), str(tmp_path), str(index))
    assert row[2] == str(md)


def test_export_row_legacy_uses_stored_fields(tmp_path):
    entry = gui.history_legacy_rows([{
        "time": "2026-11-10 12:00:00", "input": "D:\\books\\旧书.pdf",
        "status": "完成"}])[0]
    row = gui.history_export_row(entry, str(tmp_path), str(tmp_path / "no.json"))
    assert row[0] == "旧书.pdf"
    assert row[5] == "—" and row[6] == "旧批次"
    assert row[8] == "完成"
    assert row[2] == ""


def test_export_csv_escapes_and_uses_crlf():
    text = gui.history_export_csv_text([
        ["书,甲.pdf", "D:\\a\"b\\书.pdf", "带\n换行", "", None],
    ])
    assert "\r\n" in text and text.count("\r\n") == 2
    parsed = list(csv.reader(io.StringIO(text)))
    assert parsed[0] == list(gui.HISTORY_EXPORT_HEADER)
    assert parsed[1][0] == "书,甲.pdf"
    assert parsed[1][1] == 'D:\\a"b\\书.pdf'
    assert parsed[1][2] == "带\n换行"
    assert parsed[1][3:] == ["", ""]


def test_export_csv_empty_has_header_only():
    parsed = list(csv.reader(io.StringIO(gui.history_export_csv_text([]))))
    assert parsed == [list(gui.HISTORY_EXPORT_HEADER)]


def test_export_csv_bom_when_written(tmp_path):
    """与生产写法一致：newline='' 时只应有单层 CRLF，不能出现 \\r\\r\\n。"""
    path = tmp_path / "books.csv"
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        fh.write(gui.history_export_csv_text([]))
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\r\n" not in raw
    assert raw.endswith(b"\r\n")


def test_export_row_full_reason_from_db(ledger_db, tmp_path):
    """从库里读出的长失败原因不能被 60 字截断，必须原样进 CSV。"""
    long_reason = "长" * 120
    con = sqlite3.connect(ledger_db)
    con.execute("UPDATE files SET error_msg=? WHERE filename='金匮要略.pdf'",
                (long_reason,))
    con.commit()
    con.close()
    rows = gui.history_read_export_rows(ledger_db, status="失败")
    target = next(r for r in rows if r["filename"] == "金匮要略.pdf")
    record = gui.history_export_row(target, str(tmp_path), str(tmp_path / "no.json"))
    assert record[8] == long_reason


def test_export_rows_share_page_filter(ledger_db):
    """导出与页面用同一个 WHERE：全量命中行必须与台账命中行完全一致。"""
    for status in ("全部", "失败", "待处理", "完成"):
        page_rows, matched, _ = gui.history_read_ledger(
            ledger_db, status=status, page_size=100)
        export_rows = gui.history_read_export_rows(ledger_db, status=status)
        assert len(export_rows) == matched
        assert {r["path"] for r in export_rows} == {
            r["source_path"] for r in page_rows}
    rows = gui.history_read_export_rows(ledger_db, query="本草", status="全部")
    assert len(rows) == 2


def test_export_rows_read_only_connection(ledger_db, monkeypatch):
    calls = []
    original = gui.sqlite3.connect

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(gui.sqlite3, "connect", spy)
    assert len(gui.history_read_export_rows(ledger_db)) == 4
    assert calls and calls[0][1].get("uri") is True
    assert "mode=ro" in calls[0][0][0]


def test_export_rows_missing_db(tmp_path):
    with pytest.raises(FileNotFoundError):
        gui.history_read_export_rows(str(tmp_path / "nope.db"))
