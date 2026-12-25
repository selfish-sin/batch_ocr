"""Persistent source ownership and verified output caching for CLI and GUI."""

import hashlib
import json
import logging
import os
import shutil
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

logger = logging.getLogger(__name__)


_FORMATS = {"md": "markdown", "txt": "txt", "epub": "epub"}
# 成品统一收在 <output>/books/ 下（2026-10-31）：根目录只剩 assets/、状态目录与日志，
# 交付物一眼可见。旧布局 <output>/{markdown,txt,epub} 由 migrate_legacy_layout 迁移。
BOOKS_DIR = "books"
_PAGE_FIELDS = ("page_num", "ocr_status", "ocr_text", "ocr_md_text",
                "ocr_words_json", "ocr_engine", "error_msg")


def books_dir(output_dir: str | Path) -> Path:
    return Path(output_dir) / BOOKS_DIR


def format_dir(output_dir: str | Path, fmt: str) -> Path:
    """某格式成品的目录：<output>/books/{markdown,txt,epub}。"""
    return books_dir(output_dir) / _FORMATS[fmt]


def book_path(output_dir: str | Path, stem: str, fmt: str) -> Path:
    return format_dir(output_dir, fmt) / f"{stem}.{fmt}"


def _move_merge(src: Path, dst: Path) -> int:
    """可恢复式搬移：逐项合并，同名目标一律跳过（绝不覆盖已有成品）。"""
    if src.is_dir():
        dst.mkdir(parents=True, exist_ok=True)
        moved = sum(_move_merge(child, dst / child.name) for child in list(src.iterdir()))
        try:
            src.rmdir()
        except OSError:
            logger.warning("旧输出目录非空，保留待人工处理: %s", src)
        return moved
    if dst.exists():
        logger.warning("迁移跳过同名项（不覆盖）: %s", dst)
        return 0
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    return 1


_MIGRATED_ROOTS: set[str] = set()
_MIGRATED_ROOTS_LOCK = threading.Lock()


def migrate_legacy_layout(output_dir: str | Path) -> int:
    """旧布局 <output>/{markdown,txt,epub} → <output>/books/…（幂等）。

    返回搬移的条目数。同名目标不覆盖（占名机制会另取名，旧文件留着可查）；
    同一进程内每个根只扫一次——GUI 每次输出都会过 output_target，不必重复扫盘。
    """
    root = Path(output_dir)
    key = os.path.normcase(str(root))
    with _MIGRATED_ROOTS_LOCK:
        if key in _MIGRATED_ROOTS:
            return 0
        _MIGRATED_ROOTS.add(key)
    if not root.is_dir():
        return 0
    moved = 0
    for dirname in _FORMATS.values():
        old = root / dirname
        if old.is_dir():
            moved += _move_merge(old, root / BOOKS_DIR / dirname)
    if moved:
        logger.info("输出目录迁移到 %s/：%d 项（旧布局 %s/{markdown,txt,epub}）",
                    BOOKS_DIR, moved, root.name)
    return moved

# 输出规则版本：**改动会影响成品内容时 +1**（清洗规则、渲染模板、分章与守恒口径等）。
# 进指纹参与缓存判定——否则页文本没变、指纹照样命中，「从缓存重输出」交给用户的
# 还是旧规则产出的旧成品，修了清洗也到不了已有书（2026-10-10 表格修复实测：
# 重输出 820/824 直接报「已跳过（之前已完成）」，磁盘上仍是 &lt;fcel&gt; 乱码）。
# 1: 初版（10-07 指纹缓存）
# 2: 云端 HTML 表格与本地 <fcel> 表格方言统一转 markdown 表格（2026-10-10）
# 3: 图片交付——R3 保留自有 images/<sha> 引用（清掉的是残留死链），
#    MD 随附 images/ 目录、EPUB 内嵌 OEBPS/Images（2026-10-10）
# 4: EPUB 自动封面（无封面图时按书名生成并进 OEBPS/Images/cover.jpg）
#    + 书名归一（dc:title 用清洗/LLM 书名）——旧成品既没封面也是脏书名，
#    不 +1 会一直「已跳过」拿不到新成品（2026-10-31）
# 5: EPUB 元数据补出版社/年份（版权页抽取，core.generation.metadata）
# 6: 公式全链路（解析层产 $..$、清洗层不再销毁公式、EPUB 转 MathML，坑点 86）
#    + R12 单遍转义落单尖括号（幂等，坑点 87 同批）——旧成品公式是残骸，
#    不 +1 已有书重输出仍报「已跳过」（2026-11-30）
# 7: MathML 合法化——`\mathop{…}\limits` 曾产出空 <munderover/> 与 <mo><mrow>，
#    epubcheck 报 RSC-005（坑点 86 补）——存量 EPUB 需重出，不 +1 会一直「已跳过」（2026-12-01）
# 8: MD 清洗范式改口径——R14 圈码回退（[^N] → ①）、R15 页眉页脚、R16 超长行、
#    目录条目上限 500（2026-12-10）。旧成品里仍是字面 [^1] 与 5 万字符长行。
# 9: 锚点后补空行（否则 CommonMark 把标题吞进 HTML 块）+ front matter 省略空串字段
#    （空 dc:publisher 触发 EPUBCheck RSC-005）——2026-12-26，MD 转 EPUB（Pandoc）前置。
# 10: 清洗层前移 OCR 垃圾清理（$\underset{\cdot}$、$\n$、带过期签名的云端临时图链接）
OUTPUT_RULES_VERSION = 10


def _open_lock_handle(path: Path):
    """打开锁文件，对 Windows 上瞬时的共享冲突重试。

    `Path.open("a+b")` 在 Windows 上会偶发 `PermissionError(EACCES)`——同一目录下
    多个线程/进程几乎同时 open/close 同一个锁文件时，CRT 会把短暂的共享冲突报成
    EACCES（实测 `tests/test_output_identity.py` 的 workers=2 用例必现：另一个
    线程刚关掉 `index.lock`，这次 open 就失败，隔 50ms 再来就正常）。
    不重试的后果是整本书的成品归属查询直接异常 → 该本没有 output 结果。
    """
    deadline = time.monotonic() + 10
    while True:
        try:
            return path.open("a+b")
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _init_lock_marker(handle) -> None:
    """确保锁文件至少 1 字节（msvcrt.locking 需要可锁区间）。

    Windows 上 `write`/`flush` 与 `open` 一样会偶发共享冲突 EACCES（实测
    `test_same_batch_names_remain_stable_in_later_single_batch` 在基线代码上
    约 1/24 次复现，栈停在 `handle.flush()`）。只重试 open 不够，这里补同样
    的短重试；已有内容就直接返回，不覆盖其他进程写的字节。
    """
    deadline = time.monotonic() + 10
    while True:
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell():
                return
            handle.write(b"0")
            handle.flush()
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """OS locks also serialize threads and release automatically on process exit."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _open_lock_handle(path) as handle:
        _init_lock_marker(handle)
        if os.name == "nt":
            import msvcrt
            deadline = time.monotonic() + 600
            while True:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"输出锁等待超时: {path}")
                    time.sleep(0.05)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".output-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class OutputTarget:
    """Used under output_target's per-source lock throughout a generation."""

    def __init__(self, output_dir: str, source: str, preferred: str) -> None:
        self.root = Path(output_dir)
        self.source = os.path.normcase(str(Path(source).resolve()))
        self.meta_dir = self.root / ".output-ownership"
        self.index_path = self.meta_dir / "index.json"
        with _file_lock(self.meta_dir / "index.lock"):
            index = self._read_index()
            entry = index.get(self.source)
            if entry is None:
                if not preferred or Path(preferred).name != preferred or preferred in {".", ".."}:
                    raise ValueError(f"无效输出名称: {preferred}")
                occupied = {item["stem"].casefold() for item in index.values()}
                digest = hashlib.sha256(self.source.encode("utf-8")).hexdigest()[:12]
                stem, attempt = preferred, 0
                while stem.casefold() in occupied or any(self._path(stem, fmt).exists() for fmt in _FORMATS):
                    attempt += 1
                    stem = f"{preferred}_{digest}" + (f"_{attempt}" if attempt > 1 else "")
                entry = {"stem": stem, "formats": {}}
                index[self.source] = entry
                self._write_index(index)
            self.stem = entry["stem"]

    def _read_index(self) -> dict:
        if not self.index_path.exists():
            return {}
        # Invalid ownership data is a visible error, never permission to overwrite.
        data = json.loads(self.index_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("输出归属索引损坏")
        return data

    def _write_index(self, index: dict) -> None:
        _atomic_write(self.index_path, json.dumps(index, ensure_ascii=False, indent=2).encode("utf-8"))

    def _path(self, stem: str, fmt: str) -> Path:
        return book_path(self.root, stem, fmt)

    def path(self, fmt: str) -> Path:
        return self._path(self.stem, fmt)

    @staticmethod
    def fingerprint(pages: list[dict[str, Any]]) -> str:
        payload = {"rules": OUTPUT_RULES_VERSION,
                   "pages": [{key: page.get(key) for key in _PAGE_FIELDS}
                             for page in sorted(pages, key=lambda p: p.get("page_num", 0))]}
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

    def cached(self, pages: list[dict[str, Any]], formats: list[str]) -> bool:
        fingerprint = self.fingerprint(pages)
        with _file_lock(self.meta_dir / "index.lock"):
            source_entry = self._read_index().get(self.source)
            if not isinstance(source_entry, dict):
                return False
            entries = source_entry.get("formats") or {}
            for fmt in formats:
                record, path = entries.get(fmt), self.path(fmt)
                if not record or record["fingerprint"] != fingerprint or not path.is_file():
                    return False
                if hashlib.sha256(path.read_bytes()).hexdigest() != record["sha256"]:
                    return False
        return True

    def generate(self, pages: list[dict[str, Any]], formats: list[str],
                 options: Any, progress_cb: Any = None) -> dict:
        from core.generation.pipeline import generate
        # 生成先在 staging 临时目录跑，失败一趟不能污染已交付的书。
        with tempfile.TemporaryDirectory(dir=self.meta_dir, prefix="render-") as staging:
            title = Path(options.file_path).stem if options.file_path else self.stem
            result = generate(staging, title, pages, options, progress_cb,
                              images_dir=str(self.root / "assets" / "images"))
            if not (result.get("report") or {}).get("chapters"):
                raise RuntimeError("v2 无有效内容（所有页均空白/被排除），不产出空壳输出")
            # 逐格式独立落盘 + 独立记账：一个格式失败不得连坐其余已算好的格式——
            # 原先缺任一格式就 raise，staging 目录随临时目录一起删除，识别完美的
            # 书交付 0 个文件（2026-10-10 排查）。
            content = {}
            failed = {}
            for fmt in formats:
                value = result.get(fmt)
                if not value:
                    failed[fmt] = "所选格式未产出"
                    continue
                try:
                    content[fmt] = value.encode("utf-8")
                except Exception as exc:
                    logger.warning("格式 %s 取内容失败: %s", fmt, exc)
                    failed[fmt] = str(exc)
            if not content:
                raise RuntimeError(
                    "所选格式全部产出失败: " + "; ".join(f"{k}: {v}" for k, v in failed.items()))
            with _file_lock(self.meta_dir / "index.lock"):
                index = self._read_index()
                entry = index[self.source]
                for fmt, data in content.items():
                    _atomic_write(self.path(fmt), data)
                    entry["formats"][fmt] = {"fingerprint": self.fingerprint(pages),
                                             "sha256": hashlib.sha256(data).hexdigest()}
                self._write_index(index)
            if "md" in content:
                # MD 里的 `![](images/<sha>.jpg)` 要能点开：把引用到的图片从资产目录
                # （<out>/assets/images/，名字就是内容哈希，全部书共用一个目录不会撞名）
                # 复制到 md 同级 images/ 下。
                self._copy_md_images(content["md"].decode("utf-8", "replace"))
            out = {**result, **{fmt: str(self.path(fmt)) for fmt in content}}
            if failed:
                out["failed_formats"] = failed
            return out

    def _copy_md_images(self, md: str) -> None:
        from core.text_utils import own_image_names
        src_dir = self.root / "assets" / "images"
        names = own_image_names(md)
        if not names or not src_dir.is_dir():
            return
        dst_dir = format_dir(self.root, "md")
        copied = 0
        for name in names:
            src, dst = src_dir / Path(name).name, dst_dir / Path(name)
            if not src.is_file() or dst.is_file():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            copied += 1
        if copied:
            logger.info("MD 图片随附 %d 张 → %s", copied, dst_dir / "images")


@contextmanager
def output_target(output_dir: str, source: str, preferred: str | None = None) -> Iterator[OutputTarget]:
    migrate_legacy_layout(output_dir)
    identity = os.path.normcase(str(Path(source).resolve()))
    lock_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    with _file_lock(Path(output_dir) / ".output-ownership" / f"{lock_id}.lock"):
        yield OutputTarget(output_dir, source, preferred or Path(source).stem)
