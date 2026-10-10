"""Real offline output generation, source ownership and cache regressions."""

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.database import Database
from core.output_identity import output_target
from main import run_output, run_workflow


@pytest.fixture
def books(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    sources = []
    for name in ("A", "B"):
        source = tmp_path / name / "book.pdf"
        source.parent.mkdir()
        source.write_bytes(b"pdf fixture")
        fid = db.add_file(str(source), total_pages=1)["id"]
        db.add_page(fid, 1)
        db.update_page_ocr(fid, 1, "done", text=f"Unique body of book {name}.", engine="pdf_text")
        sources.append((str(source), fid))
    with patch("core.generation.pipeline.load_struct_layers", return_value=[]), \
         patch("core.generation.pipeline.load_outline_cache", return_value=None):
        yield db, sources, str(tmp_path / "output")
    db.close()


def test_separate_batches_never_overwrite_and_rerun_hits_own_cache(books):
    db, sources, out = books
    results = [run_workflow(db, None, [source], out, stages=["output"], formats=["md", "txt"])[0]["output"]
               for source, _ in sources]
    assert results[0]["md"] != results[1]["md"]
    for (source, _), result, letter in zip(sources, results, "AB"):
        assert f"book {letter}." in Path(result["md"]).read_text(encoding="utf-8")
        assert f"book {letter}." in Path(result["txt"]).read_text(encoding="utf-8")
        _, cached = run_output(db, source, out, formats=["md", "txt"])
        assert cached["status"] == "skipped"
        assert cached["md"] == result["md"]


def test_same_batch_names_remain_stable_in_later_single_batch(books):
    db, sources, out = books
    results = run_workflow(db, None, [source for source, _ in sources], out,
                           stages=["output"], workers=2)
    assert len({result["output"]["md"] for result in results}) == 2
    for result in results:
        _, later = run_output(db, result["file"], out)
        assert later["status"] == "skipped"
        assert later["md"] == result["output"]["md"]


def test_legacy_unowned_output_is_preserved(books):
    db, sources, out = books
    old = Path(out) / "markdown" / "book.md"
    old.parent.mkdir(parents=True)
    old.write_text("Existing unrelated book", encoding="utf-8")
    db.mark_stage(sources[0][1], "output", "done")
    _, result = run_output(db, sources[0][0], out)
    assert result.get("status") != "skipped"
    assert Path(result["md"]) != old
    assert old.read_text(encoding="utf-8") == "Existing unrelated book"


def test_output_digest_and_changed_page_content_invalidate_cache(books):
    db, sources, out = books
    source, fid = sources[0]
    _, initial = run_output(db, source, out)
    path = Path(initial["md"])
    path.write_text("Other book overwritten externally", encoding="utf-8")
    _, repaired = run_output(db, source, out)
    assert repaired.get("status") != "skipped"
    assert "book A." in path.read_text(encoding="utf-8")
    db.update_page_ocr(fid, 1, "done", text="Updated page body", engine="pdf_text")
    _, updated = run_output(db, source, out)
    assert updated.get("status") != "skipped"
    assert "Updated page body" in path.read_text(encoding="utf-8")


def test_gui_reoutput_shares_cli_ownership(books):
    from gui import BatchOCRGUI
    db, sources, out = books
    _, initial = run_output(db, sources[0][0], out, formats=["md", "txt"])
    ui = SimpleNamespace(_append_log=lambda *args: None)
    ok, message = BatchOCRGUI._reoutput_one(ui, db, sources[1][1], sources[1][0],
                                           "book.pdf", out, {"md", "txt"})
    assert ok, message
    assert "book A." in Path(initial["md"]).read_text(encoding="utf-8")
    _, result = run_output(db, sources[1][0], out, formats=["md", "txt"])
    assert result["status"] == "skipped"
    assert "book B." in Path(result["md"]).read_text(encoding="utf-8")


def test_epub_is_staged_and_published_to_owned_name(books):
    db, sources, out = books

    def fake_pack(chapters, filename, output_dir, *args):
        path = Path(output_dir) / "epub" / f"{filename}.epub"
        path.parent.mkdir()
        path.write_bytes(chapters[0]["md"].encode("utf-8"))
        return str(path), {"pass": True, "message": "test stub"}

    with patch("core.generation.pipeline.pack_epub", side_effect=fake_pack):
        results = [run_output(db, source, out, formats=["md", "txt", "epub"])[1]
                   for source, _ in sources]
    assert results[0]["epub"] != results[1]["epub"]
    for result, letter in zip(results, "AB"):
        assert f"book {letter}." in Path(result["epub"]).read_text(encoding="utf-8")


def test_missing_selected_format_does_not_replace_previous_output(books):
    """EPUB 失败不得连坐 md——md 是新算出来的，识别成果不该被一个格式拖死。

    2026-10-10 行为变更：原先「所选格式缺任一个就整本 raise」，staging 临时
    目录随异常一起删除，识别完美的书交付 0 个文件。现逐格式独立落盘记账，
    失败的格式单独记账、其余照常交付。
    """
    db, sources, out = books
    _, initial = run_output(db, sources[0][0], out)
    original = Path(initial["md"]).read_bytes()
    with patch("core.generation.pipeline.pack_epub", return_value=(None, {"pass": False})):
        _, result = run_output(db, sources[0][0], out, force=True, formats=["md", "epub"])
    assert not result.get("error"), "md 已产出，整本不该被判失败"
    assert db.is_stage_done(sources[0][1], "output")
    assert result.get("md") and Path(result["md"]).read_bytes() == original
    assert not result.get("epub"), "epub 没产出就不能报成功"


def test_all_formats_failing_still_fails_the_book(books):
    """兜底：所有格式都没产出时仍必须判失败（不能交付 0 文件假 done）。"""
    db, sources, out = books
    with patch("core.generation.pipeline.pack_epub", return_value=(None, {"pass": False})):
        # 只选 epub：唯一格式失败 → 没有可交付内容
        _, result = run_output(db, sources[0][0], out, force=True, formats=["epub"])
    assert result.get("error")
    assert not db.is_stage_done(sources[0][1], "output")


def _reserve_source(args):
    output, source = args
    with output_target(output, source) as target:
        return str(target.path("md"))


def test_cross_process_name_reservation_is_unique(tmp_path):
    args = [(str(tmp_path / "output"), str(tmp_path / str(i) / "book.pdf")) for i in range(3)]
    with ProcessPoolExecutor(max_workers=3) as pool:
        paths = list(pool.map(_reserve_source, args))
    assert len(set(paths)) == 3
    assert list(map(_reserve_source, args)) == paths


def test_same_source_concurrent_generations_have_consistent_cache(books):
    db, sources, out = books
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: run_output(db, sources[0][0], out)[1], range(2)))
    assert results[0]["md"] == results[1]["md"]
    assert sum(result.get("status") == "skipped" for result in results) == 1
