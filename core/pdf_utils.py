"""
PDF处理模块
负责：PDF转图片（逐页）、获取PDF信息
"""

import logging
from pathlib import Path
from typing import List, Generator, Tuple

import numpy as np

logger = logging.getLogger(__name__)


def get_pdf_page_count(pdf_path: str) -> int:
    """
    获取PDF总页数（不加载页面内容到内存）。

    只读取PDF元数据，即使几百MB的PDF也能瞬间返回页数。
    """
    import fitz  # PyMuPDF
    with fitz.open(pdf_path) as doc:
        return doc.page_count


def pdf_to_images(pdf_path: str, dpi: int = 300) -> Generator[Tuple[int, np.ndarray], None, None]:
    """
    逐页将PDF转为图片（numpy数组）- 生成器模式，一次只在内存中保留一页。

    Args:
        pdf_path: PDF文件路径
        dpi: 渲染DPI，默认300

    Yields:
        (page_num, image_array) - 页码从1开始，图片为RGB numpy数组
    """
    import fitz  # PyMuPDF

    with fitz.open(pdf_path) as doc:
        for page_idx in range(doc.page_count):
            page = doc[page_idx]

            # 计算缩放矩阵（72 DPI是PDF默认）
            zoom = dpi / 72.0
            matrix = fitz.Matrix(zoom, zoom)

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
