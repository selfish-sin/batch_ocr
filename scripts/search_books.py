"""成品全文检索（本地 FTS5 索引，零额外依赖、零网络）。

项目从「出书」到「用书」的最小一步：385 本 md 建一张 trigram 索引，
按关键词直接定位到书 + 章节 + 上下文，不用打开文件一个个翻。

用法::

    python scripts\\search_books.py --reindex          # 重建索引（默认自动建）
    python scripts\\search_books.py 阳明病              # 检索（3 字以上走 FTS5）
    python scripts\\search_books.py 中医 --limit 10     # 2 字词自动回退 LIKE
    python scripts\\search_books.py --stats             # 看索引状态

设计取舍：
- 索引落 ``<output>/.search/index.db``，与业务库完全分开（只读成品，不碰 DB）。
- FTS5 ``trigram`` 对中文子串友好（≥3 字）；2 字词退回 ``LIKE``——个人自用
  几百本书，全表扫也就一两秒，不值得为短词引入分词器。
- 章节按 md 的 ``## `` / ``### `` 标题切（``# 书名`` 不算章节）；
  没有子标题的整本算一章。
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = ROOT / "output"
# 只按二级/三级标题切章：一级 `# 书名` 是书标题，不能把前言切成「书名」章。
_HEADING = re.compile(r"^#{2,3}\s+(.+?)\s*$")
_CONTEXT = 28


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS seg USING fts5("
        "book, chapter, body, tokenize='trigram')")
    return con


def split_sections(text: str) -> list[tuple[str, str]]:
    """按 md 标题切章节，返回 [(章节名, 正文)]。

    首个标题之前的内容归到「（前言）」；没有任何标题时整本一章。
    """
    sections: list[tuple[str, str]] = []
    title = "（前言）"
    buf: list[str] = []
    for line in text.splitlines():
        match = _HEADING.match(line.strip())
        if match:
            if any(x.strip() for x in buf):
                sections.append((title, "\n".join(buf)))
            title = match.group(1).strip()
            buf = []
        else:
            buf.append(line)
    if any(x.strip() for x in buf):
        sections.append((title, "\n".join(buf)))
    return sections or [("（正文）", text)]


def reindex(output_dir: Path) -> tuple[int, int]:
    """重建索引，返回 (书数, 段数)。"""
    md_dir = output_dir / "books" / "markdown"
    if not md_dir.is_dir():
        return 0, 0
    con = _connect(output_dir / ".search" / "index.db")
    try:
        con.execute("DELETE FROM seg")
        books = segs = 0
        for path in sorted(md_dir.glob("*.md")):
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            books += 1
            for chapter, body in split_sections(text):
                con.execute(
                    "INSERT INTO seg(book, chapter, body) VALUES(?,?,?)",
                    (path.stem, chapter, body))
                segs += 1
        con.commit()
        return books, segs
    finally:
        con.close()


def _snippet(body: str, keyword: str, context: int = _CONTEXT) -> str:
    flat = re.sub(r"\s+", " ", body).strip()
    pos = flat.find(keyword)
    if pos < 0:
        return flat[: context * 2] + ("…" if len(flat) > context * 2 else "")
    start = max(0, pos - context)
    end = min(len(flat), pos + len(keyword) + context)
    return ("…" if start else "") + flat[start:end] + ("…" if end < len(flat) else "")


def search(output_dir: Path, keyword: str, limit: int = 20) -> list[dict]:
    """检索，返回 [{book, chapter, snippet}]。

    ≥3 字走 FTS5 trigram；<3 字回退 LIKE（trigram 建不出这么短的窗口）。
    """
    keyword = (keyword or "").strip()
    if not keyword:
        return []
    db_path = output_dir / ".search" / "index.db"
    if not db_path.is_file():
        reindex(output_dir)
    if not db_path.is_file():
        return []
    con = _connect(db_path)
    try:
        rows = []
        if len(keyword) >= 3:
            try:
                query = '"' + keyword.replace('"', '""') + '"'
                rows = con.execute(
                    "SELECT book, chapter, body FROM seg WHERE seg MATCH ? LIMIT ?",
                    (query, limit)).fetchall()
            except sqlite3.Error:
                rows = []
        if not rows:          # 短词或 FTS 语法失败：LIKE 兜底
            rows = con.execute(
                "SELECT book, chapter, body FROM seg WHERE body LIKE ? LIMIT ?",
                (f"%{keyword}%", limit)).fetchall()
        return [{"book": book, "chapter": chapter,
                 "snippet": _snippet(body, keyword)}
                for book, chapter, body in rows]
    finally:
        con.close()


def stats(output_dir: Path) -> dict:
    db_path = output_dir / ".search" / "index.db"
    if not db_path.is_file():
        return {"indexed": False, "books": 0, "segments": 0}
    con = _connect(db_path)
    try:
        segments = con.execute("SELECT COUNT(*) FROM seg").fetchone()[0]
        books = con.execute("SELECT COUNT(DISTINCT book) FROM seg").fetchone()[0]
        return {"indexed": True, "books": books, "segments": segments}
    finally:
        con.close()


def main(argv: list[str] | None = None) -> int:
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="成品全文检索（本地 FTS5，零网络）")
    ap.add_argument("query", nargs="?", help="关键词（≥3 字走索引，2 字自动回退）")
    ap.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    ap.add_argument("--reindex", action="store_true", help="重建索引")
    ap.add_argument("--stats", action="store_true", help="只看索引状态")
    ap.add_argument("--limit", type=int, default=20)
    args = ap.parse_args(argv)

    if args.reindex:
        books, segs = reindex(args.output_dir)
        print(f"索引已重建：{books} 本 / {segs} 段 -> "
              f"{args.output_dir / '.search' / 'index.db'}")
        return 0

    if args.stats or not args.query:
        info = stats(args.output_dir)
        if not info["indexed"]:
            print("尚未建索引：先跑 --reindex")
        else:
            print(f"索引：{info['books']} 本 / {info['segments']} 段")
        return 0

    hits = search(args.output_dir, args.query, args.limit)
    if not hits:
        print(f"没有找到「{args.query}」（若刚加书，先 --reindex）")
        return 0
    print(f"「{args.query}」命中 {len(hits)} 段：")
    for hit in hits:
        print(f"\n{hit['book']} — {hit['chapter']}")
        print(f"  {hit['snippet']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
