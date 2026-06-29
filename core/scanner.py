"""
文件扫描模块
负责：递归扫描文件夹、过滤文件、注册到数据库
"""

import os
from pathlib import Path
from typing import List


# 支持的文件类型
SUPPORTED_EXTENSIONS = {
    ".pdf",
    ".jpg", ".jpeg", ".png", ".tiff", ".tif",
    ".bmp", ".webp"
}


def scan_directory(input_path: str, extensions: set = None,
                   min_size: int = 0, max_size: int = 1024000) -> List[str]:
    """
    递归扫描文件夹，返回符合条件的文件路径列表

    Args:
        input_path: 输入文件夹路径
        extensions: 允许的文件扩展名集合（默认用SUPPORTED_EXTENSIONS）
        min_size: 最小文件大小(KB)
        max_size: 最大文件大小(KB)

    Returns:
        文件绝对路径列表
    """
    if extensions is None:
        extensions = SUPPORTED_EXTENSIONS

    input_path = Path(input_path).resolve()

    if not input_path.exists():
        raise FileNotFoundError(f"输入路径不存在: {input_path}")

    if not input_path.is_dir():
        # 如果是单个文件，检查是否符合条件
        if _is_valid_file(input_path, extensions, min_size, max_size):
            return [str(input_path)]
        return []

    # 递归扫描
    files = []
    for root, dirs, filenames in os.walk(input_path):
        # 跳过输出和系统目录（防止重复扫描输出文件）
        dirs[:] = [d for d in dirs if d not in (
            "output", "logs", "texts", "pdfs", "reports",
            "translations", ".git", "__pycache__", "node_modules"
        ) and not d.startswith(".")]

        for filename in sorted(filenames):
            filepath = Path(root) / filename
            if _is_valid_file(filepath, extensions, min_size, max_size):
                files.append(str(filepath))

    return files


def _is_valid_file(filepath: Path, extensions: set,
                   min_size: int, max_size: int) -> bool:
    """检查文件是否符合过滤条件"""
    # 扩展名检查
    if filepath.suffix.lower() not in extensions:
        return False

    # 文件大小检查（KB）
    try:
        size_kb = filepath.stat().st_size / 1024
    except OSError:
        return False

    if size_kb < min_size or size_kb > max_size:
        return False

    return True


def get_file_type(filepath: str) -> str:
    """判断文件类型：pdf 或 image"""
    ext = Path(filepath).suffix.lower()
    if ext == ".pdf":
        return "pdf"
    return "image"
