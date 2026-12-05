"""
EPUB 校验模块
负责：调用 epubcheck（项目内 tools/epubcheck/）对生成的 epub 做硬验收。

epubcheck 是 W3C 官方 EPUB 校验器，能查出 ET.fromstring 测不出来的问题：
OPF 元数据缺失、spine/manifest 不一致、ID 重复、dcterms:modified 缺失等。
验收标准：0 错误 0 警告（--failonwarnings）。

epubcheck 位置：项目内 tools/epubcheck/epubcheck-5.3.0/epubcheck.jar
（依赖项目内，不依赖外部环境；仅需本机 Java）
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

from core.runtime_paths import resource_root

# jar 可能在 tools/epubcheck/epubcheck-5.3.0/ 或 tools/epubcheck/ 下
# 冻结态从包内资源根找，不要求用户把 jar 放到 EXE 旁边
_PROJECT_ROOT = resource_root()
_JAR_CANDIDATES = [
    _PROJECT_ROOT / "tools" / "epubcheck" / "epubcheck-5.3.0" / "epubcheck.jar",
    _PROJECT_ROOT / "tools" / "epubcheck" / "epubcheck.jar",
]


def find_epubcheck_jar() -> Path | None:
    """定位项目内 epubcheck.jar。未找到返回 None。"""
    for p in _JAR_CANDIDATES:
        if p.is_file():
            return p
    return None


def validate_epub(epub_path: str) -> tuple[bool, str]:
    """用 epubcheck 校验 epub。返回 (是否通过, 消息)。

    --failonwarnings：警告也算失败（对标 skill「0 错误 0 警告」）。
    退出码 0=通过，1=有错误/警告。

    jar 未安装时返回 (True, "epubcheck未安装，跳过")，不阻断生成。
    """
    jar = find_epubcheck_jar()
    if jar is None:
        return True, "epubcheck未安装，跳过校验"

    # java 对部分中文长文件名会 File not found（实测 65 字符 CJK 名即触发，
    # ASCII 名同内容通过）——一律复制成 ASCII 临时名再校验，永久免疫
    import hashlib as _hashlib
    import shutil as _shutil
    import tempfile as _tempfile
    tmp_path = None
    try:
        src = Path(epub_path)
        digest = _hashlib.sha1(str(src).encode("utf-8")).hexdigest()[:12]
        tmp_fd, tmp_path = _tempfile.mkstemp(prefix=f"ec_{digest}_", suffix=".epub")
        os.close(tmp_fd)
        _shutil.copyfile(src, tmp_path)
        target = tmp_path
        try:
            # working dir 设为 jar 所在目录，让相对 lib/ 依赖能找到
            # errors="replace"：epubcheck 在中文 Windows 输出 GBK，避免解码异常
            result = subprocess.run(
                ["java", "-jar", str(jar), target, "--failonwarnings"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120,
                cwd=str(jar.parent),
            )
        except subprocess.TimeoutExpired:
            return False, "epubcheck超时"
        except FileNotFoundError:
            return False, "java未安装"
        except Exception as e:
            # 解码/其它子进程异常：不阻断生成，记为校验失败
            return False, f"epubcheck调用异常: {type(e).__name__}: {e}"
    finally:
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    # 解码异常时 stdout/stderr 可能为 None
    out_parts = []
    if result.stdout:
        out_parts.append(result.stdout)
    if result.stderr:
        out_parts.append(result.stderr)
    output = "".join(out_parts).strip()
    if result.returncode == 0:
        return True, "epubcheck通过（0错误0警告）"
    return False, f"epubcheck失败（退出码{result.returncode}）:\n{output}"
