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
                   min_size: int = 0, max_size: int = 1024000,
                   rejected: list | None = None) -> List[str]:
    """
    扫描输入路径，返回符合条件的文件路径列表。

    支持：
      - 单个文件: /path/to/file.pdf
      - 文件夹: /path/to/dir (递归扫描)
      - 多个路径: path1|path2|path3 (竖线分隔)
      - 混合: /dir|file1.pdf|file2.pdf

    Args:
        input_path: 输入路径（支持竖线分隔的多个路径）
        extensions: 允许的文件扩展名集合（默认用SUPPORTED_EXTENSIONS）
        min_size: 最小文件大小(KB)
        max_size: 最大文件大小(KB)
        rejected: 传入 list 时，把「扩展名对但被体积过滤」的文件
            (路径, 体积KB) 记进去——静默丢弃 >1GB 的书时用户只会看到
            「找到 N 个文件」少得莫名，这里让调用方能明确警告

    Returns:
        文件绝对路径列表
    """
    if extensions is None:
        extensions = SUPPORTED_EXTENSIONS

    # 竖线分隔：多路径模式。用 "|" 而不是 ";" —— Windows 文件名禁止 "|"，
    # 但允许 ";"（书名里"作者;作者"很常见），用 ";" 会把含分号的文件名切碎。
    # 策略：先检查完整路径是否存在，如果存在就当单文件处理；否则才拆分。
    if "|" in input_path:
        # 先试完整路径
        if Path(input_path).exists():
            input_path = Path(input_path).resolve()
            if input_path.is_dir():
                pass  # 继续走文件夹扫描
            elif _is_valid_file(input_path, extensions, min_size, max_size, rejected):
                return [str(input_path)]
            else:
                return []
        else:
            # 完整路径不存在，尝试拆分
            all_files = []
            missing = []
            for part in input_path.split("|"):
                part = part.strip()
                if part and Path(part).exists():
                    all_files.extend(scan_directory(part, extensions, min_size, max_size, rejected))
                elif part:
                    missing.append(part)
            if all_files:
                return all_files
            if missing:
                # 真的不存在才报"路径不存在"；路径都在只是全被过滤（如体积
                # 超限）时返回空，让调用方的 rejected 警告能露面——原先一律
                # 抛 FileNotFoundError，把"导入的书太大"报成"路径不存在"
                raise FileNotFoundError(f"输入路径不存在（含分隔符 |，已尝试整路径和拆分）: {input_path[:120]}...")
            return []

    input_path = Path(input_path).resolve()

    if not input_path.exists():
        raise FileNotFoundError(f"输入路径不存在: {input_path}")

    if not input_path.is_dir():
        # 如果是单个文件，检查是否符合条件
        if _is_valid_file(input_path, extensions, min_size, max_size, rejected):
            return [str(input_path)]
        return []

    # 递归扫描
    files = []
    for root, dirs, filenames in os.walk(input_path):
        # 跳过输出目录，以及下划线/点开头的目录——后者是「不参与批次」的约定
        # （2026-11-25：把排除件挪进源目录下的 _排除出批次_* 又被递归扫回，
        #  435+7 又变回 442，等于没排除；故下划线目录直接不扫）
        dirs[:] = [d for d in dirs
                   if d not in ("output", ".git", "__pycache__")
                   and not d.startswith("_") and not d.startswith(".")]

        for filename in sorted(filenames):
            filepath = Path(root) / filename
            if _is_valid_file(filepath, extensions, min_size, max_size, rejected):
                files.append(str(filepath))

    return files


def _is_valid_file(filepath: Path, extensions: set,
                   min_size: int, max_size: int,
                   rejected: list | None = None) -> bool:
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
        if rejected is not None:
            # 只记「类型对、被体积卡掉」的：那才是用户以为导入了的书
            rejected.append((str(filepath), round(size_kb, 1)))
        return False

    return True


def get_file_type(filepath: str) -> str:
    """判断文件类型：pdf 或 image"""
    ext = Path(filepath).suffix.lower()
    if ext == ".pdf":
        return "pdf"
    return "image"
