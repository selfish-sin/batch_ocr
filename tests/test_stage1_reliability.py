"""Regression tests for Stage 1 reliability fixes."""

from __future__ import annotations

import ast
import errno
import pathlib
from unittest.mock import patch

import main
from core.database import Database
from core.generation.evidence import collect_candidate_lines, normalize_page_numbers
from core.generation.llm_structure import locate_title_in_pages, quality_gate
from core.ocr_router import assess_ocr_quality
from core.utils import atomic_write_text


def test_finalize_submission_resolves_completed_chunk_with_blank_pages(tmp_path):
    """云端块返回 99/100 页且缺页仅为 empty（空白页）时应收口 resolved，不永久卡 submitted。"""
    db = Database(str(tmp_path / "sub.db"))
    try:
        fid = db.add_file("C:/books/book.pdf", total_pages=3)["id"]
        db.record_submission({
            "idempotency_key": "k-partial-ok",
            "submission_id": "job-100",
            "file_id": fid,
            "engine": "unisound",
            "pages": [1, 2, 3],
            "status": "submitted",
            "billing_units": 1,
        })
        main._finalize_submission_records(db, {
            "submission_records": [{
                "ledger_key": "k-partial-ok",
                "submission_id": "job-100",
                "pages": [1, 2, 3],
            }],
            "pages": {1: "正文一", 2: "正文二"},
            "errors": {3: "empty: 云端未返回该页内容"},
        })
        rows = db.list_submissions(file_id=fid)
        assert rows[0]["status"] == "resolved"
    finally:
        db.close()


def test_finalize_submission_keeps_submitted_when_chunk_has_transient_error(tmp_path):
    """缺页原因是 timeout/network_error 或整块 0 返回时，必须保留 submitted 供下次恢复。"""
    db = Database(str(tmp_path / "sub2.db"))
    try:
        fid = db.add_file("C:/books/book.pdf", total_pages=3)["id"]
        db.record_submission({
            "idempotency_key": "k-timeout",
            "submission_id": "job-200",
            "file_id": fid,
            "engine": "mineru",
            "pages": [1, 2, 3],
            "status": "submitted",
            "billing_units": 1,
        })
        main._finalize_submission_records(db, {
            "submission_records": [{
                "ledger_key": "k-timeout",
                "submission_id": "job-200",
                "pages": [1, 2, 3],
            }],
            "pages": {1: "正文一"},
            "errors": {2: "timeout: poll timed out", 3: "timeout: poll timed out"},
        })
        rows = db.list_submissions(file_id=fid)
        assert rows[0]["status"] == "submitted"
    finally:
        db.close()


def test_quality_gate_allows_toc_dot_leaders_but_blocks_garbage():
    """目录页点引线 >60% 不应被误判 repeated_char:'.'；纯点线或非法重复仍须拦截。"""
    toc_page = "\n".join([
        "目 录",
        "第一章 绪论 ............................................................ 1",
        "第二章 存在与时间问题 .................................................. 15",
        "第三章 基础存在论的展开 ................................................ 48",
        "第四章 历史性与时间性 .................................................. 92",
    ])
    ok, reason = assess_ocr_quality(toc_page)
    assert ok, f"TOC page with dot leaders should pass, got: {reason}"

    pure_dots = "." * 200
    ok_dots, reason_dots = assess_ocr_quality(pure_dots)
    assert not ok_dots and reason_dots == "repeated_char:'.'"

    garbage_braces = "正文" + "}" * 200
    ok_braces, reason_braces = assess_ocr_quality(garbage_braces)
    assert not ok_braces and reason_braces == "repeated_char:'}'"

    dot_plus_garbage = "." * 120 + "a" * 30
    ok_dg, reason_dg = assess_ocr_quality(dot_plus_garbage)
    assert not ok_dg and reason_dg == "repeated_char:'a'"


def test_toc_pages_normalization_handles_unhashable_dict():
    """LLM 输出 toc_pages 混入 dict/bool/字符串页码时不得抛 TypeError: unhashable type: 'dict'。"""
    assert normalize_page_numbers([1, "2", 3.0, {"page": 4}, True, None, "bad"]) == {1, 2, 3}

    pages = [
        {"page_num": 1, "content": "目录\n第一章 绪论 ...... 2"},
        {"page_num": 2, "content": "第一章 绪论\n这里是正文内容。"},
        {"page_num": 3, "content": "第二章 方法\n这里是第二章正文。"},
    ]
    cands, _hits = collect_candidate_lines(pages, toc_pages=[1, {"bad": 1}, "1"])
    assert all(not c.startswith("1 |") for c in cands)

    loc = locate_title_in_pages("第一章 绪论", pages, skip_pages=[1, {"bad": 1}])
    assert loc is not None and loc[0] == 1

    gate = quality_gate(
        [{"title": "第一章 绪论", "level": 1, "page_hint": 2},
         {"title": "第二章 方法", "level": 1, "page_hint": 3}],
        {"toc_pages": [1, {"bad": 1}, "1"], "struct_hits": 2},
        pages,
    )
    assert gate["ok"] is True


def test_atomic_write_text_backup_and_failure_preserves_original(tmp_path):
    """原子写应先生成滚动备份；替换失败时保留原文件内容且不遗留 .tmp。"""
    target = tmp_path / ".env"
    bak = tmp_path / ".env.bak"
    target.write_text("OLD_KEY=123\n", encoding="utf-8")

    atomic_write_text(target, "OLD_KEY=456\n", backup_path=bak)
    assert target.read_text(encoding="utf-8") == "OLD_KEY=456\n"
    assert bak.read_text(encoding="utf-8") == "OLD_KEY=123\n"
    assert not list(tmp_path.glob(".*.tmp"))

    with patch("os.replace", side_effect=OSError("disk full")):
        try:
            atomic_write_text(target, "CORRUPTED\n")
            assert False, "expected OSError"
        except OSError:
            pass
    assert target.read_text(encoding="utf-8") == "OLD_KEY=456\n"
    assert not list(tmp_path.glob(".*.tmp"))


def test_safe_print_swallows_pipe_errno22():
    """Windows 管道异常抛出 [Errno 22] Invalid argument 时不得击穿工作线程。"""
    with patch("builtins.print", side_effect=OSError(errno.EINVAL, "Invalid argument")):
        main._safe_print("[STATUS] test", flush=True)


def test_main_has_no_raw_print_outside_safe_print():
    """main.py 不允许再出现绕过 _safe_print 的裸 print() 调用。"""
    src = pathlib.Path("main.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    safe_lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_safe_print":
            safe_lines = set(range(node.lineno, node.end_lineno + 1))
            break
    offenders = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "print"
        and node.lineno not in safe_lines
    ]
    assert offenders == [], f"Found bare print() in main.py at lines: {offenders}"


def test_save_chain_config_temp_path_does_not_pollute_output_logs(tmp_path):
    """非默认 config_path 保存配置时备份应落目标同级目录，绝不污染生产 output/logs/。"""
    from dataclasses import replace
    from core.ocr_chains import load_chain_config, save_chain_config

    prod_logs = pathlib.Path("output/logs")
    before = set(prod_logs.glob("config.backup_*.yaml")) if prod_logs.exists() else set()

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "ocr:\n"
        "  engines:\n"
        "    mineru:\n"
        "      fallback: true\n"
        "    fallback_order: [\"somark-ocr\", \"xiaomi-ocr\", \"rapid-ocr\"]\n"
        "    auto_dispatch:\n"
        "      lane_order: [\"mineru-ocr\"]\n"
        "      max_lanes: 2\n",
        encoding="utf-8",
    )
    loaded = load_chain_config(cfg_file)
    res = save_chain_config(replace(loaded, max_lanes=3), cfg_file)
    assert res.ok, res.message
    assert res.backup_path
    assert pathlib.Path(res.backup_path).parent.resolve() == tmp_path.resolve()

    after = set(prod_logs.glob("config.backup_*.yaml")) if prod_logs.exists() else set()
    assert after == before, f"Leaked backups into output/logs/: {after - before}"


def test_xiaomi_log_rotation_triggers_over_limit(tmp_path):
    """xiaomi_server.log 超阈值时应轮转为 .1，未超阈值则保持不动。"""
    from core.xiaomi_ocr_adapter import _rotate_log_if_needed

    log_path = tmp_path / "xiaomi_server.log"
    log_path.write_bytes(b"a" * 50)
    _rotate_log_if_needed(log_path, max_bytes=100)
    assert log_path.exists()
    assert not (tmp_path / "xiaomi_server.log.1").exists()

    log_path.write_bytes(b"b" * 120)
    _rotate_log_if_needed(log_path, max_bytes=100)
    assert not log_path.exists()
    assert (tmp_path / "xiaomi_server.log.1").read_bytes() == b"b" * 120


def test_card_probe_plan_supports_teleocr_parse():
    """TeleOCR-Parse 内置卡必须映射到 teleocr 探针，不能落入 unknown。"""
    import gui

    kind, endpoint, note = gui.card_probe_plan({
        "id": "teleocr-parse",
        "type": "visual",
        "base_url": "https://api-maas.teleai.com.cn/aipaas",
        "extra": {"api_protocol": "doc_async"},
    })
    assert kind == "teleocr"
    assert "teleai.com.cn" in endpoint
    assert "文档级" in note
