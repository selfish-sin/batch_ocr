"""按安装包构建标准，在独立项目文件夹里从源码副本构建 BatchOCR。

开发版 ``D:\\projects\\batch_ocr`` 只读：本脚本只复制，不移动、不删除其中任何文件。
产物全部落在 ``D:\\projects\\安装包构建\\BatchOCR-v2026.12.05``。

用法：
    python scripts/package_release.py              # 准备副本 + 构建 + 打 zip
    python scripts/package_release.py --no-build   # 只重打 zip（复用已有 dist）
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BUILD_PARENT = Path(r"D:\projects\安装包构建")
PROJECT_NAME = "BatchOCR-v2026.12.05"
BUILD_ROOT = BUILD_PARENT / PROJECT_NAME
SRC = BUILD_ROOT / "src"
DIST = BUILD_ROOT / "dist"
WORK = BUILD_ROOT / "build"
ZIP_PATH = BUILD_ROOT / f"{PROJECT_NAME}.zip"

# 不进入构建副本：用户资产、虚拟环境、版本库、缓存、大依赖
IGNORE_DIRS = {
    ".git", ".codebuddy", ".trellis", ".agents", ".claude", ".codex",
    ".venv", "venv", "__pycache__", ".pytest_cache",
    "output", "vendor", "_jobs", "build", "dist", "tests", "docs",
    "scripts", "skills", "tools",
}
IGNORE_NAMES = {
    ".env", ".gui_history.json", ".pause_signal", ".skip_signal",
}
IGNORE_SUFFIXES = {".db", ".db-wal", ".db-shm", ".log"}

README_TEXT = """批量OCR处理系统 — 运行说明（Windows 打包版）
================================================

一、启动
  1. 双击 BatchOCR.exe 打开图形界面。
  2. 命令行 / 脚本调用：BatchOCR_CLI.exe --input 输入目录 --output 输出目录

二、首次运行
  程序会在 EXE 同目录生成以下文件（已存在则绝不覆盖）：
    config.yaml        系统行为配置
    model_cards.json   模型卡片配置
    .env.example       API Key 模板

  把 .env.example 复制为 .env，按需填写 Key。Key 只保存在 .env，
  不会写进 model_cards.json，也不会随发布包分发。

三、数据位置
  .env、config.yaml、model_cards.json、output/、.gui_history.json
  都在 EXE 同目录，升级程序时只要不删这个目录，历史与配置都会保留。

四、本地 OCR 引擎（可选）
  小米 / 混元 / PaddleOCR 等本地引擎依赖 vendor/ 目录（模型与运行时），
  体积过大不随包发布。需要时把完整的 vendor/ 放到 EXE 同目录即可；
  只使用云端引擎时不需要 vendor/。

五、EPUB 校验（可选）
  包内已带 epubcheck；本机需安装 Java 才能执行校验。
  没有 Java 时生成流程不受影响，只会跳过校验并提示。

六、常见问题
  - 界面提示“无 Key”：检查 EXE 同目录 .env 是否存在、变量名是否匹配。
  - 本地引擎启动失败：确认 vendor/ 与 EXE 同级，且模型文件完整。
  - 输出目录：默认在 EXE 同目录 output/，可在界面中改成已有输出目录。
"""


def _guard():
    """拒绝把构建目录设成开发版或开发版内部。"""
    root = PROJECT_ROOT.resolve()
    build = BUILD_ROOT.resolve()
    if build == root or root in build.parents:
        raise SystemExit("拒绝在开发版目录内构建；请检查 BUILD_ROOT")
    if build.parent != BUILD_PARENT.resolve():
        raise SystemExit("构建目录必须直接位于安装包构建根目录下")


def _ignore(_dir, names):
    ignored = set()
    for name in names:
        if name in IGNORE_DIRS or name in IGNORE_NAMES:
            ignored.add(name)
        elif name.startswith(".env.bak"):
            ignored.add(name)
        elif Path(name).suffix in IGNORE_SUFFIXES:
            ignored.add(name)
    return ignored


def prepare_source():
    BUILD_ROOT.mkdir(parents=True, exist_ok=True)
    if SRC.exists():
        shutil.rmtree(SRC)
    shutil.copytree(PROJECT_ROOT, SRC, ignore=_ignore)

    # 构建需要、但被 .gitignore 忽略的本地资源
    font = PROJECT_ROOT / "output" / "assets" / "fonts" / "LXGWWenKai-Regular.ttf"
    if font.is_file():
        dst = SRC / "output" / "assets" / "fonts"
        dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(font, dst / font.name)
    epub = PROJECT_ROOT / "tools" / "epubcheck" / "epubcheck-5.3.0"
    if epub.is_dir():
        dst = SRC / "tools" / "epubcheck" / "epubcheck-5.3.0"
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(epub, dst)

    # 双保险：副本里不能出现真实 Key / 历史 / 数据库
    for bad in (SRC / ".env", SRC / ".gui_history.json"):
        if bad.exists():
            bad.unlink()
    print(f"[src] {SRC}")


def build():
    cmd = [
        sys.executable, "-m", "PyInstaller", "build.spec",
        "--clean", "--noconfirm",
        "--distpath", str(DIST), "--workpath", str(WORK),
    ]
    print("[build]", " ".join(cmd))
    subprocess.run(cmd, cwd=SRC, check=True)


def make_zip():
    app_dir = DIST / "BatchOCR"
    if not (app_dir / "BatchOCR.exe").is_file():
        raise SystemExit(f"缺少构建产物：{app_dir / 'BatchOCR.exe'}")
    (app_dir / "README-运行说明.txt").write_text(README_TEXT, encoding="utf-8")
    if ZIP_PATH.exists():
        ZIP_PATH.unlink()

    skip_files = {".env", ".gui_history.json"}
    skip_suffix = (".db", ".db-wal", ".db-shm", ".log")
    count = 0
    with zipfile.ZipFile(ZIP_PATH, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for dirpath, dirnames, filenames in os.walk(app_dir):
            rel_dir = os.path.relpath(dirpath, app_dir)
            if rel_dir == ".":
                dirnames[:] = [d for d in dirnames if d not in {"output", "__pycache__"}]
            else:
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            for name in filenames:
                if name in skip_files or name.startswith(".env.bak") or name.endswith(skip_suffix):
                    continue
                src = Path(dirpath) / name
                rel = name if rel_dir == "." else str(Path(rel_dir) / name)
                zf.write(src, f"{PROJECT_NAME}/{rel}")
                count += 1

    with zipfile.ZipFile(ZIP_PATH) as zf:
        names = zf.namelist()
        leaks = [n for n in names
                 if n.endswith("/.env") or ".gui_history" in n
                 or n.endswith((".db", ".db-wal", ".db-shm"))
                 or "/output/" in n and not n.startswith(f"{PROJECT_NAME}/_internal/output/")]
        if leaks:
            raise SystemExit(f"发布包含用户数据：{leaks[:5]}")
        top = {n.split("/")[0] for n in names}
        if top != {PROJECT_NAME}:
            raise SystemExit(f"zip 顶层不是项目文件夹：{top}")
    print(f"[zip] {ZIP_PATH}  files={count}  "
          f"size={ZIP_PATH.stat().st_size / 1024 / 1024:.1f} MB")


def main():
    parser = argparse.ArgumentParser(description="在独立项目文件夹构建 BatchOCR 发布包")
    parser.add_argument("--no-build", action="store_true", help="跳过 PyInstaller，只重打 zip")
    args = parser.parse_args()

    _guard()
    if not args.no_build:
        prepare_source()
        build()
    make_zip()


if __name__ == "__main__":
    main()
