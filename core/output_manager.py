"""
输出管理模块
负责：Markdown 输出（v2 生成管线）与共享页面收集。

v2 起（.zcode/plans/v2-refactor-final.md T10）：
- save_markdown_output 保留旧签名，内部改走 core.generation.pipeline（六阶段），
  GUI/调用方零改动；旧 structure_document_markdown 调用点已移除。
- _collect_page_blocks 仍是 md/epub 共享的页面收集不变量（md>text、空白跳过、
  错误页标记、跨页合并），供 v2 管线 ① collect 复用。
"""

from pathlib import Path


def _collect_page_blocks(pages: list) -> list[dict]:
    """把数据库页面记录归一化为统一的 page_blocks。

    返回 [{page_num, content, is_error}, ...]，按页序。
    供 v2 pipeline.collect / save_epub_output 共用，避免两条收集逻辑漂移。

    - ocr_md_text 优先于 ocr_text；二者皆空则跳过（空白页不占位）
    - ocr_status != done 视为错误页，错误信息进 content 且 is_error=True
    - 跨页断句合并：上页末段与下页首段若属同段则连起来
    - 清洗（clean_publish_markdown）不在本函数做：留给管线 ⑥ render 统一做，
      因为 outline 抽取需要原始点引线（清洗会删点引线，须在大纲抽取之后）
    """
    from core.text_utils import _merge_cross_page_paragraphs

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
            # 引擎标记：宽松目录判定（is_toc_page_loose）与 assemble 选优用
            "engine": p.get("ocr_engine"),
            "words_json": p.get("ocr_words_json"),
        })

    # 跨页断句合并（错误页不参与，保留为独立引用块）
    page_blocks = _merge_cross_page_paragraphs(page_blocks)
    return page_blocks


def save_markdown_output(output_dir: str, filename: str, pages: list) -> str:
    """生成 Markdown 输出（v2 管线：结构恢复 + 锚点切章 + 出版清洗 + 书签 TOC）。

    - 文本优先级：ocr_md_text > ocr_text（由 _collect_page_blocks 保证）
    - 空白页跳过不占位；识别失败页以「⚠️ 识别失败」引用块呈现
    """
    # 延迟导入避免环：pipeline ① collect 复用本模块 _collect_page_blocks
    from core.generation.pipeline import GenerateOptions, generate
    from core.output_identity import format_dir

    out_dir = format_dir(output_dir, "md")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{filename}.md"

    result = generate(output_dir, filename, pages, GenerateOptions(epub=False))
    out_path.write_text(result.get("md") or "", encoding="utf-8")
    return str(out_path)


def save_txt_output(output_dir: str, filename: str, pages: list) -> str:
    """生成纯文本输出（v2 管线：与 md 共享同一份结构切章，只去 markdown 语法）。

    - 无书签 TOC / 锚点（render_txt 直出，不经过 render_markdown）
    - 识别失败页以「⚠️ 识别失败」普通文本行保留
    """
    from core.generation.pipeline import GenerateOptions, generate

    from core.output_identity import format_dir

    out_dir = format_dir(output_dir, "txt")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{filename}.txt"

    result = generate(output_dir, filename, pages, GenerateOptions(epub=False))
    out_path.write_text(result.get("txt") or "", encoding="utf-8")
    return str(out_path)
