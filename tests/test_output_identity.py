"""Real offline output generation, source ownership and cache regressions."""

import base64
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.database import Database
from core.output_identity import _file_lock, output_target
from main import run_output, run_workflow

# 1×1 透明 GIF：交付测试要真图字节（epubcheck 会校验图片文件本身，坏图 PKG-021）
TINY_GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")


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


def test_file_lock_retries_transient_open_error(tmp_path, monkeypatch):
    """Windows 上并发 open/close 锁文件会偶发 EACCES：必须短重试，不能直接炸。

    实测 workers=2 出书时，另一个线程刚关掉 `index.lock`，这次 `open("a+b")`
    就抛 PermissionError，整本拿不到 output。锁等待本身有重试，打开文件却没有。
    """
    real_open = Path.open
    calls = {"n": 0}

    def flaky(self, *args, **kwargs):
        if self.name.endswith(".lock") and calls["n"] == 0:
            calls["n"] += 1
            raise PermissionError(13, "Permission denied", str(self))
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", flaky)
    lock_path = tmp_path / ".output-ownership" / "index.lock"
    with _file_lock(lock_path):
        pass
    assert calls["n"] == 1
    assert lock_path.exists()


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
    """旧布局的同名成品不被覆盖：迁移到 books/ 后仍原样保留，新输出另取名。"""
    db, sources, out = books
    old = Path(out) / "markdown" / "book.md"
    old.parent.mkdir(parents=True)
    old.write_text("Existing unrelated book", encoding="utf-8")
    db.mark_stage(sources[0][1], "output", "done")
    _, result = run_output(db, sources[0][0], out)
    assert result.get("status") != "skipped"
    migrated = Path(out) / "books" / "markdown" / "book.md"
    assert Path(result["md"]) != migrated
    assert migrated.read_text(encoding="utf-8") == "Existing unrelated book"
    assert not old.exists(), "旧布局目录应已迁空"


def test_books_layout_groups_deliverables(books):
    """成品统一落在 <out>/books/{markdown,txt,epub}/，根目录不再有散落格式目录。"""
    db, sources, out = books
    _, result = run_output(db, sources[0][0], out, formats=["md", "txt"])
    for fmt, path in (("md", result["md"]), ("txt", result["txt"])):
        assert Path(path).parent == Path(out) / "books" / {"md": "markdown",
                                                           "txt": "txt"}[fmt]
    assert not (Path(out) / "markdown").exists()
    assert not (Path(out) / "txt").exists()


def test_migrate_legacy_layout_merges_and_keeps_conflicts(tmp_path):
    from core.output_identity import migrate_legacy_layout

    out = Path(tmp_path)
    legacy_md = out / "markdown"
    legacy_md.mkdir(parents=True)
    (legacy_md / "a.md").write_text("old a", encoding="utf-8")
    (legacy_md / "images").mkdir()
    (legacy_md / "images" / "sha.jpg").write_bytes(b"jpg")
    # 目标处已有同名成品 → 迁移必须跳过、不覆盖
    (out / "books" / "markdown").mkdir(parents=True)
    (out / "books" / "markdown" / "a.md").write_text("new a", encoding="utf-8")

    migrate_legacy_layout(out)

    assert (out / "books" / "markdown" / "a.md").read_text(encoding="utf-8") == "new a"
    assert (out / "books" / "markdown" / "images" / "sha.jpg").read_bytes() == b"jpg"
    assert (legacy_md / "a.md").is_file(), "同名冲突项留在旧目录待人工判断"
    assert migrate_legacy_layout(out) == 0, "同进程内重复调用应为空操作"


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


def test_md_output_ships_images_sidecar_and_prunes_dead_refs(books):
    """MD 交付：引用到的图随书复制到 md 同级 images/，指向不存在文件的引用被删掉。

    图片资产库是**共享内容寻址**的 `<out>/assets/images/<sha>.<ext>`（所有书一份，
    不按 fid 分目录）——交付层不必知道 fid 就能取图，续跑/重输出同理。
    """
    import zipfile

    db, sources, out = books
    source, fid = sources[0]
    sha = "c" * 64
    assets = Path(out) / "assets" / "images"
    assets.mkdir(parents=True)
    (assets / f"{sha}.gif").write_bytes(TINY_GIF)
    missing = "d" * 64
    db.update_page_ocr(
        fid, 1, "done", engine="mineru",
        text="正文",
        md_text=(f"正文段落。\n\n![](images/{sha}.gif)\n\n图 1-1 示意图\n\n"
                 f"![](images/{missing}.gif)"),
    )
    _, result = run_output(db, source, out, formats=["md", "epub"])

    md_path = Path(result["md"])
    md = md_path.read_text(encoding="utf-8")
    assert f"![](images/{sha}.gif)" in md
    assert missing not in md, "资产目录里没有的图不能留在成品里当死链"
    sidecar = md_path.parent / "images" / f"{sha}.gif"
    assert sidecar.read_bytes() == TINY_GIF

    with zipfile.ZipFile(result["epub"]) as zf:
        names = set(zf.namelist())
        assert f"OEBPS/Images/{sha}.gif" in names
        assert zf.read(f"OEBPS/Images/{sha}.gif") == TINY_GIF
        opf = zf.read("OEBPS/content.opf").decode("utf-8")
        assert f'Images/{sha}.gif' in opf, "内嵌图必须进 manifest，否则 epubcheck 报未声明资源"
        text = "".join(
            zf.read(n).decode("utf-8", "replace")
            for n in names if n.startswith("OEBPS/Text/"))
        assert f"../Images/{sha}.gif" in text, "章内引用要指向 EPUB 内相对路径"
        assert missing not in text

    # 内嵌图必须过 epubcheck 硬验收：manifest 漏声明会让它 RSC-007 直接判失败
    from core.epub_validator import validate_epub
    ok, message = validate_epub(result["epub"])
    assert ok, f"内嵌图片的 EPUB 未过 epubcheck: {message}"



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

    def fake_pack(chapters, filename, output_dir, *args, **kwargs):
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


def test_fingerprint_carries_output_rules_version(books):
    """清洗/渲染规则版本必须参与指纹，改了规则就得让缓存失效。

    2026-10-10 实测：表格清洗规则修好了，重输出 820/824 却直接报
    「已跳过（之前已完成）」——页文本没变、指纹照样命中，磁盘上留给用户的
    还是旧规则产出的 `&lt;fcel&gt;` 乱码。规则变更必须体现在指纹里。
    """
    from core import output_identity as oi

    pages = [{"page_num": 1, "ocr_status": "done", "ocr_text": "正文", "ocr_md_text": "正文"}]
    base = oi.OutputTarget.fingerprint(pages)
    assert oi.OutputTarget.fingerprint(list(reversed(pages))) == base, "页序不影响指纹"
    with patch.object(oi, "OUTPUT_RULES_VERSION", oi.OUTPUT_RULES_VERSION + 1):
        assert oi.OutputTarget.fingerprint(pages) != base, "规则版本变了指纹必须变"


def test_rules_version_changes_invalidate_cache(books):
    """规则版本一变，即便页文本与成品都没动，也不得命中缓存。"""
    from core import output_identity as oi

    db, sources, out = books
    source, fid = sources[0]
    first = run_output(db, source, out, force=True)[1]
    assert first.get("md")
    assert run_output(db, source, out)[1].get("status") == "skipped", "同规则下应命中缓存"
    with patch.object(oi, "OUTPUT_RULES_VERSION", oi.OUTPUT_RULES_VERSION + 1):
        assert run_output(db, source, out)[1].get("status") != "skipped", "换规则必须重生成"
