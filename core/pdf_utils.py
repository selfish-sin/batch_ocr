"""
PDF处理模块
负责：PDF转图片（逐页）、获取PDF信息
"""

import logging
import os
from pathlib import Path
from typing import List, Generator, Tuple

import numpy as np

logger = logging.getLogger(__name__)

# 导入期体检读尾部的字节数：PDF 规范把 %%EOF 放在文件末尾，正常文件
# 末尾几 KB 内必有。给 4KB 是为了容忍尾部追加的元数据/增量更新。
_PRECHECK_TAIL_BYTES = 4096


def get_pdf_page_count(pdf_path: str) -> int:
    """
    获取PDF总页数（不加载页面内容到内存）。

    只读取PDF元数据，即使几百MB的PDF也能瞬间返回页数。

    残缺 PDF（如下载未完成）PyMuPDF 会走修复模式**静默返 0 页**而不抛
    FileDataError——0 页在下游意味着「识别零页→假 done→空页 IndexError」
    整条假成品链（09-04 事故）。合法 PDF 至少 1 页，0 页视同文件损坏，
    抛 FileDataError 让调用方走 error 口径（防线③）。
    """
    import fitz  # PyMuPDF
    with fitz.open(pdf_path) as doc:
        if doc.page_count <= 0:
            raise fitz.FileDataError(
                f"PDF 页数为 0（文件残缺或损坏？）: {pdf_path}")
        return doc.page_count


def precheck_pdf(pdf_path: str) -> tuple:
    """PDF 导入期体检 → (是否放行, 拦下时的人话原因)。

    给 GUI「拖入/选择文件」那一刻用：只读元数据 + 尾部标记，毫秒级
    （实测 152MB 完整书 0.002s、31.8MB 残缺件 0.04s），把「下载没下完
    就拖进来」挡在提交之前——否则要等子进程跑到一半才炸，用户在界面上
    只看到一行红字日志，看不出是自己拖了个半成品（坑点 52）。

    只拦**必然跑不出成品**的三种：空文件 / 读不出或 0 页 / 尾部缺 %%EOF。
    与 get_pdf_page_count 的分工：那个 0 页时**抛异常**（运行期 error 口径，
    防线③），这里要的是「能不能进列表」的判断 + 原因，不能拿异常当返回值。

    体检自身出错（PyMuPDF 异常/权限/特殊加密 PDF）一律 warning 后放行：
    体检的职责是提示，不能自己变成新的拦截面——误判挡住好书比不体检更糟。
    """
    try:
        if os.path.splitext(pdf_path)[1].lower() != ".pdf":
            return True, ""  # 图片等非 PDF 不归它管
        size = os.path.getsize(pdf_path)
        if size == 0:
            return False, "文件是空的（0 字节）"

        import fitz  # PyMuPDF
        try:
            with fitz.open(pdf_path) as doc:
                pages = doc.page_count
        except Exception as e:
            return False, f"PDF 打不开：{type(e).__name__}: {e}"
        if pages <= 0:
            return False, "PDF 读出 0 页——多半是下载还没下完，等下完再拖进来"

        with open(pdf_path, "rb") as f:
            f.seek(max(0, size - _PRECHECK_TAIL_BYTES))
            tail = f.read()
        if b"%%EOF" not in tail:
            return False, (f"PDF 缺尾部结束标记（读到 {pages} 页 / "
                           f"{size / 1048576:.0f}MB）——多半是下载还没下完，"
                           "等下完再拖进来")
        return True, ""
    except Exception as e:
        logger.warning("PDF 导入期体检异常，放行交给运行期处理: %s (%s)", pdf_path, e)
        return True, ""


def extract_pdf_text_pages(pdf_path: str, min_chars: int = 20) -> list:
    """
    逐页提取PDF自带文本层。

    返回列表：
    [
        {"page_num": 1, "text": "...", "has_text": True},
        ...
    ]

    类比：先看看PDF里有没有“可复制的文字”。如果有，就不用把页面当图片重新OCR。
    """
    import fitz

    pages = []
    with fitz.open(pdf_path) as doc:
        for idx, page in enumerate(doc, 1):
            try:
                text = page.get_text("text") or ""
                text = text.strip()
                pages.append({
                    "page_num": idx,
                    "text": text,
                    "has_text": len(text) >= min_chars
                })
            except Exception as e:
                logger.warning(f"PDF文本层提取失败 [{pdf_path}] 第{idx}页: {e}")
                pages.append({"page_num": idx, "text": "", "has_text": False})
    return pages


def analyze_pdf_text_layer(pdf_path: str, sample_pages: int = 10, min_chars: int = 20) -> dict:
    """
    判断PDF是否需要OCR。

    规则：抽样前若干页，如果大部分页面已有足够文本，就认为不是扫描件。
    返回：
    {
        "total_pages": 100,
        "sampled_pages": 10,
        "text_pages": 9,
        "text_ratio": 0.9,
        "needs_ocr": False,
        "reason": "text_pdf"
    }
    """
    import fitz

    with fitz.open(pdf_path) as doc:
        total = doc.page_count
        if total == 0:
            return {"total_pages": 0, "sampled_pages": 0, "text_pages": 0,
                    "text_ratio": 0, "needs_ocr": True, "reason": "empty_pdf"}

        sample_count = min(sample_pages, total)
        text_pages = 0
        for i in range(sample_count):
            try:
                text = (doc[i].get_text("text") or "").strip()
                if len(text) >= min_chars:
                    text_pages += 1
            except Exception:
                pass

    ratio = text_pages / max(sample_count, 1)
    needs_ocr = ratio < 0.6
    return {
        "total_pages": total,
        "sampled_pages": sample_count,
        "text_pages": text_pages,
        "text_ratio": round(ratio, 3),
        "needs_ocr": needs_ocr,
        "reason": "scanned_or_image_pdf" if needs_ocr else "text_pdf"
    }


def pdf_to_images(pdf_path: str, dpi: int = 300,
                  only_pages=None) -> Generator[Tuple[int, np.ndarray], None, None]:
    """
    逐页将PDF转为图片（numpy数组）- 生成器模式，一次只在内存中保留一页。
    单页渲染失败时会记录警告并跳过该页，不会导致整个PDF处理中断。

    Args:
        pdf_path: PDF文件路径
        dpi: 渲染DPI，默认300
        only_pages: 只渲染这些页码（1-based 集合）；None=全部页。
            混合 PDF 的文本层页 / 缓存命中的页根本不需要图——过滤必须发生在
            渲染之前，否则 400 个文本层页也要各白渲染一张 150 DPI 位图
            （主线程串行拉取时它就是整条 OCR 流水线的吞吐上限）。

    Yields:
        (page_num, image_array) - 页码从1开始，图片为RGB numpy数组
    """
    import traceback
    import fitz  # PyMuPDF

    skipped_pages = []

    with fitz.open(pdf_path) as doc:
        for page_idx in range(doc.page_count):
            pn = page_idx + 1
            if only_pages is not None and pn not in only_pages:
                continue
            try:
                page = doc[page_idx]

                # 计算缩放矩阵（72 DPI是PDF默认）
                zoom = dpi / 72.0
                matrix = fitz.Matrix(zoom, zoom)

                # 超大页面自动降DPI，防止malloc失败/电脑卡死
                rect = page.rect
                mega = (rect.width * zoom) * (rect.height * zoom) / 1_000_000
                if mega > 50:  # 超过50兆像素自动降质
                    adj = (50 / mega) ** 0.5
                    safe_zoom = zoom * adj
                    logger.info(f"大页面({mega:.0f}MP)→降DPI={int(dpi*adj)} [{pdf_path}] 第{page_idx+1}页")
                    matrix = fitz.Matrix(safe_zoom, safe_zoom)

                # 极端大页面(降DPI后仍>50MP)：分4块渲染拼接，避免单次malloc爆炸
                mega_final = (rect.width * matrix[0]) * (rect.height * matrix[3]) / 1_000_000
                if mega_final > 50:
                    logger.info(f"超大页面({mega_final:.0f}MP)→分块渲染 [{pdf_path}] 第{page_idx+1}页")
                    strips = []
                    h = rect.height
                    for i in range(4):
                        y0 = h * i / 4
                        y1 = h * (i + 1) / 4
                        clip = fitz.Rect(rect.x0, y0, rect.x1, y1)
                        pix = page.get_pixmap(matrix=matrix, clip=clip)
                        strip = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
                            pix.height, pix.width, pix.n
                        )
                        strips.append(strip)
                    img_array = np.vstack(strips)
                    if img_array.shape[2] == 4:
                        img_array = img_array[:, :, :3].copy()
                    else:
                        img_array = img_array.copy()
                    yield (page_idx + 1, img_array)
                    continue

                # 渲染为像素图
                pix = page.get_pixmap(matrix=matrix)

                # 转为numpy数组
                img_array = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
                    pix.height, pix.width, pix.n
                )

                # 如果是RGBA，转为RGB
                if pix.n == 4:
                    img_array = img_array[:, :, :3].copy()
                else:
                    img_array = img_array.copy()

                yield (page_idx + 1, img_array)

            except Exception as e:
                skipped_pages.append(page_idx + 1)
                logger.warning(f"PDF页面渲染失败 [{pdf_path}] 第{page_idx + 1}页: {e}")
                continue

    if skipped_pages:
        logger.warning(
            f"共跳过 {len(skipped_pages)} 个无法渲染的页面: {skipped_pages[:20]}"
            + ("..." if len(skipped_pages) > 20 else "")
        )


def image_to_array(image_path: str) -> np.ndarray:
    """
    读取图片文件为numpy数组

    Args:
        image_path: 图片路径

    Returns:
        RGB格式的numpy数组
    """
    from PIL import Image

    img = Image.open(image_path)

    # 转为RGB
    if img.mode != "RGB":
        img = img.convert("RGB")

    return np.array(img)
