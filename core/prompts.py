"""提示词资产加载器（单一入口）。

范围（只收真正影响交付的两组，见 spec §5.4）：
- ``xiaomi_ocr``：单页图 → Markdown 正文。**唯一直接生成正文的提示词**。
- ``structure_system``：结构恢复系统提示词（推断卷/章大纲与书名）。

不做：封面背景提示词（固定风格、不接书名、不影响正文）、退役引擎的提示词、
``tools/`` 与 ``_jobs/`` 下的实验提示词。

文件格式：``prompts/<name>.md``，首行必须是版本头::

    <!-- version: 3 | 2026-11-18 | 变更说明 -->

原则：
- 文件是唯一来源，**代码里不再保留第二份副本**（两份必然漂移）。
- 加载失败必须显式（PromptAssetError），由调用方决定降级到哪条现有兜底链；
  调用方拿到空串要继续走「没有提示词也能跑」的路径（paddle/rapid 不需要提示词，
  结构恢复可以降级出书），绝不静默假装成功。
- 进程内缓存；改文件后需要 ``clear_cache()`` 或重启（生产中重启即可）。

查看：``python -m core.prompts --list``、``--show structure_system``。
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path
from string import Template

from core.runtime_paths import resource_root

ROOT = resource_root()
PROMPTS_DIR = ROOT / "prompts"

_HEADER = re.compile(r"^<!--\s*version:\s*(\d+)\s*\|\s*([^|]*?)\s*\|\s*(.*?)\s*-->\s*$")


class PromptAssetError(RuntimeError):
    """提示词文件缺失 / 缺版本头 / 正文为空。"""


@dataclass(frozen=True)
class PromptAsset:
    name: str
    version: int
    updated: str
    note: str
    body: str

    @property
    def header(self) -> str:
        return f"v{self.version} · {self.updated} · {self.note}"


_cache: dict[tuple[Path, str], PromptAsset] = {}


def load(name: str, *, base_dir: Path | str | None = None) -> PromptAsset:
    """读取并解析一个提示词；失败抛 PromptAssetError（不返回空串）。"""
    base = Path(base_dir) if base_dir is not None else PROMPTS_DIR
    key = (base, name)
    if key in _cache:
        return _cache[key]

    path = base / f"{name}.md"
    if not path.is_file():
        raise PromptAssetError(
            f"缺提示词文件：{path}（提示词是必需资产，从备份恢复 prompts/ 目录）")
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines:
        raise PromptAssetError(f"{path.name} 是空文件")
    match = _HEADER.match(lines[0].strip())
    if not match:
        raise PromptAssetError(
            f"{path.name} 首行缺版本头，应为：<!-- version: 1 | 2026-11-18 | 说明 -->")
    body = "\n".join(lines[1:]).strip("\n")
    if not body.strip():
        raise PromptAssetError(f"{path.name} 只有版本头、没有正文")
    asset = PromptAsset(
        name=name, version=int(match.group(1)),
        updated=match.group(2), note=match.group(3), body=body)
    _cache[key] = asset
    return asset


def get(name: str, *, base_dir: Path | str | None = None) -> str:
    return load(name, base_dir=base_dir).body


def render(name: str, *, base_dir: Path | str | None = None, **variables) -> str:
    """用 ``$变量`` 填模板（``string.Template``）。

    用 $ 而不是 str.format：提示词正文里有大量 JSON 示例 ``{...}``，
    format 会把它们当占位符直接抛 KeyError。
    """
    template = Template(get(name, base_dir=base_dir))
    try:
        return template.substitute(**variables)
    except KeyError as exc:
        raise PromptAssetError(
            f"{name} 模板缺变量 {exc.args[0]}（可用：{', '.join(sorted(variables))}）"
        ) from exc


def list_assets(base_dir: Path | str | None = None) -> list[PromptAsset]:
    """列出目录下所有可解析的提示词；解析失败的以 name 形式单独返回。"""
    base = Path(base_dir) if base_dir is not None else PROMPTS_DIR
    if not base.is_dir():
        return []
    assets: list[PromptAsset] = []
    for path in sorted(base.glob("*.md")):
        try:
            assets.append(load(path.stem, base_dir=base))
        except PromptAssetError:
            assets.append(PromptAsset(
                name=path.stem, version=0, updated="", note="解析失败", body=""))
    return assets


def clear_cache() -> None:
    _cache.clear()


def main(argv: list[str] | None = None) -> int:
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    args = list(sys.argv[1:] if argv is None else argv)
    base = PROMPTS_DIR
    if args and args[0] == "--list":
        assets = list_assets(base)
        if not assets:
            print(f"没有找到任何提示词：{base}")
            return 1
        for asset in assets:
            print(f"{asset.name:<18} {asset.header}")
        return 0 if all(a.version for a in assets) else 1
    if args and args[0] == "--show" and len(args) >= 2:
        try:
            asset = load(args[1], base_dir=base)
        except PromptAssetError as exc:
            print(f"ERROR: {exc}")
            return 1
        print(f"# {asset.name}  {asset.header}\n")
        print(asset.body)
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
