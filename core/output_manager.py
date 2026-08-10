"""
输出管理模块
负责：Markdown 输出（连续内容 + 结构书签 TOC）与共享页面收集。

书签规则：
- 用章节标题做大纲，不用「第 N 页」
- 页锚点 <a id="pN"> 仅内部定位，不出现在书签名
- 标题/大纲只在文档级 structure_document_markdown 处理一次，避免多处互相覆盖

页面收集不变量（md / epub 共享，勿让两套漂移）：
- 文本优先级：ocr_md_text > ocr_text（写入侧保证二者同次更新，避免脏链）
- 空白页跳过不占位
- 识别失败页标记 is_error，由各 writer 自行决定呈现（md 转引用块、epub 同理）
"""

from pathlib import Path

from core.text_utils import (
    _merge_cross_page_paragraphs,
    structure_document_markdown,
)


def _collect_page_blocks(pages: list) -> list[dict]:
    """把数据库页面记录归一化为统一的 page_blocks。

    返回 [{page_num, content, is_error}, ...]，按页序。
    供 save_markdown_output / save_epub_output 共用，避免两条收集逻辑漂移。

    - ocr_md_text 优先于 ocr_text；二者皆空则跳过（空白页不占位）
    - ocr_status != done 视为错误页，错误信息进 content 且 is_error=True
    - 跨页断句合并：上页末段与下页首段若属同段则连起来
    - 清洗（clean_publish_markdown）不在本函数做：留给 epub 的
      _clean_pages_for_chaptering 和 md 的 structure_document_markdown 各自做，
      因为 outline 抽取需要原始点引线（清洗会删点引线，须在大纲抽取之后）
    """
    page_blocks: list[dict] = []

    for p in pages:
        pn = p.get("page_num", 0)

        if p.get("ocr_status") != "done":
            err = p.get("error_msg") or "OCR 未生成结果"
            page_blocks.append({
                "page_num": pn,
                "content": err,
                "is_error": True,
            })
            continue

        md_text = (p.get("ocr_md_text") or "").strip()
        raw = (p.get("ocr_text") or "").strip()

        # 空白页：完全跳过
        if not md_text and not raw:
            continue

        # 同页只取一条主内容，避免 md/text 两套互相打架
        content = md_text if md_text else raw
        page_blocks.append({
            "page_num": pn,
            "content": content,
            "is_error": False,
            "words_json": p.get("ocr_words_json"),
        })

    # 跨页断句合并（错误页不参与，保留为独立引用块）
    page_blocks = _merge_cross_page_paragraphs(page_blocks)
    return page_blocks


def save_markdown_output(output_dir: str, filename: str, pages: list) -> str:
    """生成连续 Markdown 输出。

    - 文本优先级：ocr_md_text > ocr_text（由 _collect_page_blocks 保证）
    - 空白页跳过不占位
    - 文首生成「书签」TOC（真标题锚点）
    """
    out_dir = Path(output_dir) / "markdown"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{filename}.md"

    page_blocks = _collect_page_blocks(pages)

    body, _outline = structure_document_markdown(page_blocks)
    out_path.write_text(body if body else "", encoding="utf-8")
    return str(out_path)
