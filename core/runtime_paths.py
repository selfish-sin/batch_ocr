"""冻结态（PyInstaller）与源码态的运行时路径。

- ``resource_root()``：只读资源根（prompts、图标、epubcheck、默认模板）。
  冻结态指向 PyInstaller 的 ``sys._MEIPASS``。
- ``writable_root()``：可写根（``.env``、``config.yaml``、``model_cards.json``、
  ``output/``、信号文件）。冻结态指向 EXE 所在目录，避免写进临时解包目录
  （onefile 退出即丢）或 ``_internal``（升级被覆盖）。

源码态两者都等于项目根，既有行为不变。
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

# 首次运行需要落到可写目录的默认模板。``.env`` 不在其中：
# 真实 Key 只能由用户自己填，包内只带 ``.env.example``。
_BOOTSTRAP_FILES = ("config.yaml", "model_cards.json", ".env.example")


def is_frozen() -> bool:
    """是否运行在 PyInstaller 冻结产物里。"""
    return bool(getattr(sys, "frozen", False))


def resource_root() -> Path:
    """只读资源根：源码态=项目根；冻结态=解包目录。"""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass)
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def writable_root() -> Path:
    """用户数据根：源码态=项目根；冻结态=EXE 所在目录。"""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def default_output_dir() -> Path:
    """默认输出目录：冻结态固定到 EXE 旁，源码态保持当前工作目录口径。"""
    if is_frozen():
        return writable_root() / "output"
    return Path.cwd() / "output"


def ensure_runtime_files() -> list[str]:
    """冻结态首次运行：把包内默认模板复制到可写目录。

    已存在的文件一律跳过（绝不覆盖用户配置/Key）。返回实际复制的相对路径；
    源码态直接返回空列表。
    """
    if not is_frozen():
        return []
    src_root = resource_root()
    dst_root = writable_root()
    copied: list[str] = []
    for name in _BOOTSTRAP_FILES:
        src = src_root / name
        dst = dst_root / name
        if not src.is_file() or dst.exists():
            continue
        try:
            shutil.copy2(src, dst)
            copied.append(name)
        except OSError:
            # 目标目录不可写时保持只读运行：配置会走内置默认，不阻断启动
            pass
    return copied
