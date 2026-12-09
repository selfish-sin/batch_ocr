"""batch_ocr 项目健康度自检（只读、默认零付费、报告脱敏）。

用法：
    python scripts/health_report.py                # 纯本地检查，不联网
    python scripts/health_report.py --probe        # 额外做免费 Key 探活
    python scripts/health_report.py --json         # 机器可读
    python scripts/health_report.py --out D:\\x.md  # 指定报告路径

设计约束（对应 .codeartsdoer/specs/quality_upgrade/spec.md §5.1）：
- 只读：除报告文件外不写任何东西；数据库用 mode=ro 打开。
- 默认零网络：--probe 才探活，且只用不消耗解析额度的端点
  （MinerU GET /api/v4/quota 只验鉴权；结构层 GET /models）。
- 脱敏：报告不出现 Key 值，用户目录与项目根换成占位符。
- 每项独立 try：一项抛错只标「未能检查」，其余照常出结果。

刻意不做：integrity_check（本机库 900MB+，扫一遍几十秒，与「秒级」冲突）、
自动修复、CI、告警推送。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

OK = "通过"
WARN = "警告"
FAIL = "失败"
SKIP = "未能检查"

# venv 是 GUI 的启动环境（start.vbs -> venv pythonw），缺依赖会整类格式失败（坑点 20）
_DEPS_VENV = ("markdown", "fastapi", "uvicorn", "yaml", "fitz")
# 主解释器承担 pytest/ruff 验收（verify.ps1 口径）
_DEPS_MAIN = ("pytest", "ruff")

# 当前架构下「配了也不生效」的键，来自坑点 36 的实测结论。
# 报「警告 + 已知无作用」而不是「失败」——它们是可保留的兼容占位。
# 2026-12-09 修正：ocr.document_fallback_wait_seconds 不是 NOOP——
# main._wait_for_primary_recovery() 在文档救援前真实读取它（main.py:1403/2967/4135）。
# 旧体检把它列为「已知无作用」是错误口径，已移除；保留空集合兼容读取方。
_KNOWN_NOOP: dict[str, str] = {}

# 已退役引擎（config / 卡片里残留只会被忽略，不会报错）
_RETIRED_ENGINES = ("glm", "hunyuan", "vlm-ocr", "paddleocr-vl")


@dataclass
class Item:
    group: str
    name: str
    status: str
    detail: str = ""
    fix: str = ""


@dataclass
class Ctx:
    root: Path
    output_dir: Path
    env: dict = field(default_factory=dict)
    probe: bool = False


# ── 通用工具 ────────────────────────────────────────────────────────

def _run(cmd, timeout=15) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
    except Exception as exc:  # noqa: BLE001 - 体检自身绝不能抛穿
        return -1, f"{type(exc).__name__}: {exc}"


def _missing_modules(python_exe: str, mods: tuple[str, ...]) -> str:
    """返回缺失模块的逗号串（空串=全齐）。用 find_spec，不真 import。"""
    code = (
        "import importlib.util;"
        f"mods={list(mods)!r};"
        "print(','.join(m for m in mods if importlib.util.find_spec(m) is None))"
    )
    rc, out = _run([python_exe, "-c", code])
    if rc != 0:
        raise RuntimeError(out or f"解释器不可用（rc={rc}）")
    return out.strip()


def sanitize(text: str, ctx: Ctx) -> str:
    """脱敏：用户目录与项目根换占位符。Key 值从不进文本，无需处理。"""
    if not text:
        return text
    out = str(text)
    # 先替更长的项目根：临时目录本身也可能在用户目录下，先跑用户目录规则
    # 会把 root 拆成「<USERPROFILE>\\AppData\\...」，再匹配 root 就落空了。
    out = out.replace(str(ctx.root), "<PROJECT>")
    out = re.sub(r"[A-Za-z]:[\\/]Users[\\/][^\\/\s\"']+", "<USERPROFILE>", out)
    out = re.sub(r"[A-Za-z]:[\\/]path\b", "<PYTHON_HOME>", out)
    return out


def _rel(path: Path, ctx: Ctx) -> str:
    try:
        return str(path.relative_to(ctx.root))
    except ValueError:
        return str(path)


# ── 1. 解释器与依赖 ────────────────────────────────────────────────

def check_interpreters(ctx: Ctx) -> list[Item]:
    items: list[Item] = []
    seen: set[str] = set()

    candidates: list[tuple[str, str, tuple[str, ...]]] = [
        ("当前脚本解释器", sys.executable, _DEPS_MAIN),
    ]
    which = shutil.which("python")
    if which:
        candidates.append(("PATH python", which, _DEPS_MAIN))
    candidates.append(("项目 venv（GUI 启动环境）",
                       str(ctx.root / "venv" / "Scripts" / "python.exe"),
                       _DEPS_VENV))

    for label, exe, deps in candidates:
        key = os.path.normcase(os.path.abspath(exe)) if exe else ""
        if key in seen:
            continue
        seen.add(key)
        p = Path(exe)
        if not p.is_file():
            items.append(Item(
                group="", name=label, status=WARN,
                detail=f"解释器不存在：{_rel(p, ctx)}",
                fix=("GUI 由 venv 启动，缺这套环境时 OCR/出书会缺包（坑点 20）："
                     "venv\\Scripts\\python -m pip install -r requirements.txt"),
            ))
            continue
        rc, out = _run([exe, "-c", "import sys;print(sys.version.split()[0])"])
        ver = out.splitlines()[-1] if rc == 0 and out else f"rc={rc}"
        try:
            missing = _missing_modules(exe, deps)
        except Exception as exc:  # noqa: BLE001
            items.append(Item(group="", name=label, status=SKIP,
                              detail=f"{ver}；依赖检查未完成：{exc}"))
            continue
        if missing:
            items.append(Item(
                group="", name=label, status=FAIL,
                detail=f"{ver}；缺依赖：{missing}",
                fix=f'"{exe}" -m pip install ' + " ".join(
                    {"yaml": "pyyaml", "fitz": "pymupdf"}.get(m, m) for m in missing.split(",")),
            ))
        else:
            items.append(Item(group="", name=label, status=OK,
                              detail=f"{ver}；依赖齐全（{', '.join(deps)}）"))
    return items


# ── 2. Key 与卡片配置 ──────────────────────────────────────────────

def _load_cards(ctx: Ctx) -> dict:
    path = ctx.root / "model_cards.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def check_keys(ctx: Ctx) -> list[Item]:
    items: list[Item] = []

    if (ctx.env.get("MINERU_API_KEY") or "").strip():
        items.append(Item(group="", name="MinerU 云 Key", status=OK,
                          detail="已配置（值不显示）"))
    else:
        items.append(Item(
            group="", name="MinerU 云 Key", status=WARN,
            detail="未配置：云端整批跳过，全部走本地逐页慢链",
            fix="在 .env 填 MINERU_API_KEY（免费 5000 份文件/天，按提交份数计费）",
        ))

    cards = _load_cards(ctx)
    raw_layers = ((cards.get("struct_cards") or {}).get("layers")) or []
    global_key = (ctx.env.get("STRUCT_LLM_API_KEY") or "").strip()

    if not raw_layers:
        items.append(Item(
            group="", name="结构恢复 LLM 层", status=WARN,
            detail="model_cards.json 没有 struct_cards.layers：全书只能降级出书并标「需复核」",
            fix="在 GUI 模型配置页加一层结构 LLM，或在 .env 配 STRUCT_LLM_BASE_URL/MODEL/API_KEY",
        ))
    else:
        enabled = [l for l in raw_layers if isinstance(l, dict) and l.get("enabled", True)]
        usable = 0
        for i, layer in enumerate(enabled):
            name = layer.get("name") or f"L{i + 1}"
            model = (layer.get("model") or "").strip() or (ctx.env.get("STRUCT_LLM_MODEL") or "")
            base = (layer.get("base_url") or "").strip() or (ctx.env.get("STRUCT_LLM_BASE_URL") or "")
            plain = (layer.get("api_key") or "").strip()
            env_name = (layer.get("api_key_env") or "").strip()
            env_val = (ctx.env.get(env_name) or "").strip() if env_name else ""
            has_key = bool(plain or env_val or global_key)

            if plain:
                items.append(Item(
                    group="", name=f"结构层 {name} 明文 Key", status=FAIL,
                    detail="model_cards.json 里有明文 Key（会进 git）",
                    fix="把 Key 移到 .env，卡片改用 api_key_env 引用（坑点 32 的口径）",
                ))
            if env_name and not env_val:
                items.append(Item(
                    group="", name=f"结构层 {name} 的 Key 变量", status=WARN,
                    detail=f"卡片引用 {env_name}，但 .env/环境变量里没有值",
                    fix=f"在 .env 填 {env_name}=",
                ))
            if not (base and model):
                items.append(Item(
                    group="", name=f"结构层 {name}", status=WARN,
                    detail="base_url 或 model 为空，该层会被跳过",
                    fix="补齐卡片字段，或在 .env 配 STRUCT_LLM_BASE_URL / STRUCT_LLM_MODEL",
                ))
            elif not has_key:
                items.append(Item(
                    group="", name=f"结构层 {name}", status=WARN,
                    detail=f"{model} @ {base}：Key 缺失，该层会被跳过",
                    fix=f"在 .env 配 {env_name or 'STRUCT_LLM_API_KEY'}",
                ))
            else:
                usable += 1
                items.append(Item(
                    group="", name=f"结构层 {name}", status=OK,
                    detail=f"{model} @ {base}；Key 已就绪",
                ))
        if enabled and usable == 0:
            items.append(Item(
                group="", name="结构恢复可用层", status=FAIL,
                detail=f"{len(enabled)} 层配置全部不可用 → 全书降级出书",
                fix="至少修好一层：base_url + model + Key 三者齐全",
            ))

    # 其余卡片的 api_key_env 引用（OCR/生图卡）
    for card in list(cards.get("text_cards") or []) + list(cards.get("visual_cards") or []):
        if not isinstance(card, dict):
            continue
        env_name = (card.get("api_key_env") or "").strip()
        if not env_name:
            continue
        if (ctx.env.get(env_name) or "").strip():
            items.append(Item(group="", name=f"卡片 {card.get('id')} 的 Key", status=OK,
                              detail=f"{env_name} 已配置（值不显示）"))
        else:
            items.append(Item(
                group="", name=f"卡片 {card.get('id')} 的 Key", status=WARN,
                detail=f"引用 {env_name}，但环境里没有值",
                fix=f"在 .env 填 {env_name}=",
            ))
    return items


# ── 3. 配置有效性（死键 / 退役残留） ────────────────────────────────

def _get_path(data: dict, dotted: str):
    cur = data
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def check_config(ctx: Ctx) -> list[Item]:
    items: list[Item] = []
    cfg_path = ctx.root / "config.yaml"
    if not cfg_path.is_file():
        return [Item(group="", name="config.yaml", status=FAIL,
                     detail="配置文件不存在", fix="从仓库恢复 config.yaml")]
    try:
        import yaml  # noqa: PLC0415 - 只在体检时用
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        return [Item(group="", name="config.yaml", status=FAIL,
                     detail=f"解析失败：{type(exc).__name__}: {exc}",
                     fix="修好 YAML 语法（注意缩进与中文冒号）")]

    for dotted, why in _KNOWN_NOOP.items():
        if _get_path(cfg, dotted) is not None:
            items.append(Item(
                group="", name=f"已知无作用配置 {dotted}", status=WARN,
                detail=f"{why}（不是故障，可保留）",
                fix="无需处理；想减少困惑可删，删前先看 config.yaml 里的注释",
            ))

    order = _get_path(cfg, "ocr.engines.fallback_order") or []
    bad_order = [e for e in order if any(r in str(e).lower() for r in _RETIRED_ENGINES)]
    if bad_order:
        items.append(Item(
            group="", name="fallback_order 退役引擎", status=WARN,
            detail=f"含 {bad_order}，会被归一化后按「未构建成功」跳过",
            fix="从 fallback_order 删掉这些项（不改也不会报错）",
        ))

    for eng in ("glm", "hunyuan", "glm-ocr", "hunyuan-ocr"):
        if _get_path(cfg, f"ocr.engines.{eng}") is not None:
            items.append(Item(
                group="", name=f"config 退役引擎段 ocr.engines.{eng}", status=WARN,
                detail="引擎已退役，该段被忽略",
                fix="可删；保留也不会影响运行",
            ))

    # 主引擎卡片必须真实存在且启用
    slot = str(_get_path(cfg, "slots.ocr") or "").strip()
    cards = _load_cards(ctx)
    card_map = {str(c.get("id")): c for c in (cards.get("text_cards") or [])
                + (cards.get("visual_cards") or []) if isinstance(c, dict)}
    if slot:
        card = card_map.get(slot)
        if card is None:
            items.append(Item(
                group="", name="主引擎卡片", status=FAIL,
                detail=f"slots.ocr={slot}，但 model_cards.json 里没有这张卡",
                fix="在 GUI 模型配置页选一张存在的 OCR 卡",
            ))
        elif not card.get("enabled", True):
            items.append(Item(
                group="", name="主引擎卡片", status=FAIL,
                detail=f"slots.ocr={slot}，但该卡处于禁用状态",
                fix="在 GUI 模型配置页启用它，或改选其他卡",
            ))
        else:
            items.append(Item(group="", name="主引擎卡片", status=OK,
                              detail=f"{slot}（已启用）"))

    # 已退役的卡片 id（精确匹配）。★不要用子串：「paddleocr-vl-1.6」含
    # 「paddleocr」，子串匹配会把 2026-12-01 上线的飞桨 VL 卡误报成退役。
    retired_card_ids = {"glm-ocr", "hunyuan-ocr", "vlm-ocr", "paddleocr"}
    for rid in card_map:
        if rid in retired_card_ids:
            items.append(Item(
                group="", name=f"卡片池退役引擎 {rid}", status=WARN,
                detail="该引擎不在现行链路，卡片留着只会让人误判",
                fix="确认无历史记账需求后删除卡片",
            ))
    return items


# ── 4. 本地引擎与交付资产 ──────────────────────────────────────────

def check_assets(ctx: Ctx) -> list[Item]:
    items: list[Item] = []
    base = ctx.root / "vendor"
    exe = base / "llamacpp" / "llama-server.exe"
    model = base / "models" / "xiaomi-ocr-0" / "xiaomiocr0-Q8_0.gguf"
    mmproj = base / "models" / "xiaomi-ocr-0" / "mmproj-xiaomiocr0-f16.gguf"
    cuda_dll = base / "llamacpp" / "ggml-cuda.dll"

    missing = [p for p in (exe, model, mmproj) if not p.is_file()]
    if missing:
        items.append(Item(
            group="", name="Xiaomi-OCR-0 资产", status=FAIL,
            detail="缺：" + "、".join(_rel(p, ctx) for p in missing),
            fix=("从备份恢复 vendor/（vendor 不入 git）；重建方式见 "
                 "docs/CUDA_ENV.md 与 docs/xiaomi_ocr0_feasibility.md"),
        ))
    else:
        mb = round(model.stat().st_size / 1048576, 1)
        items.append(Item(group="", name="Xiaomi-OCR-0 资产", status=OK,
                          detail=f"llama-server + 模型 {mb}MB + mmproj 齐全"))

    if cuda_dll.is_file():
        items.append(Item(group="", name="llama.cpp CUDA 后端", status=OK,
                          detail=f"ggml-cuda.dll 存在（{round(cuda_dll.stat().st_size / 1048576, 1)}MB）"))
    else:
        items.append(Item(
            group="", name="llama.cpp CUDA 后端", status=WARN,
            detail="缺 ggml-cuda.dll：本地引擎只能跑 CPU，单页耗时会明显变长",
            fix="换回带 CUDA 的 llama.cpp 构建（见 docs/CUDA_ENV.md）",
        ))

    font = ctx.output_dir / "assets" / "fonts" / "LXGWWenKai-Regular.ttf"
    if font.is_file():
        items.append(Item(group="", name="封面字体", status=OK, detail=_rel(font, ctx)))
    else:
        items.append(Item(
            group="", name="封面字体", status=WARN,
            detail="缺霞鹜文楷：封面会退到系统字体（STKAITI/msyh），可能没有封面",
            fix="把字体放到 output/assets/fonts/，或用 BATCH_OCR_COVER_FONT 指定",
        ))

    # epubcheck 是交付硬线的一部分，但缺 jar 时 validate_epub 会「安静返回通过」
    # （core/epub_validator.py：jar 缺失 -> (True, "未安装，跳过校验")），属于
    # 典型的静默降质。体检必须把它报出来。
    # 口径与 core/epub_validator._JAR_CANDIDATES 一致（这里按 ctx.root 找，
    # 便于测试隔离）。
    jar = next((p for p in (
        ctx.root / "tools" / "epubcheck" / "epubcheck-5.3.0" / "epubcheck.jar",
        ctx.root / "tools" / "epubcheck" / "epubcheck.jar",
    ) if p.is_file()), None)
    if jar is None:
        items.append(Item(
            group="", name="epubcheck", status=FAIL,
            detail="缺 epubcheck.jar：EPUB 交付线会静默跳过校验（不报错，但也没验）",
            fix="从备份恢复 tools/epubcheck/，或按 tools/epubcheck/下载.sh 重新下载；仅需本机 Java",
        ))
    elif not shutil.which("java"):
        items.append(Item(
            group="", name="epubcheck", status=WARN,
            detail=f"{_rel(jar, ctx)} 存在，但找不到 java：校验会被跳过",
            fix="装 JRE/JDK 并确认 java 在 PATH 上",
        ))
    else:
        items.append(Item(group="", name="epubcheck", status=OK,
                          detail=f"{_rel(jar, ctx)} + java 就绪"))
    return items


# ── 5. GPU ────────────────────────────────────────────────────────

def check_gpu(ctx: Ctx) -> list[Item]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return [Item(
            group="", name="NVIDIA GPU", status=WARN,
            detail="找不到 nvidia-smi：可能无独显或驱动未装，本地引擎会退 CPU",
            fix="装 NVIDIA 驱动；判断是否真的用上 GPU 要靠显存增量或进程模块表（日志不可信）",
        )]
    rc, out = _run([exe, "--query-gpu=name,memory.total,memory.used,driver_version",
                    "--format=csv,noheader"])
    if rc != 0 or not out:
        return [Item(group="", name="NVIDIA GPU", status=SKIP,
                     detail=f"查询失败：{out[:200]}", fix="更新 NVIDIA 驱动后重跑")]
    lines = [l.strip() for l in out.splitlines() if l.strip()]
    items = []
    for line in lines:
        parts = [p.strip() for p in line.split(",")]
        items.append(Item(group="", name="NVIDIA GPU", status=OK,
                          detail=" / ".join(parts)))
    return items


# ── 6. 数据与成品 ─────────────────────────────────────────────────

def check_data(ctx: Ctx) -> list[Item]:
    items: list[Item] = []
    out = ctx.output_dir
    if not out.is_dir():
        return [Item(
            group="", name="产物根目录", status=WARN,
            detail=f"不存在：{_rel(out, ctx)}（首次运行会自动创建）",
            fix=f'python main.py --input <目录> --output "{out}"',
        )]

    for name, sub in (("Markdown 成品", "books/markdown"), ("EPUB 成品", "books/epub"),
                      ("TXT 成品", "books/txt")):
        d = out / sub
        if d.is_dir():
            n = sum(1 for _ in d.glob("*.md")) if sub.endswith("markdown") else \
                sum(1 for _ in d.iterdir() if _.is_file())
            items.append(Item(group="", name=name, status=OK,
                              detail=f"{n} 个（{_rel(d, ctx)}）"))
        else:
            items.append(Item(group="", name=name, status=WARN,
                              detail=f"目录不存在：{_rel(d, ctx)}",
                              fix="跑一个批次后自动创建；长期缺失说明产出链路没走通"))

    cache = out / "structure_cache"
    if cache.is_dir():
        n = sum(1 for _ in cache.glob("*.json"))
        items.append(Item(group="", name="结构恢复缓存", status=OK, detail=f"{n} 条"))
    else:
        items.append(Item(group="", name="结构恢复缓存", status=WARN,
                          detail="不存在：重输出会重新调 LLM（花额度）"))

    db = out / "batch_ocr.db"
    if not db.is_file():
        items.append(Item(group="", name="状态库", status=WARN,
                          detail=f"不存在：{_rel(db, ctx)}（首次运行自动创建）"))
        return items

    size_mb = round(db.stat().st_size / 1048576, 1)
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        try:
            files_n = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            done_n = conn.execute(
                "SELECT COUNT(*) FROM files WHERE status='done'").fetchone()[0]
            err_n = conn.execute(
                "SELECT COUNT(*) FROM files WHERE status='error'").fetchone()[0]
            proc_n = conn.execute(
                "SELECT COUNT(*) FROM files WHERE status='processing'").fetchone()[0]
            pending_n = conn.execute(
                "SELECT COUNT(*) FROM files WHERE status='pending'").fetchone()[0]
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        items.append(Item(
            group="", name="状态库", status=WARN,
            detail=f"{size_mb}MB，只读打开失败：{type(exc).__name__}: {exc}",
            fix="先退出 GUI/CLI 再重跑（WAL 被独占时只读连接也可能失败）；持续失败考虑备份后重建索引",
        ))
        return items

    items.append(Item(group="", name="状态库", status=OK,
                      detail=f"{size_mb}MB；{files_n} 本（done {done_n} / error {err_n}"
                             f" / pending {pending_n} / processing {proc_n}）"))
    if proc_n:
        items.append(Item(
            group="", name="陈旧 processing 记录", status=WARN,
            detail=f"{proc_n} 本停在 processing：多为上次进程被强杀（坑点 33/55）",
            fix="下次启动批次时 reconcile_stale_processing 会自动收口；也可直接重跑该批",
        ))
    if pending_n:
        items.append(Item(
            group="", name="待处理 pending 记录", status=WARN,
            detail=f"{pending_n} 本停在 pending：任务清单不会显示为可重试",
            fix="启动一次批次即可被收口为 error(interrupted)，之后可正常重试",
        ))

    index = out / ".output-ownership" / "index.json"
    if index.is_file():
        try:
            json.loads(index.read_text(encoding="utf-8"))
            items.append(Item(group="", name="成品归属索引", status=OK,
                              detail=_rel(index, ctx)))
        except Exception as exc:  # noqa: BLE001
            items.append(Item(
                group="", name="成品归属索引", status=FAIL,
                detail=f"JSON 解析失败：{type(exc).__name__}",
                fix="先备份 index.json，再删掉让系统重建；否则同名重输出会另起副本",
            ))
    else:
        items.append(Item(group="", name="成品归属索引", status=WARN,
                          detail="不存在：旧成品会被当成无归属副本",
                          fix="跑一次输出后自动创建"))
    return items


# ── 7. Key 探活（仅 --probe，零解析额度） ──────────────────────────

def _http_get(url: str, key: str, timeout: float = 6.0) -> tuple[int, str]:
    import urllib.error  # noqa: PLC0415
    import urllib.request  # noqa: PLC0415

    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(300).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(300).decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return -1, f"{type(exc).__name__}: {exc}"


def check_probe(ctx: Ctx) -> list[Item]:
    items: list[Item] = []

    key = (ctx.env.get("MINERU_API_KEY") or "").strip()
    if not key:
        items.append(Item(group="", name="MinerU 探活", status=SKIP,
                          detail="未配置 Key，跳过"))
    else:
        from core.mineru_api import DEFAULT_BASE_URL  # noqa: PLC0415
        code, body = _http_get(f"{DEFAULT_BASE_URL}/api/v4/quota", key)
        if code == 200:
            items.append(Item(
                group="", name="MinerU 探活", status=OK,
                detail="鉴权通过（quota 接口不消耗解析额度；user_left_quota 是付费余额，"
                       "免费档恒 0，不代表不可用）",
            ))
        elif code in (401, 403):
            items.append(Item(
                group="", name="MinerU 探活", status=FAIL,
                detail=f"Key 被拒（HTTP {code}）",
                fix="重新复制 MINERU_API_KEY（注意首尾空格）；确认没用到期的旧 Key",
            ))
        else:
            items.append(Item(group="", name="MinerU 探活", status=WARN,
                              detail=f"HTTP {code}：{body[:160]}",
                              fix="网络/服务端问题，稍后重试；不影响本地链出书"))

    cards = _load_cards(ctx)
    raw_layers = ((cards.get("struct_cards") or {}).get("layers")) or []
    for i, layer in enumerate(raw_layers):
        if not isinstance(layer, dict) or not layer.get("enabled", True):
            continue
        name = layer.get("name") or f"L{i + 1}"
        base = (layer.get("base_url") or "").strip()
        key = ((layer.get("api_key") or "").strip()
               or (ctx.env.get((layer.get("api_key_env") or "").strip() or "") or "").strip()
               or (ctx.env.get("STRUCT_LLM_API_KEY") or "").strip())
        if not (base and key):
            items.append(Item(group="", name=f"结构层 {name} 探活", status=SKIP,
                              detail="base_url 或 Key 缺失，跳过"))
            continue
        code, body = _http_get(f"{base.rstrip('/')}/models", key)
        if code == 200:
            items.append(Item(group="", name=f"结构层 {name} 探活", status=OK,
                              detail=f"GET /models 通过（免费）"))
        elif code in (401, 403):
            items.append(Item(group="", name=f"结构层 {name} 探活", status=FAIL,
                              detail=f"Key 被拒（HTTP {code}）",
                              fix=f"核对 {layer.get('api_key_env') or 'STRUCT_LLM_API_KEY'}"))
        elif code in (404, 405, -1):
            items.append(Item(group="", name=f"结构层 {name} 探活", status=SKIP,
                              detail=f"端点未提供 /models（HTTP {code}），改用真实调用才知道",
                              fix="可用「测试」按钮做一次极小真实调用（会产生费用）"))
        else:
            items.append(Item(group="", name=f"结构层 {name} 探活", status=WARN,
                              detail=f"HTTP {code}：{body[:160]}"))

    # 判分/复核卡引用的模型是否还在端点清单里（厂商下线或改名时唯一能自动发现的信号）
    for card in cards.get("judge_cards") or []:
        if not isinstance(card, dict):
            continue
        label = card.get("name") or card.get("id")
        model = str(card.get("model_id") or "").strip()
        base = str(card.get("base_url") or "").strip()
        env_name = str(card.get("api_key_env") or "").strip()
        key = ((ctx.env.get(env_name) or "").strip() if env_name
               else (ctx.env.get("STRUCT_LLM_API_KEY") or "").strip())
        if not (model and base and key):
            items.append(Item(group="", name=f"决策卡 {label} 探活", status=SKIP,
                              detail="模型/端点/Key 缺失，跳过"))
            continue
        try:
            from core.ocr_judge import models_url  # noqa: PLC0415
            url = models_url(base)
        except Exception:  # noqa: BLE001
            url = base.rstrip("/") + "/models"
        code, body = _http_get(url, key)
        if code == 200:
            try:
                ids = {str(x.get("id")).strip()
                       for x in (json.loads(body).get("data") or []) if isinstance(x, dict)}
            except Exception:  # noqa: BLE001
                ids = set()
            if ids and model not in ids:
                items.append(Item(
                    group="", name=f"决策卡 {label} 探活", status=FAIL,
                    detail=f"端点清单里没有 {model}（模型可能已下线/改名）",
                    fix="在卡片行的模型下拉里换一个仍可用的模型"))
            else:
                items.append(Item(group="", name=f"决策卡 {label} 探活", status=OK,
                                  detail=f"{model} 在端点清单中（免费）"))
        elif code in (401, 403):
            items.append(Item(group="", name=f"决策卡 {label} 探活", status=FAIL,
                              detail=f"Key 被拒（HTTP {code}）",
                              fix=f"核对 {env_name or 'STRUCT_LLM_API_KEY'}"))
        elif code in (404, 405, -1):
            items.append(Item(group="", name=f"决策卡 {label} 探活", status=SKIP,
                              detail=f"端点未提供 /models（HTTP {code}），改用真实调用才知道"))
        else:
            items.append(Item(group="", name=f"决策卡 {label} 探活", status=WARN,
                              detail=f"HTTP {code}：{body[:160]}"))
    return items


# ── 7b. 提示词资产 ────────────────────────────────────────────────

def check_prompts(ctx: Ctx) -> list[Item]:
    """提示词是必需资产：缺失时识别引擎跳过 / 结构恢复降级，必须报出来。"""
    base = ctx.root / "prompts"
    if not base.is_dir():
        return [Item(
            group="", name="提示词目录", status=FAIL,
            detail="缺 prompts/：Xiaomi 引擎与结构恢复都会降级",
            fix="从备份恢复 prompts/（xiaomi_ocr.md / structure_system.md）",
        )]
    try:
        from core.prompts import load  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        return [Item(group="", name="提示词加载器", status=FAIL,
                     detail=f"core.prompts 导入失败：{exc}",
                     fix="确认 core/prompts.py 存在且未被损坏")]

    items: list[Item] = []
    for name in ("xiaomi_ocr", "structure_system"):
        try:
            asset = load(name, base_dir=base)
            items.append(Item(group="", name=f"提示词 {name}", status=OK,
                              detail=asset.header))
        except Exception as exc:  # noqa: BLE001
            items.append(Item(
                group="", name=f"提示词 {name}", status=FAIL,
                detail=f"不可用：{exc}",
                fix="首行必须是 <!-- version: N | 日期 | 说明 -->，正文不能为空",
            ))
    return items


# 卡片没有写 api_key_env 时的内置映射（与 GUI `_ENV_KEY_FOR_CARD` 同口径）。
# 顺序即优先级：Key 池变量优先于单 Key。
_CARD_KEY_ENVS = {
    "mineru-ocr": ("MINERU_API_KEYS", "MINERU_API_KEY"),
    "xf-ocr": ("XF_MAAS_API_KEY",),
}


def _card_key_env_names(card: dict) -> list[str]:
    """卡片对应的 .env 变量名（顶层 → extra → 内置映射）。"""
    extra = card.get("extra") or {}
    name = str(card.get("api_key_env") or extra.get("api_key_env") or "").strip()
    if name:
        return [name]
    return list(_CARD_KEY_ENVS.get(str(card.get("id") or "").strip(), ()))


def check_card_protocols(ctx: Ctx) -> list[Item]:
    """卡片协议自洽：协议可判定、有适配器、Key 可解析、判分协议与模型匹配。

    只读、零网络。2026-12-08 的两次事故都属于「配置自相矛盾，跑批才暴露」：
    ① 连接测试把 PaddleOCR-VL / SoMark 当同步 layout_parsing 打（405/404）；
    ② 判分卡换成通用 VLM 却保留 ``mode=jev``，每次判分都拿到自由文本。
    这里把这类矛盾提前到体检，而不是等出书时才看见。
    """
    items: list[Item] = []
    cards = _load_cards(ctx)
    if not cards:
        return [Item(group="", name="模型卡", status=FAIL,
                     detail="model_cards.json 缺失或为空",
                     fix="从仓库恢复 model_cards.json（Key 只在 .env）")]

    sys.path.insert(0, str(ctx.root))
    try:
        from core.engine_lanes import card_api_protocol, card_has_adapter  # noqa: PLC0415
        from core.ocr_judge import resolve_judge_mode  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001 - 体检自身不能抛穿
        return [Item(group="", name="模型卡协议", status=SKIP,
                     detail=f"无法导入 core 模块：{type(exc).__name__}: {exc}")]

    def _key_ok(card: dict) -> bool:
        if (card.get("api_key") or "").strip():
            return True
        return any((ctx.env.get(n) or "").strip() for n in _card_key_env_names(card))

    for card in cards.get("visual_cards") or []:
        if not isinstance(card, dict):
            continue
        name = card.get("name") or card.get("id")
        proto = card_api_protocol(card)
        if proto == "unknown":
            items.append(Item(
                group="", name=f"卡片协议 {name}", status=FAIL,
                detail="判不出接口协议（既不是内置卡，也认不出地址形态）",
                fix="在该卡 extra.api_protocol 声明 doc_async / openai_chat / layout_parsing",
            ))
            continue
        if not card_has_adapter(card.get("id"), card):
            items.append(Item(
                group="", name=f"卡片协议 {name}", status=FAIL,
                detail=f"协议={proto}，但没有引擎适配器（进了池也只会被静默跳过）",
                fix="先在 core/engine_lanes.ADAPTER_CARDS 登记，再让它出现在下拉与池里",
            ))
            continue
        if proto in ("orchestrator", "local"):
            items.append(Item(group="", name=f"卡片协议 {name}", status=OK,
                              detail=f"协议={proto}"))
            continue
        if not _key_ok(card):
            envs = " / ".join(_card_key_env_names(card)) or "对应变量名"
            items.append(Item(
                group="", name=f"卡片协议 {name}", status=FAIL,
                detail=f"协议={proto}，但 Key 未配置（卡片与 .env 均无）",
                fix=f"在 .env 配 {envs}",
            ))
            continue
        items.append(Item(group="", name=f"卡片协议 {name}", status=OK,
                          detail=f"协议={proto}"))

    layers = [l for l in ((cards.get("struct_cards") or {}).get("layers") or [])
              if isinstance(l, dict) and l.get("enabled", True)]
    layer_envs = {str(l.get("api_key_env") or "").strip() for l in layers}

    for card in cards.get("judge_cards") or []:
        if not isinstance(card, dict):
            continue
        name = card.get("name") or card.get("id")
        model = str(card.get("model_id") or "").strip()
        env_name = str(card.get("api_key_env") or "").strip()
        if not model:
            items.append(Item(group="", name=f"决策卡 {name}", status=FAIL,
                              detail="没有填模型 ID",
                              fix="在卡片行下拉里选一个已配置的模型"))
            continue
        if not _key_ok(card):
            items.append(Item(group="", name=f"决策卡 {name}", status=FAIL,
                              detail=f"Key 未配置（需要 {env_name or '对应变量名'}）",
                              fix=f"在 .env 配 {env_name}"))
            continue
        # 引用了 STRUCT_LLM_KEY_*，但启用结构层里没人再用这个变量 → 那条层被删了
        if env_name.startswith("STRUCT_LLM_KEY_") and env_name not in layer_envs:
            items.append(Item(
                group="", name=f"决策卡 {name}", status=FAIL,
                detail=f"引用的结构层已删除（{env_name} 不再被任何启用层使用）",
                fix="把卡片切到一个仍存在的层，或换用独立 Key 的端点",
            ))
            continue
        if card.get("type") == "judge" or card.get("id") == "jev-judge":
            mode, source = resolve_judge_mode(model, (card.get("extra") or {}).get("mode"))
            if source == "auto_downgrade":
                items.append(Item(
                    group="", name=f"决策卡 {name}", status=WARN,
                    detail=f"卡片声明 jev，但 {model} 不实现 minicpm_ocr_jev 扩展"
                           "（运行时会自动降级 generic）",
                    fix="把卡片 extra.mode 改成 generic，避免每次判分都靠兜底",
                ))
                continue
            items.append(Item(group="", name=f"决策卡 {name}", status=OK,
                              detail=f"协议={mode} · 模型={model}"))
            continue
        items.append(Item(group="", name=f"决策卡 {name}", status=OK,
                          detail=f"模型={model} · Key={env_name or '默认'}"))
    return items


def check_chain_consistency(ctx: Ctx) -> list[Item]:
    """链路自洽：退役卡、重复卡、逐页卡误入分发链、缺适配器/Key 的链项。

    复用 core.ocr_chains 的解析与诊断，避免体检与运行时两套判据。
    只读、零网络；预览模式（无 engine_map）的结果按 diagnostics/inert 展示。
    """
    items: list[Item] = []
    sys.path.insert(0, str(ctx.root))
    try:
        from core.ocr_chains import load_chain_config, resolve_chains  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001 - 体检自身不能抛穿
        return [Item(group="", name="链路自洽", status=SKIP,
                     detail=f"无法导入 core.ocr_chains：{type(exc).__name__}: {exc}")]
    try:
        cfg_path = ctx.root / "config.yaml"
        if not cfg_path.exists():
            return [Item(group="", name="链路自洽", status=SKIP,
                         detail="config.yaml 不存在")]
        spec = load_chain_config(cfg_path)
        cards = _load_cards(ctx)
        resolved = resolve_chains(spec, cards=cards)
    except Exception as exc:  # noqa: BLE001 - 配置异常应显示，不阻断其他检查
        return [Item(group="", name="链路自洽", status=FAIL,
                     detail=f"链配置解析失败：{exc}", fix="检查 config.yaml 的 ocr 段")]

    for d in spec.diagnostics:
        if d.code in ("duplicate_card", "retired_card", "invalid_fallback_order",
                      "invalid_lane_order"):
            items.append(Item(group="", name=f"链路配置 {d.code}", status=WARN,
                              detail=d.message, fix="在 GUI「引擎链管理」里修正顺序"))

    for inert in resolved.inert:
        if inert.reason.startswith("主引擎自身") or "预览" in inert.reason:
            continue
        items.append(Item(group="", name=f"链上无效项 {inert.card_id}", status=WARN,
                          detail=inert.reason,
                          fix="在 GUI「引擎链管理」里移除或修正该卡"))

    if not items:
        items.append(Item(group="", name="链路自洽", status=OK,
                          detail=f"分发 {len(resolved.dispatch)} · 前置 "
                                 f"{len(resolved.early_document)} · 逐页 "
                                 f"{len(resolved.local_page)} · 后置 "
                                 f"{len(resolved.post_document)}"))
    return items


CHECKS = (
    ("解释器与依赖", check_interpreters),
    ("Key 与卡片", check_keys),
    ("配置有效性", check_config),
    ("链路自洽", check_chain_consistency),
    ("卡片协议自洽", check_card_protocols),
    ("引擎与交付资产", check_assets),
    ("提示词资产", check_prompts),
    ("GPU", check_gpu),
    ("数据与成品", check_data),
)


# ── 渲染 ──────────────────────────────────────────────────────────

def _count(items: list[Item], status: str) -> int:
    return sum(1 for i in items if i.status == status)


def render_markdown(items: list[Item], ctx: Ctx) -> str:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        "# batch_ocr 健康自检报告",
        "",
        f"- 生成时间：{stamp}",
        f"- 项目根：{sanitize(str(ctx.root), ctx)}",
        f"- 产物根：{sanitize(str(ctx.output_dir), ctx)}",
        f"- 结论：通过 {_count(items, OK)} / 警告 {_count(items, WARN)}"
        f" / 失败 {_count(items, FAIL)} / 未能检查 {_count(items, SKIP)}",
        "",
        "> 本报告只读生成：未修改任何业务数据，未发起付费调用"
        + ("（--probe 只用了不消耗解析额度的鉴权端点）" if ctx.probe else "（未联网）"),
        "",
        "## 汇总",
        "",
        "| 检查项 | 结论 | 说明 |",
        "|---|---|---|",
    ]
    for it in items:
        detail = it.detail.replace("|", "\\|")
        lines.append(f"| {it.name} | {it.status} | {detail} |")

    lines += ["", "## 明细与修复", ""]
    current = None
    for it in items:
        if it.group != current:
            current = it.group
            lines += [f"### {current or '其他'}", ""]
        mark = {OK: "OK", WARN: "WARN", FAIL: "FAIL", SKIP: "SKIP"}[it.status]
        lines.append(f"- **[{mark}] {it.name}** — {it.detail}")
        if it.fix:
            lines.append(f"  - 修复：{it.fix}")
    lines += ["", "---", "由 scripts/health_report.py 生成；改判定口径时同步更新测试。", ""]
    return sanitize("\n".join(lines), ctx)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="batch_ocr 项目健康度自检（只读、默认零付费）")
    ap.add_argument("--root", type=Path, default=ROOT, help="项目根（默认脚本上级）")
    ap.add_argument("--output-dir", type=Path, default=None, help="产物根（默认 <root>/output）")
    ap.add_argument("--out", type=Path, default=None, help="报告路径（默认 output/quality_audit/）")
    ap.add_argument("--probe", action="store_true", help="做免费 Key 探活（只验鉴权，不耗解析额度）")
    ap.add_argument("--json", action="store_true", help="stdout 输出 JSON（报告仍写文件）")
    args = ap.parse_args(argv)

    root = args.root.resolve()
    sys.path.insert(0, str(root))
    from core.env_loader import load_env  # noqa: PLC0415

    load_env(root / ".env")

    out_dir = (args.output_dir or (root / "output")).resolve()
    ctx = Ctx(root=root, output_dir=out_dir, env=dict(os.environ), probe=args.probe)

    items: list[Item] = []
    for group, fn in CHECKS + ((("Key 探活", check_probe),) if args.probe else ()):
        try:
            got = fn(ctx)
            for it in got:
                it.group = group
                it.detail = sanitize(it.detail, ctx)
                it.fix = sanitize(it.fix, ctx)
            items.extend(got)
        except Exception as exc:  # noqa: BLE001 - 一项失败不能连坐
            items.append(Item(
                group=group, name=f"{group}（整体）", status=SKIP,
                detail=sanitize(f"{type(exc).__name__}: {exc}", ctx),
                fix="按报错修这一项自身；其余检查项不受影响",
            ))

    report = render_markdown(items, ctx)
    out_path = args.out
    if out_path is None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        out_path = out_dir / "quality_audit" / f"health_{stamp}.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(report, encoding="utf-8")

    if args.json:
        print(json.dumps({
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "probe": ctx.probe,
            "summary": {s: _count(items, s) for s in (OK, WARN, FAIL, SKIP)},
            "items": [asdict(it) for it in items],
            "report": str(out_path),
        }, ensure_ascii=False, indent=2))
    else:
        print(report)
        print(f"报告已写入：{out_path}")

    return 1 if _count(items, FAIL) else 0


if __name__ == "__main__":
    sys.exit(main())
