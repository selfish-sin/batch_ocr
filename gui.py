"""批量 OCR 处理系统 GUI — 识别 · 生成 · 用量
"""
import os, sys, json, subprocess, threading, time, re, sqlite3, csv, io, queue
import logging
from pathlib import Path
from core.mineru_api import DAILY_FILE_CAP
# 导入期 PDF 体检（拖入那一刻就拦下「下载没下完」的半成品，坑点 52）。
# 顶层直接引：pdf_utils 的重量依赖（fitz/numpy）都在函数内延迟导入。
from core.pdf_utils import precheck_pdf
from core.scanner import scan_directory
from core.utils import atomic_write_text, page_hint

# 模块级 logger：导入期体检放行、拦下清单、结算补拉 DB 等分支都要写日志。
# 之前三处 logger.* 全靠「运行时没走到」才没炸（ruff F821 抓到）；except 里
# 再抛 NameError 会掩盖原始错误，正是坑点 48 那类显示层拖垮主流程的形态。
logger = logging.getLogger(__name__)

# Windows 下隐藏控制台黑窗口：必须在任何 heavy import 之前执行，
# 否则启动阶段（导入 tkinterdnd2 等）黑窗会一直可见。start.bat 一闪即退后，
# 这里是 `python gui.py` 等直接启动方式的兜底。
if sys.platform == "win32":
    import ctypes
    try:
        _hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if _hwnd:
            ctypes.windll.user32.ShowWindow(_hwnd, 0)  # SW_HIDE
    except Exception:
        pass

import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk

# GUI 进程自身也要加载 .env：结构层 Key 状态显示 / 「测试」按钮 / 送图自检
# 都直接读 os.environ。批处理是另一条子进程（main.py 导入时各自 load_env），
# 此处不加载的话，Key 只存 .env 时界面会误报「无Key」且测试必然失败。
from core.env_loader import load_env
from core.ocr_chains import (
    ChainConfig, chain_config_from_mapping, load_chain_config,
    local_page_card_ids, resolve_chains, save_chain_config,
)
from core.runtime_paths import (
    default_output_dir, ensure_runtime_files, is_frozen, resource_root,
    writable_root,
)

# 冻结态首次运行先把包内默认模板落到 EXE 同目录；已存在文件绝不覆盖
ensure_runtime_files()
load_env()

# 输出能力（用于"从缓存重输出"功能）——只引入输出相关模块，不拉 OCR/openai
try:
    from core.database import Database
    from core.output_manager import save_markdown_output, save_txt_output
    HAS_OUTPUT_LIBS = True
except Exception as _e:  # 缺依赖也不影响主流程
    HAS_OUTPUT_LIBS = False
    Database = None
    save_markdown_output = None
    save_txt_output = None

# tkinterdnd2: 可靠的 Tkinter 原生拖拽支持
try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except ImportError:
    HAS_DND = False

# 托盘图标 + 桌面通知（pystray 缺失时功能降级，不影响主流程）
try:
    from core.desktop_notify import Notifier
    from core.tray_icon import TrayIcon
except Exception:
    Notifier = None
    TrayIcon = None

# UI 图标：统一取 Windows 系统图标字体（Segoe Fluent Icons / MDL2）渲染
# 的线性图标；字体或 Pillow 缺失时 available() 为 False，全 GUI 退回纯文字。
try:
    from core import ui_icons as UI_ICONS
except Exception:
    UI_ICONS = None

# 单实例：重复点击桌面图标 → 唤起已有进程的主窗口，不另开新进程
try:
    from core.single_instance import (is_first_instance, signal_show_window,
                                      create_show_event, wait_show_event,
                                      batch_mutex_name, is_busy,
                                      launch_guard_name, try_lock, unlock)
except Exception:
    is_first_instance = lambda *a, **k: True
    signal_show_window = lambda *a, **k: None
    create_show_event = lambda *a, **k: None
    wait_show_event = lambda *a, **k: False
    batch_mutex_name = lambda *a, **k: ""
    is_busy = lambda *a, **k: False
    launch_guard_name = lambda *a, **k: ""
    try_lock = lambda *a, **k: True
    unlock = lambda *a, **k: None

# 用户数据统一落在可写根：源码态=项目根，冻结态=EXE 同目录
_RUNTIME_ROOT = str(writable_root())
_RESOURCE_ROOT = str(resource_root())

HISTORY_FILE = os.path.join(_RUNTIME_ROOT, ".gui_history.json")

# 跳过当前文件的信号文件路径（main.py 监听这个文件存在就跳过当前文件）
# 内容两种格式：空/时间戳 = 跳过「当前这本」（旧语义）；
# JSON {"files": [绝对路径...]} = 精确取消名单（单独取消某一本，其他书照跑）。
SKIP_SIGNAL_FILE = os.path.join(_RUNTIME_ROOT, ".skip_signal")


def _read_cancel_targets():
    """读取精确取消名单（规范化绝对路径）；空/旧格式 → 空集。"""
    try:
        with open(SKIP_SIGNAL_FILE, "r", encoding="utf-8") as f:
            raw = f.read().strip()
    except OSError:
        return set()
    if not raw:
        return set()
    try:
        data = json.loads(raw)
    except ValueError:
        return set()
    files = data.get("files") if isinstance(data, dict) else data
    if not isinstance(files, list):
        return set()
    return {os.path.normcase(os.path.abspath(p)) for p in files
            if isinstance(p, str) and p.strip()}
# 书级暂停信号（main.py 只在书边界检查：不打断已提交的云端块）
PAUSE_SIGNAL_FILE = os.path.join(_RUNTIME_ROOT, ".pause_signal")


MODEL_CARDS_FILE = os.path.join(_RUNTIME_ROOT, "model_cards.json")

# .env 路径提成常量：_sync_env_file 原先写死 dirname(__file__)，导致任何构造
# GUI 的测试都会去改写真实 .env（内容虽只重写已有键，但不该让单测碰用户 Key 文件）
ENV_FILE = os.path.join(_RUNTIME_ROOT, ".env")

# 主窗口/任务栏图标（与托盘、桌面快捷方式同款品牌图标）
WINDOW_ICON_FILE = os.path.join(_RESOURCE_ROOT,
                                "QQ_1783700246356_256x256.ico")

# ── GUI 行为配置（config.yaml 的 gui: 段，缺字段用内置默认，不崩）────────
_GUI_CONFIG_FILE = os.path.join(_RUNTIME_ROOT, "config.yaml")

# 多批次并行（「批次」页签）总开关。
#   False = 界面与旧版完全一致：不注册页签、主批次不加 --batch-id、
#           日志仍写共用的 batch_ocr.log（后端 --batch-id/--primary 能力保留，只是 GUI 不用）。
#   True  = 恢复批次页签与多批次面板；代码一直保留，不需要回滚。
ENABLE_BATCH_TAB = False


def _load_gui_config():
    """读取 config.yaml 的 gui: 段；文件缺失/损坏时返回内置默认。"""
    default = {
        "tray": {"enabled": True, "close_to_tray": True},
        "notifications": {"enabled": True, "min_interval_seconds": 10},
        # 多批次并行上限：同时跑的批次数（含「处理」页签的主批次）
        "batches": {"max_concurrent": 4},
    }
    try:
        import yaml
        with open(_GUI_CONFIG_FILE, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        gui = cfg.get("gui") or {}
        tray = dict(default["tray"])
        tray.update(gui.get("tray") or {})
        notif = dict(default["notifications"])
        notif.update(gui.get("notifications") or {})
        batches = dict(default["batches"])
        batches.update(gui.get("batches") or {})
        return {"tray": tray, "notifications": notif, "batches": batches}
    except Exception:
        return default


def _save_auto_dispatch(lane_order, max_lanes):
    """自动分发池保存的薄封装：统一走 core.ocr_chains.save_chain_config。

    保留原签名与「成功 None / 失败错误串」契约，避免 GUI 弹窗与既有测试改动。
    """
    try:
        current = load_chain_config(_GUI_CONFIG_FILE)
        new = ChainConfig(
            fallback_order=current.fallback_order,
            dispatch_order=tuple(str(c) for c in lane_order),
            max_lanes=max(0, int(max_lanes)),
            enabled=current.enabled,
            mineru_fallback=current.mineru_fallback,
            policy=current.policy,
        )
        result = save_chain_config(new, _GUI_CONFIG_FILE)
        return None if result.ok else result.message
    except Exception as exc:  # noqa: BLE001 — 写配置失败应回显而不是崩界面
        return str(exc)


def _load_auto_dispatch():
    """读 config.yaml 的自动分发配置；缺失返回 (空列表, 4)。

    只读 `ocr.engines.auto_dispatch`（与 main.py 实际读取位置一致，
    不兼容旧的 `ocr.auto_dispatch`——否则能读到却存不回去）。
    """
    import yaml
    with open(_GUI_CONFIG_FILE, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    ocr = cfg.get("ocr") or {}
    dispatch = ((ocr.get("engines") or {}).get("auto_dispatch") or {})
    order = [str(x).strip() for x in (dispatch.get("lane_order") or []) if str(x).strip()]
    raw_lanes = dispatch.get("max_lanes", 4)
    try:
        lanes = int(raw_lanes)
    except (TypeError, ValueError):
        lanes = 4
    return order, lanes


def _auto_pool_adapters(cards=None):
    """自动分发池可选的卡 id：有适配器、非本地/退役的云卡。

    过去这里只返回 AUTO_POOL_ORDER 两家，新加的 PaddleOCR-VL / SoMark
    即使有适配器也显示不出来。现在按当前卡片动态发现，同时保留默认顺序；
    自建卡只要 `extra.engine` 绑定了已实现引擎，也会出现在候选里。
    """
    from core.engine_lanes import auto_pool_candidates
    return auto_pool_candidates(cards)


def _auto_dispatch_active(order, cards=None):
    """把 lane_order 拆成（真正会参与分发的项, 被忽略的无效项）。

    main.py 只按 id 查 engine_map；查不到的卡不会报错，会兜底成本地逐页。
    界面据此把无效项显式标出来（而不是当成正常参与项显示）。
    """
    from core.engine_lanes import canonical_card_id
    adapters = {canonical_card_id(c) for c in _auto_pool_adapters(cards)}
    norm = [canonical_card_id(str(c).strip()) for c in order if str(c).strip()]
    return ([c for c in norm if c in adapters],
            [c for c in norm if c not in adapters])


# 自动分发并发（auto-ocr 卡）：config.yaml 的 ocr.auto_dispatch.max_lanes。
# 0/1 = 关闭（单 lane 串行换引擎）；>1 = 按书分给 N 个引擎同时跑。
# ★候选池只有一家时直接返回 0：开 lane 只会让「同时处理几本书」失效
#   （文档级 lane 恒 1 本书），界面调了没反应比不调更糟。
def _auto_lane_count():
    try:
        import yaml
        with open(_GUI_CONFIG_FILE, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        ocr = cfg.get("ocr") or {}
        dispatch = ((ocr.get("engines") or {}).get("auto_dispatch")
                    or ocr.get("auto_dispatch") or {})
        order = dispatch.get("lane_order") or []
        if not isinstance(order, (list, tuple)):
            order = []
        # 只数「有适配器」的项：无效项写进 lane_order 也不会被 main 路由过去，
        # 按原始长度算会让界面以为开了多 lane、实际只有一家在跑。
        active, _inert = _auto_dispatch_active(
            [str(x).strip() for x in order if str(x).strip()])
        if len(active) <= 1:
            return 0
        raw = dispatch.get("max_lanes", 4)
        return max(0, int(raw or 0))
    except Exception:
        return 4


# ── 并发场景预设（批次面板「并发方案」下拉的唯一数据源）───────────────
# 为什么要有这张表：并发共有三个旋钮，彼此会互相覆盖，用户既不懂「lane」也
# 无法判断「调了到底有没有用」。这里把「明天想怎么跑」翻译成一组确定的值，
# 选完就不再需要理解后面三个数字；只有「自定义」才需要自己动。
#   cloud_inflight = 同一云端账号同时上传任务数（main.py --cloud-inflight）
#   workers        = 同时处理几个文件（main.py --workers）
#   ocr_workers    = 单个文件内同时识别几页（main.py --ocr-workers；云端逐页默认 2）
_CONC_PRESETS = (
    {"label": "自动分发（推荐）", "cloud_inflight": 2, "workers": 4,
     "ocr_workers": 2,
     "hint": "各家云各跑一本（谁先跑完谁领下一本），逐页云单本内 2 页并行"},
    {"label": "最稳（一收一出）", "cloud_inflight": 1, "workers": 1,
     "ocr_workers": 1,
     "hint": "同一账号前一个任务返回结果才传下一个，一次只跑 1 本"},
    {"label": "只跑本地", "cloud_inflight": 1, "workers": 2, "ocr_workers": 4,
     "hint": "不用云端、全本地引擎时用：2 本并行、单页并发 4"},
    {"label": "自定义", "cloud_inflight": 0, "workers": 0, "ocr_workers": 0,
     "hint": "下面三个旋钮由你决定（改动任意一个都会切到这里）"},
)

# 本地逐页链：单一事实源在 core.ocr_chains（不再硬编码、不再读错路径）。
_local_ocr_cache = None


def _local_ocr_ids():
    global _local_ocr_cache
    if _local_ocr_cache is not None:
        return _local_ocr_cache
    try:
        ids = frozenset(local_page_card_ids())
    except Exception as exc:  # noqa: BLE001 — 显示层读配置失败不应拖垮主流程
        logger.warning("读取本地逐页链失败：%s", exc)
        ids = frozenset(("xiaomi-ocr", "rapid-ocr"))
    _local_ocr_cache = ids
    return _local_ocr_cache


# 云端端点已知的「具体接口后缀」：测试/取列表前收敛成根地址，
# 否则会拼出 /v1/chat/completions/models 这类不存在的路径。
_ENDPOINT_SUFFIXES = ("/layout_parsing", "/document-parse",
                      "/chat/completions", "/completions")


def _card_base_url(card):
    """卡片的 Base URL：顶层优先，历史卡片只写在 extra.base_url。

    xf-ocr 等卡片没有顶层 base_url，旧代码直接
    card.get("base_url", "") 拿到空串，再拼成 "/layout_parsing"，
    requests 抛 Invalid URL: No scheme supplied，被误报成网络故障。
    """
    for value in (card.get("base_url"), (card.get("extra") or {}).get("base_url")):
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _normalize_url(url):
    """补 scheme、去尾斜杠；空串原样返回空串。

    漏写 https:// 时 requests 同样报 No scheme supplied，这里自动补全，
    让诊断落在真实的连接/鉴权问题上，而不是「检查代理/VPN」。
    """
    text = str(url or "").strip()
    if not text:
        return ""
    if text.startswith("//"):
        return "https:" + text
    if "://" not in text:
        return "https://" + text
    return text.rstrip("/")


def _api_root(url):
    """把具体接口端点（chat/completions、layout_parsing 等）收敛成根地址。"""
    text = _normalize_url(url)
    for suffix in _ENDPOINT_SUFFIXES:
        if text.endswith(suffix):
            return text[: -len(suffix)]
    return text


def _is_unisound_async_endpoint(base_url, card=None):
    """是否云知声 MaaS 的「异步文档解析」接口（u2-ocr）。

    按地址判定而不是卡片 id：用户自建卡的 id 是 `custom_<ts>`，不可靠。
    官方接口是上传 → 建任务 → 轮询，没有同步 /layout_parsing（实测 404
    path error），所以连接测试不能套 MinerU 那套探针。

    主机名判定复用 `core.engine_lanes.is_unisound_endpoint`，避免 GUI 与
    自动分发池两处口径漂移（子串匹配会把 `unisound.com.example` 也算进来）。
    """
    from core.engine_lanes import is_unisound_endpoint
    if is_unisound_endpoint(base_url):
        return True
    kind = ((card or {}).get("extra") or {}).get("ocr_api")
    return str(kind or "") == "unisound_async"


def card_probe_plan(card):
    """连接测试该打哪个端点：返回 ``(kind, endpoint, note)``，纯函数不联网。

    协议判定交给 ``core.engine_lanes.card_api_protocol``（单一事实源），这里只
    把协议落到具体探针：

    | kind            | 探针                                   | 是否消耗额度 |
    |-----------------|----------------------------------------|--------------|
    | local           | 不发请求                               | 否 |
    | orchestrator    | 只列池内引擎，不发请求                  | 否 |
    | mineru          | POST 批量上传空文件列表                 | 否 |
    | paddle          | GET 一个不存在的 jobId                  | 否 |
    | somark          | POST /usage（表单 api_key）             | 否 |
    | unisound        | 上传一张 64px 白图 → 建任务 → 轮询一次   | 极小 |
    | openai_chat     | POST 32px 白图到 /chat/completions      | 极小 |
    | layout_parsing  | POST 白图到 /layout_parsing             | 极小 |
    | unknown         | 不发请求，提示补 extra.api_protocol     | 否 |

    ★2026-12-08 之前这里缺失，兜底拼 ``/layout_parsing`` 把 PaddleOCR-VL 打成
    405、SoMark 打成 404——异步任务型接口没有同步 layout_parsing。
    """
    from core.engine_lanes import canonical_card_id, card_api_protocol, card_engine_id

    proto = card_api_protocol(card)
    base = _normalize_url(_card_base_url(card))
    cid = canonical_card_id(card.get("id"))

    if proto in ("local", "orchestrator"):
        return proto, "", ""

    if proto == "doc_async":
        engine = card_engine_id(card)
        if cid == "mineru-ocr" or engine == "mineru":
            return "mineru", base, ""
        if cid == "paddleocr-vl-1.8" or engine == "paddleocr-vl":
            return "paddle", base, ""
        if cid == "somark-ocr" or engine == "somark":
            return "somark", base, ""
        if cid == "teleocr-parse" or engine == "teleocr-parse":
            return "teleocr", base, "文档级异步查询探针（零额度）"
        if engine == "unisound":
            return "unisound", base, ""
        return "unknown", base, "文档级引擎，但没有对应探针"

    if proto == "openai_chat":
        endpoint = base
        if not endpoint.endswith("/chat/completions"):
            endpoint = endpoint.rstrip("/") + "/chat/completions"
        return "openai_chat", endpoint, ""

    if proto == "layout_parsing":
        endpoint = base
        if not endpoint.endswith("/layout_parsing"):
            endpoint = endpoint.rstrip("/") + "/layout_parsing"
        return "layout_parsing", endpoint, ""

    return "unknown", base, ""


def _auto_lane_order():
    """``ocr.engines.auto_dispatch.lane_order``（与 main.py:3575/4198 同一事实源）。"""
    try:
        import yaml
        with open(_GUI_CONFIG_FILE, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        engines = ((cfg.get("ocr") or {}).get("engines") or {})
        lanes = (engines.get("auto_dispatch") or {}).get("lane_order") or []
        return [str(x) for x in lanes if str(x).strip()]
    except Exception:
        return []


# 云知声 base_resp.status_code → (是否可用, 标题, 处置建议)。
# 100105 来自 2026-11-29 实测（上传成功、建任务被拒：模型未开通）。
_UNISOUND_CODE_HINTS = {
    100001: (False, "❌ 参数错误（100001）", "请求参数不被接受：核对 model（u2-ocr）与 file_id"),
    100101: (False, "❌ 鉴权失败（100101）", "Key 无效或已过期：去控制台重新生成"),
    100104: (False, "❌ 账户欠费（100104）",
             "额度用尽/欠费：去 https://maas.unisound.com/admin/finance/overview 充值后重试"),
    100105: (False, "❌ 模型未开通（100105）",
             "这个 Key 没有该模型权限：核对 model id 是否与控制台已开通的模型一致（u2 实测无权限）"),
    100110: (True, "⏳ 5 小时上限（100110）",
             "当前模型 5 小时使用限额已满，到重置时间后再试；也可换用其他已开通模型"),
    100301: (False, "❌ 路径错误（100301）",
             "接口路径不对：Base URL 应是 https://maas-api.unisound.com/v1"),
    100501: (True, "⚠ 触发限流（100501）", "Key 有效，但 RPM 超限：稍后重试"),
    100999: (False, "❌ 服务端错误（100999）", "平台内部错误：稍后重试"),
}


def _unisound_probe_verdict(payload):
    """把云知声 base_resp 翻译成 (ok, 标题, 说明)。纯函数，便于单测覆盖。"""
    base = (payload or {}).get("base_resp") or {}
    code = base.get("status_code")
    if code in (0, "0"):
        return True, "✅ 接口可用（base_resp=0）", ""
    if code in _UNISOUND_CODE_HINTS:
        return _UNISOUND_CODE_HINTS[code]
    msg = str(base.get("status_msg") or "").strip()
    return False, f"❌ 接口返回错误（{code}）", msg[:200] or "未提供错误详情"


def _ocr_engine_cfg():
    """config.yaml 的 ocr.engines：与 main.py / extra_engines 同一事实源。

    modelbest 实际运行读的是这里（卡片上的 Base URL 只是展示），
    连接测试必须打同一个端点，否则测通了跑起来照样 404。
    """
    try:
        import yaml
        with open(_GUI_CONFIG_FILE, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        engines = (cfg.get("ocr") or {}).get("engines") or {}
        return engines if isinstance(engines, dict) else {}
    except Exception:
        return {}


def normalize_key_pool(items):
    """收敛 API Key 池：接受 .env 原始串或字符串列表，去空白/去重、保序。

    池顺序就是轮换顺序（第一位是主 key），所以只去重、绝不排序。
    同一把 Key 出现两次只会让轮换白跳一格，重复项直接丢弃。
    """
    if isinstance(items, str):
        parts = re.split(r"[,;\r\n]+", items)
    else:
        parts = []
        for item in items or []:
            parts.extend(re.split(r"[,;\r\n]+", str(item)))
    out, seen = [], set()
    for part in parts:
        key = part.strip().strip('"').strip("'")
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def card_display_options(cards, pool_key="visual_cards", max_label=16):
    """模型下拉的 [(显示名, card_id)]：显示 name，id 仅用于重名消歧。

    用户改的是卡片「显示名称」，下拉却显示 id（custom_<ts>）会让人误以为
    改名没生效。此函数把显示与存储分开：展示 name，落盘/传参仍用 id。
    与行级下拉 `_task_card_options` 共用同一口径，避免两处漂移。
    """
    out, seen = [], set()
    for c in (cards or {}).get(pool_key, []) or []:
        cid = (c.get("id") or "").strip()
        if not cid:
            continue
        label = (c.get("name") or cid).strip()
        if len(label) > max_label:
            label = label[:max_label] + "…"
        if label in seen:
            label = f"{label} [{cid}]"
        seen.add(label)
        out.append((label, cid))
    return out


def slot_id_for_label(label_maps, slot_key, label):
    """选中显示名 → card_id；映射不存在/标签未命中返回空串。

    单独成函数是为了让「映射刷新后仍能解析新卡片」可被纯函数测试覆盖——
    事件回调里若捕获初始 dict，卡片池增删后新增卡片会解析失败（审查发现）。
    """
    return (label_maps or {}).get(slot_key, {}).get(label, "")


# F4：LLM/引擎 error_type → 人话（日志分类呈现，用户是非工程师）
_ERROR_TYPE_HUMAN = {
    "missing_api_key": "未配置 API Key",
    "rate_limited": "限流，已自动退避",
    "network_error": "网络不通",
    "timeout": "请求超时",
    "auth_error": "鉴权失败（Key 无效或过期）",
    "quota_error": "额度不足",
    "sensitive_content": "内容被安全策略拦截",
    "server_error": "服务端错误",
    "endpoint_error": "端点不存在（检查 Base URL）",
    "json_parse_error": "模型输出无法解析为 JSON",
    "quality_gate_exhausted": "质检门多次未通过",
    "empty_response": "模型返回了空内容",
    "cooldown": "限流冷却中",
}

# 复核原因 → 处理建议（结算页直接呈现，用户无需再翻文件/日志）
_REVIEW_ADVICE = (
    ("LLM 结构恢复失败", "重新生成试试；仍失败建议人工核对章标题"),
    ("质检门放行", "章节结构存疑，建议人工核对目录后重新生成"),
    ("字数守恒", "部分页未被正文纳入，建议核对缺页/空白页"),
    ("识别未完成页", "有识别失败页，建议重跑该书或核对缺页"),
    ("识别未完成", "有识别失败页，建议重跑该书或核对缺页"),
)


def _review_advice(reason: str) -> str:
    """复核原因 → 一句话处理建议；无匹配返回空串（不显示箭头）。"""
    for key, adv in _REVIEW_ADVICE:
        if key in reason:
            return adv
    return ""


def format_review_lines(review_books, limit=5):
    """需复核书目 → 展示行列表（结算页与批次完成面板共用，含处理建议箭头）。"""
    books = review_books or []
    lines = []
    for rb in books[:limit]:
        lines.append(
            f"{rb.get('file', '')[:44]} · {rb.get('mode')} · "
            f"守恒 {rb.get('ratio')} · {rb.get('chapters')} 章")
        for r in rb.get("reasons") or []:
            adv = _review_advice(r)
            lines.append(f"    · {r}" + (f"  → {adv}" if adv else ""))
    extra = len(books) - limit
    if extra > 0:
        lines.append(f"    …另有 {extra} 本，见日志黄色/红色行")
    return lines


# ── 失败原因归因（坑点 52）──────────────────────────────────
# 用户原话：「尽量把所有的失败原因都标注上，之前往往就是日志前面出现的
# 错误」——末梢那句「文本识别异常: <某异常>」是**症状**不是病根，病根在更早
# 的行里（分块上传失败 / 额度打满 / 文件打不开 / 鉴权失败）。所以这里按
# **时间序全量留存**、不去重成「最后一条」：展示时第一条＝最早那条＝根因。
#
# 三路归因合并到同一份档案，缺一路就会漏：
#   ① 运行期日志的 ERROR/WARNING 行（最早、最全，含子进程里的引擎告警）
#   ② main.py 的 [STATUS] reason=（结构化权威，失败那一刻发）
#   ③ 结算时从 DB 只读拉 error_msg（覆盖部分页失败等 GUI 没见到行的路径）
_FAIL_ADVICE = (
    ("识别未完成", "部分页识别失败——重跑该书；反复失败查引擎或额度"),
    ("recognize failed pages", "部分页识别失败——重跑该书"),
    ("页数为 0", "文件没下载完——等下载完成再重新导入"),
    ("下载还没下完", "文件没下载完——等下载完成再重新导入"),
    ("尾部结束标记", "PDF 尾部缺失，下载未完成——重新下载"),
    ("%%EOF", "PDF 尾部缺失，下载未完成——重新下载"),
    ("残缺", "文件残缺——重新下载"),
    ("打不开", "文件可能已损坏或格式不支持——换文件或重新下载"),
    ("Failed to open file", "源文件打不开——可能已移动、删除或下载未完成"),
    ("encrypted", "PDF 已加密——先解密再导入"),
    ("加密", "PDF 已加密——先解密再导入"),
    ("额度", "MinerU 今日额度用尽——可改走本地引擎或明天再跑"),
    ("quota", "MinerU 今日额度用尽——可改走本地引擎或明天再跑"),
    ("401", "API Key 鉴权失败——去「模型」页检查 Key"),
    ("鉴权", "API Key 鉴权失败——去「模型」页检查 Key"),
    ("块失败", "云端分块解析失败——重跑该书"),
    ("上传", "上传失败（多为网络或体积）——重跑该书"),
    ("超时", "超时——重跑该书"),
    ("timeout", "超时——重跑该书"),
    ("[Errno 22]", "子进程输出通道断开（多为 GUI 被关/管道破裂）——重跑该书"),
    ("Invalid argument", "子进程输出通道断开——重跑该书"),
    ("No module named", "运行环境缺依赖——装上依赖后重跑"),
    ("page_blocks 为空", "上游 0 页或结果未落库——查该书识别日志与源文件"),
    ("NoneType", "代码内部空指针——查日志区该书的第一条错误行"),
    ("磁盘", "磁盘/IO 问题——检查剩余空间后重跑"),
    ("源文件找不到", "源文件已被移动、改名或删除——从现在的位置重新导入"),
    ("不存在", "源文件已被移动或删除——重新导入"),
    ("no such file", "源文件已被移动、改名或删除——从现在的位置重新导入"),
)


# 「no such file」是 fitz/PyMuPDF 在源文件被移动后抛的原始串，三路归因里
# 会以三种包装出现（ERROR 日志带「文本识别异常: 」/ [STATUS] reason / DB 的
# `run_recognize: ...`）。归一成同一句话才能去重，否则一本只坏在一件事上的书
# 会显示「3 条原因」，看着像三种故障（2026-11-14 实测 7 本全部如此）。
_NO_SUCH_FILE_RE = re.compile(
    r"no such file(?: or directory)?\s*:\s*['\"]?(.+?)['\"]?\s*$", re.I | re.S)


def _humanize_reason(msg: str) -> str:
    """机器异常串 → 人话；命中不了就原样返回（不乱猜）。"""
    m = _NO_SUCH_FILE_RE.search(msg or "")
    if m:
        return f"源文件找不到：{m.group(1).strip()}（文件可能已被移动、改名或删除）"
    return msg


def normalize_reason(reason: str) -> str:
    """DB/日志里的原始失败串 → 人话一行。

    为什么要这一步：`error_msg` 存的是给机器看的串，真实库 35 本失败里
    最常见的一条是 `recognize failed pages: [242, 340]`——用户看不懂这是
    「缺了 242 和 340 两页」，也匹配不到任何建议。原始串仍留在 DB 里，
    这里只做展示层改写，不改数据。
    """
    r = (reason or "").strip()
    m = re.match(r"^recognize failed pages:\s*\[([\d,\s]+)\]", r)
    if m:
        pages = [int(x) for x in re.findall(r"\d+", m.group(1))]
        if pages:
            return f"识别未完成 {len(pages)} 页（第 {page_hint(pages)} 页）"
    m = re.match(r"^(run_recognize|run_output|uncaught)\s*[:：]\s*(.+)$", r, re.S)
    if m:
        core = m.group(2).strip()
        human = _humanize_reason(core)
        if human != core:
            return human          # 归一后不带阶段后缀，三路归因才能合成一条
        stage = {"run_recognize": "识别阶段", "run_output": "出书阶段",
                 "uncaught": "未捕获"}[m.group(1)]
        return f"{core}（{stage}）"
    return _humanize_reason(r)


# 日志模块的行首是「MM-DD HH:MM:SS [LEVEL] logger: 消息」，日期段可选
# （有的调用方只打时间）。旧正则只匹配纯时间戳，实际从未命中——归因里
# 就带着整段时间戳噪音，界面上的「去时间戳」也等于没做。
_LOG_PREFIX_RE = re.compile(
    r'^(?:(?:\d{4}-)?\d{2}-\d{2}\s+)?\d{2}:\d{2}:\d{2}\s+'
    r'\[(?:WARNING|ERROR|INFO|CRITICAL)\]\s+\S+:\s*')


def _strip_log_prefix(line: str) -> str:
    """去掉「日期 时间 [级别] logger: 」前缀，只留人话消息。"""
    return _LOG_PREFIX_RE.sub('', line or '').rstrip()


def fail_advice(reason: str) -> str:
    """失败原因 → 一句话处理建议；无匹配返回空串（不显示箭头）。

    大小写不敏感：`No such file` 写进表里，真实异常却是小写 `no such file`，
    曾导致 7 本「文件被移走」的书一条处理建议都不显示。
    """
    low = (reason or "").lower()
    for key, adv in _FAIL_ADVICE:
        if key.lower() in low:
            return adv
    return ""


def record_file_reason(store, filename, reason, limit=8):
    """把一条原因归到文件名下（去重保序、封顶），返回该文件的原因列表。

    保序是刻意的：最早出现的那条是根因。若同名不同文件，调用方须先按
    basename 对齐（本项目任务清单就是以 basename 为主键）。
    """
    if not filename:
        return []
    r = re.sub(r"\s+", " ", normalize_reason(reason)).strip()
    if not r:
        return store.get(filename, [])
    lst = store.setdefault(filename, [])
    if r not in lst:
        lst.append(r)
        del lst[limit:]
    return lst


def format_failed_lines(failed, reasons=None, limit=6):
    """未成功书目 → 展示行（结算页）：文件名 + 全部已知原因 + 处理建议。

    与 format_review_lines 同构：主行是书名，缩进行是原因，命中建议表时
    跟一个箭头。**没有原因也要出一行**并显式写「原因未捕获」——静默不写
    等于回到「用户不知道发生了什么」的老问题。
    """
    reasons = reasons or {}
    failed = list(failed or [])
    lines = []
    for name, _status in failed[:limit]:
        rs = reasons.get(name) or []
        lines.append(f"· {name[:46]}" + (f"（{len(rs)} 条原因）" if len(rs) > 1 else ""))
        if not rs:
            lines.append("    · 原因未捕获（见日志区红色行）")
            continue
        for r in rs[:3]:
            adv = fail_advice(r)
            lines.append(f"    · {r[:150]}" + (f"  → {adv}" if adv else ""))
        if len(rs) > 3:
            lines.append(f"    · …另有 {len(rs) - 3} 条，见日志")
    extra = len(failed) - limit
    if extra > 0:
        lines.append(f"…共 {len(failed)} 本未成功，另有 {extra} 本未列出")
    return lines


def settlement_snapshot(task_statuses, task_paths, stats, review_books, when=None, reasons=None):
    """整批完成时的结算快照——结算弹窗与「完成记录」入口共用同一份数据。

    任务清单随下一批 start() 重建（_init_task_items 清空 _task_items），
    弹窗若直接引用 live 状态，重开完成记录时失败清单/重试路径会被新批次
    冲掉，必须浅拷贝定格。task_statuses 为 [(文件名, 状态)]（按清单顺序）。

    reasons: {文件名: [原因…]}，按时间序（最早的＝根因）。可空——旧调用方
    不传时快照结构不变。judge 子字典单独拷一份，避免重开完成记录时
    被下一批 live 统计改写。
    """
    stats_copy = dict(stats) if stats else None
    if stats_copy:
        for key in ("judge", "page_review"):
            if isinstance(stats_copy.get(key), dict):
                stats_copy[key] = dict(stats_copy[key])
    return {
        "time": when or time.strftime("%Y-%m-%d %H:%M:%S"),
        "stats": stats_copy,
        "review_books": [dict(rb) for rb in (review_books or [])],
        "failed": [(name, status) for name, status in task_statuses
                   if status in ("error", "skipped")],
        "paths": dict(task_paths),
        "reasons": {k: list(v) for k, v in (reasons or {}).items()},
    }

# ── 任务清单状态纯函数（_recount_task_header / 结算页共用，可离线单测）─────
def tier_summary_parts(stats):
    """内容质量档位 → 展示片段（如 ["良好 12", "一般 2"]）；无数据返回 []。

    档位只做展示：交付判定仍是三绿（pass/review），不因档位改判。
    """
    tiers = (stats or {}).get("tiers") or {}
    return [f"{name} {tiers[name]}" for name in ("良好", "一般", "建议复核")
            if tiers.get(name)]


def judge_summary_text(stats):
    """Jev 抽查摘要；无样本返回空串。低分只提示复核，不改交付判定。"""
    judge = (stats or {}).get("judge") or {}
    scored = int(judge.get("scored") or 0)
    if not scored:
        return ""
    parts = [f"Jev 抽查 {scored} 块"]
    low = int(judge.get("low") or 0)
    if low:
        parts.append(f"低分 {low} 块（建议复核）")
    errors = int(judge.get("errors") or 0)
    if errors:
        parts.append(f"判分失败 {errors} 块")
    return "，".join(parts)


def page_review_text(stats):
    """完结复核摘要（结算页一行）；无样本返回空串。只提示，不改交付判定。"""
    pr = (stats or {}).get("page_review") or {}
    sampled = int(pr.get("sampled") or 0)
    if not sampled:
        return ""
    parts = [f"完结复核 {int(pr.get('books') or 0)} 本 / 抽 {sampled} 页"]
    flagged = int(pr.get("flagged") or 0)
    if flagged:
        parts.append(f"疑似 {flagged} 页（{int(pr.get('errors') or 0)} 处，建议翻看）")
    failed = int(pr.get("failed") or 0)
    if failed:
        parts.append(f"调用失败 {failed} 页")
    cost = float(pr.get("cost") or 0)
    if cost:
        parts.append(f"¥{cost:.3f}")
    return "，".join(parts)


def task_breakdown(statuses):
    """按行状态统计任务清单，返回 (已完成, 失败, 跳过, 剩余待处理)。

    剩余 = pending / running 等一切未结束状态。
    """
    done = error = skipped = remain = 0
    for s in statuses:
        if s == "done":
            done += 1
        elif s == "error":
            error += 1
        elif s == "skipped":
            skipped += 1
        else:
            remain += 1
    return done, error, skipped, remain


def should_autoclear_import(error_cnt, skipped_cnt):
    """整批完成后是否自动清空导入栏：仅当没有失败/跳过文件时。

    失败/跳过意味着可能有书没出来，保留导入列表便于用户重跑。
    """
    return error_cnt == 0 and skipped_cnt == 0


# ── 处理历史台账：纯函数 + 只读查询（可离线单测，不碰真实库）──────────────
# 数据源是 output/batch_ocr.db 的 files 表；本页只读，不实例化 Database（避免 DDL）。
HISTORY_PAGE_SIZE = 50
_HISTORY_STATUS_MAP = {"完成": "done", "失败": "error", "待处理": "pending"}
_HISTORY_STATE_LABELS = {"done": "完成", "error": "失败", "pending": "处理中", "—": "—"}


def _history_state_label(value):
    """阶段状态英文码 → 中文标签；未知值原样返回（旧批次行是「识别 + 生成」）。"""
    return _HISTORY_STATE_LABELS.get(value, value)


def history_stage_states(row):
    """(识别状态, 生成状态)：从 status + stage_status(JSON) 推导，不误判阶段。

    stage_status 非法 JSON 视为空；缺失阶段时按总体 status 兜底，
    但 status='error' 且识别未 done 时不把锅甩给生成阶段。
    """
    raw = row.get("stage_status") or "{}"
    try:
        stages = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except (ValueError, TypeError):
        stages = {}
    if not isinstance(stages, dict):
        stages = {}
    status = row.get("status") or ""
    recognize = stages.get("recognize")
    if not recognize:
        recognize = status if status in ("done", "error") else "—"
    output = stages.get("output")
    if not output:
        if status == "done":
            output = "done"
        elif status == "error" and recognize == "done":
            output = "error"
        else:
            output = "—"
    return recognize, output


def history_row_from_file(row):
    """files 表一行 → 台账 8 列契约 + 隐藏字段（file_id/source_path/status）。"""
    path = row.get("path") or ""
    total = int(row.get("total_pages") or 0)
    done = int(row.get("processed_pages") or 0)
    reason = (row.get("error_msg") or "").strip()
    return {
        "title": row.get("filename") or "",
        "source_dir": os.path.basename(os.path.dirname(path)) or "—",
        "recognize_state": history_stage_states(row)[0],
        "output_state": history_stage_states(row)[1],
        "pages": f"{done}/{total}" if total > 0 else "—",
        "batch": row.get("batch_id") or "—",
        "time": row.get("updated_at") or "",
        "reason": (reason[:60] + "…") if len(reason) > 60 else reason,
        "file_id": row.get("id"),
        "source_path": path,
        "status": row.get("status") or "",
    }


def history_filter(rows, query="", status_filter="全部"):
    """纯函数：按搜索词（书名+路径）与状态筛选台账行。"""
    q = (query or "").strip().lower()
    target = _HISTORY_STATUS_MAP.get(status_filter)
    out = []
    for r in rows or []:
        if status_filter == "旧批次":
            if r.get("status") != "旧批次":
                continue
        elif target and r.get("status") != target:
            continue
        if q and q not in (r.get("title") or "").lower() \
                and q not in (r.get("source_path") or "").lower():
            continue
        out.append(r)
    return out


def history_page(rows, page, page_size=HISTORY_PAGE_SIZE):
    """纯函数：(页码从 1 起) → (当前页行, 总页数)；空结果也返回 1 页。"""
    rows = rows or []
    total_pages = max(1, (len(rows) + page_size - 1) // page_size)
    page = max(1, min(int(page or 1), total_pages))
    start = (page - 1) * page_size
    return rows[start:start + page_size], total_pages


def history_legacy_rows(entries):
    """.gui_history.json 条目 → 旧批次只读台账行（复用旧 mode 兼容口径）。"""
    rows = []
    for e in entries or []:
        stages = e.get("stages")
        if not (isinstance(stages, list) and stages):
            stages = ["recognize", "output"]  # 旧记录只有 mode → 全流程，绝不还原成空
        names = {"recognize": "识别", "output": "生成"}
        label = " + ".join(names.get(s, s) for s in stages)
        src = e.get("input") or ""
        rows.append({
            "title": os.path.basename(src) or "—",
            "source_dir": os.path.basename(os.path.dirname(src)) or "—",
            "recognize_state": label,
            "output_state": "—",
            "pages": "—",
            "batch": "旧批次",
            "time": e.get("time") or "",
            "reason": e.get("status") or "",
            "file_id": None,
            "source_path": src,
            "status": "旧批次",
            "entry": e,
        })
    return rows


def history_output_info(index_path, source_path):
    """只读 ownership 索引 → {formats, output_name, warning}；缺失/损坏不阻断台账。"""
    unavailable = {"formats": [], "output_name": "", "warning": "输出索引不可用"}
    try:
        with open(index_path, encoding="utf-8") as fh:
            index = json.load(fh)
    except (OSError, ValueError, TypeError):
        return unavailable
    if not isinstance(index, dict):
        return unavailable
    target = os.path.normcase(os.path.normpath(source_path or ""))
    rec = None
    for key, value in index.items():
        if os.path.normcase(os.path.normpath(key)) == target:
            rec = value
            break
    if not isinstance(rec, dict):
        # 索引本身可用，只是这本书没有产出记录——不能误报成「索引不可用」
        return {"formats": [], "output_name": "", "warning": "未找到产出记录"}
    # 真实索引：{stem: str, formats: {md: {...}, txt: {...}}}；
    # 兼容早期扁平记录（格式直接是顶层键）。
    formats = rec.get("formats")
    if isinstance(formats, dict):
        names = list(formats)
    else:
        names = [k for k in rec if k != "stem"]
    return {
        "formats": sorted(names),
        "output_name": rec.get("stem") or "",
        "warning": "",
    }


_HISTORY_OUTPUT_SUBDIR = {"md": "markdown", "epub": "epub", "txt": "txt"}


def history_output_paths(root, output_name, formats):
    """产出文件候选路径：新布局 `books/{markdown|epub|txt}/`，旧布局 `{同子目录}/`。

    注意 md 的目录名是 `markdown` 而不是 `md`（成品布局见 CONTEXT.md）。
    """
    formats = formats or ["md"]
    ext = "md" if "md" in formats else formats[0]
    subdir = _HISTORY_OUTPUT_SUBDIR.get(ext, ext)
    return [
        os.path.join(root, "books", subdir, f"{output_name}.{ext}"),
        os.path.join(root, subdir, f"{output_name}.{ext}"),
    ]


def _history_ro_connection(db_path):
    """只读连接（mode=ro），不碰 WAL 写锁；库不存在抛 FileNotFoundError。"""
    path = os.path.abspath(db_path)
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    con = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    return con


def _history_where(query="", status="全部"):
    """搜索/状态筛选的唯一 WHERE 构造；台账分页与 CSV 导出共用，避免口径漂移。"""
    where, params = [], []
    q = (query or "").strip().lower()
    if q:
        where.append("(lower(filename) LIKE ? OR lower(path) LIKE ?)")
        params.extend([f"%{q}%", f"%{q}%"])
    target = _HISTORY_STATUS_MAP.get(status)
    if target:
        # 筛选按总体 status，与行契约一致；pending/processing 同归待处理
        if target == "pending":
            where.append("status IN ('pending','processing')")
        else:
            where.append("status=?")
            params.append(target)
    return ((" WHERE " + " AND ".join(where)) if where else ""), params


def history_read_ledger(db_path, query="", status="全部", page=1,
                        page_size=HISTORY_PAGE_SIZE):
    """只读查 files 表 → (台账行列表, 命中数, 总书数)。

    「命中 X / 共 Y」= 筛选后命中数 / 全库书数；总页数由 UI 按 page_size 计算。
    """
    con = _history_ro_connection(db_path)
    try:
        clause, params = _history_where(query, status)
        matched = int(con.execute(
            "SELECT COUNT(*) FROM files" + clause, params).fetchone()[0])
        total_all = int(con.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        total_pages = max(1, (matched + page_size - 1) // page_size)
        page = max(1, min(int(page or 1), total_pages))
        rows = con.execute(
            "SELECT id, path, filename, status, total_pages, processed_pages, "
            "error_msg, stage_status, batch_id, updated_at FROM files" + clause +
            " ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            params + [page_size, (page - 1) * page_size],
        ).fetchall()
        return [history_row_from_file(dict(r)) for r in rows], matched, total_all
    finally:
        con.close()


def history_read_logs(db_path, file_id, limit=20):
    """只读查 logs 表最近 N 条，供详情面板；失败上抛由调用方转态。"""
    con = _history_ro_connection(db_path)
    try:
        rows = con.execute(
            "SELECT level, message, created_at FROM logs WHERE file_id=? "
            "ORDER BY id DESC LIMIT ?", (file_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


# ── 处理历史导出：只读全量行 → UTF-8 BOM CSV 工作清单 ───────────
HISTORY_EXPORT_HEADER = (
    "书名", "来源绝对路径", "产出文件", "识别状态", "生成状态",
    "页数", "批次", "更新时间", "失败原因",
)


def history_read_export_rows(db_path: str, query: str = "",
                             status: str = "全部") -> list[dict]:
    """只读查全部命中行（不分页、不截断失败原因）→ dict 列表。"""
    con = _history_ro_connection(db_path)
    try:
        clause, params = _history_where(query, status)
        rows = con.execute(
            "SELECT id, path, filename, status, total_pages, processed_pages, "
            "error_msg, stage_status, batch_id, updated_at FROM files" + clause +
            " ORDER BY updated_at DESC", params,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def history_export_row(row: dict, output_root: str,
                       index_path: str) -> list[str]:
    """files 原始行 / 旧批次行 → CSV 一行（产出路径只读解析）。

    导出要用完整失败原因；history_row_from_file 的 reason 已截到 60 字，
    所以这里只接受 files 原始行或旧批次行，不接收台账展示行。
    """
    is_db_row = "filename" in row
    base = history_row_from_file(row) if is_db_row else row
    source = base.get("source_path") or ""
    output_path = ""
    if not is_db_row or row.get("status") != "旧批次":
        info = history_output_info(index_path, source)
        if not info["warning"] and info["output_name"]:
            candidates = history_output_paths(
                output_root, info["output_name"], info["formats"])
            output_path = next((p for p in candidates if os.path.isfile(p)), "")
    # 界面列的失败原因截到 60 字；导出必须给下游完整原文，不能截。
    reason = ((row.get("error_msg") or "").strip() if is_db_row
              else (base.get("reason") or ""))
    return [
        base.get("title") or "", source, output_path,
        _history_state_label(base.get("recognize_state") or "—"),
        _history_state_label(base.get("output_state") or "—"),
        base.get("pages") or "—", base.get("batch") or "—",
        base.get("time") or "", reason,
    ]


def history_export_csv_text(records: list[list[str]]) -> str:
    """CSV 正文（表头 + 行，CRLF）；BOM 由调用方写文件时用 utf-8-sig 加。"""
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(HISTORY_EXPORT_HEADER)
    for record in records or []:
        writer.writerow(["" if value is None else str(value) for value in record])
    return buf.getvalue()


def completed_db_paths(db_path):
    """只读查库 → {规范化旧路径: (旧路径, 文件名)}，只收「真正已完成」的书。

    判据必须是 `status='done'` **且** `stage_status.output='done'`：
    识别跑完但出书失败/没出过的不算完成，跳掉就等于把坏书藏起来。
    库不存在返回空 dict；SQL/JSON1 异常直接上抛，由调用方决定是否安全降级。
    """
    import sqlite3
    path = os.path.join(db_path, "batch_ocr.db") if os.path.isdir(db_path) else db_path
    if not os.path.isfile(path):
        return {}
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        rows = con.execute(
            "SELECT path, filename FROM files WHERE status='done' "
            "AND json_extract(coalesce(stage_status,'{}'), '$.output')='done'"
        ).fetchall()
    finally:
        con.close()
    return {os.path.normcase(os.path.normpath(r[0])): (r[0], r[1]) for r in rows}


def split_completed_paths(paths, done_rows, expand_dirs=None):
    """拆分导入清单 → (本次要跑的路径, [(跳过的路径, why, 匹配到的旧路径)]).

    why = 'exact'：完整路径命中已完成记录；
          'moved'：文件被移走（旧路径已不在盘上）且同名已完成记录唯一，
                   按文件名跳过——11-14 整目录搬到 01_中医学习 后重导的场景。
    旧路径仍在盘的**不按同名跳**，那是另一本同名的书；同名记录多条也不跳。
    expand_dirs 传入目录展开函数（生产用 core.scanner.scan_directory），
    目录项会先展开再逐本判，返回值里只留没被跳过的文件。
    """
    done_rows = done_rows or {}
    by_name = {}
    for _key, (old_path, filename) in done_rows.items():
        by_name.setdefault(os.path.basename(old_path) or filename, []).append(old_path)

    kept, skipped = [], []
    for raw in paths or []:
        p = (raw or "").strip()
        if not p:
            continue
        candidates = [p]
        if expand_dirs is not None and os.path.isdir(p):
            try:
                candidates = expand_dirs(p) or []
            except Exception:
                candidates = [p]      # 展开失败不拦，交回主流程按原路径处理
        for one in candidates:
            key = os.path.normcase(os.path.normpath(one))
            hit = done_rows.get(key)
            if hit:
                skipped.append((one, "exact", hit[0]))
                continue
            same = by_name.get(os.path.basename(one)) or []
            if len(same) == 1 and not os.path.exists(same[0]):
                skipped.append((one, "moved", same[0]))
                continue
            kept.append(one)
    return kept, skipped


def needs_force_flag(stages, force):
    """本次是否要给子进程传 `--force`。

    除用户勾的「已有结果也重新识别」外，**只跑文档生成时也算强制**：不 force 就必然
    命中输出缓存、一个文件都不生成（`main._run_output_target` 的 all_cached
    分支直接返回 skipped），用户会以为重排版过而实际什么都没发生。
    此时 `--force` 只传给 `run_output`——识别环节压根不在 stages 里，不会重识别。
    """
    return bool(force) or list(stages or []) == ["output"]


def rerun_plan(recognize, output, force, force_ocr):
    """把「跑哪几段 × 重识别 × 强制 OCR」翻译成一句「这次会做什么」。

    返回 (文案, level)，level="warn" 表示这组勾选跑不出任何结果。纯函数，
    不碰 Tk：GUI 只负责喂布尔值，方便离线单测（gui 里没有窗口级测试）。
    """
    rec, out = bool(recognize), bool(output)
    if not rec and not out:
        return ("未勾选任何环节：点「开始处理」会被拦下", "warn")
    if out and not rec:
        try:
            from core.output_identity import OUTPUT_RULES_VERSION as _rules_v
        except Exception:
            _rules_v = "?"
        return (f"只重出成品：识别结果直接复用，成品按当前清洗规则 v{_rules_v} "
                "必然重新生成（旧版本产出的成品会被重写）", "info")
    if rec and not out:
        if force_ocr:
            return ("只跑文本识别：所有页强制走 OCR 重识别，不产出成品", "info")
        if force:
            return ("只跑文本识别：忽略已有结果全部重识别，不产出成品", "info")
        return ("只跑文本识别：只补未完成的页，不产出成品", "info")
    if force_ocr:
        return ("全部页强制走 OCR 重识别 → 重新出成品", "info")
    if force:
        return ("忽略已有结果：全部重识别 → 重新出成品", "info")
    return ("补跑：识别只补未完成页；成品仅在内容变化时重出", "info")


# ═══════════════════════════════════════════════════════════
#  视觉主题 — 低对比 · 紧凑 · 雅致
# ═══════════════════════════════════════════════════════════
# MinerU 免费额度：**每日 5000 份文件**（账号级、按自然日重置）。
# 2026-10-08 后台截图 + 真实调用实测更正——计费单位是「文件」不是「页」：
# 提交一次任务扣 1 份，与该文件页数无关（实测 8 页书提交即扣 1 份）。
# ★单点定义已移到 core.mineru_api.DAILY_FILE_CAP（CLI 侧 main._mineru_daily_cap
# 也引用它）——2026-10-10 之前只有 gui 有 5000、CLI 是另一份写死的字面量，
# 改口径要改两处且容易漏。这里保留本名做兼容别名。
MINERU_DAILY_FILE_CAP = DAILY_FILE_CAP


def mineru_quota_text(files_today, daily_cap=MINERU_DAILY_FILE_CAP, remaining=False):
    """MinerU 当日额度文案。

    返回 (text, level)，level∈{ok, warn(≥80%), full(≥100%)}。
    remaining=True 用「剩余」视角（结算页/批次完成面板），默认「已用」
    视角（用量页）；两种视角阈值口径一致，单点在本函数。
    单位是**文件份数**（见 MINERU_DAILY_FILE_CAP），不是页数——展示成页数
    会与 MinerU 后台的「今日解析文件数」对不上。
    """
    try:
        n = max(0, int(files_today or 0))
    except Exception:
        n = 0
    if remaining:
        text = f"MinerU 今日剩余：{max(0, daily_cap - n):,} / {daily_cap:,} 份"
    else:
        text = f"今日 MinerU：{n:,} / {daily_cap:,} 份"
    if daily_cap and n >= daily_cap:
        return text + "（额度已用完，走本地引擎）", "full"
    if daily_cap and n >= daily_cap * 0.8:
        return text + "（余额偏少）", "warn"
    return text, "ok"


def cloud_quota_text(usage, mineru_cap=MINERU_DAILY_FILE_CAP):
    """当日各云引擎用量，一行展示。

    单位不同（MinerU 份 / 其余按页或次），逐段带名字写，绝不做总和。
    文档级云（云知声 / PaddleOCR-VL / SoMark）只有当日真调用过才出现，
    否则一行会被没配 Key 的引擎堆满、反而看不出谁在干活。
    返回 (text, level)，level∈{ok, warn, full}，与 mineru_quota_text 同口径。
    """
    usage = usage or {}
    m = int((usage.get("mineru") or {}).get("chunks") or 0)
    x = int((usage.get("xf-ocr") or {}).get("calls") or 0)
    parts = [
        f"MinerU 剩余 {max(0, mineru_cap - m):,}/{mineru_cap:,} 份",
        f"讯飞 今日 {x:,} 页（限免至 12-31）",
    ]
    # 文档级云一次调用 = 一块（extra.batch_pages 累加页数）；失败块没有页数时才
    # 退化成「次」，避免把 0 页写成「今日 0 页」看起来像没调用。
    for engine, label in (("unisound", "云知声 U2OCR"),
                          ("paddleocr-vl", "PaddleOCR-VL"),
                          ("somark", "SoMark")):
        rec = usage.get(engine) or {}
        calls = int(rec.get("calls") or 0)
        if not calls:
            continue
        pages = int(rec.get("pages") or 0)
        parts.append(f"{label} 今日 {pages:,} 页" if pages
                     else f"{label} 今日 {calls:,} 次")
    if m >= mineru_cap:
        level = "full"
    elif m >= mineru_cap * 0.8:
        level = "warn"
    else:
        level = "ok"
    return " ｜ ".join(parts), level


# ─── 模态劫持自愈（坑点 21 家族兜底）───────────────────────
def release_stuck_grab(root):
    """解除「模态劫持」：持 grab 的窗口随主窗一起不可见时，输入被永久锁死。

    坑点 21 同族（2026-08-27 用户实测补充）：批次失败结算页弹出 → 主窗又被
    最小化 → transient 窗口随之隐藏但 grab 仍在 —— 任务栏点不亮、托盘唤不
    醒，外观上就是闪退。凡是发现「存在 grab 且持有者不可见或主窗隐藏」，
    一律松开 grab 让系统回到可交互态；返回是否发生了释放。

    不动主窗自身的显示状态（收托盘时用户刻意后台，是否拉起由调用方定夺）。
    """
    try:
        holder = root.grab_current()
    except Exception:
        return False
    if holder is None or str(holder) == ".":
        return False
    try:
        hidden = (not holder.winfo_viewable()) or \
                 root.state() in ("iconic", "withdrawn")
    except Exception:
        return False
    if not hidden:
        return False
    try:
        holder.grab_release()
    except Exception:
        pass
    return True


def parse_tkdnd_files(data):
    """解析 TkDND `<<Drop>>` 事件携带的文件列表为路径列表。

    TkDND 格式：多路径以空格分隔，含空格的路径用 {} 包裹，如
    `{C:/my dir/a.pdf} C:/b.pdf`。不能把整串当一个路径——资源管理器
    多选拖入（无空格路径）会解析成单个不存在路径而被整批丢弃。
    """
    paths = []
    for braced, plain in re.findall(r"\{([^{}]*)\}|(\S+)", data or ""):
        path = (braced or plain).strip()
        if path:
            paths.append(path)
    return paths


def render_precision_sample(path, dpi):
    """按 DPI 渲染精度自检样张（PDF 第 1 页 / 图片原图）→ PIL Image。

    与主线渲染同口径：fitz `Matrix(dpi/72, dpi/72)`；只在本机做，不调用任何模型。
    """
    from PIL import Image
    if os.path.splitext(path)[1].lower() == ".pdf":
        import fitz
        with fitz.open(path) as doc:
            page = doc[0]
            zoom = float(dpi) / 72.0
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
            return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    return Image.open(path).convert("RGB")


class Theme:
    # 对比度刻意压低：灰墨 + 浅暖灰，避免硬黑/硬白
    BG = "#F0EDE8"
    SURFACE = "#F7F5F1"
    SURFACE_2 = "#EBE7E1"
    INK = "#3E4550"          # 主字（非纯黑）
    INK_SOFT = "#5A6270"
    MUTED = "#8B919C"
    LINE = "#DDD8D0"
    ACCENT = "#A08B6A"       # 柔青铜
    ACCENT_SOFT = "#C2B39A"
    ACCENT_BG = "#EFE9DF"
    PRIMARY = "#4A5360"      # 主按钮略柔
    PRIMARY_FG = "#F6F3EE"
    DANGER = "#A05A5A"
    DANGER_BG = "#F0E6E4"
    SUCCESS = "#4A6F64"
    WARN = "#A07A48"
    HEADER = "#E8E4DD"       # 浅顶栏，不再深墨大色块
    HEADER_FG = "#3E4550"
    HEADER_SUB = "#8B919C"
    LOG_BG = "#2F343C"       # 日志仍略深以便阅读，但比纯墨浅
    LOG_FG = "#C8C4BC"
    DROP_BG = "#F4F1EB"
    ACTIVE = "#E8E2D6"
    IDLE_CARD = "#F3F0EA"
    LOCAL_CARD = "#ECF0ED"
    # 优雅字体优先：文楷/思源/等线 → 雅黑
    FONT_CANDIDATES = (
        "LXGW WenKai",
        "霞鹜文楷",
        "Source Han Sans SC",
        "Noto Sans SC",
        "等线",
        "DengXian",
        "Segoe UI",
        "Microsoft YaHei UI",
        "Microsoft YaHei",
    )
    MONO_CANDIDATES = (
        "Cascadia Code",
        "Cascadia Mono",
        "JetBrains Mono",
        "Consolas",
        "Courier New",
    )
    FONT = "Microsoft YaHei UI"
    FONT_FALLBACK = "Microsoft YaHei"
    MONO = "Consolas"
    MONO_FALLBACK = "Courier New"


T = Theme

# MinerU 额度文案 level → 颜色（用量页 / 结算页 / 批次完成面板共用一个映射）
MINERU_QUOTA_COLORS = {"ok": T.MUTED, "warn": T.WARN, "full": T.DANGER}


class BatchOCRGUI:

    def __init__(self, root):
        self.root = root
        self.root.title("批量 OCR  ·  BatchOCR")
        self.root.configure(bg=T.BG)

        # 任务栏/窗口图标：与桌面快捷方式同款；缺失时静默用默认图标
        if os.path.isfile(WINDOW_ICON_FILE):
            try:
                self.root.iconbitmap(WINDOW_ICON_FILE)              # 当前窗口（任务栏）
                self.root.iconbitmap(default=WINDOW_ICON_FILE)      # 后续弹窗继承
            except Exception:
                pass

        try:
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            win_w = max(900, min(int(sw * 0.78), 1500))
            win_h = max(680, min(int(sh * 0.82), 1100))
        except Exception:
            win_w, win_h = 980, 760
        self.root.geometry(f"{win_w}x{win_h}")
        self.root.minsize(820, 620)

        # 变量
        self.input_var = tk.StringVar()
        self.output_var = tk.StringVar(value=str(default_output_dir()))
        self.recognize_var = tk.BooleanVar(value=True)
        self.output_var_stage = tk.BooleanVar(value=True)
        self.force_var = tk.BooleanVar(value=False)
        self.force_ocr_var = tk.BooleanVar(value=False)
        self.skip_done_var = tk.BooleanVar(value=True)   # 开始前跳过已完成的书
        self._clear_task_btns = []   # 用户清单标题行的「清空清单」（处理中禁用）
        # 并发三旋钮（与 main.py 命令行一一对应，绝不出现「调了不生效」的项）：
        #   cloud_inflight → --cloud-inflight   同一云端账号同时上传任务数
        #   workers        → --workers          同时处理几个文件
        #   ocr_workers    → --ocr-workers      单个文件内同时识别几页（本地逐页引擎）
        self.workers_var = tk.IntVar(value=4)        # 同时跑几本书（自动分发时 = lane 数）
        self.ocr_workers_var = tk.IntVar(value=2)    # 页面级 OCR 并发（自动分发默认 2）
        self.cloud_inflight_var = tk.IntVar(value=2)  # 同一账号在飞任务数（1=严格一收一出）
        self.out_md_var = tk.BooleanVar(value=True)
        self.out_txt_var = tk.BooleanVar(value=True)
        self.out_epub_var = tk.BooleanVar(value=False)

        self.running = False
        self.process = None
        # 多批次并行：每批一个子进程（--batch-id / --primary），云引擎进程级隔离。
        # tasks: batch_id -> {process, input, output, primary, status, is_main, ui...}
        self.tasks = {}
        self._batch_queue = []          # 超并发上限后排队等待启动的 batch_id
        self._batch_refreshing = False
        self._main_batch_id = None      # 「处理」页签当前批次的 batch_id
        self._max_concurrent_batches = 4
        self._quitting = False          # 退出竞态兜底：Popen 返回后若已退出立即杀掉
        self._last_settlement = None   # 上批结算快照（settlement_snapshot），「完成记录」入口用
        self._quota_line = None        # (text, level) MinerU 剩余额度行缓存，start/finish/弹窗时刷新
        self.start_time = None
        self.history = self._load_history()
        self.cards = self._load_cards()
        try:
            if os.path.exists(SKIP_SIGNAL_FILE):
                os.remove(SKIP_SIGNAL_FILE)
        except Exception:
            pass

        self._apply_theme()
        self._build_ui()
        self._setup_dnd()
        self._setup_traces()

        # 窗口关闭时收进托盘（真正退出走托盘菜单「退出」）
        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close)

        # 托盘图标 + 桌面通知（config.yaml 的 gui: 段控制，缺依赖自动降级）
        self._trayed = False
        self._tray = None
        self._notifier = None
        self._gui_cfg = _load_gui_config()
        try:
            self._max_concurrent_batches = max(
                1, int((self._gui_cfg.get("batches") or {}).get("max_concurrent", 4)))
        except (TypeError, ValueError):
            self._max_concurrent_batches = 4
        if TrayIcon is not None and self._gui_cfg["tray"].get("enabled", True):
            try:
                self._tray = TrayIcon("批量 OCR · BatchOCR",
                                      on_show=self._show_window,
                                      on_quit=self._quit_app)
                self._tray.start()
            except Exception:
                self._tray = None
        notif_cfg = self._gui_cfg["notifications"]
        self._notifier = Notifier(
            enabled=bool(notif_cfg.get("enabled", True)),
            min_interval=float(notif_cfg.get("min_interval_seconds", 10)),
            sender=(self._tray_notify if self._tray is not None else None),
        )

        # 单实例唤起事件轮询：桌面图标重复点击 → 恢复并聚焦主窗口
        try:
            self._show_event = create_show_event()
        except Exception:
            self._show_event = None
        if self._show_event:
            self._poll_show_event()

        self._update_status("就绪")
        # 模态劫持自愈兜底：任何窗口的 grab 撞上主窗隐藏/最小化都能被解开
        self.root.after(2000, self._unstick_modal_grab)

    def _unstick_modal_grab(self):
        try:
            release_stuck_grab(self.root)
        except Exception:
            pass
        self.root.after(2000, self._unstick_modal_grab)

    def _poll_show_event(self):
        """单实例唤起事件轮询（300ms）：收到信号即恢复并聚焦主窗口。"""
        try:
            if wait_show_event(self._show_event):
                self._show_window()
        except Exception:
            pass
        self.root.after(300, self._poll_show_event)

    def _on_window_close(self):
        """窗口关闭事件：收进系统托盘（后台继续），托盘菜单「退出」才真正退出。"""
        if self._tray is not None and self._gui_cfg["tray"].get("close_to_tray", True):
            self._trayed = True
            self.root.withdraw()
            self._notify("tray", "已收进系统托盘",
                         "处理仍在后台继续，双击托盘图标可重新打开窗口")
            return
        self._quit_app()

    def _quit_app(self):
        """真正退出：清理所有子进程后退出（托盘菜单「退出」/ 未开托盘时关闭窗口）。"""
        self._stop_requested = True
        self._quitting = True
        # 多批次并行：主批次 + 批次页签启动的每一批都要杀进程树，避免退出后残留
        procs, seen = [], set()
        for proc in [self.process] + [t.get("process") for t in
                                      getattr(self, "tasks", {}).values()]:
            if proc is not None and id(proc) not in seen:
                seen.add(id(proc))
                procs.append(proc)
        for proc in procs:
            try:
                pid = proc.pid
                proc.kill()
                if proc.poll() is None:
                    subprocess.run(f"taskkill /F /T /PID {pid}",
                                   shell=True, capture_output=True, timeout=5)
            except Exception:
                pass

        if self._tray is not None:
            try:
                self._tray.stop()
            except Exception:
                pass

        # 销毁窗口（仅主线程直接调；托盘线程走 os._exit 兜底）
        if threading.current_thread() is threading.main_thread():
            try:
                self.root.destroy()
            except Exception:
                pass
        # 兜底：强杀残留线程（reader 线程等）
        os._exit(0)

    def _show_window(self):
        """从托盘恢复主窗口（pystray 线程回调，转主线程执行）。"""
        try:
            self.root.after(0, self._restore_window)
        except Exception:
            pass

    def _restore_window(self):
        try:
            self.root.deiconify()
            self.root.state("normal")
            self.root.lift()
            self.root.focus_force()
            self._trayed = False
        except Exception:
            pass

    def _tray_notify(self, title, message):
        """Notifier 的发送器：走托盘气泡；托盘未就绪返回 False 静默降级。"""
        if self._tray is not None:
            return self._tray.notify(title, message)
        return False

    def _notify(self, kind, title, message):
        """桌面通知（带 None 保护；通知器未启用/被限流时静默跳过）。"""
        if self._notifier is not None:
            self._notifier.notify(kind, title, message)

    # ═══════════════════════════════════════════════════════
    #  主题 / 控件工厂
    # ═══════════════════════════════════════════════════════

    def _resolve_fonts(self):
        """按本机可用字体解析雅致中英文字体（只做一次）。"""
        if getattr(self, "_fonts_resolved", False):
            return
        try:
            import tkinter.font as tkfont
            available = set(tkfont.families())
        except Exception:
            available = set()

        def pick(cands, fallback):
            for name in cands:
                if name in available:
                    return name
            return fallback

        T.FONT = pick(T.FONT_CANDIDATES, T.FONT_FALLBACK)
        T.MONO = pick(T.MONO_CANDIDATES, T.MONO_FALLBACK)
        self._fonts_resolved = True

    def _font(self, size=9, bold=False, mono=False):
        self._resolve_fonts()
        family = T.MONO if mono else T.FONT
        # 文楷等显示字重较细，bold 用 normal 略放大更优雅
        if bold and not mono and ("楷" in family or "WenKai" in family or "Kaiti" in family):
            return (family, size + 1)
        return (family, size, "bold") if bold else (family, size)

    def _apply_theme(self):
        """统一 ttk 样式与根窗口底色。"""
        self._resolve_fonts()
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass

        style.configure(".", background=T.BG, foreground=T.INK, font=self._font(9))
        style.configure("TFrame", background=T.BG)
        style.configure("Card.TFrame", background=T.SURFACE)
        style.configure("TLabel", background=T.BG, foreground=T.INK, font=self._font(9))
        style.configure("Muted.TLabel", background=T.BG, foreground=T.MUTED, font=self._font(8))
        style.configure("Title.TLabel", background=T.HEADER, foreground=T.HEADER_FG,
                        font=self._font(12, bold=True))
        style.configure("Sub.TLabel", background=T.HEADER, foreground=T.HEADER_SUB,
                        font=self._font(8))

        # Tab：小而克制，贴近内容区，不做厚重胶囊
        style.configure(
            "TNotebook",
            background=T.BG,
            borderwidth=0,
            tabmargins=(4, 2, 4, 0),
        )
        style.configure(
            "TNotebook.Tab",
            background=T.BG,
            foreground=T.MUTED,
            padding=(10, 3),
            font=self._font(9),
            borderwidth=0,
            focuscolor=T.BG,
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", T.SURFACE), ("active", T.SURFACE_2)],
            foreground=[("selected", T.INK), ("active", T.INK_SOFT)],
            expand=[("selected", (0, 0, 0, 1))],
        )
        # 去掉 notebook 外框厚边
        try:
            style.layout("TNotebook", [
                ("Notebook.client", {"sticky": "nswe"}),
            ])
        except Exception:
            pass

        style.configure(
            "Horizontal.TProgressbar",
            troughcolor=T.LINE,
            background=T.ACCENT_SOFT,
            bordercolor=T.LINE,
            lightcolor=T.ACCENT_SOFT,
            darkcolor=T.ACCENT,
            thickness=5,
        )
        style.configure(
            "Treeview",
            background=T.SURFACE,
            fieldbackground=T.SURFACE,
            foreground=T.INK,
            rowheight=24,
            borderwidth=0,
            font=self._font(8),
        )
        style.configure(
            "Treeview.Heading",
            background=T.SURFACE_2,
            foreground=T.INK_SOFT,
            relief="flat",
            font=self._font(8, bold=True),
        )
        style.map("Treeview", background=[("selected", T.ACCENT_BG)],
                  foreground=[("selected", T.INK)])
        style.configure(
            "TCombobox",
            fieldbackground=T.SURFACE,
            background=T.SURFACE,
            foreground=T.INK,
            arrowcolor=T.MUTED,
            padding=2,
        )
        style.configure("TScrollbar", background=T.SURFACE_2, troughcolor=T.BG,
                        bordercolor=T.BG, arrowcolor=T.MUTED)

        self.root.option_add("*Font", self._font(9))
        self.root.option_add("*Background", T.BG)
        self.root.option_add("*Foreground", T.INK)
        self.root.option_add("*selectBackground", T.ACCENT_BG)
        self.root.option_add("*selectForeground", T.INK)

    def _icon(self, name, size=12, color=None, angle=0):
        """取图标 PhotoImage；不可用 / 失败返回 None（调用方退回纯文字）。

        模块级已强缓存 PhotoImage，此处再存一份引用，避免任何情况下被 GC。
        angle 用于旋转动画（任务清单运行中的转圈）。
        """
        if UI_ICONS is None or not name:
            return None
        try:
            color = color or T.INK_SOFT
            img = UI_ICONS.tk_icon(name, size, color, angle)
        except Exception:
            return None
        if img is None:
            return None
        if not hasattr(self, "_icon_refs"):
            self._icon_refs = {}
        self._icon_refs[(name, size, color, angle)] = img
        return img

    def _section(self, parent, title, icon=None, **pack_kw):
        """带标题的卡片分区（紧凑）。icon 为图标名，不可用时退回细色条。"""
        wrap = tk.Frame(parent, bg=T.BG)
        pack_kw.setdefault("fill", "x")
        pack_kw.setdefault("pady", (0, 6))
        wrap.pack(**pack_kw)

        head = tk.Frame(wrap, bg=T.BG)
        head.pack(fill="x", pady=(0, 3))
        mark = self._icon(icon, 13, T.ACCENT) if icon else None
        if mark is not None:
            tk.Label(head, image=mark, bg=T.BG).pack(side="left", padx=(0, 5))
        else:
            tk.Frame(head, bg=T.ACCENT_SOFT, width=2, height=11).pack(side="left", padx=(0, 6))
        tk.Label(
            head, text=title, bg=T.BG, fg=T.INK_SOFT,
            font=self._font(9, bold=True),
        ).pack(side="left")

        body = tk.Frame(
            wrap, bg=T.SURFACE, highlightthickness=1,
            highlightbackground=T.LINE, highlightcolor=T.LINE, bd=0, padx=10, pady=8,
        )
        # expand=True（并排两栏时给最后一节）让卡片自身也拉高，
        # 两栏底边才能齐平；否则左栏比右栏短一截，看着像没排版。
        if pack_kw.get("expand"):
            body.pack(fill="both", expand=True)
        else:
            body.pack(fill="x")
        return body

    def _btn(self, parent, text, command=None, kind="ghost", width=None, icon=None, **kw):
        """kind: primary | danger | ghost | accent

        danger 不用硬红底白/黑字，改为浅暖红底 + 柔红字 + 细描边（克制警示）。
        icon= 图标名（取按钮自身文字色渲染；不可用时保持纯文字）。
        """
        styles = {
            "primary": dict(
                bg=T.PRIMARY, fg=T.PRIMARY_FG,
                activebackground=T.INK_SOFT, activeforeground=T.PRIMARY_FG,
                disabledforeground="#A8ADB6",
            ),
            "danger": dict(
                bg=T.DANGER_BG, fg=T.DANGER,
                activebackground="#E8D4D1", activeforeground="#8A4545",
                disabledforeground="#B8A8A6",
            ),
            "accent": dict(
                bg=T.ACCENT, fg="#F7F4EF",
                activebackground=T.ACCENT_SOFT, activeforeground=T.INK,
                disabledforeground="#C8C0B4",
            ),
            "ghost": dict(
                bg=T.SURFACE, fg=T.INK_SOFT,
                activebackground=T.ACCENT_BG, activeforeground=T.INK,
                disabledforeground="#B0B4BA",
            ),
        }
        s = styles.get(kind, styles["ghost"])
        img = self._icon(icon, 12, s["fg"]) if icon else None
        if img is not None:
            kw.setdefault("image", img)
            kw.setdefault("compound", "left")
            text = " " + text          # 图标与文字之间留一点呼吸
        btn = tk.Button(
            parent, text=text, command=command,
            font=self._font(8, bold=(kind in ("primary", "accent"))),
            relief="flat", bd=0, cursor="hand2",
            padx=10, pady=3, highlightthickness=0,
            **s, **kw,
        )
        if width is not None and img is None:   # 带 image 时 -width 按像素解释，会压扁
            btn.configure(width=width)
        if kind == "ghost":
            btn.configure(
                highlightthickness=1, highlightbackground=T.LINE, highlightcolor=T.ACCENT_SOFT,
            )
        elif kind == "danger":
            # 细描边点出「可中断」，避免实心红块
            btn.configure(
                highlightthickness=1, highlightbackground="#D4B8B4", highlightcolor=T.DANGER,
            )
        return btn

    def _entry(self, parent, textvariable, width=48):
        e = tk.Entry(
            parent, textvariable=textvariable, width=width,
            font=self._font(9), bg=T.SURFACE, fg=T.INK,
            relief="flat", bd=0, insertbackground=T.INK,
            highlightthickness=1, highlightbackground=T.LINE, highlightcolor=T.ACCENT_SOFT,
        )
        return e

    def _label(self, parent, text="", muted=False, bold=False, size=9, **kw):
        return tk.Label(
            parent, text=text,
            bg=kw.pop("bg", parent.cget("bg") if parent.winfo_class() != "TFrame" else T.BG),
            fg=T.MUTED if muted else T.INK,
            font=self._font(size, bold=bold),
            **kw,
        )

    def _caption(self, parent, text, icon=None, fg=None, bg=None, size=8):
        """小标题行（图标 + 粗体文字）；图标不可用时退回纯文字。"""
        bg = bg or T.SURFACE
        fg = fg or T.INK_SOFT
        row = tk.Frame(parent, bg=bg)
        img = self._icon(icon, 12, fg) if icon else None
        if img is not None:
            tk.Label(row, image=img, bg=bg).pack(side="left", padx=(0, 4))
        tk.Label(row, text=text, bg=bg, fg=fg,
                 font=self._font(size, bold=True)).pack(side="left")
        return row

    def _titled_box(self, parent, title, icon=None, **kw):
        """带图标标题的 LabelFrame（图标不可用时退回原本的纯文字标题）。"""
        box = tk.LabelFrame(parent, **kw)
        box_bg = kw.get("bg") or T.SURFACE
        img = self._icon(icon, 13, kw.get("fg") or T.INK) if icon else None
        if img is None:
            box.configure(text=f"  {title}  ")
            return box
        head = tk.Frame(box, bg=box_bg)
        tk.Label(head, image=img, bg=box_bg).pack(side="left")
        tk.Label(head, text=" " + title + " ", bg=box_bg, fg=kw.get("fg") or T.INK,
                 font=kw.get("font")).pack(side="left")
        box.configure(labelwidget=head)
        return box

    def _plain_btn(self, parent, text, icon=None, **kw):
        """对话框里的原生按钮（保留系统默认外观）+ 前置线性图标。

        注意：Tk 的 -width 在带 image 时按像素解释，会把按钮压扁——带图标时丢掉
        width，让按钮按内容自适应。
        """
        width = kw.pop("width", None)
        btn = tk.Button(parent, text=text, **kw)
        img = self._icon(icon, 12, kw.get("fg") or T.INK_SOFT) if icon else None
        if img is not None:
            btn.config(image=img, compound="left", text=" " + text)
        elif width is not None:
            btn.config(width=width)
        return btn

    def _inline_icon(self, label, icon, color=None):
        """给已有 Label（compound=left）换前置图标；icon 为 None 时清除。"""
        if label is None:
            return
        img = self._icon(icon, 12, color) if icon else None
        try:
            if img is not None:
                label.configure(image=img, compound="left")
            else:
                label.configure(image="")
        except tk.TclError:
            pass


    # ═══════════════════════════════════════════════════════
    #  UI
    # ═══════════════════════════════════════════════════════


    def _build_ui(self):
        self.canvas = tk.Canvas(self.root, highlightthickness=0, bg=T.BG, bd=0)
        self.scrollbar = ttk.Scrollbar(self.root, orient="vertical", command=self.canvas.yview)

        self.scroll_frame = tk.Frame(self.canvas, bg=T.BG)
        self.scroll_frame.bind("<Configure>", self._on_scroll_frame_configure)

        self.canvas_window = self.canvas.create_window((0, 0), window=self.scroll_frame, anchor="nw")
        self.canvas.configure(yscrollcommand=self.scrollbar.set)

        self.canvas.pack(side="left", fill="both", expand=True)
        self.scrollbar.pack(side="right", fill="y")

        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.root.bind_all("<MouseWheel>", self._on_canvas_mousewheel)
        self.root.after(100, self._sync_canvas_width)

        # ── 顶栏（浅色、紧凑）──
        header = tk.Frame(self.scroll_frame, bg=T.HEADER, height=36)
        header.pack(fill="x")
        header.pack_propagate(False)
        inner_h = tk.Frame(header, bg=T.HEADER)
        inner_h.pack(fill="both", expand=True, padx=12, pady=6)
        tk.Label(
            inner_h, text="批量 OCR", bg=T.HEADER, fg=T.HEADER_FG,
            font=self._font(11, bold=True),
        ).pack(side="left")
        tk.Label(
            inner_h, text="  ·  识别  ·  生成  ·  用量", bg=T.HEADER, fg=T.HEADER_SUB,
            font=self._font(8),
        ).pack(side="left")
        tk.Label(
            inner_h, text="v4.5", bg=T.HEADER, fg=T.MUTED,
            font=self._font(8),
        ).pack(side="right")
        # 底部分隔线
        tk.Frame(self.scroll_frame, bg=T.LINE, height=1).pack(fill="x")

        # ── 页签（小尺寸文字 tab）──
        nb_wrap = tk.Frame(self.scroll_frame, bg=T.BG)
        nb_wrap.pack(fill="both", expand=True, padx=8, pady=(2, 8))
        self.notebook = ttk.Notebook(nb_wrap)
        self.notebook.pack(fill="both", expand=True)
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        self._add_tab("tab_main", "处理", "play", self._build_main_tab)
        self._add_tab("tab_history", "历史", "history", self._build_history_tab)
        self._add_tab("tab_usage", "用量", "chart", self._build_usage_tab)
        self._add_tab("tab_model", "模型", "chip", self._build_model_tab)
        # 2026-12-04：决策配置已并回「模型」页（放第一屏），不再单独占页签。
        # 批次页签默认隐藏（ENABLE_BATCH_TAB=False，界面与旧版一致）。
        # 依赖模型页签的 slot_vars（引擎下拉取当前 OCR 卡），必须排在它后面。
        if ENABLE_BATCH_TAB:
            self._add_tab("tab_batch", "批次", "list", self._build_batch_tab)

    def _on_tab_changed(self, _event=None):
        """切回「处理」页时刷新分发池摘要。

        模型页与处理页读写同一份 config.yaml；模型页保存后不刷新这边，
        用户切回来看到的就是旧值（「改了没生效」那类误判）。
        """
        try:
            if self.notebook.index("current") != 0:
                return
        except Exception:
            return
        self._refresh_conc_pool()

    def _add_tab(self, attr, text, icon, builder):
        """加一个带图标的页签（图标不可用时退回纯文字 tab）。

        先挂 self.<attr> 再建内容：各 _build_*_tab 都从 self.tab_* 取容器。
        """
        frame = tk.Frame(self.notebook, bg=T.BG, padx=8, pady=6)
        img = self._icon(icon, 13, T.INK_SOFT)
        if img is not None:
            self.notebook.add(frame, text=" " + text, image=img, compound="left")
        else:
            self.notebook.add(frame, text=text)
        setattr(self, attr, frame)
        builder()
        return frame


    def _on_scroll_frame_configure(self, event):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        width = self.canvas.winfo_width()
        if width > 1:
            self.canvas.itemconfig(self.canvas_window, width=width)
        self._sync_inner_height()

    def _on_canvas_configure(self, event):
        if event.width > 1:
            self.canvas.itemconfig(self.canvas_window, width=event.width)
        self._sync_inner_height()
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _sync_inner_height(self):
        try:
            ch = self.canvas.winfo_height()
            sh = self.scroll_frame.winfo_reqheight()
            target = max(ch, sh)
            self.canvas.itemconfig(self.canvas_window, height=target)
        except Exception:
            pass

    def _on_canvas_mousewheel(self, event):
        try:
            target = event.widget
        except Exception:
            target = None

        in_log = False
        if target is not None and hasattr(self, "log"):
            w = target
            while w is not None:
                if w is self.log:
                    in_log = True
                    break
                try:
                    w = w.master
                except Exception:
                    break

        if in_log:
            return

        if self.scroll_frame.winfo_height() > self.canvas.winfo_height():
            self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _bind_log_wheel(self):
        def _scroll_log(event):
            self.log.yview_scroll(int(-1 * (event.delta / 120)), "units")
            return "break"

        self.log.bind("<MouseWheel>", _scroll_log)
        for child in self.log.winfo_children():
            if isinstance(child, tk.Text):
                child.bind("<MouseWheel>", _scroll_log)

    def _sync_canvas_width(self):
        if self.root.winfo_exists():
            w = self.canvas.winfo_width()
            if w > 1:
                self.canvas.itemconfig(self.canvas_window, width=w)
                self._sync_inner_height()
                self.canvas.configure(scrollregion=self.canvas.bbox("all"))
            else:
                self.root.after(50, self._sync_canvas_width)


    def _build_main_tab(self):
        m = self.tab_main
        m.configure(bg=T.BG)

        # 导入 / 输出
        body = self._section(m, "文件", icon="folder")
        r1 = tk.Frame(body, bg=T.SURFACE); r1.pack(fill="x", pady=(0, 5))
        tk.Label(r1, text="导入", width=4, anchor="e", bg=T.SURFACE, fg=T.MUTED,
                 font=self._font(8)).pack(side="left")
        self._btn(r1, "添加文件", self.choose_files, "ghost", icon="doc").pack(
            side="left", padx=(6, 1))
        self._btn(r1, "添加文件夹", self.choose_folder, "ghost", icon="folder").pack(
            side="left", padx=1)
        self._btn(r1, "清空导入", self._clear_files, "ghost", icon="trash").pack(
            side="left", padx=1)

        r2 = tk.Frame(body, bg=T.SURFACE); r2.pack(fill="x")
        tk.Label(r2, text="输出", width=4, anchor="e", bg=T.SURFACE, fg=T.MUTED,
                 font=self._font(8)).pack(side="left")
        self._entry(r2, self.output_var, width=46).pack(side="left", padx=6, fill="x", expand=True)
        self._btn(r2, "选择", self.choose_output, "ghost", icon="folder-open").pack(
            side="left", padx=1)
        self._btn(r2, "打开", self.open_output, "ghost", icon="open-external").pack(
            side="left", padx=1)

        # 拖拽导入栏：嵌在文件区底部，虚线框 + 柔和层次
        self._build_drop_zone(body)

        # 已导入文件列表（带 × 删除）
        self._build_file_list(body)

        # 开始前挑书：只在这一步过滤输入清单，和「已有结果也重新识别」不是一回事。
        skip_row = tk.Frame(body, bg=T.SURFACE)
        skip_row.pack(fill="x", pady=(2, 0))
        self._skip_row = skip_row   # 已导入列表 pack(before=...) 的锚点
        self.cb_skip_done = tk.Checkbutton(
            skip_row, text="开始前跳过已完成的书",
            variable=self.skip_done_var,
            bg=T.SURFACE, fg=T.INK, selectcolor=T.SURFACE, activebackground=T.SURFACE,
            font=self._font(9),
        )
        self.cb_skip_done.pack(side="left")
        tk.Label(skip_row,
                 text="只在点「开始处理」时挑书：识别与出书都完成的会跳过 · "
                      "重跑旧书要取消本项，并在「文本识别」下勾「已有结果也重新识别」",
                 bg=T.SURFACE, fg=T.MUTED, font=self._font(8),
                 anchor="w").pack(side="left", padx=(10, 0), fill="x", expand=True)

        # ── 处理与并发：横向两栏，不再把三块竖着堆 ──────────────────
        # 旧版三块各占满一整行，右侧大片空白、纵向要滚才看得全。
        # 左栏「跑什么」（环节 / 产出格式），右栏「怎么跑」（重跑开关 + 三个旋钮）。
        # 控件名保持不变：`_on_conc_preset` / `_refresh_conc_summary` 仍在读它们。
        cols = tk.Frame(m, bg=T.BG)
        cols.pack(fill="x")
        cols.columnconfigure(0, weight=0, minsize=400)
        cols.columnconfigure(1, weight=1)
        col_l = tk.Frame(cols, bg=T.BG)
        col_l.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        col_r = tk.Frame(cols, bg=T.BG)
        col_r.grid(row=0, column=1, sticky="nsew")

        # 处理流程：跑哪几段 + 识别环节的两个方式开关（重识别 / 强制 OCR）。
        # 左栏只留这一张卡，产出格式并到卡内下半段——左右各一张，像对开的
        # 「跑什么 / 怎么跑」，不再出现四块小卡高低参差。
        body = self._section(col_l, "处理流程", icon="flow", pady=(0, 0),
                             fill="both", expand=True)

        # 环节与其附属选项共用一张 grid：识别环节的两个开关缩进挂在它下面，
        # 一眼能看出「这两个只属于文本识别」。放「并发与重跑」里时，它们是
        # 全局缓存开关的样子，和导入区的「跳过已完成」看着像同一件事。
        flow = tk.Frame(body, bg=T.SURFACE)
        flow.pack(fill="x")
        flow.columnconfigure(1, weight=1)

        def _flow_check(row, text, var, indent=0):
            cb = tk.Checkbutton(
                flow, text=text, variable=var,
                bg=T.SURFACE, fg=T.INK, selectcolor=T.SURFACE,
                activebackground=T.SURFACE, font=self._font(9),
                disabledforeground=T.MUTED, command=self._refresh_rerun_state,
            )
            cb.grid(row=row, column=0, sticky="w", padx=(indent, 8))
            return cb

        def _flow_hint(row, text):
            lb = tk.Label(flow, text=text, bg=T.SURFACE, fg=T.MUTED,
                          font=self._font(8), anchor="w", justify="left",
                          wraplength=230)
            lb.grid(row=row, column=1, sticky="w")
            return lb

        self.cb_recognize = _flow_check(0, "文本识别", self.recognize_var)
        self.cb_force = _flow_check(1, "已有结果也重新识别", self.force_var,
                                    indent=18)
        _flow_hint(1, "已识别的页也重跑；不勾只补缺页")
        self.cb_force_ocr = _flow_check(2, "强制走 OCR", self.force_ocr_var,
                                        indent=18)
        self._force_ocr_hint = _flow_hint(2, "有文字层也渲染成图；图片等同强制重识别")
        self.cb_output = _flow_check(3, "文档生成", self.output_var_stage)
        # 四行定高：右卡也是四行（方案 + 三个旋钮），两边逐行对齐。
        for _r in range(4):
            flow.rowconfigure(_r, minsize=30)

        # 效果预告：勾了什么 → 这次到底会跑哪几步，不必等跑完再翻日志确认。
        self._rerun_effective = tk.Label(
            body, text="", bg=T.SURFACE, fg=T.MUTED, font=self._font(8),
            justify="left", anchor="w", wraplength=345)
        self._rerun_effective.pack(fill="x", pady=(5, 0))

        # 产出格式：只决定交付什么文件，不掺杂重跑开关。
        tk.Frame(body, bg=T.LINE, height=1).pack(fill="x", pady=(10, 6))
        self._caption(body, "产出格式", "download").pack(anchor="w", pady=(0, 2))
        _fmt = tk.Frame(body, bg=T.SURFACE)
        _fmt.pack(fill="both", expand=True)
        for _c in (0, 1, 2):
            _fmt.columnconfigure(_c, weight=1, uniform="fmt")
        self._fmt_checks = []
        for _i, (_text, _var, _cmd) in enumerate((
                ("Markdown", self.out_md_var, None),
                ("TXT", self.out_txt_var, None),
                ("EPUB", self.out_epub_var, None))):
            _r, _c = divmod(_i, 3)
            _fmt.rowconfigure(_r, weight=1)
            _cb = tk.Checkbutton(
                _fmt, text=_text, variable=_var, anchor="w",
                bg=T.SURFACE, fg=T.INK, selectcolor=T.SURFACE,
                activebackground=T.SURFACE, font=self._font(9),
                disabledforeground=T.MUTED, command=_cmd,
            )
            _cb.grid(row=_r, column=_c, sticky="w")
            # 产出格式只在「文档生成」环节有意义：该环节不勾时整组置灰，
            # 否则勾了格式再取消文档生成，点开始会被拦下（旧版的硬报错）。
            self._fmt_checks.append(_cb)

        # 并发：先选方案，再细调三个旋钮，分发池和「本次生效」收在同一张卡里。
        # 右栏也只留这一张卡，和左边对齐成「跑什么 / 怎么跑」两块。
        # 重跑开关已归到「处理流程」的文本识别名下——它们只作用于识别环节，
        # 摆在这里会被当成全局缓存开关。
        body = self._section(col_r, "并发", icon="sliders", pady=(0, 0),
                             fill="both", expand=True)

        # ── 并发（方案 + 三个真旋钮）─────────────────────────────────────
        # 为什么这样排：用户原话「lane 是什么我不知道 / 改了一下午没效果」。
        # 旧面板摆了 4 个旋钮，其中「预渲染」对云端文档级引擎完全无效、「OCR并发」
        # 会被文档级引擎强制压回 1，改完界面上看不出到底生效了哪个。现在：
        #   1) 先选方案（自动分发/最稳/只跑本地），一键把三个旋钮全设好；
        #   2) 下面的旋钮与 main.py 命令行参数一一对应，一个不多一个不少。
        # 一张 grid：标签列定宽、控件列定宽、说明列吃剩余宽度。
        conc = tk.Frame(body, bg=T.SURFACE); conc.pack(fill="x")
        conc.columnconfigure(0, minsize=62)
        conc.columnconfigure(1, minsize=152)
        conc.columnconfigure(2, weight=1)

        def _conc_label(row, text):
            tk.Label(conc, text=text, anchor="w", bg=T.SURFACE, fg=T.INK,
                     font=self._font(9)).grid(
                         row=row, column=0, sticky="w", padx=(0, 8))

        def _conc_hint_label(row, text):
            lb = tk.Label(conc, text=text, bg=T.SURFACE, fg=T.MUTED,
                          font=self._font(8), justify="left", anchor="w",
                          wraplength=360)
            lb.grid(row=row, column=2, sticky="w", padx=(6, 0))
            return lb

        # 方案置顶：它显示的是三个旋钮组合出来的场景（改任一旋钮就落回「自定义」），
        # 先选整体策略再往下细调，比先拧旋钮再去下面找方案顺手。
        _conc_label(0, "方案")
        self.conc_preset_var = tk.StringVar(value=_CONC_PRESETS[0]["label"])
        self.conc_preset_combo = ttk.Combobox(
            conc, textvariable=self.conc_preset_var,
            values=[p["label"] for p in _CONC_PRESETS],
            state="readonly", width=16)
        self.conc_preset_combo.grid(row=0, column=1, sticky="we")
        self.conc_preset_combo.bind("<<ComboboxSelected>>",
                                    lambda e: self._on_conc_preset())
        self._conc_hint = _conc_hint_label(0, _CONC_PRESETS[0]["hint"])

        # 旋钮 1：同一账号同时上传任务数（唯一决定「会不会同时传多个文件」的键）
        _conc_label(1, "同时上传")
        self.cloud_inflight_spin = tk.Spinbox(
            conc, from_=1, to=4, width=4, textvariable=self.cloud_inflight_var,
            font=self._font(9), bg=T.SURFACE, fg=T.INK, relief="flat",
            highlightthickness=1, highlightbackground=T.LINE,
            buttonbackground=T.SURFACE_2, command=self._on_conc_knob_change,
        )
        self.cloud_inflight_spin.grid(row=1, column=1, sticky="we")
        _conc_hint_label(1, "每账号同时在飞任务数 · 1=严格一收一出 · 默认 2")

        # 旋钮 2：同时跑几本书
        _conc_label(2, "同时跑")
        self.workers_spin = tk.Spinbox(
            conc, from_=1, to=8, width=4, textvariable=self.workers_var,
            font=self._font(9), bg=T.SURFACE, fg=T.INK, relief="flat",
            highlightthickness=1, highlightbackground=T.LINE,
            buttonbackground=T.SURFACE_2, command=self._on_conc_knob_change,
        )
        self.workers_spin.grid(row=2, column=1, sticky="we")
        _conc_hint_label(2, "同时跑几本书 · 自动分发时 = 几条 lane")

        # 旋钮 3：单文件内页级识别并发（云端逐页默认 2，本地/文档级仍为 1）
        _conc_label(3, "单页并发")
        self.ocr_workers_spin = tk.Spinbox(
            conc, from_=1, to=8, width=4, textvariable=self.ocr_workers_var,
            font=self._font(9), bg=T.SURFACE, fg=T.INK, relief="flat",
            highlightthickness=1, highlightbackground=T.LINE,
            buttonbackground=T.SURFACE_2, command=self._on_conc_knob_change,
        )
        self.ocr_workers_spin.grid(row=3, column=1, sticky="we")
        self._ocr_workers_hint = _conc_hint_label(
            3, "单文件内同时识别几页 · 云端逐页默认 2")
        # 四行定高：左卡也是四行，两边逐行对齐。
        for _r in range(4):
            conc.rowconfigure(_r, minsize=30)

        # 与左卡「补跑」那行同高同字体：既是右卡这一栏的说明，也把两队
        # 分隔线压在同一条水平线上。方案会随旋钮变「自定义」不是所有人知道。
        tk.Label(
            body, text="改任一旋钮后，方案会落回「自定义」",
            bg=T.SURFACE, fg=T.MUTED, font=self._font(8),
            justify="left", anchor="w", wraplength=345,
        ).pack(fill="x", pady=(5, 0))

        # 分发池 + 本次生效：留在并发卡下半段。池决定「最多几本在飞」，
        # 本次生效把三个旋钮和池子一起翻成人话，挨着看。
        # 参数在「模型」页也能改，两处读写同一份 config.yaml；开不开分发是在
        # 这一页决定的，来回切页很烦，所以入口留在这里。
        tk.Frame(body, bg=T.LINE, height=1).pack(fill="x", pady=(10, 6))
        self._caption(body, "分发池", "list").pack(anchor="w", pady=(0, 2))
        pool_row = tk.Frame(body, bg=T.SURFACE)
        pool_row.pack(fill="x")
        self._conc_pool_label = tk.Label(
            pool_row, text="", anchor="w", bg=T.SURFACE, fg=T.MUTED,
            font=self._font(8), justify="left", wraplength=430)
        self._conc_pool_label.pack(side="left", fill="x", expand=True)
        self._btn(pool_row, "编辑", self._edit_auto_dispatch, "ghost",
                  icon="edit").pack(side="left", padx=(4, 0))
        self._refresh_conc_pool()

        # 「本次生效」做成卡内页脚条：灰底小字，和左边最后一行格式勾同一行。
        self._conc_effective = tk.Label(
            body, text="", anchor="w", justify="left", bg=T.SURFACE_2,
            fg=T.INK_SOFT, font=self._font(8), padx=8, pady=4)
        self._conc_effective.pack(fill="x", pady=(8, 0))
        self._refresh_conc_summary()
        self._refresh_rerun_state()

        # 操作按钮
        br = tk.Frame(m, bg=T.BG)
        br.pack(fill="x", pady=(8, 10))
        self.btn_start = self._btn(br, "开始处理", self.start, "primary", icon="play")
        self.btn_start.pack(side="left", padx=(0, 6))
        self.btn_stop = self._btn(br, "停止", self.stop, "danger", icon="stop")
        self.btn_stop.configure(state="disabled")
        self.btn_stop.pack(side="left", padx=3)
        # 书级暂停：点一次写信号（当前书跑完后停住），再点一次继续
        self.btn_pause = self._btn(br, "暂停", self.toggle_pause, "ghost",
                                   icon="pause")
        self.btn_pause.configure(state="disabled")
        self.btn_pause.pack(side="left", padx=3)
        self.btn_skip = self._btn(br, "跳过当前", self.skip_current, "ghost", icon="next")
        self.btn_skip.configure(state="disabled")
        self.btn_skip.pack(side="left", padx=3)
        # 完成记录入口：结算页是自动弹窗，常被用户随手关掉/被别的窗口挡住——
        # 这里随时可重开上批结算内容（数据来自 settlement_snapshot 定格快照）。
        self.btn_record = self._btn(br, "完成记录", self._reopen_last_settlement, "ghost",
                                    icon="list")
        self.btn_record.configure(state="disabled")
        self.btn_record.pack(side="left", padx=(12, 0))

        # 只读体检入口：以前只能在命令行跑，界面上看不见等于没有。
        self.btn_health = self._btn(br, "项目体检", self._run_health_check, "ghost",
                                    icon="check-circle")
        self.btn_health.pack(side="left", padx=(12, 0))
        # 成品检索：直接查已出的 md，不用一本本翻（FTS5，本地零网络）。
        self.btn_search = self._btn(br, "全书检索", self._ask_search, "ghost",
                                    icon="list")
        self.btn_search.pack(side="left", padx=(6, 0))

        # 批次完成效果：用户清单（左） + 完成结果（右） 50/50 分栏，一览全图
        body = self._section(m, "批次完成效果", icon="check-circle")
        split = tk.Frame(body, bg=T.SURFACE)
        split.pack(fill="both", expand=True)
        split.columnconfigure(0, weight=1, uniform="half")
        split.columnconfigure(1, weight=1, uniform="half")
        split.rowconfigure(0, weight=1)

        # 左栏：用户清单（原任务清单）
        left = tk.Frame(split, bg=T.SURFACE)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 6))

        # 标题行右侧：「快速清空」——跑完一批后清单里堆着 done/error 行，
        # 逐行 × 只能删 pending，导入栏「清空导入」也只清输入路径。
        task_hdr = tk.Frame(left, bg=T.SURFACE)
        task_hdr.pack(fill="x")
        self._caption(task_hdr, "用户清单", "list").pack(side="left")
        self.btn_clear_tasks = self._btn(
            task_hdr, "清空清单", self._clear_task_list, "ghost", icon="trash")
        self.btn_clear_tasks.pack(side="right")
        self._clear_task_btns.append(self.btn_clear_tasks)
        # 本批模型：只影响仍为「跟随默认」的行（行级选择优先）
        self.batch_card_var = tk.StringVar(value="跟随本批")
        self._batch_card_combo = ttk.Combobox(
            task_hdr, textvariable=self.batch_card_var,
            values=[o[0] for o in self._task_card_options()],
            state="readonly", width=20)
        self._batch_card_combo.pack(side="right", padx=(0, 6))
        self._batch_card_combo.bind("<<ComboboxSelected>>",
                                    self._on_batch_card_change)
        tk.Label(task_hdr, text="本批模型", bg=T.SURFACE, fg=T.MUTED,
                 font=self._font(8)).pack(side="right", padx=(0, 3))
        self.btn_row_default = self._btn(
            task_hdr, "全部跟随本批", self._reset_row_cards, "ghost")
        self.btn_row_default.pack(side="right", padx=(0, 6))
        self.task_progress_var = tk.StringVar(value="")
        prog_row = tk.Frame(left, bg=T.SURFACE)
        prog_row.pack(fill="x", pady=(1, 3))
        tk.Label(prog_row, textvariable=self.task_progress_var, bg=T.SURFACE,
                 fg=T.MUTED, font=self._font(8)).pack(side="left")
        # 提交窗口：只把前 N 本交给子进程并锁定，其余行仍可改模型（运行中可继续选）
        self._submit_chunk_var = tk.StringVar(value="4 本")
        self._submit_chunk_combo = ttk.Combobox(
            prog_row, textvariable=self._submit_chunk_var,
            values=["2 本", "4 本", "全部"], state="readonly", width=6)
        self._submit_chunk_combo.pack(side="right")
        tk.Label(prog_row, text="每批提交", bg=T.SURFACE, fg=T.MUTED,
                 font=self._font(8)).pack(side="right", padx=(0, 3))
        self.task_progress_bar = ttk.Progressbar(
            left, mode="determinate",
            style="Horizontal.TProgressbar")
        self.task_progress_bar.pack(fill="x", pady=(0, 4))

        # 可滚动文件列表
        tl_wrap = tk.Frame(left, bg=T.SURFACE, highlightthickness=1,
                           highlightbackground=T.LINE, bd=0)
        tl_wrap.pack(fill="x", expand=False)
        self.task_canvas = tk.Canvas(tl_wrap, bg=T.SURFACE, highlightthickness=0)
        self.task_scrollbar = ttk.Scrollbar(tl_wrap, orient="vertical",
                                            command=self.task_canvas.yview)
        self.task_canvas.configure(yscrollcommand=self.task_scrollbar.set)
        self.task_scrollbar.pack(side="right", fill="y")
        self.task_canvas.pack(side="left", fill="both", expand=True)
        self._task_list_inner = tk.Frame(self.task_canvas, bg=T.SURFACE)
        self._task_canvas_win = self.task_canvas.create_window(
            (0, 0), window=self._task_list_inner, anchor="nw")
        self._task_list_inner.bind("<Configure>",
            lambda e: self.task_canvas.configure(scrollregion=self.task_canvas.bbox("all")))
        self.task_canvas.bind("<Configure>",
            lambda e: self.task_canvas.itemconfig(self._task_canvas_win, width=e.width))

        # 任务清单状态
        self._task_items = {}   # filename -> {"label": widget, "status": str}
        self._task_order = []   # 文件名顺序
        # 路径 -> 卡片 id：_init_task_list 每批重建行时用它恢复用户选择
        self._card_by_path = {}
        self._submit_paths = []  # 本次子进程实际提交的书（其余留在清单里可编辑）
        self._spinner_id = None
        # 失败原因档案 filename -> [原因…]（按时间序，首条＝根因，坑点 52）
        self._file_reasons = {}
        self._reason_tip = None
        self._spinner_frame = 0

        # 右栏：批次完成结果（计数 / 交付判定 / 需复核明细 / 未成功 / MinerU 剩余额度）
        right = tk.Frame(split, bg=T.SURFACE)
        right.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        self._caption(right, "批次完成结果", "check-circle").pack(anchor="w")
        self.result_status_var = tk.StringVar(value="尚未开始")
        status_row = tk.Frame(right, bg=T.SURFACE)
        status_row.pack(anchor="w", pady=(1, 2))
        self.result_status_icon = tk.Label(status_row, bg=T.SURFACE)
        self.result_status_icon.pack(side="left", padx=(0, 4))
        tk.Label(status_row, textvariable=self.result_status_var, bg=T.SURFACE,
                 fg=T.MUTED, font=self._font(8)).pack(side="left")
        self.result_counts_var = tk.StringVar(value="")
        tk.Label(right, textvariable=self.result_counts_var, bg=T.SURFACE,
                 fg=T.INK_SOFT, font=self._font(8)).pack(anchor="w")
        self.result_delivery_var = tk.StringVar(value="")
        self.result_delivery_label = tk.Label(
            right, textvariable=self.result_delivery_var, bg=T.SURFACE,
            fg=T.INK_SOFT, font=self._font(8), justify="left",
            anchor="nw", wraplength=340, compound="left")
        self.result_delivery_label.pack(anchor="w", fill="x", pady=(3, 0))
        self.result_judge_var = tk.StringVar(value="")
        self.result_judge_label = tk.Label(
            right, textvariable=self.result_judge_var, bg=T.SURFACE,
            fg=T.WARN, font=self._font(8), justify="left",
            anchor="w", wraplength=340, compound="left")
        self.result_judge_label.pack(anchor="w", fill="x", pady=(2, 0))
        self.result_quota_var = tk.StringVar(value="")
        self.result_quota_label = tk.Label(
            right, textvariable=self.result_quota_var, bg=T.SURFACE,
            fg=T.MUTED, font=self._font(8), justify="left",
            anchor="nw", wraplength=340)
        self.result_quota_label.pack(anchor="w", fill="x", pady=(2, 0))
        self.result_review_var = tk.StringVar(value="")
        self.result_review_label = tk.Label(
            right, textvariable=self.result_review_var, bg=T.SURFACE,
            fg=T.WARN, font=self._font(8), justify="left",
            anchor="nw", wraplength=340, compound="left")
        self.result_review_label.pack(anchor="w", fill="x", pady=(3, 0))
        self.result_failed_var = tk.StringVar(value="")
        self.result_failed_label = tk.Label(
            right, textvariable=self.result_failed_var, bg=T.SURFACE,
            fg=T.DANGER, font=self._font(8), justify="left",
            anchor="nw", wraplength=340, compound="left")
        self.result_failed_label.pack(anchor="w", fill="x", pady=(3, 0))

        # 多行文本换行宽度跟随栏宽（窄窗口不截断）
        def _sync_wraplength(event, labels=(self.result_delivery_label,
                                            self.result_judge_label,
                                            self.result_quota_label,
                                            self.result_review_label,
                                            self.result_failed_label)):
            for lb in labels:
                lb.configure(wraplength=max(220, event.width - 12))
        right.bind("<Configure>", _sync_wraplength)

        # 进度
        body = self._section(m, "进度", icon="clock")
        self.stage_labels = {}
        self.stage_icons = {}
        for key, name in [("recognize", "文本识别"), ("output", "文档生成")]:
            row = tk.Frame(body, bg=T.SURFACE); row.pack(fill="x", pady=2)
            var = tk.StringVar(value="等待中")
            tk.Label(
                row, text=name, width=10, anchor="e", bg=T.SURFACE, fg=T.MUTED,
                font=self._font(9),
            ).pack(side="left")
            icon_lbl = tk.Label(row, bg=T.SURFACE)
            icon_lbl.pack(side="left", padx=(8, 4))
            self._inline_icon(icon_lbl, "clock", T.MUTED)
            tk.Label(
                row, textvariable=var, anchor="w", bg=T.SURFACE, fg=T.INK_SOFT,
                font=self._font(9),
            ).pack(side="left")
            self.stage_labels[key] = var
            self.stage_icons[key] = icon_lbl

        eng_row = tk.Frame(body, bg=T.SURFACE); eng_row.pack(fill="x", pady=(6, 0))
        tk.Label(
            eng_row, text="引擎", width=10, anchor="e", bg=T.SURFACE, fg=T.MUTED,
            font=self._font(9),
        ).pack(side="left")
        self.engine_var = tk.StringVar(value="—")
        self.engine_label = tk.Label(
            eng_row, textvariable=self.engine_var, anchor="w",
            bg=T.SURFACE, fg=T.ACCENT, font=self._font(9, bold=True), compound="left",
        )
        self.engine_label.pack(side="left", padx=8)
        self.scan_var = tk.StringVar(value="")
        self.scan_label = tk.Label(
            eng_row, textvariable=self.scan_var, anchor="w",
            bg=T.SURFACE, fg=T.MUTED, font=self._font(8),
        )
        self.scan_label.pack(side="left", padx=(8, 0))

        self.progress = ttk.Progressbar(body, mode="determinate", style="Horizontal.TProgressbar")
        self.progress.pack(fill="x", pady=(10, 4))
        self.progress_label = tk.Label(
            body, text="", anchor="e", bg=T.SURFACE, fg=T.MUTED,
            font=self._font(8, mono=True),
        )
        self.progress_label.pack(fill="x")

        # 并行明细：4 条 lane 同时跑时，单个「文本识别 17/375」看不出整体，
        # 用户会以为只跑了一本（2026-11-26 实测反馈）。这里把每本的在跑进度
        # 并排列出来，一眼看到「并行 4 本」。
        self._parallel_var = tk.StringVar(value="")
        self._parallel_label = tk.Label(
            body, textvariable=self._parallel_var, anchor="w", justify="left",
            bg=T.SURFACE, fg=T.ACCENT, font=self._font(8), wraplength=780,
        )
        self._parallel_label.pack(fill="x", pady=(2, 0))

        sr = tk.Frame(m, bg=T.BG)
        sr.pack(fill="x", pady=(0, 6))
        self.status_var = tk.StringVar(value="就绪")
        tk.Label(
            sr, textvariable=self.status_var, anchor="w", bg=T.BG, fg=T.INK_SOFT,
            font=self._font(9),
        ).pack(side="left")
        self.auto_scroll = tk.BooleanVar(value=True)
        tk.Checkbutton(
            sr, text="自动滚动", variable=self.auto_scroll,
            bg=T.BG, fg=T.MUTED, selectcolor=T.BG, activebackground=T.BG,
            font=self._font(8),
        ).pack(side="left", padx=12)
        self.time_label = tk.Label(sr, text="", anchor="e", bg=T.BG, fg=T.MUTED, font=self._font(9))
        self.time_label.pack(side="right")

        # 深色日志区
        log_wrap = tk.Frame(
            m, bg=T.LOG_BG, highlightthickness=1,
            highlightbackground=T.INK, bd=0, padx=2, pady=2,
        )
        log_wrap.pack(fill="x", expand=False, pady=(4, 0))
        self.log = scrolledtext.ScrolledText(
            log_wrap, width=90, height=9, wrap="word",
            font=self._font(8, mono=True),
            bg=T.LOG_BG, fg=T.LOG_FG, insertbackground=T.ACCENT_SOFT,
            relief="flat", bd=0, padx=8, pady=6,
            selectbackground=T.ACCENT, selectforeground=T.PRIMARY_FG,
        )
        self.log.pack(fill="both", expand=True)
        # 日志区高度跟随窗口剩余空间（8~22 行）：写死 9 行在大窗口里会留出
        # 大片白边，expand 又会一打开吃掉整页（2026-12-04 两次反馈）。
        self._log_rows = 0

        def _fit_log_rows(event=None):
            log_widget = getattr(self, "log", None)
            if log_widget is None:
                return
            try:
                from tkinter import font as tkfont

                line_h = tkfont.Font(font=log_widget.cget("font")).metrics("linespace") or 15
                others = sum(w.winfo_height() for w in m.pack_slaves()
                             if w is not log_wrap)
                avail = (m.winfo_height() or 0) - others - 12
                rows = max(8, min(22, int(avail / max(1, line_h))))
            except (tk.TclError, ValueError, TypeError):
                return
            if rows != self._log_rows:
                self._log_rows = rows
                log_widget.configure(height=rows)

        m.bind("<Configure>", _fit_log_rows, add="+")
        self.log.tag_configure("error", foreground="#C98989")
        self.log.tag_configure("success", foreground="#8AADA0")
        self.log.tag_configure("info", foreground="#9BB0C4")
        self.log.tag_configure("dim", foreground="#8A8680")
        self.log.tag_configure("warning", foreground="#C4A882")
        self.log.tag_configure("engine", foreground="#B8A88C")
        self.log.tag_configure("file", foreground="#D8D2C6", font=self._font(8, bold=True, mono=True))
        self.log.tag_configure("progress", foreground="#9A968E")
        # 内联图标字形：日志里的 emoji（✅ ⚠️ 📄 …）换成图标字体字形，
        # 只覆盖字体不改颜色（行 tag 的配色照旧生效）；字体缺失时保持原样。
        self._log_icon_tag = None
        if UI_ICONS is not None:
            _fam = UI_ICONS.font_family()
            if _fam:
                self.log.tag_configure("icon", font=(_fam, 8))
                self._log_icon_tag = "icon"

        self._bind_log_wheel()
        # 初始状态：MinerU 剩余额度读一次 + 结果面板首刷
        self._refresh_quota_line()
        self._refresh_result_panel()

    # ═══════════════════════════════════════════════════════
    #  拖拽导入栏
    # ═══════════════════════════════════════════════════════

    def _build_drop_zone(self, parent):
        """突出而不突兀：虚线框 + 左侧点缀 + 柔和底色，嵌入文件区。"""
        # 与上方路径行留一点呼吸
        shell = tk.Frame(parent, bg=T.SURFACE)
        shell.pack(fill="x", pady=(10, 0))

        # 外层：略深于卡片底，形成浅浅托盘
        tray = tk.Frame(shell, bg=T.SURFACE_2, bd=0)
        tray.pack(fill="x")

        # Canvas 画虚线边框（真正的 drop 热区）
        self.drop_zone = tk.Frame(tray, bg=T.DROP_BG, bd=0, cursor="hand2")
        self.drop_zone.pack(fill="x", padx=1, pady=1)

        # 虚线层叠在内容下：用 Canvas 铺底
        self.drop_canvas = tk.Canvas(
            self.drop_zone, bg=T.DROP_BG, highlightthickness=0, bd=0, height=56,
            cursor="hand2",
        )
        self.drop_canvas.pack(fill="both", expand=True)

        # 内容叠在 canvas 上（place 居中）
        self.drop_inner = tk.Frame(self.drop_canvas, bg=T.DROP_BG, cursor="hand2")
        self._drop_inner_win = self.drop_canvas.create_window(
            0, 0, window=self.drop_inner, anchor="center",
        )

        row = tk.Frame(self.drop_inner, bg=T.DROP_BG, cursor="hand2")
        row.pack()

        # 左侧柔和标识块（线性 download 图标，悬停换亮色）
        badge = tk.Frame(row, bg=T.ACCENT_BG, width=28, height=28, cursor="hand2")
        badge.pack(side="left", padx=(0, 10))
        badge.pack_propagate(False)
        self._drop_badge_off = self._icon("download", 15, T.ACCENT)
        self._drop_badge_on = self._icon("download", 15, T.SURFACE)
        if self._drop_badge_off is not None:
            self.drop_badge_lbl = tk.Label(
                badge, image=self._drop_badge_off, bg=T.ACCENT_BG, cursor="hand2",
            )
        else:
            self.drop_badge_lbl = tk.Label(
                badge, text="↓", bg=T.ACCENT_BG, fg=T.ACCENT,
                font=self._font(12), cursor="hand2",
            )
        self.drop_badge_lbl.place(relx=0.5, rely=0.5, anchor="center")

        text_col = tk.Frame(row, bg=T.DROP_BG, cursor="hand2")
        text_col.pack(side="left")
        self.drop_hint = tk.Label(
            text_col,
            text="拖入文件到此处，或点击选择",
            bg=T.DROP_BG, fg=T.INK_SOFT, font=self._font(9, bold=True),
            cursor="hand2", anchor="w",
        )
        self.drop_hint.pack(anchor="w")
        self.drop_sub = tk.Label(
            text_col,
            text="PDF  ·  JPG  ·  PNG  ·  TIFF  ·  BMP  ·  WEBP",
            bg=T.DROP_BG, fg=T.MUTED, font=self._font(7),
            cursor="hand2", anchor="w",
        )
        self.drop_sub.pack(anchor="w", pady=(1, 0))

        self._drop_hover = False
        self._drop_widgets = [
            self.drop_zone, self.drop_canvas, self.drop_inner, row, badge,
            self.drop_badge_lbl, text_col, self.drop_hint, self.drop_sub,
        ]

        def _on_canvas_configure(event):
            self.drop_canvas.coords(self._drop_inner_win, event.width / 2, event.height / 2)
            self._draw_drop_border()

        self.drop_canvas.bind("<Configure>", _on_canvas_configure)
        self.root.after(50, self._draw_drop_border)

    def _draw_drop_border(self):
        """虚线边框：常态细虚线；悬停略实、略暖。"""
        c = getattr(self, "drop_canvas", None)
        if c is None:
            return
        try:
            w = max(c.winfo_width(), 4)
            h = max(c.winfo_height(), 4)
        except Exception:
            return
        c.delete("border")
        if w < 8 or h < 8:
            return
        pad = 4
        if self._drop_hover:
            outline, width, dash = T.ACCENT, 1, (5, 2)
        else:
            outline, width, dash = T.ACCENT_SOFT, 1, (3, 3)
        c.create_rectangle(
            pad, pad, w - pad, h - pad,
            outline=outline, width=width, dash=dash, tags="border",
        )

    def _set_drop_hover(self, active: bool):
        if getattr(self, "_drop_hover", None) is active:
            return
        self._drop_hover = active
        bg = T.ACCENT_BG if active else T.DROP_BG
        badge_bg = T.ACCENT_SOFT if active else T.ACCENT_BG
        badge_fg = T.SURFACE if active else T.ACCENT
        hint_fg = T.INK if active else T.INK_SOFT
        hint_text = "松开鼠标，导入所选文件" if active else "拖入文件到此处，或点击选择"

        for w in getattr(self, "_drop_widgets", []):
            try:
                if w in (self.drop_badge_lbl,):
                    continue
                if w.winfo_class() in ("Frame", "Canvas", "Label"):
                    w.configure(bg=bg)
            except Exception:
                pass
        try:
            self.drop_canvas.configure(bg=bg)
            self.drop_badge_lbl.master.configure(bg=badge_bg)
            if getattr(self, "_drop_badge_off", None) is not None:
                self.drop_badge_lbl.configure(
                    bg=badge_bg,
                    image=self._drop_badge_on if active else self._drop_badge_off)
            else:
                self.drop_badge_lbl.configure(bg=badge_bg, fg=badge_fg)
            self.drop_hint.configure(bg=bg, fg=hint_fg, text=hint_text)
            self.drop_sub.configure(bg=bg)
        except Exception:
            pass
        self._draw_drop_border()

    # ─── 已导入文件列表 ───────────────────────────────────

    def _build_file_list(self, parent):
        """在 drop zone 下方构建可滚动的文件列表区域。"""
        self._file_list_frame = tk.Frame(parent, bg=T.SURFACE)
        self._file_list_frame.pack(fill="x", pady=(6, 0))
        # 初始不显示（无文件时隐藏）
        self._file_list_rows = []

    def _refresh_file_list(self):
        """根据 input_var 重建文件列表 UI。"""
        frame = getattr(self, "_file_list_frame", None)
        if frame is None:
            return
        # 清除旧行
        for w in frame.winfo_children():
            w.destroy()
        self._file_list_rows = []

        current = self.input_var.get().strip()
        if not current:
            frame.pack_forget()
            return

        paths = [p.strip() for p in current.split("|") if p.strip()]
        if not paths:
            frame.pack_forget()
            return

        anchor = getattr(self, "_skip_row", None)
        try:
            if anchor is not None and anchor.winfo_exists():
                frame.pack(fill="x", pady=(6, 0), before=anchor)
            else:
                frame.pack(fill="x", pady=(6, 0))
        except tk.TclError:
            frame.pack(fill="x", pady=(6, 0))

        # 标题行
        hdr = tk.Frame(frame, bg=T.SURFACE)
        hdr.pack(fill="x")
        hdr_icon = self._icon("list", 12, T.MUTED)
        if hdr_icon is not None:
            tk.Label(hdr, image=hdr_icon, bg=T.SURFACE).pack(side="left", padx=(0, 4))
        tk.Label(hdr, text=f"已导入 {len(paths)} 个文件", bg=T.SURFACE, fg=T.MUTED,
                 font=self._font(8)).pack(side="left")

        # 文件行（最多显示 8 行，超出滚动）
        list_box = tk.Frame(frame, bg=T.SURFACE)
        list_box.pack(fill="x", pady=(2, 0))

        canvas = tk.Canvas(list_box, bg=T.SURFACE, highlightthickness=0, bd=0,
                           height=min(len(paths), 8) * 24)
        scrollbar = ttk.Scrollbar(list_box, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=T.SURFACE)

        inner.bind("<Configure>",
                   lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)

        if len(paths) > 8:
            scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        for norm in paths:
            row = tk.Frame(inner, bg=T.SURFACE)
            row.pack(fill="x", pady=1)
            # 文件名（截断显示）
            display = os.path.basename(norm)
            if len(display) > 50:
                display = display[:24] + "…" + display[-24:]
            row_icon = self._icon("doc", 12, T.ACCENT_SOFT)
            if row_icon is not None:
                tk.Label(row, image=row_icon, bg=T.SURFACE).pack(side="left")
            else:
                tk.Label(row, text="·", bg=T.SURFACE, fg=T.ACCENT_SOFT,
                         font=self._font(9)).pack(side="left")
            tk.Label(row, text=display, bg=T.SURFACE, fg=T.INK_SOFT,
                     font=self._font(8), anchor="w").pack(side="left", padx=(4, 0))
            # × 删除按钮
            rm_icon = self._icon("close", 11, T.DANGER)
            if rm_icon is not None:
                btn = tk.Label(row, image=rm_icon, bg=T.SURFACE, cursor="hand2")
            else:
                btn = tk.Label(row, text="×", bg=T.SURFACE, fg=T.DANGER,
                               font=self._font(9, bold=True), cursor="hand2")
            btn.pack(side="right", padx=(4, 0))
            btn.bind("<Button-1>", lambda e, p=norm: self._remove_file(p))
            self._file_list_rows.append(row)

        # 绑定滚轮
        def _on_wheel(event):
            canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
            return "break"
        canvas.bind("<MouseWheel>", _on_wheel)
        inner.bind("<MouseWheel>", _on_wheel)

    def _setup_dnd(self):
        if not hasattr(self, "drop_zone"):
            return
        self._dnd_ready = False
        if not HAS_DND:
            try:
                self.drop_hint.config(
                    text="拖拽需安装 tkinterdnd2  ·  仍可点击选择",
                    fg=T.MUTED,
                )
            except Exception:
                pass
            # 仍可点击选择
            for w in getattr(self, "_drop_widgets", [self.drop_zone]):
                w.bind("<Button-1>", lambda e: self.choose_files())
            return

        # 拖放目标 = 顶部拖放区 + 主页面 + 底部用户清单区域：
        # 拖到「用户清单」上也能直接入列，不再只有顶部虚线框一条窄路。
        targets = list(getattr(self, "_drop_widgets", [self.drop_zone]))
        for extra in (getattr(self, "tab_main", None),
                      getattr(self, "task_canvas", None),
                      getattr(self, "_task_list_inner", None)):
            if extra is not None and extra not in targets:
                targets.append(extra)
        for w in targets:
            try:
                w.drop_target_register(DND_FILES)
                w.dnd_bind("<<Drop>>", self._on_dnd_drop)
            except Exception:
                pass
        self._dnd_ready = True

        def _enter(_e=None):
            self._set_drop_hover(True)

        def _leave(e):
            # 只有指针真正离开 drop_zone 树时才复位（避免子控件抖动）
            try:
                x, y = self.drop_zone.winfo_pointerxy()
                wx, wy = self.drop_zone.winfo_rootx(), self.drop_zone.winfo_rooty()
                ww, wh = self.drop_zone.winfo_width(), self.drop_zone.winfo_height()
                if wx <= x < wx + ww and wy <= y < wy + wh:
                    return
            except Exception:
                pass
            self._set_drop_hover(False)

        for w in getattr(self, "_drop_widgets", [self.drop_zone]):
            w.bind("<Enter>", _enter)
            w.bind("<Leave>", _leave)
            w.bind("<Button-1>", lambda e: self.choose_files())

        def _drop_enter(_e=None):
            self._set_drop_hover(True)
            return "copy"      # tkdnd 要求 Drop* 回调返回动作

        def _drop_leave(e=None):
            _leave(e)
            return ""

        # 拖入文件时的系统 DnD 反馈：tkdnd 事件名是 DropEnter/DropLeave，
        # 旧写法 DragEnter/DragLeave 永不触发，悬停高亮形同虚设。
        try:
            self.drop_zone.dnd_bind("<<DropEnter>>", _drop_enter)
            self.drop_zone.dnd_bind("<<DropLeave>>", _drop_leave)
        except Exception:
            pass

    def _on_dnd_drop(self, event):
        """tkdnd <<Drop>>：解析拖入路径并导入；返回 'copy' 供拖放源确认动作。"""
        try:
            raw = getattr(event, "data", "") or ""
            files, missing = [], []
            for path in parse_tkdnd_files(raw):
                try:
                    abs_path = os.path.abspath(path)
                except Exception:
                    missing.append(path)
                    continue
                if os.path.exists(abs_path):
                    files.append(abs_path)
                else:
                    missing.append(path)
            if files:
                self._on_drop(files)
            elif missing:
                # 旧实现静默丢弃（GUI 下控制台隐藏，异常/空结果都看不见）
                self._update_status(
                    f"拖入失败：{len(missing)} 个路径找不到文件")
                logger.warning("拖入路径不存在: %s", missing[:5])
        except Exception as e:
            logger.exception("拖入处理失败: %s", e)
            try:
                self._update_status(f"拖入失败：{e}")
            except Exception:
                pass
        return "copy"

    def _on_drop(self, files):
        if not files:
            return
        self._append_files(files, source="drop")

    def _precheck_import(self, paths):
        """导入期体检 → (放行的路径列表, [(完整路径, 原因)])。

        只拦必然跑不出成品的文件（空/0 页/缺 %%EOF）；体检自身出错一律放行，
        契约见 core.pdf_utils.precheck_pdf——误判挡住好书比不体检更糟。
        拦下列表给的是**完整路径**（不是文件名）：用户选「仍要导入」时
        要原样放回，不能再靠文件名回查——同目录重名文件会回查串号。
        """
        good, bad = [], []
        for p in paths:
            try:
                ok, reason = precheck_pdf(p)
            except Exception as e:
                logger.warning("导入期体检调用失败，放行: %s (%s)", p, e)
                ok, reason = True, ""
            if ok:
                good.append(p)
            else:
                bad.append((p, reason))
        return good, bad

    def _append_files(self, files, source="dialog"):
        """追加文件到导入列表（去重），同步 input_var、文件列表 UI 和用户清单。"""
        VALID_EXT = {".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp"}

        existing = set()
        ordered = []          # 原有路径按顺序保留（set 迭代序不稳定，不能拿 list(set) 回写）
        current = self.input_var.get().strip()
        if current:
            for p in current.split("|"):
                p = p.strip()
                if p:
                    norm = os.path.normpath(p)
                    if norm not in existing:
                        existing.add(norm)
                        ordered.append(norm)

        added = []
        duplicates = []
        skipped = 0
        blocked = 0          # 导入期体检拦下的疑似未下载完文件（与不支持类型分开报）
        # 必须先初始化：下面 `elif skipped and not bad` 会在「一个文件都没新增
        # （全是重复项或不支持的类型）」时走到，而 bad 只在 `if added:` 分支里
        # 赋值 → 否则 UnboundLocalError，拖拽全不支持的文件时静默失效。
        bad = []
        for f in files:
            p = str(f).strip()
            ext = os.path.splitext(p)[1].lower()
            if ext not in VALID_EXT and not os.path.isdir(p):
                skipped += 1
                continue
            norm = os.path.normpath(p)
            if norm in existing:
                duplicates.append(norm)
                continue
            existing.add(norm)
            added.append(norm)

        if added:
            # 导入期体检：下载没下完的 PDF 当场拦下并说清原因（坑点 52）。
            # 不拦的话用户只能看到日志里一句「文本识别异常」，界面全程无感。
            added, bad = self._precheck_import(added)
            if bad:
                force = messagebox.askyesno(
                    "有文件可能没下载完",
                    "以下文件看起来没下载完，导入后大概率跑不出成品：\n\n"
                    + "\n".join(f"· {os.path.basename(p)}\n    {r}"
                                for p, r in bad[:5])
                    + (f"\n…另有 {len(bad) - 5} 个" if len(bad) > 5 else "")
                    + "\n\n是「下载还没下完」的话，等下完再拖进来。\n"
                      "确定仍要导入吗？（选「否」＝丢弃这些文件）",
                    default="no")
                if force:
                    added = added + [p for p, _ in bad]
                else:
                    blocked += len(bad)
                    self._update_status(
                        f"拦下 {len(bad)} 个疑似未下载完的文件"
                        "（等下载完成再导入）")
                    logger.info("导入期拦下未下载完文件 %d 个: %s",
                                len(bad), [os.path.basename(p) for p, _ in bad])

        if added:
            # 只回写「原有 + 放行的新增」：被体检拦下丢弃的文件不能留在导入列表里
            all_paths = ordered + added
            self.input_var.set("|".join(all_paths))
            msg = f"已导入 {len(all_paths)} 个文件（新增 {len(added)}）"
            if skipped:
                msg += f"，跳过 {skipped} 个不支持类型"
            if blocked:
                msg += f"，拦下 {blocked} 个疑似未下载完"
            self._update_status(msg)
            if hasattr(self, "drop_hint"):
                self.drop_hint.configure(
                    text=f"已导入 {len(all_paths)} 个文件 · 可继续拖入添加")
            self._refresh_file_list()
            # 拖入/选择文件即刻同步进用户清单（刚跑完一批、空闲态也要看得见）
            self._sync_task_rows_with_files(added)
        elif duplicates:
            # 文件已在导入列表：不重复追加，但仍同步用户清单（空闲时重拖可把
            # 上一批残留的已完成/失败行复位成待处理）
            changed = self._sync_task_rows_with_files(duplicates)
            self._update_status(
                "文件已在导入列表中，已重新加入用户清单" if changed
                else "文件已在导入列表中")
        elif skipped and not bad:
            self._update_status(f"跳过 {skipped} 个不支持的文件类型")
    def _clear_files(self):
        self.input_var.set("")
        self._refresh_file_list()
        if hasattr(self, "drop_hint"):
            self.drop_hint.configure(text="拖入文件到此处，或点击选择")
        # 同步清除用户清单里的 pending 行（空闲时拖入的行也在清单里，一起收掉）
        self._prune_pending_rows([])
        self._update_status("已清空导入列表")

    def _remove_file(self, norm_path):
        """从导入列表移除指定文件（用户清单里的待处理行一起删）。"""
        current = self.input_var.get().strip()
        if not current:
            return
        norm_path = os.path.normpath(norm_path)
        paths = [p.strip() for p in current.split("|") if p.strip()]
        paths = [p for p in paths if os.path.normpath(p) != norm_path]
        self.input_var.set("|".join(paths))
        for name, item in list(getattr(self, "_task_items", {}).items()):
            if (os.path.normpath(item.get("path") or "") == norm_path
                    and item.get("status") == "pending"):
                self._remove_task_item(name)
                break
        self._refresh_file_list()
        count = len(paths)
        if hasattr(self, "drop_hint"):
            self.drop_hint.configure(
                text=f"已导入 {count} 个文件 · 可继续拖入添加" if count
                else "拖入文件到此处，或点击选择")

    def _setup_traces(self):
        pass  # 原 cmd 预览联动已随「命令预览」区移除；如需输入联动刷新在此登记

    def choose_files(self):
        paths = filedialog.askopenfilenames(
            title="选择文件（可多选）",
            filetypes=[("PDF/图片", "*.pdf *.jpg *.jpeg *.png *.tif *.tiff *.bmp *.webp")])
        if paths:
            self._append_files(list(paths))

    def choose_folder(self):
        p = filedialog.askdirectory()
        if p:
            self._append_files([p])

    def choose_output(self):
        p = filedialog.askdirectory()
        if p: self.output_var.set(p)

    def open_output(self):
        out = self.output_var.get()
        if os.path.isdir(out): os.startfile(out)
        else: messagebox.showinfo("提示", f"目录不存在：{out}")

    # ═══════════════════════════════════════════════════════
    #  控制
    # ═══════════════════════════════════════════════════════

    def start(self):
        self._refresh_quota_line()
        # ── 运行中：加入队列 ──
        if self.running:
            paths = [p.strip() for p in self.input_var.get().split("|") if p.strip()]
            added = 0
            for p in paths:
                if self._add_task_row(os.path.basename(p), p):
                    added += 1
            if added:
                self._recount_task_header()
                self._update_status(f"已加入队列 {added} 个文件")
            else:
                self._update_status("清单里的文件都已在队列中")
            return

        # 本轮尝试还没真正拉起子进程：_finish 的自动续跑只认「跑过一轮并结束」
        # 的批次。启动前就被挡下/取消的（已有批次在跑 / 配置错 / 识别未完整
        # 取消）清单行还全是 pending，旧逻辑据此自动重入 start() → 同一个弹窗
        # 无限复弹、日志反复刷新（2026-12-15 实测）。
        self._batch_started = False

        # ── 首次启动 ──
        if not self.input_var.get():
            messagebox.showerror("错误", "请先导入文件"); return

        # 开始前跳过已完成的书：只在「用户主动点开始处理」时挑书。完成记录里
        # 「重新入队 / 重试未成功」带一次性绕过标志，_finish 的自动续跑
        # 也不再过滤（那批路径本来就是刚排进队列的）。
        override = getattr(self, "_force_no_skip_done", False)
        self._force_no_skip_done = False
        auto_cont = getattr(self, "_auto_continue", False)
        if self.skip_done_var.get() and not override and not auto_cont:
            paths = [p.strip() for p in self.input_var.get().split("|") if p.strip()]
            try:
                rows = completed_db_paths(self.output_var.get())
                kept, skipped = split_completed_paths(
                    paths, rows, expand_dirs=scan_directory)
            except Exception as e:
                # 读不了库就不跳任何书：静默跳过比不跳危险得多
                logger.warning("自动跳过：读取完成记录失败，本次不跳过: %s", e)
                self._append_log(
                    f"⚠ 自动跳过不可用（读库失败：{e}），本次照常处理全部文件\n",
                    "warning")
                kept, skipped = paths, []
            if skipped:
                self.input_var.set("|".join(kept))
                # 用户清单同步剔除被跳过的待处理行，导入栏 UI 同步刷新（旧版此处
                # 只改 input_var 不刷新界面，列表会留着已被跳过的文件）
                self._prune_pending_rows(kept)
                self._refresh_file_list()
                if hasattr(self, "drop_hint"):
                    self.drop_hint.configure(
                        text=f"已导入 {len(kept)} 个文件 · 可继续拖入添加"
                        if kept else "拖入文件到此处，或点击选择")
                detail = "\n".join(
                    f"  · {os.path.basename(p)}"
                    f"（{'旧位置已失效，按同名跳过' if why == 'moved' else '路径完全一致'}）"
                    for p, why, _old in skipped)
                self._append_log(
                    f"开始前跳过已完成的书 {len(skipped)} 本（识别+出书均完成）：\n"
                    f"{detail}\n", "info")
                self._update_status(
                    f"跳过已完成的书 {len(skipped)} 本，本次处理 {len(kept)} 本")
            if not kept:
                messagebox.showinfo(
                    "没有需要处理的书",
                    f"导入的 {len(skipped)} 本都已完成，已跳过。\n"
                    "要重跑：取消「开始前跳过已完成的书」，或在「完成记录」里重新入队；"
                    "已入队的书在「文本识别」下勾「已有结果也重新识别」。")
                return

        # 提交窗口：只把前 N 本交给子进程并锁定，其余留在清单里继续选模型。
        # 每批跑完 _finish 会把剩余 pending 自动续跑（沿用同一 batch_id）。
        all_paths = [p.strip() for p in self.input_var.get().split("|") if p.strip()]
        _n = self._submit_chunk_size()
        self._submit_paths = all_paths if _n is None else all_paths[:_n]
        if _n is not None and len(all_paths) > _n:
            self._append_log(
                f"提交窗口：本批先跑 {len(self._submit_paths)} 本，"
                f"其余 {len(all_paths) - _n} 本留在清单里（可继续改模型）\n", "info")

        # 主批次也过同一道闸：同引擎并发 = 抢额度，同目录清单重叠 = 重复上传。
        # 检查在建行/置 running 之前做，被拦下时界面保持「未启动」，不出现假运行态。
        card_id_now = (self._effective_card_id()
                       if hasattr(self, "slot_vars") else "")
        probe_id = (getattr(self, "_main_batch_id", None)
                    if (auto_cont and getattr(self, "_main_batch_id", None))
                    else self._derive_batch_id(self.input_var.get()))
        probe = {"batch_id": probe_id, "input": self.input_var.get(),
                 "output": self.output_var.get(), "primary": card_id_now,
                 "is_main": True}
        conflict = self._batch_engine_conflict(probe)
        overlap = self._batch_input_overlap(probe) if not conflict else None
        if conflict or overlap:
            if conflict:
                msg = (f"引擎 {card_id_now} 正在批次「{conflict}」上使用。\n"
                       "云引擎不能同时跑两批（会互抢额度/限流），"
                       "请先停下该批或换引擎。")
            else:
                msg = (f"本次清单与运行中的批次「{overlap}」有交集（同一输出目录）。\n"
                       "同一本书被两个进程同时处理会重复上传、重复计费，已取消。")
            self._append_log("⚠ " + msg.replace("\n", " ") + "\n", "warning")
            self._ask_main_thread("批次冲突，未启动", msg, kind="warning")
            return

        # 注册到「批次」面板：主批次也是多批次里的一行，进度/停止与其他批一致。
        # 自动续跑沿用同一 batch_id，否则续跑那一截的进度会丢。
        if auto_cont and getattr(self, "_main_batch_id", None):
            self._main_batch_id = self._register_batch_task(
                self._main_batch_id, self.input_var.get(), self.output_var.get(),
                card_id_now, is_main=True)
        else:
            self._main_batch_id = self._register_batch_task(
                self._derive_batch_id(self.input_var.get()), self.input_var.get(),
                self.output_var.get(), card_id_now)

        # 重置停止标志（stop() 设置后由 start() 清除，避免 _run_process 误判）
        self._stop_requested = False
        self._paused = False
        try:
            if os.path.exists(PAUSE_SIGNAL_FILE):
                os.remove(PAUSE_SIGNAL_FILE)
        except Exception:
            pass
        self.running = True; self.start_time = time.time()
        for btn in getattr(self, "_clear_task_btns", ()):
            btn.configure(state="disabled")
        self.btn_start.config(text=" 加入队列", state="normal")
        self.btn_stop.config(state="normal")
        self.btn_pause.config(state="normal", text="暂停")
        self.btn_skip.config(state="normal")
        # 隐藏文件列表区
        if hasattr(self, "_file_list_frame"):
            self._file_list_frame.pack_forget()
        self.progress["value"] = 0; self.progress["mode"] = "indeterminate"
        self.progress.start(15); self.progress_label.config(text="准备中...")
        if getattr(self, "_auto_continue", False):
            self._auto_continue = False
        else:
            self._snapshot_card_choices()
            self._init_task_list()
        self.log.delete("1.0", tk.END)
        for v in self.stage_labels.values(): v.set("· 等待中")
        for k in getattr(self, "stage_icons", {}):
            self._inline_icon(self.stage_icons[k], "clock", T.MUTED)
        if hasattr(self, "engine_var"):
            self.engine_var.set("—")
            self._inline_icon(self.engine_label, None)
        if hasattr(self, "scan_var"):
            self.scan_var.set("")
        self._update_status("处理中..."); self._tick_timer()
        # 开跑前预览（后台算，不阻塞启动）：要几份 / 额度够不够 / 大概多久。
        threading.Thread(target=self._preview_batch, daemon=True).start()
        threading.Thread(target=self._run_process, daemon=True).start()

    def toggle_pause(self):
        """书级暂停/继续：写/删 .pause_signal，由 main.py 在书边界生效。"""
        if not self.running or not self.process:
            return
        if os.path.exists(PAUSE_SIGNAL_FILE):
            try:
                os.remove(PAUSE_SIGNAL_FILE)
            except Exception as e:
                self._append_log(f"继续失败（删暂停信号）: {e}\n", "error")
                return
            self._paused = False
            self.btn_pause.config(text="暂停")
            self._update_status("处理中...")
            self._append_log("▶ 已继续：下一本书开始（已完成的书不会重传）\n", "info")
        else:
            try:
                with open(PAUSE_SIGNAL_FILE, "w", encoding="utf-8") as fh:
                    fh.write(str(int(time.time())))
            except Exception as e:
                self._append_log(f"暂停信号写入失败: {e}\n", "error")
                return
            self._paused = True
            self.btn_pause.config(text="继续")
            self._update_status("暂停中（等待当前书完成）")
            self._append_log(
                "⏸ 已请求暂停：当前书剩余块会跑完并落库，之后停住；"
                "不会打断在传的云端块\n", "warning")

    def stop(self):
        # 标记用户主动停止：阻止 _run_process 在子进程被 kill 后触发"异常退出"自动续跑。
        # 该标志只在此处置 True，在 start() 首次启动时置 False，避免 _finish 重置引发的竞态。
        self._stop_requested = True
        if not self.process:
            self._finish("已停止")
            return

        pid = self.process.pid
        self._append_log(f"\n⚠️ 硬中断：强杀子进程 PID={pid}\n", "error")

        try:
            self.process.kill()
        except Exception as e:
            self._append_log(f"kill 调用失败: {e}\n", "error")

        try:
            self.process.wait(timeout=3)
        except Exception:
            self._append_log(f"3秒未退出，taskkill 强杀进程树\n", "error")
            if self.process.poll() is None:
                try:
                    import subprocess as _sp
                    _sp.run(f'taskkill /F /T /PID {pid}', shell=True,
                            capture_output=True, timeout=5)
                except Exception as e:
                    self._append_log(f"taskkill 失败: {e}\n", "error")

        try:
            if os.path.exists(SKIP_SIGNAL_FILE):
                os.remove(SKIP_SIGNAL_FILE)
        except Exception:
            pass
        try:
            if os.path.exists(PAUSE_SIGNAL_FILE):
                os.remove(PAUSE_SIGNAL_FILE)
        except Exception:
            pass
        self._paused = False

        self._append_log("✓ 已停止\n", "success")
        self._finish("已停止")

    def _on_row_action(self, filename):
        """行尾按钮：队列里的行 = 从清单删除；已提交批次的行 = 单独取消这一本。"""
        item = self._task_items.get(filename)
        if not item:
            return
        path = item.get("path") or ""
        in_batch = (os.path.normpath(path)
                    in getattr(self, "_batch_paths", set())) if path else False
        if (self.running and in_batch
                and item.get("status") in ("pending", "running")):
            self._cancel_task_file(filename)
            return
        self._remove_task_item(filename)

    def _cancel_task_file(self, filename):
        """单独取消某一本：写精确取消名单，其他书（其他 lane）照跑。

        限制（如实提示）：已提交到云端的文档块不会被打断——当前块跑完、
        下一块提交前才停；已上传的云端任务照样计费。
        """
        item = self._task_items.get(filename)
        if not item:
            return
        path = item.get("path") or ""
        if not path:
            return
        targets = _read_cancel_targets()
        targets.add(os.path.normcase(os.path.abspath(path)))
        try:
            with open(SKIP_SIGNAL_FILE, "w", encoding="utf-8") as f:
                json.dump({"files": sorted(targets)}, f, ensure_ascii=False)
        except Exception as e:
            self._append_log(f"取消信号写入失败: {e}\n", "error")
            return
        prog = item.get("progress")
        if prog is not None:
            try:
                prog.config(text="取消中…", fg=T.DANGER)
            except tk.TclError:
                pass
        self._append_log(
            f"⏹ 已请求取消: {filename}（只取消这一本；"
            f"已上传云端的任务会跑完，费用照计）\n", "info")

    def skip_current(self):
        if not self.running or not self.process:
            return
        try:
            with open(SKIP_SIGNAL_FILE, "w", encoding="utf-8") as f:
                f.write(str(int(time.time())))
            self._append_log("⏭ 已请求跳过当前文件（下一个文件继续）\n", "info")
            self.btn_skip.config(state="disabled", text=" 跳过中...")
            self.root.after(2000, lambda: self.btn_skip.config(
                state="normal" if self.running else "disabled", text=" 跳过当前"))
        except Exception as e:
            self._append_log(f"跳过信号写入失败: {e}\n", "error")

    def _finish(self, msg="完成"):
        self.running = False; self.process = None
        for btn in getattr(self, "_clear_task_btns", ()):
            btn.configure(state="normal")
        self._stop_spinner()
        # 重置冻结的 running 项
        for v in self._task_items.values():
            if v["status"] == "running":
                v["status"] = "pending"
                self._set_task_icon(v, "pending")
                v["name"].config(fg=T.MUTED)
                if v.get("rm_btn"):
                    rm_img = self._icon("close", 11, T.MUTED)
                    v["rm_btn"].config(text="" if rm_img is not None else "×",
                                       image=rm_img if rm_img is not None else "",
                                       cursor="hand2")
        self.btn_stop.config(state="disabled")
        self.btn_pause.config(state="disabled", text="暂停")
        self._batch_card_combo.configure(state="readonly")
        self.btn_row_default.configure(state="normal")
        for _item in self._task_items.values():
            try:
                _item.get("card_combo") and _item["card_combo"].configure(state="readonly")
            except Exception:
                pass
        self.btn_skip.config(state="disabled", text=" 跳过当前")
        self._paused = False
        self.progress.stop(); self.progress["mode"] = "determinate"
        try:
            if os.path.exists(SKIP_SIGNAL_FILE):
                os.remove(SKIP_SIGNAL_FILE)
        except Exception:
            pass
        try:
            if os.path.exists(PAUSE_SIGNAL_FILE):
                os.remove(PAUSE_SIGNAL_FILE)
        except Exception:
            pass

        # 子进程崩溃后 GUI 视图可能滞后于 db（书已 done/error 仍显示 pending）：
        # 先对齐任务清单，否则 _finish 自动续跑会把它们整批重跑（实测 512/514/515）
        self._sync_task_items_with_db()

        # 检查队列中是否还有 pending 文件 → 自动续跑
        # 只续跑「运行中加入队列」的文件（不在本批次 _batch_paths 中的），
        # 批次内文件已发给子进程，即使 GUI 状态仍为 pending 也不重复处理。
        # 且必须「这一轮真的拉起过子进程并已退出」：启动前被挡下/取消的尝试
        # 没有 _batch_paths，_task_items 里全是初始 pending 行，旧逻辑会把它们
        # 当队列文件无限重入 start()（弹窗每 ~0.5s 复弹一次、日志反复清空重刷）。
        batch = getattr(self, "_batch_paths", set())
        launched = bool(getattr(self, "_batch_started", False))
        ran_to_end = (msg == "处理完成" or msg == "完成"
                      or str(msg or "").startswith("异常退出"))
        pending = [
            v["path"] for v in self._task_items.values()
            if v["status"] == "pending"
            and os.path.normpath(v["path"]) not in batch
        ] if (launched and ran_to_end) else []
        if pending and "停止" not in msg:
            self.input_var.set("|".join(pending))
            self._auto_continue = True
            self._update_status(f"{msg} · 队列剩余 {len(pending)} 个，自动继续...")
            self.root.after(500, self.start)
            return

        # 批次面板收口：主批次这一行标记结果，并放行排队中的批次
        task = self.tasks.get(getattr(self, "_main_batch_id", None) or "")
        if task is not None:
            task["process"] = None
            self._set_batch_status(task, "完成" if msg == "处理完成" else (msg or "结束"))

        # 全部完成，恢复 UI
        self.btn_start.config(text=" 开始处理", state="normal")
        if hasattr(self, "_file_list_frame"):
            self._file_list_frame.pack(fill="x", pady=(6, 0))
        self._update_status(msg)
        # 干净完成（退出码 0 且无续跑）：自动清空导入栏 + 弹结算页。
        # 停止/异常退出/取消走其它 msg，不进这里；自动续跑在 pending 分支提前 return。
        if msg == "处理完成":
            self._autoclear_import_list()
            self.root.after(100, self._show_completion_summary)
        self._refresh_quota_line()
        self._refresh_result_panel()

    def _update_status(self, msg): self.status_var.set(msg)

    def _tick_timer(self):
        if not self.running: return
        elapsed = int(time.time() - self.start_time)
        m, s = divmod(elapsed, 60)
        self.time_label.config(text=f"耗时 {m:02d}:{s:02d}")
        self.root.after(1000, self._tick_timer)

    # ═══════════════════════════════════════════════════════
    #  多批次并行（每批一个子进程 / 一个 batch_id / 一个云引擎）
    # ═══════════════════════════════════════════════════════

    BATCH_STATUS_COLORS = {
        "运行中": "#1677ff",
        "排队中": T.WARN,
        "完成": "#2e7d32",
        "已停止": T.MUTED,
        "已取消": T.MUTED,
        "启动失败": T.DANGER,
    }

    def _build_batch_tab(self):
        tab = self.tab_batch
        tab.configure(bg=T.BG)
        tk.Label(tab, text="多批次并行", bg=T.BG, fg=T.INK_SOFT,
                 font=self._font(10, bold=True)).pack(anchor="w", pady=(0, 1))
        tk.Label(
            tab,
            text="每批一份清单 + 一个云引擎，进程级隔离（额度/限流/熔断/日志各自独立）；"
                 f"本地引擎由多批共用（排队）。并发上限 {self._max_concurrent_batches} 批。",
            bg=T.BG, fg=T.MUTED, font=self._font(8),
        ).pack(anchor="w", pady=(0, 6))

        body = self._section(tab, "新批次", icon="play")
        r1 = tk.Frame(body, bg=T.SURFACE); r1.pack(fill="x", pady=(0, 4))
        tk.Label(r1, text="清单", width=4, anchor="e", bg=T.SURFACE, fg=T.MUTED,
                 font=self._font(8)).pack(side="left")
        self.batch_input_var = tk.StringVar()
        self._entry(r1, self.batch_input_var, width=40).pack(
            side="left", padx=6, fill="x", expand=True)
        self._btn(r1, "文件夹", self._batch_choose_folder, "ghost",
                  icon="folder").pack(side="left", padx=1)
        self._btn(r1, "文件", self._batch_choose_files, "ghost",
                  icon="doc").pack(side="left", padx=1)

        r2 = tk.Frame(body, bg=T.SURFACE); r2.pack(fill="x", pady=(0, 4))
        tk.Label(r2, text="输出", width=4, anchor="e", bg=T.SURFACE, fg=T.MUTED,
                 font=self._font(8)).pack(side="left")
        self.batch_output_var = tk.StringVar(value=self.output_var.get())
        self._entry(r2, self.batch_output_var, width=40).pack(
            side="left", padx=6, fill="x", expand=True)
        self._btn(r2, "选择", self._batch_choose_output, "ghost",
                  icon="folder-open").pack(side="left", padx=1)

        r3 = tk.Frame(body, bg=T.SURFACE); r3.pack(fill="x")
        tk.Label(r3, text="引擎", width=4, anchor="e", bg=T.SURFACE, fg=T.MUTED,
                 font=self._font(8)).pack(side="left")
        ids = self._all_visual_ids()
        default_engine = ""
        if hasattr(self, "slot_vars"):
            default_engine = self.slot_vars["ocr"].get()
        self.batch_engine_var = tk.StringVar(value=default_engine or (ids[0] if ids else ""))
        ttk.Combobox(r3, textvariable=self.batch_engine_var, values=ids,
                     state="readonly", width=26).pack(side="left", padx=6)
        self._btn(r3, "启动新批次", self._start_batch, "primary",
                  icon="play").pack(side="left", padx=(10, 2))
        self.batch_queue_var = tk.StringVar(value="")
        tk.Label(r3, textvariable=self.batch_queue_var, bg=T.SURFACE, fg=T.MUTED,
                 font=self._font(8)).pack(side="left", padx=8)

        body = self._section(tab, "批次进度", icon="list", pady=(0, 4))
        head = tk.Frame(body, bg=T.SURFACE); head.pack(fill="x")
        for text, w in (("清单", 26), ("引擎", 20), ("页进度", 24), ("状态", 14)):
            tk.Label(head, text=text, width=w, anchor="w", bg=T.SURFACE, fg=T.MUTED,
                     font=self._font(8)).pack(side="left")
        self.batch_table = tk.Frame(body, bg=T.SURFACE)
        self.batch_table.pack(fill="x")
        self.batch_empty_label = tk.Label(
            self.batch_table, text="（还没有批次）", anchor="w",
            bg=T.SURFACE, fg=T.MUTED, font=self._font(8))
        self.batch_empty_label.pack(anchor="w", pady=2)

        body = self._section(tab, "批次日志（每行带批次前缀）", icon="doc", pady=(0, 0))
        log_wrap = tk.Frame(body, bg=T.LOG_BG, highlightthickness=0, bd=0)
        log_wrap.pack(fill="both", expand=True)
        self.batch_log = scrolledtext.ScrolledText(
            log_wrap, height=9, wrap="word", font=self._font(8, mono=True),
            bg=T.LOG_BG, fg=T.LOG_FG, insertbackground=T.ACCENT_SOFT,
            relief="flat", bd=0, padx=8, pady=6,
        )
        self.batch_log.pack(fill="both", expand=True)
        for tag, color in (("error", "#C98989"), ("success", "#8AADA0"),
                           ("info", "#9BB0C4"), ("warning", "#C4A882"),
                           ("dim", "#8A8680")):
            self.batch_log.tag_configure(tag, foreground=color)

        self.root.after(2000, self._tick_batch_panel)

    # ─── 批次任务登记 / 行渲染 ──────────────────────────────

    def _derive_batch_id(self, input_str):
        """按输入目录名生成批次标识（与 main._derive_batch_id 同口径）。"""
        first = next((p.strip() for p in str(input_str).split("|") if p.strip()), "")
        p = os.path.abspath(first or ".")
        if os.path.isfile(p):
            p = os.path.dirname(p)
        name = os.path.basename(p.rstrip("\\/")) or "default"
        slug = re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]+", "_", name).strip("._-")[:40]
        return slug or "default"

    def _unique_batch_id(self, base):
        if base not in self.tasks:
            return base
        i = 2
        while f"{base}-{i}" in self.tasks:
            i += 1
        return f"{base}-{i}"

    def _register_batch_task(self, batch_id, input_str, output, primary, is_main=False):
        """登记/复位一批并画行；返回实际使用的 batch_id。

        批次页签关闭时（ENABLE_BATCH_TAB=False）直接返回 None：不建行，也不给
        主批次加 --batch-id，保证主流程与旧版完全一致（共用日志、不写 files.batch_id）。
        """
        if not ENABLE_BATCH_TAB or getattr(self, "batch_table", None) is None:
            return None
        task = None
        if is_main:
            # 只复用「主批次」自己的行（自动续跑必须沿用同一 batch_id），
            # 绝不接管批次页签里同名的并行批——否则会丢掉它的进程句柄。
            existing = self.tasks.get(batch_id)
            if existing is not None and existing.get("is_main"):
                task = existing
            else:
                batch_id = self._unique_batch_id(batch_id)
        else:
            batch_id = self._unique_batch_id(batch_id)
        if task is None:
            task = {"batch_id": batch_id, "ui": {}, "is_main": is_main}
            self.tasks[batch_id] = task
            self._build_batch_row(task)
        task.update({
            "input": input_str, "output": output, "primary": primary,
            "process": None, "queued": False, "user_stopped": False,
            "started_at": time.time(), "elapsed": 0,
        })
        self._set_batch_ui(task, name=batch_id, engine=primary or "—")
        self._set_batch_status(task, "运行中")
        return batch_id

    def _build_batch_row(self, task):
        row = tk.Frame(self.batch_table, bg=T.SURFACE)
        row.pack(fill="x", pady=1)
        name = tk.Label(row, text=task["batch_id"], width=26, anchor="w",
                        bg=T.SURFACE, fg=T.INK, font=self._font(8))
        name.pack(side="left")
        engine = tk.Label(row, text="—", width=20, anchor="w", bg=T.SURFACE,
                          fg=T.MUTED, font=self._font(8))
        engine.pack(side="left")
        pages = tk.Label(row, text="—", width=24, anchor="w", bg=T.SURFACE,
                         fg=T.MUTED, font=self._font(8, mono=True))
        pages.pack(side="left")
        status = tk.Label(row, text="等待中", width=14, anchor="w", bg=T.SURFACE,
                          fg=T.MUTED, font=self._font(8))
        status.pack(side="left")
        stop_btn = self._btn(row, "停止",
                             lambda bid=task["batch_id"]: self._stop_batch_task(bid),
                             "danger", width=6)
        stop_btn.pack(side="left", padx=(4, 0))
        task["ui"] = {"row": row, "name": name, "engine": engine,
                      "pages": pages, "status": status, "stop": stop_btn}
        if getattr(self, "batch_empty_label", None) is not None:
            self.batch_empty_label.pack_forget()

    def _set_batch_ui(self, task, name=None, engine=None):
        ui = task.get("ui") or {}
        for key, value in (("name", name), ("engine", engine)):
            lbl = ui.get(key)
            if value is not None and lbl is not None:
                try:
                    lbl.config(text=value)
                except Exception:
                    pass

    def _set_batch_status(self, task, status):
        task["status"] = status
        ui = task.get("ui") or {}
        lbl = ui.get("status")
        if lbl is not None:
            color = self.BATCH_STATUS_COLORS.get(status, T.DANGER)
            try:
                lbl.config(text=status[:14], fg=color)
            except Exception:
                pass
        btn = ui.get("stop")
        if btn is not None:
            finished = status in ("完成", "已停止", "已取消", "启动失败") \
                or status.startswith("异常")
            try:
                btn.config(state="disabled" if finished else "normal")
            except Exception:
                pass

    # ─── 启动 / 停止 / 排队 ─────────────────────────────────

    def _batch_choose_folder(self):
        p = filedialog.askdirectory()
        if p:
            self._append_batch_input([p])

    def _batch_choose_files(self):
        paths = filedialog.askopenfilenames(
            title="选择本批次文件（可多选）",
            filetypes=[("PDF/图片", "*.pdf *.jpg *.jpeg *.png *.tif *.tiff *.bmp *.webp")])
        if paths:
            self._append_batch_input(list(paths))

    def _batch_choose_output(self):
        p = filedialog.askdirectory()
        if p:
            self.batch_output_var.set(p)

    def _append_batch_input(self, items):
        cur = [p for p in self.batch_input_var.get().split("|") if p.strip()]
        for it in items:
            if it not in cur:
                cur.append(it)
        self.batch_input_var.set("|".join(cur))

    def _batch_stages_formats(self):
        """批次沿用「处理」页签的环节/格式开关（两套入口同一口径）。"""
        stages = []
        if self.recognize_var.get():
            stages.append("recognize")
        if self.output_var_stage.get():
            stages.append("output")
        formats = []
        if "output" in stages:      # 不生成文件时格式无意义，与主入口一致
            if self.out_md_var.get():
                formats.append("md")
            if self.out_txt_var.get():
                formats.append("txt")
            if self.out_epub_var.get():
                formats.append("epub")
            if not formats:
                formats = ["md"]
        return stages, formats

    def _active_batch_count(self):
        n = 1 if self.running else 0
        for task in self.tasks.values():
            if task.get("is_main"):
                continue
            if task.get("process") is not None or task.get("status") == "运行中":
                n += 1
        return n

    # ─── 防灾难：云引擎不重复 + 清单不重叠 ───────────────────

    @staticmethod
    def _norm_path(p):
        return os.path.normcase(os.path.abspath(str(p)))

    @classmethod
    def _paths_overlap(cls, a, b):
        """同一路径，或一方是另一方的父目录（目录 ⊃ 文件/子目录）。"""
        if a == b:
            return True
        try:
            return os.path.commonpath([a, b]) in (a, b)
        except ValueError:      # 跨盘符
            return False

    def _running_tasks(self):
        return [t for t in self.tasks.values()
                if t.get("status") == "运行中" and not t.get("queued")]

    def _batch_engine_conflict(self, task):
        """同一云引擎不允许两批同时跑；本地引擎设计上就是共享的。

        这是 11-25「多批同时跑互相抢额度、重复上传」的直接防线：
        「云引擎各自独立」不等于「同一引擎可以开两批」。
        """
        engine = (task.get("primary") or "").strip()
        if not engine or engine in _local_ocr_ids():
            return None
        for other in self._running_tasks():
            if other.get("batch_id") == task.get("batch_id"):
                continue
            if (other.get("primary") or "").strip() == engine:
                return other.get("batch_id")
        return None

    def _batch_input_overlap(self, task):
        """同一输出目录下两批清单有交集 → 同一本书会被两个进程重复处理。"""
        try:
            my_out = self._norm_path(task.get("output") or "output")
        except Exception:
            return None
        mine = [self._norm_path(p) for p in str(task.get("input") or "").split("|")
                if p.strip()]
        if not mine:
            return None
        for other in self._running_tasks():
            if other.get("batch_id") == task.get("batch_id"):
                continue
            try:
                if self._norm_path(other.get("output") or "output") != my_out:
                    continue
            except Exception:
                continue
            theirs = [self._norm_path(p) for p in str(other.get("input") or "").split("|")
                      if p.strip()]
            if any(self._paths_overlap(p, q) for p in theirs for q in mine):
                return other.get("batch_id")
        return None

    def _has_same_output_running(self, output, exclude=None):
        """同输出目录是否已有本 GUI 的批次在跑（决定要不要 --allow-concurrent）。"""
        try:
            target = self._norm_path(output or "output")
        except Exception:
            return False
        if self.running and self._norm_path(self.output_var.get()) == target:
            return True
        for task in self.tasks.values():
            if exclude is not None and task.get("batch_id") == exclude.get("batch_id"):
                continue
            if task.get("status") != "运行中" or task.get("queued") \
                    or not task.get("output"):
                continue
            try:
                if self._norm_path(task["output"]) == target:
                    return True
            except Exception:
                continue
        return False

    def _start_batch(self):
        input_str = self.batch_input_var.get().strip()
        if not input_str:
            messagebox.showerror("错误", "请先为本批次选择清单（文件夹或文件）")
            return
        primary = self.batch_engine_var.get().strip()
        if not primary:
            messagebox.showerror("错误", "请选择本批次使用的 OCR 引擎")
            return
        # 卡片存在 ≠ 能跑：main 的 engine_map 只认有适配器的卡，其余会静默退回
        # 本地 PaddleOCR（2026-11-29 u2-ocr 实测）。启动前直接拦下并点名。
        from core.engine_lanes import card_has_adapter
        _pri_card = self._find_card(primary, "visual") or {}
        if not card_has_adapter(primary, _pri_card):
            _name = _pri_card.get("name") or primary
            messagebox.showerror(
                "引擎不可用",
                f"「{_name}」这张卡没有 OCR 适配器，不能作为本批引擎。\n\n"
                "这类卡（自建卡 / 已下线引擎）以前会被静默改跑本地 PaddleOCR，"
                "界面和用量还显示原卡名，所以现在直接拦下。\n\n"
                "请换一张卡；确实要用它，需要先给它写引擎适配器。")
            return
        stages, formats = self._batch_stages_formats()
        if not stages:
            messagebox.showerror(
                "错误", "「处理」页签的环节至少要选一个（识别 / 文档生成）")
            return
        output = self.batch_output_var.get().strip() or self.output_var.get()
        if not output:
            messagebox.showerror("错误", "请先选择输出目录")
            return
        batch_id = self._unique_batch_id(self._derive_batch_id(input_str))
        task = {
            "batch_id": batch_id, "input": input_str, "output": output,
            "primary": primary, "process": None, "queued": False,
            "user_stopped": False, "started_at": time.time(), "elapsed": 0,
            "is_main": False, "ui": {}, "stages": stages, "formats": formats,
        }
        # 入队前先拦：同引擎 / 同书重复处理都是 11-25 那类「灾难」的直接成因
        conflict = self._batch_engine_conflict(task)
        if conflict:
            messagebox.showerror(
                "引擎已被占用",
                f"引擎 {primary} 正在批次「{conflict}」上使用。\n\n"
                "云引擎之间必须错开（各自额度/限流/熔断独立），"
                "本地引擎才能多批共用。请换一个引擎，或等该批结束。")
            return
        overlap = self._batch_input_overlap(task)
        if overlap:
            messagebox.showerror(
                "清单与运行中的批次重叠",
                f"本批清单与批次「{overlap}」有交集（同一输出目录）。\n\n"
                "同一本书被两个进程同时处理会重复上传、重复计费，已取消。")
            return
        self.tasks[batch_id] = task
        self._build_batch_row(task)
        self._set_batch_ui(task, name=batch_id, engine=primary)
        # 清单已交给本批次，清空避免同一批书被再点一次造成重复跑
        self.batch_input_var.set("")

        if self._active_batch_count() >= self._max_concurrent_batches:
            task["queued"] = True
            self._batch_queue.append(batch_id)
            self._set_batch_status(task, "排队中")
            self._append_batch_log(
                batch_id,
                f"并发已满（上限 {self._max_concurrent_batches} 批），排队等待\n", "warning")
            self._refresh_queue_label()
            return
        self._launch_batch(task)

    def _launch_batch(self, task):
        # 排队期间引擎/清单可能被别的批占用，启动前再核一次（防灾难的最后一道闸）
        conflict = self._batch_engine_conflict(task)
        overlap = self._batch_input_overlap(task) if not conflict else None
        if conflict or overlap:
            reason = (f"引擎 {task['primary']} 已被批次「{conflict}」占用" if conflict
                      else f"清单与批次「{overlap}」重叠")
            task["queued"] = True
            self._set_batch_status(task, "排队中")
            if task["batch_id"] not in self._batch_queue:
                self._batch_queue.append(task["batch_id"])
            self._append_batch_log(task["batch_id"], f"{reason}，继续排队\n", "warning")
            self._refresh_queue_label()
            return

        main_py = os.path.join(os.path.dirname(__file__), "main.py")
        task["queued"] = False
        task["started_at"] = time.time()
        try:
            cmd = self._build_process_cmd(
                main_py, task.get("stages") or ["recognize", "output"],
                task.get("formats") or ["md"],
                input_str=task["input"], output_str=task["output"],
                ocr_card_id=task["primary"], batch_id=task["batch_id"],
                # 只有「本 GUI 已在同目录跑另一批」才放行并发；
                # 否则保留 main.py 的互斥体保护（外部进程在跑时照旧拒绝）。
                allow_concurrent=self._has_same_output_running(
                    task["output"], exclude=task))
        except ValueError as exc:
            self._set_batch_status(task, "启动失败")
            self._append_batch_log(task["batch_id"], f"启动失败：{exc}\n", "error")
            self._drain_batch_queue()
            return
        self._set_batch_status(task, "运行中")
        self._append_batch_log(task["batch_id"], f"命令：{' '.join(cmd)}\n", "dim")
        threading.Thread(target=self._run_batch_task, args=(task, cmd),
                         daemon=True).start()

    def _run_batch_task(self, task, cmd):
        """批次子进程：抽干 stdout → 写入批次日志（带前缀），退出后收口状态。"""
        batch_id = task["batch_id"]
        env = os.environ.copy(); env["PYTHONIOENCODING"] = "utf-8"
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as exc:
            self._append_batch_log(batch_id, f"启动失败：{exc}\n", "error")
            self.root.after(0, lambda: self._finish_batch_task(task, "启动失败"))
            return
        task["process"] = proc
        if getattr(self, "_quitting", False):
            # 同上：退出竞态兜底
            try:
                proc.kill()
            except Exception:
                pass
        self._append_batch_log(
            batch_id, f"PID={proc.pid} 已启动（引擎 {task['primary']}）\n", "success")

        def _reader():
            # 必须抽干到 EOF：管道写满会把子进程卡死（与主批次同一条教训）
            try:
                for line in proc.stdout:
                    if line.strip():
                        self._append_batch_log(batch_id, line)
            except Exception:
                pass

        reader_t = threading.Thread(target=_reader, daemon=True)
        reader_t.start()
        try:
            code = proc.wait()
            reader_t.join(timeout=5)
        except Exception:
            code = -1
        task["process"] = None
        task["elapsed"] = int(time.time() - task.get("started_at", time.time()))
        if task.get("user_stopped"):
            status = "已停止"
        elif code == 0:
            status = "完成"
        else:
            status = f"异常({code})"
        self.root.after(0, lambda: self._finish_batch_task(task, status))

    def _finish_batch_task(self, task, status):
        self._set_batch_status(task, status)
        self._append_batch_log(
            task["batch_id"], f"批次结束：{status}（耗时 {task.get('elapsed', 0)}s）\n",
            "success" if status == "完成" else "error")
        self._drain_batch_queue()

    def _stop_batch_task(self, batch_id):
        """只停这一批；主批次走原有 stop()（它还要收口任务清单与结算页）。"""
        task = self.tasks.get(batch_id)
        if task is None:
            return
        if task.get("is_main"):
            self.stop()
            return
        if task.get("queued"):
            task["queued"] = False
            try:
                self._batch_queue.remove(batch_id)
            except ValueError:
                pass
            self._set_batch_status(task, "已取消")
            self._refresh_queue_label()
            self._append_batch_log(batch_id, "已从队列移除\n", "warning")
            return
        proc = task.get("process")
        if proc is None:
            return
        task["user_stopped"] = True
        self._append_batch_log(batch_id, f"⚠ 只停止本批次 PID={proc.pid}\n", "warning")
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=2)
        except Exception:
            if proc.poll() is None:
                try:
                    subprocess.run(f"taskkill /F /T /PID {proc.pid}", shell=True,
                                   capture_output=True, timeout=5)
                except Exception:
                    pass

    def _drain_batch_queue(self):
        """放行排队批：跳过硬冲突（同引擎 / 清单重叠）的那几条，避免死循环。"""
        while self._batch_queue and \
                self._active_batch_count() < self._max_concurrent_batches:
            launched = False
            for batch_id in list(self._batch_queue):
                if self._active_batch_count() >= self._max_concurrent_batches:
                    break
                task = self.tasks.get(batch_id)
                if task is None or task.get("status") != "排队中":
                    self._batch_queue.remove(batch_id)
                    continue
                if self._batch_engine_conflict(task) or self._batch_input_overlap(task):
                    continue
                self._batch_queue.remove(batch_id)
                self._launch_batch(task)
                launched = True
            if not launched:
                break
        self._refresh_queue_label()

    def _refresh_queue_label(self):
        if hasattr(self, "batch_queue_var"):
            n = len(self._batch_queue)
            self.batch_queue_var.set(f"排队 {n} 批" if n else "")

    # ─── 进度刷新（DB 按 batch_id 聚合）──────────────────────

    def _read_batch_summary(self, output, batch_id):
        """只读聚合一个批次的页进度；库/表还不存在就返回 None。

        刻意不走 Database.__init__——它会跑 journal_mode / 建表 / 迁移 / 建索引，
        GUI 每 2s 对正在写的库做 DDL 只会制造锁竞争。read-only URI 保证零写入。
        """
        db_path = os.path.join(os.path.abspath(output or "output"), "batch_ocr.db")
        if not os.path.exists(db_path):
            return None
        conn = sqlite3.connect(Path(db_path).as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS files, "
                " SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS done_files, "
                " SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS error_files, "
                " COALESCE(SUM(total_pages),0) AS total_pages, "
                " COALESCE(SUM(processed_pages),0) AS processed_pages "
                "FROM files WHERE COALESCE(batch_id,'')=?",
                (batch_id or "",)
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        keys = ("files", "done_files", "error_files", "total_pages", "processed_pages")
        return {k: int(v or 0) for k, v in zip(keys, row)}

    def _tick_batch_panel(self):
        try:
            self._refresh_batch_progress()
        except Exception:
            logger.debug("批次进度刷新失败", exc_info=True)
        try:
            self.root.after(2000, self._tick_batch_panel)
        except Exception:
            pass

    def _refresh_batch_progress(self):
        """后台线程读 DB（别让 SQLite 锁等阻塞主线程），回到主线程刷行。"""
        if self._batch_refreshing or not self.tasks:
            return
        targets = [t for t in list(self.tasks.values()) if t.get("output")]
        if not targets:
            return
        self._batch_refreshing = True

        def work():
            out = []
            for task in targets:
                try:
                    summary = self._read_batch_summary(task["output"], task["batch_id"])
                    if summary is not None:
                        out.append((task["batch_id"], summary))
                except Exception:
                    pass

            def apply():
                self._batch_refreshing = False
                for bid, summary in out:
                    task = self.tasks.get(bid)
                    if task is not None:
                        self._apply_batch_summary(task, summary)
            try:
                self.root.after(0, apply)
            except Exception:
                self._batch_refreshing = False

        threading.Thread(target=work, daemon=True).start()

    def _apply_batch_summary(self, task, summary):
        ui = task.get("ui") or {}
        total = int(summary.get("total_pages") or 0)
        done = int(summary.get("processed_pages") or 0)
        files = int(summary.get("files") or 0)
        done_files = int(summary.get("done_files") or 0)
        err_files = int(summary.get("error_files") or 0)
        lbl = ui.get("pages")
        if lbl is not None:
            text = f"{done}/{total} 页" if total else ("—" if not files else "0 页")
            if files:
                text += f" · {done_files}/{files} 本"
            if err_files:
                text += f"（{err_files} 失败）"
            try:
                lbl.config(text=text)
            except Exception:
                pass
        if task.get("status") == "运行中" and task.get("started_at"):
            slbl = ui.get("status")
            if slbl is not None:
                m, s = divmod(int(time.time() - task["started_at"]), 60)
                try:
                    slbl.config(text=f"运行中 {m:02d}:{s:02d}")
                except Exception:
                    pass

    def _append_batch_log(self, batch_id, text, tag=None):
        """批次页签统一日志：每行加 [批次] 前缀，多批交错也能区分归属。"""
        def do():
            widget = getattr(self, "batch_log", None)
            if widget is None:
                return
            try:
                for line in text.splitlines(True):
                    widget.insert(tk.END, f"[{batch_id}] ", tag)
                    if tag:
                        widget.insert(tk.END, line, tag)
                    else:
                        widget.insert(tk.END, line)
                if int(widget.index("end-1c").split(".")[0]) > 3000:
                    widget.delete("1.0", "500.0")
                widget.see(tk.END)
            except Exception:
                pass
        try:
            self.root.after(0, do)
        except Exception:
            pass

    # ─── 任务清单 ───────────────────────────────────────────
    _SPINNER_STEPS = 8              # 运行中转圈：sync 图标每帧旋转 45°
    # 进度静默时的心跳节奏（单位：10s 的 tick 数）→ 约 30s / 60s / 120s / 240s。
    # 原先是每 10s 一行、连刷 6 次后消失，屏幕上全是重复噪音。
    # 240s 之后不再静默：每 60s 续报一次（见 _heartbeat_due），否则用户不知道
    # 进程到底还在等、还是已经死了（2026-12-05 用户反馈）。
    _HEARTBEAT_TICKS = {3, 6, 12, 24}
    _HEARTBEAT_CONTINUE_EVERY = 6   # 240s 后每 6 个 tick（60s）续报

    @classmethod
    def _heartbeat_due(cls, tick):
        """该 tick 是否该打印心跳：前四次按稀疏节奏，之后每 60s 一次。"""
        return (tick in cls._HEARTBEAT_TICKS
                or (tick > max(cls._HEARTBEAT_TICKS)
                    and tick % cls._HEARTBEAT_CONTINUE_EVERY == 0))

    _STATUS_ICON = {
        "pending": ("ring", T.MUTED),
        "running": ("sync", "#1677ff"),
        "done":    ("check-circle", "#2e7d32"),
        "error":   ("error", "#d32f2f"),
        "skipped": ("next", "#9a6700"),
    }
    # 图标不可用时的字符兜底（老机器没装图标字体也不至于空白）
    _STATUS_TEXT = {"pending": "○", "running": "◐", "done": "✓",
                    "error": "✗", "skipped": "⏭"}

    def _follow_label(self):
        """行级下拉「跟随」项文案：自带本批实际模型名。

        用户实测反馈：上面「本批模型」写的是自动分发，下面每行仍显示
        「跟随默认」——两处文案不一致，看起来像「改了没生效」。把实际值写进
        选项名，跟随关系就不再需要脑补。
        """
        raw = ""
        try:
            raw = (self.batch_card_var.get() or "").strip()
        except Exception:
            raw = ""
        if not raw or raw.startswith("跟随"):
            return "跟随本批"
        name = raw
        for cut in ("（", "("):
            if cut in name:
                name = name.split(cut)[0]
        name = name.strip()
        if len(name) > 12:
            name = name[:12] + "…"
        return f"跟随本批 · {name}"

    def _task_card_options(self):
        """用户清单行级下拉选项：[(显示名, card_id)]，首项「跟随本批 · X」。"""
        opts = [(self._follow_label(), "")]
        opts.extend(card_display_options(getattr(self, "cards", {}) or {}))
        return opts

    def _on_batch_card_change(self, *_args):
        """本批模型变化：刷新所有行级下拉的「跟随」文案（值不改）。"""
        opts = self._task_card_options()
        labels = [o[0] for o in opts]
        follow = labels[0]
        for item in (getattr(self, "_task_items", {}) or {}).values():
            combo = item.get("card_combo")
            if combo is None:
                continue
            try:
                combo.configure(values=labels)
            except tk.TclError:
                continue
            prev = item.get("follow_label")
            if prev and item["card_var"].get() == prev:
                item["card_var"].set(follow)
            item["follow_label"] = follow
        self._refresh_conc_summary()

    def _add_task_row(self, name, path):
        """在用户清单追加一行；已存在返回 False（三处入队路径共用一份）。"""
        if name in self._task_items:
            return False
        row = tk.Frame(self._task_list_inner, bg=T.SURFACE)
        row.pack(fill="x", pady=1)
        img = self._icon("ring", 12, T.MUTED)
        if img is not None:
            icon_lbl = tk.Label(row, image=img, bg=T.SURFACE)
        else:
            icon_lbl = tk.Label(row, text="○", width=2, anchor="e",
                                bg=T.SURFACE, fg=T.MUTED, font=self._font(9))
        name_lbl = tk.Label(row, text=name, anchor="w", bg=T.SURFACE,
                            fg=T.MUTED, font=self._font(8))
        rm_img = self._icon("close", 11, T.MUTED)
        if rm_img is not None:
            rm_btn = tk.Label(row, image=rm_img, bg=T.SURFACE, cursor="hand2")
        else:
            rm_btn = tk.Label(row, text="×", width=2, anchor="e", cursor="hand2",
                              bg=T.SURFACE, fg=T.MUTED, font=self._font(9))
        rm_btn.pack(side="right")
        # 行尾按钮两种语义：队列里 = 从清单删除；已提交批次 = 单独取消这一本
        rm_btn.bind("<Button-1>", lambda e, n=name: self._on_row_action(n))
        # 行级 OCR 卡片：默认「跟随默认」；只锁已提交给子进程的行。
        opts = self._task_card_options()
        label_by_id = {cid: label for label, cid in opts}
        saved = getattr(self, "_card_by_path", {}).get(
            os.path.normpath(path), "")
        card_var = tk.StringVar(value=label_by_id.get(saved, opts[0][0]))
        submitted = getattr(self, "_batch_paths", set())
        locked = (getattr(self, "running", False)
                  and os.path.normpath(path) in submitted)
        card_combo = ttk.Combobox(row, textvariable=card_var, values=[o[0] for o in opts],
                                  state="disabled" if locked else "readonly",
                                  width=18)
        card_combo.pack(side="right", padx=(0, 6))
        # ★先 pack 右侧控件、最后 pack 书名：书名很长时 Label 的请求宽度会把
        #   最后 pack 的下拉框挤成 1px（看起来像「摆设」、点不开）。
        icon_lbl.pack(side="left")
        name_lbl.pack(side="left", padx=(2, 0), fill="x", expand=True)
        self._task_items[name] = {"icon": icon_lbl, "name": name_lbl,
                                  "status": "pending", "row": row,
                                  "rm_btn": rm_btn, "path": path,
                                  "follow_label": opts[0][0],
                                  "card_var": card_var, "card_combo": card_combo}
        card_combo.bind("<<ComboboxSelected>>",
                        lambda e, n=name: self._on_row_card_change(n))
        self._task_order.append(name)
        # 拖到用户清单行上也能导入（与顶部拖放区同一入口）
        for _w in (row, icon_lbl, name_lbl, rm_btn, card_combo):
            self._register_drop_target(_w)
        return True

    def _register_drop_target(self, w):
        """把一个控件注册成拖放目标；tkdnd 未就绪时静默跳过（仍可点选）。"""
        if not HAS_DND or not getattr(self, "_dnd_ready", False):
            return
        try:
            w.drop_target_register(DND_FILES)
            w.dnd_bind("<<Drop>>", self._on_dnd_drop)
        except Exception:
            pass

    def _sync_task_rows_with_files(self, paths):
        """把导入列表里的文件同步进用户清单，返回新加入/复位的行数。

        旧版只在 self.running 时才写用户清单：刚跑完一批（空闲态）拖入文件，
        清单里仍显示上一批的旧行，用户看起来就是「拖入文件后进不了用户清单」。
        现在任何状态都立即出现 pending 行；上一批残留的同路径已结束行复位成
        待处理（重新拖入同一本书时也看得见）。
        """
        changed = 0
        if not hasattr(self, "_task_items"):
            return 0
        for p in paths:
            name = os.path.basename(p)
            item = self._task_items.get(name)
            if item is None:
                if self._add_task_row(name, p):
                    changed += 1
                continue
            same = (os.path.normpath(item.get("path") or "")
                    == os.path.normpath(p))
            if not same:
                continue
            if item.get("status") in ("pending", "running"):
                continue
            if self.running:
                # 运行中不重排旧批次行（状态仍可能被 _finish 结算读取）
                continue
            self._reset_task_row_to_pending(name)
            changed += 1
        if changed:
            self._recount_task_header()
        return changed

    def _reset_task_row_to_pending(self, name):
        """把上一批残留的已结束行复位成待处理（重新拖入同一本书时用）。"""
        item = self._task_items.get(name)
        if not item:
            return False
        item["status"] = "pending"
        self._set_task_icon(item, "pending")
        try:
            item["name"].config(fg=T.MUTED)
        except (tk.TclError, AttributeError):
            pass
        prog = item.get("progress")
        if prog is not None:
            try:
                prog.config(text="", fg=T.MUTED)
            except tk.TclError:
                pass
        try:
            self._file_reasons.pop(name, None)
        except AttributeError:
            self._file_reasons = {}
        self._refresh_row_action(item)
        return True

    def _prune_pending_rows(self, allowed_paths):
        """移除不在 allowed_paths 里的 pending 行（批次内已提交的行不动）。"""
        if not hasattr(self, "_task_items"):
            return 0
        allowed = {os.path.normpath(p) for p in allowed_paths}
        batch = getattr(self, "_batch_paths", set()) if self.running else set()
        removed = 0
        for name in list(self._task_order):
            item = self._task_items.get(name)
            if not item or item.get("status") != "pending":
                continue
            path = item.get("path") or ""
            norm = os.path.normpath(path) if path else ""
            if norm in allowed:
                continue
            if self.running and norm in batch:
                continue
            try:
                item["row"].destroy()
            except (tk.TclError, KeyError, AttributeError):
                pass
            del self._task_items[name]
            self._task_order.remove(name)
            removed += 1
        if removed:
            self._recount_task_header()
        return removed

    def _on_row_card_change(self, filename):
        item = self._task_items.get(filename)
        if not item:
            return
        label = item["card_var"].get()
        cid = dict(self._task_card_options()).get(label, "")
        # 持久化到路径：_init_task_list 重建行、分批续跑都要靠它
        self._card_by_path[os.path.normpath(item["path"])] = cid
        if cid:
            self._update_status(f"{filename}: 本卡 {cid}")

    def _snapshot_card_choices(self):
        """重建行之前，把当前下拉选择快照到 _card_by_path。"""
        label2id = dict(self._task_card_options())
        for item in getattr(self, "_task_items", {}).values():
            var = item.get("card_var")
            if var is None:
                continue
            self._card_by_path[os.path.normpath(item["path"])] = \
                label2id.get(var.get(), "")

    def _submit_chunk_size(self):
        """每批提交几本；None = 全部。"""
        txt = self._submit_chunk_var.get() if hasattr(self, "_submit_chunk_var") else "4 本"
        if txt.startswith("2"):
            return 2
        if txt.startswith("4"):
            return 4
        return None

    def _refresh_row_action(self, item):
        """刷新行尾按钮语义：批次内 → 取消这一本；队列里 → 从清单删除。"""
        rm = item.get("rm_btn")
        path = item.get("path") or ""
        if rm is None or not path:
            return
        status = item.get("status")
        in_batch = (os.path.normpath(path)
                    in getattr(self, "_batch_paths", set()))
        try:
            if self.running and in_batch and status in ("pending", "running"):
                img = self._icon("stop", 11, T.DANGER)
                rm.configure(image=img if img is not None else "",
                             text="" if img is not None else "⏹",
                             cursor="hand2")
            elif status == "pending":
                img = self._icon("close", 11, T.MUTED)
                rm.configure(image=img if img is not None else "",
                             text="" if img is not None else "×",
                             cursor="hand2")
            else:
                rm.configure(image="", text="", cursor="")
        except tk.TclError:
            pass

    def _lock_task_rows(self):
        """只锁已提交给子进程的行；队列里的行保持可编辑。"""
        submitted = getattr(self, "_batch_paths", set())
        for item in self._task_items.values():
            combo = item.get("card_combo")
            if combo is not None:
                locked = os.path.normpath(item["path"]) in submitted
                try:
                    combo.configure(state="disabled" if locked else "readonly")
                except Exception:
                    pass
            # 批次内行尾 × 变成「单独取消这一本」
            self._refresh_row_action(item)

    def _reset_row_cards(self):
        """全部跟随本批：清掉未提交行的卡片覆盖（已提交行不改）。"""
        first = self._task_card_options()[0][0]
        submitted = getattr(self, "_batch_paths", set()) if self.running else set()
        for item in self._task_items.values():
            if os.path.normpath(item["path"]) in submitted:
                continue
            try:
                item["card_var"].set(first)
                self._card_by_path[os.path.normpath(item["path"])] = ""
            except Exception:
                pass
        self._update_status("已把未提交的行设为「跟随本批」")

    def _set_task_icon(self, item, status, angle=0):
        """刷新某行的状态图标（不可用时退回字符符号）。"""
        icon, color = self._STATUS_ICON.get(status, ("ring", T.MUTED))
        lbl = item.get("icon")
        if lbl is None:
            return
        img = self._icon(icon, 12, color, angle)
        try:
            if img is not None:
                lbl.config(image=img, text="", fg=color)
            else:
                lbl.config(image="", text=self._STATUS_TEXT.get(status, "?"), fg=color)
        except tk.TclError:
            pass

    def _clear_task_list(self):
        """一键清空用户清单（含已完成/失败行）+ 导入栏残留。

        导入栏「清空导入」只清 input_var（运行中顺带删 pending 行），跑完
        留下的 done/error 行只能靠这里收掉。运行中禁用——批次内文件已交给
        子进程，抹掉行会让状态回写找不到目标。
        """
        if self.running:
            self._update_status("处理中不能清空清单（批次内文件已交给子进程）")
            return
        self._hide_reason_tip()
        self._clear_files()
        for row in self._task_list_inner.winfo_children():
            row.destroy()
        self._task_items = {}
        self._task_order = []
        self._file_reasons = {}
        self._review_books = []
        self._v2_stats = None
        self._batch_paths = set()
        self._card_by_path = {}
        self._submit_paths = []
        self._recount_task_header()
        self._update_status("已清空用户清单")

    def _init_task_list(self):
        """批量开始时，从 input_var 构建任务清单。"""
        for w in self._task_list_inner.winfo_children():
            w.destroy()
        self._task_items = {}
        self._task_order = []
        # 上一批的「已提交」集合不能带到新一批，否则同路径行会被误锁
        self._batch_paths = set()
        # 失败原因档案随批次重置：上一批的原因不该挂到这一批的书上
        self._file_reasons = {}
        self._stop_spinner()

        paths = [p.strip() for p in self.input_var.get().split("|") if p.strip()]
        for p in paths:
            self._add_task_row(os.path.basename(p), p)

        self._recount_task_header()

    def _remove_task_item(self, filename):
        """从队列中移除一个尚未处理的文件（仅限运行中加入的，批次内文件不可删）。"""
        item = self._task_items.get(filename)
        if not item or item["status"] != "pending":
            return
        path = item["path"]
        # 批次内文件已发给子进程，禁止删除
        batch = getattr(self, "_batch_paths", set())
        if self.running and os.path.normpath(path) in batch:
            return
        current = [p.strip() for p in self.input_var.get().split("|") if p.strip()]
        current = [p for p in current if os.path.normpath(p) != os.path.normpath(path)]
        self.input_var.set("|".join(current))
        # 从 UI 移除
        item["row"].destroy()
        del self._task_items[filename]
        self._task_order.remove(filename)
        self._card_by_path.pop(os.path.normpath(path), None)
        self._recount_task_header()
        self._refresh_file_list()

    def _resolve_task_name(self, filename):
        """把 stdout 里的 ``file`` 映射到清单行的 key。

        ★子进程发的是 ``Path(filepath).stem``（无扩展名），清单行 key 是
        ``os.path.basename``（带 .pdf）——不映射的话行级进度/状态永远更新不到，
        界面上就只剩底部一行汇总（2026-11-26 实测「并行 3 本但行不动」）。
        """
        if not filename:
            return None
        items = getattr(self, "_task_items", {}) or {}
        if filename in items:
            return filename
        base = os.path.basename(filename)
        if base in items:
            return base
        stem = os.path.splitext(base)[0]
        for key in items:
            if os.path.splitext(key)[0] == stem:
                return key
        return None

    def _update_task_status(self, filename, status, reason=None):
        """更新单文件状态并刷新进度。

        reason 非空时归入该书的失败原因档案（坑点 52）。失败行直接把
        **首条**原因贴在行尾——首条即最早那条＝根因，全量在 tooltip 里。
        """
        item = self._task_items.get(self._resolve_task_name(filename) or filename)
        if not item:
            return
        item["status"] = status
        filename = self._resolve_task_name(filename) or filename
        if reason:
            record_file_reason(self._file_reasons, filename, reason)
        rs = self._file_reasons.get(filename) or []
        self._set_task_icon(item, status)
        fg = T.INK_SOFT if status in ("done", "running") else T.MUTED
        item["name"].config(fg=fg)
        self._refresh_row_action(item)

        prog = item.get("progress")
        if prog is not None and rs and status in ("error", "skipped"):
            first = rs[0]
            prog.config(text=(first[:26] + "…") if len(first) > 26 else first,
                        fg=T.DANGER)
            # 全量原因挂悬浮提示：行内只放首条，长文本会把整行撑变形
            for w in (item.get("row"), item.get("name"), prog):
                if w is None:
                    continue
                w.bind("<Enter>", lambda e, f=filename: self._show_reason_tip(f))
                w.bind("<Leave>", lambda e: self._hide_reason_tip())

        if status == "running":
            self._start_spinner()

        self._recount_task_header()

    def _hide_reason_tip(self):
        """关掉悬浮原因提示（不 grab，鼠标一移开即消失）。"""
        tip = getattr(self, "_reason_tip", None)
        if tip is not None:
            try:
                tip.destroy()
            except tk.TclError:
                pass
            self._reason_tip = None

    def _show_reason_tip(self, filename):
        """悬浮任务行 → 显示该书全部已知失败原因（含处理建议）。

        刻意不用 messagebox：那会 grab 住输入，鼠标还停在列表上时整个
        应用对键盘无响应（坑点 21 同族：模态框劫持）。这里用无 grab 的
        Toplevel，鼠标移开即销毁。
        """
        rs = self._file_reasons.get(filename) or []
        if not rs:
            return
        self._hide_reason_tip()
        lines = [f"失败原因 · {filename}"]
        for i, r in enumerate(rs, 1):
            lines.append(f"{i}. {r}")
            adv = fail_advice(r)
            if adv:
                lines.append(f"    → {adv}")
        tip = tk.Toplevel(self.root)
        tip.overrideredirect(True)
        tip.attributes("-topmost", True)
        tk.Label(tip, text="\n".join(lines), justify="left", anchor="w",
                 bg="#2b2b2b", fg="#f0f0f0", padx=10, pady=6,
                 font=self._font(8), wraplength=460).pack()
        try:
            x = self.root.winfo_pointerx() + 12
            y = self.root.winfo_pointery() + 18
            tip.geometry(f"+{x}+{y}")
        except tk.TclError:
            pass
        self._reason_tip = tip

    # ── 并行明细（自动分发多条 lane 时，让「同时跑几本」看得见）──────────
    def _note_live_book(self, filename, pages="", engine=""):
        """记录／刷新一本正在跑的书（由 stdout 的 file+pages+engine 事件驱动）。"""
        if not filename:
            return
        live = getattr(self, "_live_books", None)
        if live is None:
            live = self._live_books = {}
        item = live.setdefault(filename, {"pages": "", "engine": ""})
        if pages:
            item["pages"] = pages
        if engine:
            item["engine"] = engine
        # 行首转圈：有的引擎首个事件不是「开始」（MinerU 先报预检/云端解析），
        # 只靠 stage="开始" 会漏掉那一行 → 用「有实时进度」反推它在跑。
        key = self._resolve_task_name(filename) or filename
        row = (getattr(self, "_task_items", None) or {}).get(key)
        if row is not None and row.get("status") != "running":
            row["status"] = "running"
            self._set_task_icon(row, "running")
            self._start_spinner()
        self._refresh_parallel_line()

    def _drop_live_book(self, filename):
        live = getattr(self, "_live_books", None)
        if live and filename in live:
            live.pop(filename, None)
            self._refresh_parallel_line()

    def _refresh_parallel_line(self):
        var = getattr(self, "_parallel_var", None)
        if var is None:
            return
        live = getattr(self, "_live_books", None) or {}
        if not live:
            var.set("")
            return
        names = {
            "mineru-ocr": "MinerU", "mineru": "MinerU",
            "xf-ocr": "讯飞", "modelbest-ocr": "ModelBest",
            "modelbest": "ModelBest", "xiaomi-ocr": "本地", "xiaomi": "本地",
            "paddleocr": "PaddleOCR", "paddleocr-vl": "PaddleOCR",
            "rapid-ocr": "RapidOCR", "rapid": "RapidOCR",
            "pdf_text": "文本层", "auto": "自动", "auto-ocr": "自动",
        }
        parts = []
        for fname, it in list(live.items())[:6]:
            stem = os.path.splitext(os.path.basename(fname))[0]
            if len(stem) > 14:
                stem = stem[:14] + "…"
            eng = names.get(it.get("engine") or "", it.get("engine") or "…")
            parts.append(f"{stem} {it.get('pages') or '…'} · {eng}")
        extra = f" 等 {len(live)} 本" if len(live) > 6 else ""
        var.set(f"并行 {len(live)} 本：{' ｜ '.join(parts)}{extra}")

    def _reset_live_books(self):
        self._live_books = {}
        var = getattr(self, "_parallel_var", None)
        if var is not None:
            var.set("")

    def _sync_task_items_with_db(self):
        """任务清单与 db 对齐：pending 项若在库里已 done/error，同步为对应状态。

        子进程中途崩溃时 GUI 收不到完成事件，视图停在 pending；
        不校正会被 _finish 的自动续跑整批重跑已 done 的书（实测 512/514/515）。
        只读连接（mode=ro）不碰 WAL 写锁，模式同 _pending_recognition_summary。
        """
        try:
            import sqlite3
            db_path = os.path.join(self.output_var.get(), "batch_ocr.db")
            if not os.path.isfile(db_path):
                return
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            try:
                for name, v in list(self._task_items.items()):
                    if v["status"] != "pending":
                        continue
                    row = con.execute(
                        "SELECT status FROM files WHERE path=?", (v["path"],)
                    ).fetchone()
                    if row and row[0] in ("done", "error"):
                        self._update_task_status(name, row[0])
            finally:
                con.close()
        except Exception:
            pass  # 读不了库就保持原状，不阻断主流程

    def _fit_task_canvas(self):
        """清单画布高度跟随行数：Canvas 默认 265px，只有一两行时留一大片空白
        （2026-12-04 截图反馈）。上限 240px，超出走滚动。"""
        canvas = getattr(self, "task_canvas", None)
        inner = getattr(self, "_task_list_inner", None)
        if canvas is None or inner is None:
            return
        try:
            inner.update_idletasks()
            need = inner.winfo_reqheight()
            rows = len(getattr(self, "_task_order", []) or [])
            height = min(240, max(44, need + 4)) if rows else 44
            canvas.configure(height=height)
        except tk.TclError:
            pass

    def _recount_task_header(self):
        """按行状态重算头部计数：已完成 · 失败 · 跳过 · 剩余。"""
        done, err, skip, remain = task_breakdown(
            v["status"] for v in self._task_items.values())
        total = len(self._task_items)
        self.task_progress_var.set(
            f"已完成 {done} · 失败 {err} · 跳过 {skip} · 剩余 {remain}")
        self.task_progress_bar["maximum"] = max(total, 1)
        self.task_progress_bar["value"] = done + err + skip
        self._fit_task_canvas()
        self._refresh_result_panel()

    def _start_spinner(self):
        """确保旋转动画在跑：一个动画驱动全部 running 行（多 worker 并发时各行状态独立）。"""
        if self._spinner_id is None:
            self._spinner_frame = 0
            self._tick_spinner()

    def _tick_spinner(self):
        if not self.running:
            self._spinner_id = None
            return
        items = [v for v in self._task_items.values() if v["status"] == "running"]
        if not items:
            self._spinner_id = None
            return
        # 取负 → 顺时针（PIL rotate 正角为逆时针）
        angle = -(self._spinner_frame % self._SPINNER_STEPS) * (360 // self._SPINNER_STEPS)
        for item in items:
            self._set_task_icon(item, "running", angle=angle)
        self._spinner_frame += 1
        self._spinner_id = self.root.after(130, self._tick_spinner)

    def _stop_spinner(self):
        if self._spinner_id:
            self.root.after_cancel(self._spinner_id)
            self._spinner_id = None

    def _preview_batch(self):
        """开跑前预览：要几份 / 额度够不够 / 大概多久（后台算，结果写日志）。

        口径与 ``main.estimate_batch_plan`` / ``format_batch_preview`` 共用同一出口，
        这里只负责收集页数与额度。**任何一步失败都静默跳过**——预览不能影响开跑。
        """
        try:
            raw = [p.strip() for p in self.input_var.get().split("|") if p.strip()]
            paths = []
            for p in raw:
                if os.path.isdir(p):
                    paths.extend(scan_directory(p) or [])
                else:
                    paths.append(p)
            files, pages, sizes = [], {}, {}
            for p in paths:
                if not os.path.isfile(p):
                    continue
                files.append(p)
                sizes[p] = os.path.getsize(p)
                if p.lower().endswith(".pdf"):
                    try:
                        import fitz
                        with fitz.open(p) as doc:
                            pages[p] = doc.page_count
                    except Exception:
                        pages[p] = 0
            if not files:
                return

            from main import (estimate_batch_plan, format_batch_preview,
                              history_sec_per_page)

            # 主引擎是否文档级（MinerU）——与 main 的 ("mineru" in primary_id) 同口径
            slot = ""
            try:
                import yaml
                cfg_path = _GUI_CONFIG_FILE
                with open(cfg_path, encoding="utf-8") as fh:
                    slot = str(((yaml.safe_load(fh) or {}).get("slots") or {})
                               .get("ocr") or "")
            except Exception:
                pass

            used, sec_per_page, hist_runs = 0, 6.0, 0
            out = self.output_var.get() or os.path.abspath("output")
            db_path = os.path.join(out, "batch_ocr.db")
            if os.path.isfile(db_path):
                db = Database(db_path)
                try:
                    used = db.get_mineru_daily_files()
                    sec_per_page, hist_runs = history_sec_per_page(db)
                finally:
                    db.close()

            plan = estimate_batch_plan(
                files, pages, sizes=sizes,
                document_level=(("mineru" in slot.lower()
                                 or "auto" in slot.lower())),
                cap=DAILY_FILE_CAP, used=used,
                sec_per_page=sec_per_page, history_runs=hist_runs)
            text = "\n".join(format_batch_preview(plan)) + "\n"
            self.root.after(0, lambda: self._append_log(text, "info"))
        except Exception as exc:      # 预览失败不影响开跑
            logger.debug("批次预览跳过：%s", exc)

    def _run_process(self):
        main_py = os.path.join(os.path.dirname(__file__), "main.py")

        stages = []
        if self.recognize_var.get(): stages.append("recognize")
        if self.output_var_stage.get(): stages.append("output")
        if not stages:
            self.root.after(0, lambda: messagebox.showerror("错误", "请至少选择一个环节"))
            self.root.after(0, lambda: self._finish("启动失败"))
            return

        # 产出格式只在「文档生成」环节有意义：该环节没勾就根本不收集，
        # 避免把「选了格式」误读成「会出文件」（此时格式区已置灰）。
        formats = []
        if "output" in stages:
            if self.out_md_var.get():
                formats.append("md")
            if self.out_txt_var.get():
                formats.append("txt")
            if self.out_epub_var.get():
                formats.append("epub")
            # 环节开着但一种格式都没勾：保 Markdown，避免零产出
            if not formats:
                formats = ["md"]
                # 本函数跑在工作线程，不能直接写 Tk 变量（可能触发重绘/崩溃）；
                # 异步回主线程补勾。formats 已按 md 继续，不影响本次命令行。
                self.root.after(0, lambda: self.out_md_var.set(True))

        # 只把「提交窗口」内的书交给子进程；其余留在清单里可继续选模型
        submit_paths = getattr(self, "_submit_paths", None) or [
            p.strip() for p in self.input_var.get().split("|") if p.strip()]
        input_arg = "|".join(submit_paths)

        try:
            cmd = self._build_process_cmd(main_py, stages, formats,
                                          input_str=input_arg,
                                          batch_id=getattr(self, "_main_batch_id", None),
                                          allow_row_cards=True)
        except ValueError as exc:
            self.root.after(0, lambda msg=str(exc): messagebox.showerror("模型配置错误", msg))
            self.root.after(0, lambda: self._finish("启动失败"))
            return

        # ── F6：输出前识别未完整汇总（一次弹全批，不逐书打扰）──
        if "output" in stages and not self.force_var.get():
            pending_books = self._pending_recognition_summary()
            if pending_books:
                total_p = sum(p[1] for p in pending_books)
                total_e = sum(p[2] for p in pending_books)
                pages_n = sum(p[3] for p in pending_books)
                # 耗时预估按当前所选引擎档
                card_id = self.slot_vars["ocr"].get().strip()
                per_page = 2.0
                for k, v in (("xiaomi", 2.7), ("glm", 2.0), ("paddle", 3.0), ("rapid", 1.0)):
                    if k in card_id:
                        per_page = v
                        break
                est_min = int((total_p + total_e) * per_page / 60) + 1
                listing = "\n".join(
                    f"  · {b[0][:36]}（待识别 {b[1]} / 失败 {b[2]} 页）"
                    for b in pending_books[:8])
                more = f"\n  …共 {len(pending_books)} 本" if len(pending_books) > 8 else ""
                msg = (f"以下 {len(pending_books)} 本书识别未完整"
                       f"（共 {pages_n} 页中：待识别 {total_p} 页、失败 {total_e} 页）：\n\n"
                       f"{listing}{more}\n\n"
                       f"补跑约需 {est_min} 分钟（约 {(total_p + total_e)} 页 × "
                       f"{per_page:.0f}s/页）。\n\n"
                       "「是」= 先补跑识别再输出（推荐）\n"
                       "「否」= 照常输出（失败页将以 ⚠ 块标注，不影响出书）\n"
                       "「取消」= 停止本次运行")
                ans = self._ask_main_thread("识别未完整", msg)
                if ans is None:
                    self._append_log("已取消运行（识别未完整确认）\n", "warning")
                    self.root.after(0, lambda: self._finish("已取消"))
                    return
                if ans and "recognize" not in stages:
                    stages = ["recognize", "output"]
                    self._append_log("将先补跑识别环节再输出\n", "info")
                    cmd = self._build_process_cmd(
                        main_py, stages, formats,
                        input_str=input_arg,
                        batch_id=getattr(self, "_main_batch_id", None),
                        allow_row_cards=True)

        # v2 批次统计（F4）
        self._v2_stats = {"books": 0, "pass": 0, "review": 0,
                          "degraded": 0, "calls": 0, "cache_hits": 0,
                          "active_models": []}
        self._reset_live_books()
        # 本批「需人工复核」书目明细（结算页直接呈现，不用翻日志）
        self._review_books = []
        if self._notifier is not None:
            self._notifier.reset_batch()

        self._append_log(f"环节：{' → '.join(stages)}\n", "info")
        self._append_log(f"命令：{' '.join(cmd)}\n\n", "info")
        self._current_stage = ""
        self._current_step = ""
        self._current_engine = ""
        self._llm_layer_label = ""

        env = os.environ.copy(); env["PYTHONIOENCODING"] = "utf-8"
        # 同输出目录只允许一个批次（2026-11-25：3 个批次并发，互相标中断 + 重复上传）。
        # 这里只探测不占锁——子进程自己会用 is_first_instance 持有互斥体。
        # 例外：本 GUI「批次」页签已在同目录并行跑（各自独立 batch_id / 云引擎），
        # 那是用户在界面上显式编排的，放行并补 --allow-concurrent，否则主批次会被自己的并行批挡住。
        gui_parallel = any(
            t.get("process") is not None and t.get("output")
            and os.path.abspath(t["output"]) == os.path.abspath(self.output_var.get())
            for t in getattr(self, "tasks", {}).values())
        # 「探测空闲 + 拉起子进程」必须是一个跨进程原子动作：两个窗口同时点
        # 「开始处理」时，各自的 is_busy 都可能在对方子进程拿到批次互斥体之前
        # 返回空闲，于是同目录起两个一模一样的批次（2026-11-26 实测）。
        guard = try_lock(launch_guard_name(self.output_var.get()))
        if guard is None:
            msg = ("另一个窗口正在启动同一输出目录的批次。\n\n"
                   "同时跑两个会重复上传同一本书、争抢额度、互相把记录标成中断。\n"
                   "请等它起来后再操作。")
            self._append_log("另一个窗口正在启动同目录批次，本次已取消。\n", "warning")
            self._ask_main_thread("正在启动", msg, kind="warning")
            self.root.after(0, lambda: self._finish("已取消"))
            return
        try:
            if gui_parallel:
                if "--allow-concurrent" not in cmd:
                    cmd.append("--allow-concurrent")
                self._append_log("同输出目录已有并行批，按 --allow-concurrent 继续\n", "warning")
            elif is_busy(batch_mutex_name(self.output_var.get())):
                msg = ("同一输出目录已经有一个批次在跑。\n\n"
                       "同时跑两个会争抢 MinerU 额度、互相把运行记录标成「中断」，\n"
                       "还会重复上传同一本书。请等它结束，或换一个输出目录。")
                self._append_log("已有批次在同一输出目录运行，本次启动已取消。\n", "warning")
                self._ask_main_thread("已有批次在运行", msg, kind="warning")
                self.root.after(0, lambda: self._finish("已取消"))
                guard = unlock(guard)
                return
            self.process = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            # 子进程确实拉起来了：之后无论是正常跑完还是异常退出，_finish
            # 才允许对「运行中追加进队列」的文件做自动续跑
            self._batch_started = True
            # 等子进程真正占住批次互斥体再放闸：否则另一个窗口紧接着探测
            # 仍会看到「空闲」，刚修好的竞态又回来了。
            _deadline = time.time() + 3.0
            while (time.time() < _deadline
                   and not is_busy(batch_mutex_name(self.output_var.get()))):
                time.sleep(0.05)
            guard = unlock(guard)
            # 退出竞态兜底：点「退出」正好卡在 Popen 返回前后时，_quit_app 抓不到
            # 这个刚出生的进程，这里补一刀，保证退出后无残留子进程。
            if getattr(self, "_quitting", False):
                try:
                    self.process.kill()
                except Exception:
                    pass
            # 记录本批次实际发给子进程的文件（用于 _finish 续跑判断和 × 删除限制）
            self._batch_paths = {
                os.path.normpath(p.strip())
                for p in input_arg.split("|") if p.strip()
            }
            # 只锁已提交的行；队列中的行保持可编辑
            self.root.after(0, self._lock_task_rows)

            import queue
            output_queue = queue.Queue()

            def _reader():
                # 抽干到 EOF 是这里唯一安全的退出条件，**不能**因为 self.running
                # 变 False 就 break：GUI 监控循环一旦因任何异常结束（哪怕只是一行
                # 显示代码抛错）并置 running=False，管道就没人抽了——子进程写 stdout
                # 会被写满的管道永久卡死，书还在跑、额度还在烧，却再也写不出结果
                # （2026-10-11 实测：心跳分支 NameError → 整批 6 本书变僵尸进程）。
                # 这里不排空 queue 只是日志行的堆积（每本几十~几百行），可接受。
                try:
                    for line in self.process.stdout:
                        output_queue.put(line)
                except Exception:
                    pass
                finally:
                    output_queue.put(None)

            reader_t = threading.Thread(target=_reader, daemon=True)
            reader_t.start()

            stall_count = 0
            self._current_file = ""
            self._current_page = ""
            display_errors = 0
            while self.running:
                try:
                    line = output_queue.get(timeout=10)
                except queue.Empty:
                    stall_count += 1
                    if self.process.poll() is not None:
                        break
                    # 心跳：说明**在等什么**、等多久了，而不是刷一个没有信息量的
                    # 秒数。间隔按 30/60/120s 拉长（原先每 10s 一行、连刷 6 次，
                    # 屏幕上全是重复噪音，却看不出是正常的云端长阻塞）。
                    # 心跳是纯显示，它崩了同样不许终止整批监控（见下方同源注释）。
                    # 已暂停时子进程本来就不产出：心跳改成明确提示，不判卡死
                    if getattr(self, "_paused", False):
                        if self._heartbeat_due(stall_count):
                            self._append_log(
                                "  ⏸ 已暂停，等待继续（当前书已完成，未开始新书）\n",
                                "dim")
                        continue
                    if self._heartbeat_due(stall_count):
                        try:
                            waited = stall_count * 10
                            if self._current_stage == "云端解析":
                                self._append_log(
                                    f"  ⏳ 云端解析中，已等待 {waited // 60} 分 {waited % 60} 秒"
                                    f"（{self._current_file or '当前书籍'}）"
                                    f"——整本上传后由云端处理，这段静默属正常\n", "dim")
                            else:
                                ctx = self._current_file or "引擎"
                                pg = f" · {self._current_page}" if self._current_page else ""
                                stage = getattr(self, "_current_stage", "")
                                step = getattr(self, "_current_step", "")
                                if stage == "文档生成" and step:
                                    # 六阶段内部进度：明确「卡在哪一阶段」，
                                    # 结构分析再带上当前模型（2026-12-05 用户反馈）
                                    extra = ""
                                    layer = getattr(self, "_llm_layer_label", "")
                                    if step == "结构分析" and layer:
                                        extra = f" · 当前模型 {layer}"
                                    self._append_log(
                                        f"  ⏳ 文档生成 · {step}中 {ctx}{pg}"
                                        f"（已等待 {waited} 秒）{extra}\n", "dim")
                                elif stage == "文本识别" and getattr(self, "_current_engine", ""):
                                    self._append_log(
                                        f"  ⏳ 文本识别 · {self._current_engine} {ctx}{pg}"
                                        f"（已等待 {waited} 秒）\n", "dim")
                                else:
                                    self._append_log(
                                        f"  ⏳ 仍在处理 {ctx}{pg}（已等待 {waited} 秒）\n", "dim")
                        except Exception:
                            display_errors += 1
                    continue

                stall_count = 0
                if line is None:
                    break

                # ── 显示逻辑一律不许影响批处理 ──
                # 这两行只是把子进程输出画到界面上。任何一行解析/渲染失败，都只该
                # 丢掉那一行的显示，不该终止监控循环——原先它们与监控同处一个 try，
                # 一次 NameError（心跳分支的 _HEARTBEAT_TICKS 漏写 self.）就让整批
                # 6 本书判「启动失败」：进度全丢、子进程仍在后台跑、额度继续烧，
                # 用户只看到「卡住」（2026-10-11 事故）。
                for _show in (self._parse_status, self._render_log_line):
                    try:
                        _show(line)
                    except Exception:
                        display_errors += 1

            # 用户主动停止时，stop() 已调用 _finish("已停止") 并置 self.process=None；
            # 必须在 wait() 之前检查，否则 NoneType.wait() 抛异常 → except 误触自动续跑。
            if getattr(self, "_stop_requested", False):
                return

            if display_errors:
                self._append_log(
                    f"\n⚠ 有 {display_errors} 行日志未能显示（处理本身不受影响）\n",
                    "warning")

            code = self.process.wait()
            self._add_history("完成" if code == 0 else f"错误({code})", stages)
            self._v2_batch_summary()
            if code == 0:
                self._append_log("\n✅ 处理完成！\n", "success")
                self._batch_done_notify()
                self.root.after(0, lambda: self._finish("处理完成"))
            else:
                self._append_log(f"\n❌ 进程退出码：{code}\n", "error")
                self._batch_error_notify(code)
                self.root.after(0, lambda: self._finish(f"异常退出(code={code})"))
        except Exception as e:
            guard = unlock(guard)
            if getattr(self, "_stop_requested", False):
                return
            self._append_log(f"\n❌ 启动失败：{e}\n", "error")
            self.root.after(0, lambda: self._finish("启动失败"))

    def _build_process_cmd(self, main_py, stages, formats, *,
                           input_str=None, output_str=None, ocr_card_id=None,
                           batch_id=None, allow_concurrent=False,
                           allow_row_cards=False):
        """Build a reproducible CLI command from the GUI's live selections.

        关键字参数供「批次」页签复用：只覆盖输入/输出/引擎，其余（并发、环节、
        格式、force 开关）仍取界面当前值，避免两套入口各写一遍命令行。
        """
        if ocr_card_id is None:
            ocr_card_id = self.slot_vars["ocr"].get().strip()
        if not ocr_card_id:
            raise ValueError("请选择一个 OCR 模型后再开始处理")
        # 本批模型（用户显式选择）优先作为本次主卡；行级选择仍由 manifest 覆盖。
        # 旧实现只把本批模型写进 manifest.default，主路由仍按全局槽位构建，
        # 于是「本批选了讯飞、实际仍跑自动分发」（2026-11-29 用户实测）。
        label2id = dict(self._task_card_options()) if allow_row_cards else {}
        batch_card = ""
        if allow_row_cards:
            batch_card = label2id.get(
                self.batch_card_var.get() if hasattr(self, "batch_card_var") else "", "")
        effective_card = batch_card or ocr_card_id
        if input_str is None:
            input_str = self.input_var.get()
        if output_str is None:
            output_str = self.output_var.get()

        # GUI 以 pythonw.exe（无控制台）启动时，子进程改用同目录 python.exe。
        # main.py 有大量 print，其 stdout 已被 PIPE 重定向（不为 None，print 仍安全），
        # 但显式用 python.exe + CREATE_NO_WINDOW 更稳健，避免无控制台边界问题。
        # 冻结态没有可执行的 main.py：改为启动随包分发的 CLI 子程序。
        if is_frozen():
            cli_exe = os.path.join(_RUNTIME_ROOT, "BatchOCR_CLI.exe")
            if not os.path.isfile(cli_exe):
                raise ValueError("打包缺少 BatchOCR_CLI.exe，无法启动识别子进程")
            launcher = [cli_exe]
        else:
            interpreter = sys.executable
            if sys.platform == "win32" and interpreter.lower().endswith("pythonw.exe"):
                python_exe = os.path.join(os.path.dirname(interpreter), "python.exe")
                if os.path.isfile(python_exe):
                    interpreter = python_exe
            launcher = [interpreter, main_py]

        cmd = launcher + [
            "--input", input_str,
            "--output", output_str,
            "--workers", str(self.workers_var.get()),
            "--stages", ",".join(stages),
            "--ocr-card", effective_card,
            "--ocr-workers", str(self.ocr_workers_var.get()),
            # 同一云端账号同时上传任务数：默认 1=严格串行。这是唯一决定
            # 「会不会同时传多个文件」的参数，其余并发都受它封顶。
            "--cloud-inflight", str(self.cloud_inflight_var.get()),
        ]
        if batch_id:
            # 每批独立 batch_id：落库 files.batch_id + 独立日志 batch_ocr_<slug>.log
            cmd.extend(["--batch-id", batch_id])
        if allow_concurrent:
            cmd.append("--allow-concurrent")
        if formats:
            cmd.extend(["--formats", ",".join(formats)])
        # 只跑文档生成时 --force 是隐含的：否则输出缓存必然命中、一个文件都
        # 不生成（旧版静默跳过，用户以为重排版过）。--force-ocr 只在文本识别
        # 环节存在时才下发，避免命令行里挂一个不会生效的开关。
        if needs_force_flag(stages, self.force_var.get()):
            cmd.append("--force")
        if self.force_ocr_var.get() and "recognize" in stages:
            cmd.append("--force-ocr")

        # 按书选模型：行级覆盖写 manifest；未选的行跟随「本批模型」（缺省=槽位）
        # 只对主批次启用（批次页签有自己的 --ocr-card，不能被主界面清单污染）
        wanted = {os.path.normcase(os.path.abspath(p))
                  for p in str(input_str).split("|") if p.strip()}
        row_cards = {}
        for item in (getattr(self, "_task_items", {}) or {}).values():
            if not allow_row_cards:
                break
            path = item.get("path")
            if not path:
                continue
            if wanted and os.path.normcase(os.path.abspath(path)) not in wanted:
                continue
            label = item["card_var"].get() if item.get("card_var") else ""
            cid = label2id.get(label, "")
            if cid:
                row_cards[os.path.abspath(path)] = cid
        if row_cards or batch_card:
            logs_dir = os.path.join(output_str or os.path.abspath("output"), "logs")
            os.makedirs(logs_dir, exist_ok=True)
            slug = re.sub(r"[^0-9A-Za-z_.-]+", "_", str(batch_id or "main"))[:40] or "main"
            manifest_path = os.path.join(logs_dir, f".engine_map_{slug}.json")
            payload = {"version": 1,
                       "default": batch_card or ocr_card_id,
                       # 本批模型是用户显式选的：main 端要用它压过 files.ocr_card，
                       # 否则上一轮自动分发落到的引擎会把本次选择覆盖掉
                       "default_explicit": bool(batch_card),
                       "files": row_cards}
            with open(manifest_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            cmd.extend(["--file-engines", manifest_path])
            self._append_log(
                f"  按书选模型: {len(row_cards)} 本指定卡片，默认 {payload['default']}"
                f"（manifest: {manifest_path}）\n", "info")

        # 自动分发卡 → 书级并发：不同书分到不同引擎，4 本同时跑。
        # 行级手选仍然优先（manifest 覆盖），这里只给「跟随默认」的书开并发。
        dispatched_card = (batch_card or ocr_card_id or "").strip()
        if dispatched_card in ("auto", "auto-ocr"):
            # 「同时跑几本书」= 自动分发时的 lane 数：用户把 4 调成 2 就真的只开
            # 2 条 lane（上限仍是可用引擎数），不再出现「界面调了没反应」。
            lanes = min(max(1, int(self.workers_var.get() or 1)),
                        _auto_lane_count())
            if lanes > 1:
                cmd.extend(["--auto-lanes", str(lanes)])
                self._append_log(
                    f"  自动分发: {lanes} 条 lane 动态取书（跑完一本领下一本）\n",
                    "info")
        return cmd

    def _note_failure_reason(self, reason):
        """把一条运行期错误/告警归到「当前正在处理的那本书」（坑点 52）。

        日志行本身不带文件名，靠 _current_file 归因——多 worker 并发时该
        字段是最近一次 [STATUS] 的 file，个别行可能归错书，因此这里只是
        **兜底补录**：真正的权威原因走 [STATUS] reason= 与 DB error_msg，
        三路合并去重后才展示，不会因为某一处归错就给出错误结论。
        """
        fname = getattr(self, "_current_file", "") or ""
        if not fname:
            return
        store = self.__dict__.setdefault("_file_reasons", {})
        record_file_reason(store, fname, reason)

    def _on_pause_status(self, stage):
        """main.py 的书边界暂停三态（暂停中/暂停/继续）。"""
        if stage == "继续":
            self._paused = False
            self.btn_pause.config(text="暂停")
            self._update_status("处理中...")
        elif stage == "暂停":
            self._paused = True
            self.btn_pause.config(text="继续")
            self._update_status("已暂停（等待继续）")
        else:
            self._update_status("暂停中（等待当前书完成）")

    def _parse_status(self, line):
        m = re.match(r'\[STATUS\]\s+(\{.+\})', line)
        if not m: return
        try: data = json.loads(m.group(1))
        except json.JSONDecodeError: return

        # ── 任务清单状态更新 ──
        fname = data.get("file", "")
        stage = data.get("stage", "")
        # 记住当前环节：心跳要据此区分「云端长阻塞」与「逐页处理」，
        # 否则只能刷出一个没有信息量的秒数（2026-10-10 用户反馈）
        self._current_stage = stage
        # 换书时清空上一本的阶段/模型，避免心跳把旧书的「结构分析」显示到新书上
        if stage == "开始":
            self._current_step = ""
            self._current_engine = ""
            self._llm_layer_label = ""
        # 文档生成内部六阶段（页面收集/结构分析/…）：心跳要显示具体卡在哪一步
        if data.get("step"):
            self._current_step = data["step"]
        if data.get("engine"):
            self._current_engine = data["engine"]
        self._current_file = fname or self._current_file
        if stage in ("暂停中", "暂停", "继续"):
            self.root.after(0, lambda s=stage: self._on_pause_status(s))
            return
        if stage == "完成":
            self._refresh_quota_line()  # 每本完成即刷新当日额度，别等整批结束
        if fname and self._task_items:
            # reason= 是 main.py 在失败那一刻给的权威原因（人话短因）
            reason = data.get("reason", "") or ""
            if stage == "开始":
                self.root.after(0, lambda f=fname: self._update_task_status(f, "running"))
            elif stage == "完成":
                self.root.after(0, lambda f=fname: self._update_task_status(f, "done"))
                self.root.after(0, lambda f=fname: self._drop_live_book(f))
            elif stage == "失败":
                self.root.after(0, lambda f=fname, r=reason:
                                self._update_task_status(f, "error", reason=r))
                self.root.after(0, lambda f=fname: self._drop_live_book(f))
            elif stage == "跳过":
                self.root.after(0, lambda f=fname, r=reason:
                                self._update_task_status(f, "skipped", reason=r))
                self.root.after(0, lambda f=fname: self._drop_live_book(f))

        # 并行明细：lane 并发时每条事件都带自己的 file / engine，
        # 攒成一行「并行 N 本：书名 页进度 · 引擎」。行内不再写页数——
        # 行首转圈 + 这一行就够，行尾数字反而占宽度（用户 2026-11-26 反馈）。
        if fname and self._task_items:
            pages = data.get("pages", "")
            _eng = data.get("engine", "")
            if pages or _eng:
                self.root.after(0, lambda f=fname, p=pages, en=_eng:
                                self._note_live_book(f, p, en))

        stage = data.get("stage", "")
        # 云端解析 = 文档级引擎（MinerU）的整本上传阶段，仍属「文本识别」环节
        mapping = {"文本识别": "recognize", "文档生成": "output",
                   "云端解析": "recognize"}
        key = mapping.get(stage)
        if key and key in self.stage_labels:
            pages = data.get("pages", "")
            live_n = len(getattr(self, "_live_books", None) or {})
            if stage == "云端解析":
                label = f"云端解析中 {pages}"
            elif live_n > 1:
                # 多条 lane 并发时这一行会被不同书的事件来回覆盖，
                # 只显示最后一本的页数会让人误以为只跑了一本。
                label = (f"并行 {live_n} 本 · 最新 {pages}" if pages
                         else f"并行 {live_n} 本识别中")
            else:
                label = pages if pages else "进行中"
            self.root.after(0, lambda k=key, t=label:
                            self.stage_labels[k].set(t))
            self.root.after(0, lambda k=key:
                self._inline_icon(self.stage_icons[k], "sync", T.ACCENT))

        engine = data.get("engine", "")
        scan = data.get("scan", "")
        text_ratio = data.get("text_ratio")

        if stage == "预检" and scan:
            ratio_str = f"文本比例 {text_ratio:.0%}" if isinstance(text_ratio, (int, float)) else ""
            if scan == "text_pdf":
                scan_text = f" 文字型PDF {ratio_str}（将直接提取文字，跳过OCR）"
                color, icon = "#2e7d32", "doc"
            elif scan == "scanned_or_image_pdf":
                scan_text = f" 扫描型PDF {ratio_str}（将走OCR）"
                color, icon = "#9a6700", "search"
            elif scan == "empty_pdf":
                scan_text = " 空PDF"
                color, icon = "#d32f2f", "warning"
            else:
                scan_text = f" 预检: {scan} {ratio_str}"
                color, icon = "#888", None
            self.root.after(0, lambda s=scan_text, c=color, i=icon: (
                self.engine_var.set(s), self.engine_label.config(fg=c),
                self._inline_icon(self.engine_label, i, c)))
            self.root.after(0, lambda: self.stage_labels["recognize"].set("预检中..."))

        elif stage == "文本识别" and engine:
            if engine == "pdf_text":
                eng_text = " 文字提取（PDF文本层，无OCR）"
                color, icon = "#2e7d32", "doc"
            elif engine in ("xiaomi", "xiaomi-ocr"):
                eng_text = " OCR · 小米视觉模型（本地）"
                color, icon = "#1677ff", "search"
            elif engine in ("glm", "glm-ocr"):
                # GLM-OCR 已退役（额度耗尽）；仅用于历史库记录的展示
                eng_text = " OCR · GLM 视觉模型（已退役）"
                color, icon = "#888", "search"
            elif engine == "rapid":
                eng_text = " OCR · Rapid 本地引擎"
                color, icon = "#9a6700", "search"
            else:
                eng_text = f" 引擎: {engine}"
                color, icon = "#555", "search"
            avg = data.get("avg")
            eta = data.get("eta")
            extra = []
            if avg: extra.append(f"{avg}")
            if eta: extra.append(f"ETA {eta}")
            if extra:
                eng_text += " · " + " · ".join(extra)
            self.root.after(0, lambda s=eng_text, c=color, i=icon: (
                self.engine_var.set(s), self.engine_label.config(fg=c),
                self._inline_icon(self.engine_label, i, c)))

        elif stage == "文档生成":
            step = data.get("step", "")
            if step:
                self.root.after(0, lambda s=f" 生成: {step}": (
                    self.engine_var.set(s), self.engine_label.config(fg="#555"),
                    self._inline_icon(self.engine_label, "doc-lines", "#555")))
            # v2 结构分析阶段统计（F4 批次汇总口径）
            if step == "结构分析":
                st = getattr(self, "_v2_stats", None)
                if st is not None:
                    if data.get("cache_hit"):
                        st["cache_hits"] += 1
                    else:
                        st["calls"] += int(data.get("calls") or 0)
                    models = data.get("active_models") or []
                    for _m in models:
                        if _m not in st["active_models"]:
                            st["active_models"].append(_m)
                    source = data.get("structure_source") or ""
                    src_text = {
                        "cache": "命中缓存（本轮零 LLM 调用）",
                        "llm": "实际调用 LLM",
                        "none": "未配置结构层（降级切章）",
                    }.get(source, "")
                    if src_text or models:
                        shown = ", ".join(models[:2])
                        if len(models) > 2:
                            shown += f" …共{len(models)}层"
                        head = f" 结构恢复：{src_text}" if src_text else " 结构恢复："
                        text = head + (f" · {shown}" if shown else "")
                        self.root.after(0, lambda s=text: self.engine_var.set(s))

        elif stage == "跳过":
            self.root.after(0, lambda: (
                self.engine_var.set("⏭ 已跳过当前文件"),
                self.engine_label.config(fg="#9a6700")))

        pv = data.get("pages", "")
        if isinstance(pv, str) and "/" in pv:
            m = re.match(r'^(\d+)/(\d+)$', pv)
            if m:
                try:
                    d, t = int(m.group(1)), int(m.group(2))
                    self.root.after(0, lambda: self._set_progress(d, t))
                except ValueError:
                    pass

    def _handle_event(self, ev):
        """F1/F4：v2 质量事件呈现（失败标红、完成摘要、批次统计）。"""
        name = ev.get("event")
        st = getattr(self, "_v2_stats", None)
        if st is None:
            st = self._v2_stats = {"books": 0, "pass": 0, "review": 0,
                                   "degraded": 0, "calls": 0, "cache_hits": 0,
                                   "active_models": []}
        if name == "book_done":
            st["books"] += 1
            overall = ev.get("overall")
            st["pass" if overall == "pass" else "review"] += 1
            # 内容质量档位（良好/一般/建议复核）：按批累计，结算页与结果面板显示。
            # 与交付判定分开：档位不改变 pass/review（口径变更不改判存量书）。
            tier = ev.get("quality_tier")
            if tier:
                tiers = st.setdefault("tiers", {})
                tiers[tier] = tiers.get(tier, 0) + 1
            ratio = ev.get("ratio")
            ratio_s = f"{ratio:.0%}" if isinstance(ratio, (int, float)) else "-"
            base = os.path.basename(str(ev.get("file", "")))
            if overall == "pass":
                self._append_log(
                    f"📗 完成：{base} · {ev.get('structure_mode')} · 守恒 {ratio_s} · "
                    f"{ev.get('chapters')} 章 · ✅ 可交付\n", "success")
            else:
                self._append_log(
                    f"📕 完成：{base} · {ev.get('structure_mode')} · 守恒 {ratio_s} · "
                    f"{ev.get('chapters')} 章 · ⚠️ 需人工复核\n", "error")
                for r in ev.get("review_reasons") or []:
                    self._append_log(f"     └ {r}\n", "warning")
                self._review_books = getattr(self, "_review_books", None) or []
                self._review_books.append({
                    "file": base,
                    "mode": ev.get("structure_mode"),
                    "ratio": ratio_s,
                    "chapters": ev.get("chapters"),
                    "reasons": ev.get("review_reasons") or [],
                })
                # 需人工复核 = 必须用户处理 → 桌面通知（同类 10 秒限流）
                reason = (ev.get("review_reasons") or [""])[0] or \
                    f"守恒 {ratio_s} · {ev.get('structure_mode')}"
                self._notify("book_review", f"{base} 需人工复核",
                             reason[:120])
        elif name in ("jev_decision", "page_review_decision"):
            # 批次启动时把「本批实际生效」写进日志：用户在面板上改了开关，
            # 这里能看到后端到底按什么跑的（改动只影响下一批）。
            label = "Jev 判分" if name == "jev_decision" else "完结复核"
            state = "开" if ev.get("enabled") else "关"
            if name == "page_review_decision":
                detail = (f"来源={ev.get('source') or '?'} · "
                          f"模型={ev.get('model') or '?'} · "
                          f"抽 {ev.get('pages') or '?'} 页")
            else:
                detail = (f"抽样率={ev.get('sample_rate') or '?'} · "
                          f"上限={ev.get('max_blocks') or '?'} 块/本")
            self._append_log(f"  · 本批{label}：{state}（{detail}）\n", "dim")
        elif name == "jev_summary":
            judge = st.setdefault("judge", {"scored": 0, "low": 0, "errors": 0})
            for key in ("scored", "low", "errors"):
                judge[key] = int(judge.get(key) or 0) + int(ev.get(key) or 0)
            text = judge_summary_text(st)
            if text:
                self._append_log(f"  · {text}\n",
                                 "warning" if judge.get("low") else None)
        elif name == "page_review":
            # 完结复核（旁路）：只提示，不改交付判定、不改页
            pr = st.setdefault("page_review", {"books": 0, "sampled": 0,
                                               "flagged": 0, "failed": 0,
                                               "errors": 0, "cost": 0.0})
            pr["books"] = int(pr.get("books") or 0) + 1
            for key in ("sampled", "flagged", "failed", "errors"):
                pr[key] = int(pr.get(key) or 0) + int(ev.get(key) or 0)
            pr["cost"] = round(float(pr.get("cost") or 0)
                               + float(ev.get("cost") or 0), 4)
            sampled = int(ev.get("sampled") or 0)
            flagged = int(ev.get("flagged") or 0)
            base = os.path.basename(str(ev.get("file", "")))
            if sampled:
                line = f"  🔍 完结复核：{base} 抽 {sampled} 页 · 疑似 {flagged} 页"
                if int(ev.get("errors") or 0):
                    line += f"（{int(ev.get('errors'))} 处）"
                report = str(ev.get("report") or "")
                if report:
                    line += f" → {report}"
                self._append_log(line + "\n", "warning" if flagged else None)
            if ev.get("threshold_exceeded"):
                self._notify(
                    "book_review", f"{os.path.splitext(base)[0]} 完结复核未过",
                    f"{flagged}/{sampled} 页疑似有问题，详见 books/review/")
        elif name == "output_queue":
            # 出书队列只做展示：排队数不参与状态机/交付判定。
            pending = ev.get("pending")
            pending_s = f"{int(pending)}" if isinstance(pending, (int, float)) else "?"
            base = os.path.basename(str(ev.get("file", "")))
            self._append_log(
                f"  📚 已排队生成：{base} · 当前 {pending_s} 本待出书\n", "dim")
        elif name == "llm_layer":
            # 结构分析逐层决策：开始 / 成功 / 超时 / 失败 / 跳过。
            # 用户要能在日志里看到「现在在等哪个模型、为什么切下一层」。
            phase = ev.get("phase")
            layer = str(ev.get("layer") or "")
            model = str(ev.get("model") or "")
            label = f"{layer}({model})" if model and model != layer else layer
            label = label or "未命名层"
            idx, total = ev.get("index"), ev.get("total")
            seq = f"第 {idx}/{total} 层 " if idx and total else ""
            timeout = ev.get("timeout")
            timeout_s = f"{float(timeout):g}" if isinstance(timeout, (int, float)) else "120"
            elapsed = ev.get("elapsed")
            elapsed_s = f"，{float(elapsed):.1f}s" if isinstance(elapsed, (int, float)) else ""
            if phase == "start":
                self._llm_layer_label = label
                self._append_log(
                    f"  🧠 结构分析：{seq}{label} 开始（硬超时 {timeout_s}s）\n",
                    "info")
            elif phase == "ok":
                self._append_log(
                    f"  ✓ 结构分析：{seq}{label} 返回{elapsed_s}\n", "dim")
            elif phase == "timeout":
                self._append_log(
                    f"  ⏱ 结构分析：{seq}{label} 超过 {timeout_s}s → 硬切下一层\n",
                    "warning")
            elif phase == "skip":
                reason = (_ERROR_TYPE_HUMAN.get(ev.get("error_type"),
                                                ev.get("error_type")) or "不可用")
                remain = ev.get("cooldown_remaining_sec")
                if ev.get("reason") == "cooldown" and isinstance(remain, (int, float)):
                    reason += f"，冷却剩余 {float(remain):.0f}s"
                self._append_log(
                    f"  ⏭ 结构分析：{seq}{label} 跳过（{reason}）\n", "dim")
            elif phase == "budget":
                self._append_log(
                    f"  ⏱ 结构分析：{seq}{label} 触发整本预算 → 不再切层，按降级路径出书\n",
                    "warning")
            else:
                reason = (_ERROR_TYPE_HUMAN.get(ev.get("error_type"),
                                                ev.get("error_type")) or "未知原因")
                self._append_log(
                    f"  ⚠ 结构分析：{seq}{label} 失败（{reason}{elapsed_s}）→ 下一层\n",
                    "warning")
        elif name == "llm_budget":
            # 整本生成预算：开始报额度，到点明确告知走降级出书。
            budget = ev.get("budget_sec")
            budget_s = f"{float(budget):g}" if isinstance(budget, (int, float)) else "300"
            if ev.get("phase") == "start":
                self._append_log(
                    f"  🧠 结构分析：本书生成预算 {budget_s}s（超时/失败都只降级，不无限重试）\n",
                    "dim")
            else:
                elapsed = ev.get("elapsed_sec")
                elapsed_s = f"{float(elapsed):.1f}s" if isinstance(elapsed, (int, float)) else "预算上限"
                self._append_log(
                    f"  ⏱ 结构分析：整本预算 {budget_s}s 已用（{elapsed_s}）→ 降级出书\n",
                    "warning")
        elif name == "llm_gate":
            # 质检门裁决：过门/不过门都要让用户看到，否则只看到「在等」。
            rnd, max_rounds = ev.get("round"), ev.get("max_rounds")
            seq = f"第 {rnd}/{max_rounds} 轮" if rnd else ""
            if ev.get("ok"):
                self._append_log(
                    f"  ✓ 结构分析：质检门通过（{ev.get('mode') or '-'}，"
                    f"{ev.get('matched', 0)}/{ev.get('returned', 0)} 条命中）\n",
                    "dim")
            else:
                fb = str(ev.get("feedback") or "未命中").replace("\n", " ")[:120]
                self._append_log(
                    f"  ⚠ 结构分析：质检门未通过 {seq}：{fb} → 换层重试\n",
                    "warning")
        elif name == "llm_degraded":
            st["degraded"] += 1
            etype = ev.get("error_type")
            reason = _ERROR_TYPE_HUMAN.get(etype, etype) or "未知原因"
            self._append_log(
                f"  ⚠ 结构恢复降级：{reason} → 改用 {ev.get('mode', '兜底切章')}\n",
                "warning")
            # 只有「必须人工处理」的错误才通知；网络/限流等自动兜底不打扰
            if etype in ("missing_api_key", "auth_error", "quota_error"):
                self._notify("must_act", "需要你处理",
                             f"结构分析引擎：{reason}，已改用兜底切章。"
                             "处理后重新生成即可恢复。")
        elif name == "ocr_degraded":
            # 主引擎云端降级（兜底引擎降级不发此事件）：告知用户缺页仍在由后续
            # 云端/本地兜底补漏；只有整本最终仍缺页时才需要重跑。
            reason = str(ev.get("reason") or "未知原因")
            base = os.path.basename(str(ev.get("file", ""))) or "当前书"
            self._append_log(f"  ⚠ 主引擎云端受限：{base} → {reason}\n", "warning")
            if ev.get("permanent"):
                self._notify(
                    "must_act", "主云端 Key/额度受限",
                    f"{base}：{reason[:100]}。缺页正由后续兜底引擎继续补漏，"
                    "成品页数齐全一般无需重跑；批次结束仍缺页再处理主云端。")
            else:
                self._notify("book_review", f"{base} 云端解析降级",
                             f"{reason[:100]}。缺页正由后续兜底补漏，页数齐全一般无需重跑。")
        elif name == "recognition_incomplete":
            base = os.path.basename(str(ev.get("file", "")))
            self._append_log(
                f"  ⚠ 识别未完整：{base}（待识别 {ev.get('pending_pages', 0)} 页 / "
                f"失败 {ev.get('error_pages', 0)} 页，将以 ⚠ 块标注）\n", "warning")
            self._notify("book_review", f"{base} 识别未完整",
                         f"待识别 {ev.get('pending_pages', 0)} 页 / "
                         f"失败 {ev.get('error_pages', 0)} 页，需决定是否补跑")
        # 本方法跑在 _run_process 读管道线程：统计/复核明细变更后调度主线程刷面板
        self.root.after(0, self._refresh_result_panel)

    def _v2_batch_summary(self):
        """F4：批次结束汇总一行。"""
        st = getattr(self, "_v2_stats", None)
        if not st or not st["books"]:
            return
        active = ", ".join(st.get("active_models") or [])
        if active:
            layer_line = (f"   生效层：{active}（本轮实际调用；其余后备层未触发）\n")
        elif st.get("cache_hits"):
            layer_line = "   生效层：本轮命中缓存，未调用结构模型\n"
        else:
            layer_line = ""
        self._append_log(
            f"\n📊 批次汇总：结构恢复 {st['calls']} 次调用 · 命中缓存 {st['cache_hits']} 本 · "
            f"降级 {st['degraded']} 本 · ✅ 可交付 {st['pass']} 本 · "
            f"⚠️ 需复核 {st['review']} 本\n" + layer_line, "info")

    def _batch_done_notify(self):
        """批次完成通知：每批 1 条，含可交付/需复核/失败计数与耗时。"""
        st = getattr(self, "_v2_stats", None)
        if st and st["books"]:
            parts = [f"✅ 可交付 {st['pass']} 本", f"⚠️ 需复核 {st['review']} 本"]
        else:
            done = sum(1 for v in self._task_items.values()
                       if v["status"] == "done")
            err = sum(1 for v in self._task_items.values()
                      if v["status"] == "error")
            parts = [f"完成 {done} 本"]
            if err:
                parts.append(f"失败 {err} 本")
        if self.start_time:
            m, s = divmod(int(time.time() - self.start_time), 60)
            parts.append(f"耗时 {m:02d}:{s:02d}")
        self._notify("batch_done", "批次完成", " · ".join(parts))

    def _batch_error_notify(self, code):
        """批次异常退出通知（退出码 2 = 主引擎不可用，其余看日志）。"""
        if code == 2:
            msg = "主引擎不可用（检查 API Key / 模型配置），本批次未开始处理"
        else:
            msg = f"进程异常退出（退出码 {code}），请打开窗口查看日志"
        self._notify("batch_failed", "批次异常", msg)

    def _ask_main_thread(self, title, message, kind="yesnocancel", timeout=300):
        """工作线程里同步弹窗：主线程执行 messagebox，Event 等结果。

        kind：``yesnocancel``/``yesno`` 返回用户选择；``warning``/``error``/``info``
        只是告知（单个「确定」），返回 None。告知类消息不要套成是非题——调用方
        并不消费答案，弹出「是/否」只会让用户以为点了能解决。
        """
        result = {"v": None}
        done = threading.Event()

        def _show():
            try:
                # 原生 message 挂在主窗上，主窗最小化/收托盘时会跟着不可见，
                # 却仍在等用户应答——先恢复可见再问（坑点 21 同族，2026-08-27）。
                # 否则工作线程被 Event 静默等满超时，运行被无提示取消。
                if self.root.state() in ("iconic", "withdrawn") or \
                        getattr(self, "_trayed", False):
                    self._restore_window()
                if kind == "yesnocancel":
                    result["v"] = messagebox.askyesnocancel(title, message)
                elif kind == "yesno":
                    result["v"] = messagebox.askyesno(title, message)
                elif kind == "error":
                    messagebox.showerror(title, message)
                elif kind == "info":
                    messagebox.showinfo(title, message)
                else:
                    messagebox.showwarning(title, message)
            finally:
                done.set()

        if threading.current_thread() is threading.main_thread():
            # 已在主线程（如 start() 的批次冲突分支）：直接弹。走 root.after +
            # Event.wait 会把主线程自己堵住（after 回调要等 mainloop 才跑），
            # 白等满 timeout 才返回，界面看起来就是卡死。
            _show()
            return result["v"]
        self.root.after(0, _show)
        done.wait(timeout=timeout)
        return result["v"]

    def _pending_recognition_summary(self):
        """F6：只读查 db——本批输入里识别未完整（pending/error）的书。

        返回 [(书名, 待识别页, 失败页, 总页)]；只读连接不碰 WAL 写锁。
        """
        try:
            import sqlite3
            db_path = os.path.join(self.output_var.get(), "batch_ocr.db")
            if not os.path.isfile(db_path):
                return []
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            try:
                prefixes = tuple(os.path.normpath(p.strip())
                                 for p in self.input_var.get().split("|") if p.strip())
                rows = con.execute(
                    "select f.path, f.filename, f.total_pages, "
                    "sum(case when p.ocr_status='pending' then 1 else 0 end) pending, "
                    "sum(case when p.ocr_status='error' then 1 else 0 end) err "
                    "from files f join pages p on p.file_id=f.id "
                    "group by f.id having pending>0 or err>0").fetchall()
                out = []
                for path, fname, total, pending, err in rows:
                    np = os.path.normpath(path or "")
                    if prefixes and not any(np.startswith(p) for p in prefixes):
                        continue
                    out.append((fname or path, int(pending or 0), int(err or 0),
                                int(total or 0)))
                return out
            finally:
                con.close()
        except Exception:
            return []

    def _set_progress(self, done, total):
        if total > 0:
            self.progress.stop(); self.progress["mode"] = "determinate"
            self.progress["maximum"] = total; self.progress["value"] = done
            self.progress_label.config(text=f"{done}/{total} 页")

    def _ask_open_output(self):
        out = self.output_var.get()
        if os.path.isdir(out):
            if messagebox.askyesno("完成", "处理完成！是否打开输出目录？"):
                os.startfile(out)

    def _autoclear_import_list(self):
        """整批干净完成时自动清空导入栏；有失败/跳过文件则保留便于重跑。"""
        statuses = [v["status"] for v in self._task_items.values()]
        _, err, skip, _ = task_breakdown(statuses)
        if not should_autoclear_import(err, skip):
            self._update_status(f"处理完成 · {err + skip} 个文件未成功，导入列表已保留")
            return
        self.input_var.set("")
        self._refresh_file_list()
        if hasattr(self, "drop_hint"):
            self.drop_hint.configure(text="拖入文件到此处，或点击选择")
        self._update_status("处理完成 · 导入列表已自动清空")

    def _retry_paths(self, paths):
        """把指定文件重新放入导入列表并启动处理（完成记录「重新入队/重试」共用）。

        paths 取自已结束批次的任务清单（_task_items），与 input_var 无关——
        导入栏可能在整批完成后已被自动清空。
        """
        if self.running or not paths:
            return
        seen, uniq = set(), []
        for p in paths:
            n = os.path.normpath(p)
            if n in seen:
                continue
            seen.add(n)
            uniq.append(p)
        self.input_var.set("|".join(uniq))
        # 「重新入队 / 重试未成功」是明确要把书放回队列：本次绕过开始前筛选，
        # 否则点了按钮却被过滤掉，等于按钮失效。重跑与否仍由「已有结果也重新识别」决定。
        self._force_no_skip_done = True
        self._update_status(f"重新入队 {len(uniq)} 个文件...")
        self.start()

    def _show_completion_summary(self):
        """F5：整批完成结算页——摘要 + 重新入队 / 一键重试未成功 / 打开输出目录。

        仅在整批真正完成时弹出（_finish 干净完成分支触发）；主窗口不可见
        （收托盘 withdrawn / 最小化 iconic）时先恢复再弹，确保结果能在桌面看到。
        弹窗内容来自 settlement_snapshot 定格快照：「完成记录」按钮随时重开
        同一份数据，不受下一批任务清单重建（_init_task_list 清空）影响。
        """
        if getattr(self, "_trayed", False) or self.root.state() in ("iconic", "withdrawn"):
            # 主窗口最小化/收托盘时直接弹结算页会把整个应用卡死：结算页是
            # transient(主窗口) 的模态窗，主窗口隐藏时它也不被显示，但输入已
            # 被 grab 锁住——用户点任务栏图标怎么点都不显示（实测）。
            # 先按托盘菜单「显示主窗口」同路径恢复（_restore_window 重置 _trayed），
            # 让主窗口回到 normal 再弹，弹出位置才会按可见窗口居中并正常置顶。
            self._restore_window()

        # 未成功（失败+跳过）行：重试入口。路径取自任务清单而非 input_var。
        # reasons 一起定格：重开「完成记录」也要看得到原因
        self._merge_db_failure_reasons()
        self._last_settlement = settlement_snapshot(
            [(n, self._task_items[n]["status"]) for n in self._task_order],
            {n: self._task_items[n]["path"] for n in self._task_order},
            getattr(self, "_v2_stats", None),
            getattr(self, "_review_books", None) or [],
            reasons=getattr(self, "_file_reasons", None),
        )
        if getattr(self, "btn_record", None):
            self.btn_record.configure(state="normal")
        self._refresh_quota_line()
        self._refresh_result_panel()
        self._open_settlement_window(self._last_settlement)

    def _merge_db_failure_reasons(self):
        """第三路归因：结算前从 DB 只读拉未成功文件的 error_msg 补进档案。

        为什么必须有这一路：「部分页失败」这类路径 GUI 全程收不到对应日志
        行，只有 DB 记得原因；缺它就会出现「结算页写着原因未捕获」。
        只读连接（mode=ro）不碰 WAL 写锁，失败静默保持原状（同
        _sync_task_items_with_db 的口径：读不到不是阻断项）。
        """
        store = self.__dict__.setdefault("_file_reasons", {})
        rows = [(n, v["path"]) for n, v in self._task_items.items()
                if v["status"] in ("error", "skipped")]
        if not rows:
            return
        try:
            import sqlite3
            db_path = os.path.join(self.output_var.get(), "batch_ocr.db")
            if not os.path.isfile(db_path):
                return
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            try:
                for name, path in rows:
                    r = con.execute(
                        "SELECT error_msg FROM files WHERE path=?",
                        (path,)).fetchone()
                    if r and r[0]:
                        record_file_reason(store, name, r[0])
            finally:
                con.close()
        except Exception as e:
            logger.warning("补拉 DB 失败原因失败（不阻断结算）: %s", e)

    def _reopen_last_settlement(self):
        """「完成记录」按钮：重开上批结算页（快照定格，与新批次互不影响）。"""
        snap = getattr(self, "_last_settlement", None)
        if snap:
            self._open_settlement_window(snap)

    def _open_settlement_window(self, snap):
        """按快照渲染结算页弹窗（完成时刻与「完成记录」入口共用）。"""
        st = snap["stats"]

        # 未成功（失败+跳过）行：重试入口。路径取自快照而非 input_var。
        failed = [n for n, _s in snap["failed"]]
        all_paths = list(snap["paths"].values())

        w = tk.Toplevel(self.root)
        w.title("批次完成")
        w.configure(bg=T.SURFACE)
        w.resizable(False, False)
        w.transient(self.root)
        # 不 grab_set：结算页是「完成提示」不是必须应答的对话——弹窗后用户若
        # 再最小化主窗，transient 窗口随之隐藏而 grab 仍持有，输入被永久劫持
        # （任务栏点不亮、托盘唤不醒，外观=闪退；2026-08-27 用户实测确认）。
        # release_stuck_grab 看门狗兜底其余 grab 弹窗，但这里从源头不设 grab。
        w.protocol("WM_DELETE_WINDOW", w.destroy)
        try:
            w.iconbitmap(WINDOW_ICON_FILE)
        except Exception:
            pass

        pad = 16
        # 内容区独立滚动：失败书一多，原先「全部直接 pack 到 Toplevel」会把
        # 窗口撑到屏幕外，底下的失败原因和按钮根本看不到（11-14 用户实测）。
        # 按钮行留在外层固定在底部，不随明细滚走。
        view = tk.Frame(w, bg=T.SURFACE)
        view.pack(fill="x")
        canvas = tk.Canvas(view, bg=T.SURFACE, width=510, height=420,
                           highlightthickness=0, bd=0)
        vsb = ttk.Scrollbar(view, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="x")
        body = tk.Frame(canvas, bg=T.SURFACE)
        canvas_win = canvas.create_window((0, 0), window=body, anchor="nw")
        body.bind("<Configure>",
                  lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfig(canvas_win, width=max(e.width, 510)))

        def _on_wheel(e):
            canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")
            return "break"
        # 子控件的 bindtags 含 Toplevel，绑在 w 上即覆盖整个内容区
        w.bind("<MouseWheel>", _on_wheel)

        title_row = tk.Frame(body, bg=T.SURFACE)
        title_row.pack(anchor="w", padx=pad, pady=(14, 0))
        title_icon = self._icon("check-circle", 20, T.SUCCESS)
        if title_icon is not None:
            tk.Label(title_row, image=title_icon, bg=T.SURFACE).pack(side="left", padx=(0, 8))
        tk.Label(title_row, text="处理完成！", bg=T.SURFACE, fg=T.INK,
                 font=self._font(13, bold=True)).pack(side="left")
        tk.Label(body, text=f"完成时间 {snap['time']}", bg=T.SURFACE, fg=T.MUTED,
                 font=self._font(8), anchor="w").pack(anchor="w", padx=pad, pady=(2, 4))
        if st and st["books"]:
            tk.Label(body, text=(f"结构恢复：{st['calls']} 次调用 · "
                              f"命中缓存 {st['cache_hits']} 本 · 降级 {st['degraded']} 本"),
                     bg=T.SURFACE, fg=T.INK_SOFT, font=self._font(9),
                     anchor="w", justify="left").pack(anchor="w", padx=pad)
            d_color = "#2e7d32" if not st["review"] else "#9a6700"
            delivery_lbl = tk.Label(
                body, text=(f" 交付判定：可交付 {st['pass']} 本 · "
                         f"需人工复核 {st['review']} 本"),
                bg=T.SURFACE, fg=d_color, font=self._font(9), anchor="w", compound="left")
            delivery_lbl.pack(anchor="w", padx=pad, pady=(2, 0))
            self._inline_icon(delivery_lbl, "check-circle", d_color)
            tier_parts = tier_summary_parts(st)
            if tier_parts:
                tk.Label(body, text="  内容质量：" + " · ".join(tier_parts),
                         bg=T.SURFACE, fg=T.INK_SOFT, font=self._font(9),
                         anchor="w").pack(anchor="w", padx=pad)
            judge_text = judge_summary_text(st)
            if judge_text:
                tk.Label(body, text="  " + judge_text, bg=T.SURFACE,
                         fg=T.WARN if (st.get("judge") or {}).get("low") else T.INK_SOFT,
                         font=self._font(9), anchor="w").pack(anchor="w", padx=pad)
            review_text = page_review_text(st)
            if review_text:
                tk.Label(body, text="  " + review_text, bg=T.SURFACE,
                         fg=T.WARN if (st.get("page_review") or {}).get("flagged")
                         else T.INK_SOFT,
                         font=self._font(9), anchor="w").pack(anchor="w", padx=pad)
            if st["review"]:
                review_head = tk.Label(
                    body, text=f" 需人工复核 {st['review']} 本，原因与处理建议如下：",
                    bg=T.SURFACE, fg=T.WARN, font=self._font(9, bold=True),
                    anchor="w", compound="left")
                review_head.pack(anchor="w", padx=pad, pady=(4, 0))
                self._inline_icon(review_head, "warning", T.WARN)
                for line in format_review_lines(snap["review_books"]):
                    is_head = not line.startswith("    ")
                    tk.Label(body, text=line, bg=T.SURFACE,
                             fg=T.INK if is_head else T.INK_SOFT,
                             font=self._font(9, bold=True) if is_head else self._font(8),
                             anchor="w", justify="left",
                             wraplength=470).pack(anchor="w", padx=pad,
                                                  pady=(2, 0) if is_head else (0, 0))

        # 当日各云引擎额度（额度敏感用户决定下一批切哪个引擎的依据）
        if getattr(self, "_quota_line", None):
            q_text, q_level = self._quota_line
            tk.Label(body, text=q_text, bg=T.SURFACE,
                     fg=MINERU_QUOTA_COLORS.get(q_level, T.MUTED),
                     font=self._font(9), anchor="w", justify="left",
                     wraplength=470).pack(anchor="w", padx=pad, pady=(6, 0))

        if failed:
            err_n = sum(1 for _n, s in snap["failed"] if s == "error")
            skip_n = len(failed) - err_n
            tk.Frame(body, bg=T.LINE, height=1).pack(fill="x", padx=pad, pady=(10, 8))
            fail_head = tk.Label(
                body, text=f" 未成功 {len(failed)} 本（失败 {err_n} · 跳过 {skip_n}）",
                bg=T.SURFACE, fg=T.DANGER, font=self._font(10, bold=True),
                anchor="w", compound="left")
            fail_head.pack(anchor="w", padx=pad)
            self._inline_icon(fail_head, "error", T.DANGER)
            # 失败原因直接列在这里：用户不必再翻日志区去找（坑点 52）
            for line in format_failed_lines(snap["failed"],
                                            snap.get("reasons") or {}):
                is_head = not line.startswith(" ")
                tk.Label(body, text=line, bg=T.SURFACE,
                         fg=T.INK if is_head else T.INK_SOFT,
                         font=self._font(9, bold=True) if is_head else self._font(8),
                         anchor="w", justify="left",
                         wraplength=470).pack(anchor="w", padx=pad,
                                              pady=(2, 0) if is_head else (0, 0))

        btns = tk.Frame(w, bg=T.SURFACE)
        btns.pack(fill="x", padx=pad, pady=(12, 14))
        if all_paths:
            # 「重新入队」只把书带回清单：已完成的书复用已有结果直接跳过，不会
            # 重跑。旧文案叫「重新处理」，点了之后一本都没动——纯误导。
            tk.Label(
                btns,
                text="「重新入队」不会重跑：已完成的书复用已有结果、直接跳过；"
                     "要重跑先在「文本识别」下勾「已有结果也重新识别」。",
                bg=T.SURFACE, fg=T.MUTED, font=self._font(8),
                anchor="w", justify="left", wraplength=470,
            ).pack(fill="x", pady=(0, 8))
        row = tk.Frame(btns, bg=T.SURFACE)
        row.pack(fill="x")
        if all_paths:
            self._btn(row, "重新入队",
                      lambda: self._close_and_retry(w, all_paths), "accent",
                      icon="refresh").pack(side="left")
        if failed:
            self._btn(row, f"重试未成功 {len(failed)} 本",
                      lambda: self._close_and_retry(
                          w, [snap["paths"][n] for n in failed]),
                      "danger", icon="sync").pack(side="left", padx=(6, 0))
        out = self.output_var.get()
        if os.path.isdir(out):
            self._btn(row, "打开输出目录", lambda: os.startfile(out), "ghost",
                      icon="folder-open").pack(side="right")
        self._btn(row, "关闭", w.destroy, "ghost", icon="close").pack(side="right", padx=(0, 6))

        # 视口高度：内容再长也只占屏幕 80%，其余靠滚动条/滚轮；短内容不撑高。
        w.update_idletasks()
        content_h = body.winfo_reqheight()
        max_h = max(320, min(760, int(self.root.winfo_screenheight() * 0.8)))
        canvas.configure(height=min(max(content_h, 240), max_h))
        w.update_idletasks()

        # 居中于主窗口
        x = self.root.winfo_rootx() + (self.root.winfo_width() - w.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - w.winfo_reqheight()) // 3
        w.geometry(f"+{max(x, 0)}+{max(y, 0)}")

        # 弹到前台：主窗口最小化/位于其它窗口后面时，Toplevel 未必显示在最上层，
        # 结算页很可能被挡住——lift + 短时 topmost 保证用户看到完成结果。
        w.lift()
        w.focus_force()
        try:
            w.attributes("-topmost", True)
        except Exception:
            pass

        def _clear_topmost():
            try:
                w.attributes("-topmost", False)
            except Exception:
                pass
        w.after(400, _clear_topmost)

    def _close_and_retry(self, w, paths):
        w.destroy()
        self._retry_paths(paths)

    def _refresh_quota_line(self):
        """读当日各云引擎用量 → 额度行缓存（结算页 / 批次完成面板共用）。

        db 不存在（还没跑过批）置 None 行隐藏；查询异常给出错误文案不静默。
        主线程调用（start/_finish/弹结算页都是），单条聚合查询开销可忽略。
        """
        if Database is None:
            self._quota_line = None
            return
        out = self.output_var.get() or os.path.abspath("output")
        db_path = os.path.join(out, "batch_ocr.db")
        if not os.path.isfile(db_path):
            self._quota_line = None
            return
        try:
            db = Database(db_path)
            try:
                self._quota_line = cloud_quota_text(db.get_cloud_daily_usage())
            finally:
                db.close()
        except Exception as e:
            self._quota_line = (f"云引擎额度读取失败：{e}", "warn")

    def _refresh_result_panel(self):
        """右栏「批次完成结果」面板：计数/交付判定/复核明细/未成功/剩余额度。

        主线程调用（_recount_task_header 尾部 / _handle_event 经 after 调度）。
        运行中即实时呈现；上批快照只影响状态行文案，明细永远跟 live 任务
        清单走——结算页定格历史，这里一览当前批次。
        """
        if not hasattr(self, "result_status_var"):
            return
        if self.running:
            self.result_status_var.set("处理中…")
            self._inline_icon(self.result_status_icon, "sync", T.MUTED)
        else:
            snap = getattr(self, "_last_settlement", None)
            self.result_status_var.set(
                f"上批完成 {snap['time']}" if snap else "尚未开始")
            self._inline_icon(self.result_status_icon,
                              "check-circle" if snap else None, T.SUCCESS)
        done, err, skip, remain = task_breakdown(
            v["status"] for v in self._task_items.values())
        self.result_counts_var.set(
            f"已完成 {done} · 失败 {err} · 跳过 {skip} · 剩余 {remain}")
        st = getattr(self, "_v2_stats", None)
        if st and st["books"]:
            tier_parts = tier_summary_parts(st)
            extra = f"\n内容质量：{' · '.join(tier_parts)}" if tier_parts else ""
            self.result_delivery_var.set(
                f" 可交付 {st['pass']} 本 · 需复核 {st['review']} 本\n"
                f"结构恢复：{st['calls']} 次调用 · 命中缓存 {st['cache_hits']} 本"
                f" · 降级 {st['degraded']} 本" + extra)
            d_color = "#2e7d32" if not st["review"] else "#9a6700"
            self.result_delivery_label.configure(fg=d_color)
            self._inline_icon(self.result_delivery_label, "check-circle", d_color)
        else:
            self.result_delivery_var.set("")
            self._inline_icon(self.result_delivery_label, None)
        judge_text = judge_summary_text(st)
        judge_low = bool(((st or {}).get("judge") or {}).get("low"))
        self.result_judge_var.set(("  " + judge_text) if judge_text else "")
        self.result_judge_label.configure(fg=T.WARN if judge_low else T.INK_SOFT)
        self._inline_icon(self.result_judge_label,
                          "warning" if judge_low else None, T.WARN)
        review = getattr(self, "_review_books", None) or []
        self.result_review_var.set(
            (" " + "\n".join(format_review_lines(review))) if review else "")
        self._inline_icon(self.result_review_label, "warning" if review else None, T.WARN)
        failed = [n for n in self._task_order
                  if self._task_items[n]["status"] in ("error", "skipped")]
        if failed:
            err_n = sum(1 for n in failed
                        if self._task_items[n]["status"] == "error")
            lines = [f" 未成功 {len(failed)} 本"
                     f"（失败 {err_n} · 跳过 {len(failed) - err_n}）"]
            lines.extend(f"  · {n[:46]}" for n in failed[:6])
            if len(failed) > 6:
                lines.append(f"  …共 {len(failed)} 本")
            self.result_failed_var.set("\n".join(lines))
            self._inline_icon(self.result_failed_label, "error", T.DANGER)
        else:
            self.result_failed_var.set("")
            self._inline_icon(self.result_failed_label, None)
        q = getattr(self, "_quota_line", None)
        if q:
            self.result_quota_var.set(q[0])
            self.result_quota_label.configure(
                fg=MINERU_QUOTA_COLORS.get(q[1], T.MUTED))
        else:
            self.result_quota_var.set("")

    def _append_log(self, text, tag=None):
        def do():
            runs = None
            if UI_ICONS is not None and self._log_icon_tag:
                runs = UI_ICONS.split_emoji(text)
                if len(runs) == 1 and not runs[0][1]:
                    runs = None      # 无 emoji：走普通插入，零额外开销
            if runs is None:
                if tag: self.log.insert(tk.END, text, tag)
                else: self.log.insert(tk.END, text)
            else:
                for seg, is_icon in runs:
                    tags = tuple(t for t in
                                 (tag, self._log_icon_tag if is_icon else None) if t)
                    if tags:
                        self.log.insert(tk.END, seg, tags)
                    else:
                        self.log.insert(tk.END, seg)
            if self.auto_scroll.get():
                self.log.see(tk.END)
        self.root.after(0, do)

    def _render_log_line(self, line):
        """将子进程输出行解析为结构化日志显示。"""
        # [EVENT] JSON → v2 质量事件（F1 协议：llm_degraded / recognition_incomplete / book_done）
        if "[EVENT]" in line:
            m = re.match(r'\[EVENT\]\s+(\{.+\})', line)
            if m:
                try:
                    self._handle_event(json.loads(m.group(1)))
                except json.JSONDecodeError:
                    self._append_log(line)
            return

        # [STATUS] JSON → 已由 _parse_status 处理，输出结构化摘要
        if "[STATUS]" in line:
            m = re.match(r'\[STATUS\]\s+(\{.+\})', line)
            if m:
                try:
                    data = json.loads(m.group(1))
                    self._render_status_log(data)
                except json.JSONDecodeError:
                    self._append_log(line)
            return

        # WARNING 行（适配器告警：空响应、网络错误、降级等）
        if "[WARNING]" in line or "WARNING" in line:
            # 提取核心信息，去掉时间戳和logger前缀
            msg = _strip_log_prefix(line)
            if not msg:
                msg = line.rstrip()
            self._note_failure_reason(msg)
            self._append_log(f"  ⚠ {msg}\n", "warning")
            return

        # ERROR / FATAL
        if "[ERROR]" in line or "FATAL" in line or "❌" in line:
            msg = _strip_log_prefix(line) or line.rstrip()
            self._note_failure_reason(msg)
            self._append_log(f"  ✖ {msg}\n", "error")
            return

        # 引擎初始化/配置信息
        if any(k in line for k in ("主引擎", "兜底", "fallback", "模型配置", "RapidOCR")):
            self._append_log(f"  {line.rstrip()}\n", "engine")
            return

        # 文件级操作（开始/完成/跳过）
        if "[SKIP]" in line:
            self._append_log(f"  ⏭ {line.strip().replace('[SKIP] ', '')}\n", "dim")
            return
        if line.strip().startswith("[OK]") or "找到" in line:
            self._append_log(f"  {line.rstrip()}\n", "info")
            return

        # 成功/完成
        if "✅" in line or "处理完成" in line or "成功" in line:
            self._append_log(f"  {line.rstrip()}\n", "success")
            return

        # 失败
        if "失败" in line or "[X]" in line:
            self._append_log(f"  {line.rstrip()}\n", "error")
            return

        # 资源消耗报告（含当日 MinerU 额度行：开始前 [额度] + 完成后汇总）
        if ("资源消耗" in line or "次调用" in line or "总计耗时" in line
                or "今日 MinerU" in line):
            self._append_log(f"  {line.rstrip()}\n", "progress")
            return

        # 分隔线/标题
        if line.strip().startswith("===") or line.strip().startswith("──"):
            self._append_log(line.rstrip() + "\n", "dim")
            return

        # 默认：原样输出
        if line.strip():
            self._append_log(line if line.endswith("\n") else line + "\n")

    def _render_status_log(self, data):
        """将 [STATUS] JSON 渲染为可读的结构化日志行。"""
        stage = data.get("stage", "")
        filename = data.get("file", "")
        pages = data.get("pages", "")
        engine = data.get("engine", "")
        err_count = data.get("err")
        batch = data.get("batch", "")
        scan = data.get("scan", "")
        dpi = data.get("dpi")

        # 更新当前上下文（供等待消息使用）
        if filename:
            self._current_file = filename
        if pages:
            self._current_page = pages

        # ── 文件开始 ──
        if stage == "开始":
            self._append_log(f"\n{'─'*50}\n", "dim")
            batch_info = f" [{batch}]" if batch else ""
            self._append_log(f"📄 {filename}{batch_info}\n", "file")
            return

        # ── 预检 ──
        if stage == "预检":
            scan_names = {
                "scanned_or_image_pdf": "扫描件/图片PDF",
                "text_pdf": "文字型PDF",
                "empty_pdf": "空PDF",
            }
            scan_text = scan_names.get(scan, scan)
            ratio = data.get("text_ratio")
            ratio_text = f" · 文本{ratio:.0%}" if isinstance(ratio, (int, float)) else ""
            dpi_text = f" · {dpi}dpi" if dpi else ""
            self._append_log(
                f"  🔎 预检: {scan_text}{ratio_text}{dpi_text}\n", "progress")
            return

        # ── 文本识别进度 ──
        if stage == "文本识别":
            eng_names = {
                "mineru": "MinerU 云端（文档级主引擎）", "mineru-ocr":
                "MinerU 云端（文档级主引擎）",
                "xiaomi": "小米本地视觉", "xiaomi-ocr": "小米本地视觉",
                "paddleocr": "PaddleOCR中层", "paddleocr-vl": "PaddleOCR中层",
                "rapid": "RapidOCR兜底",
                "rapid-ocr": "RapidOCR兜底",
                "pdf_text": "PDF文本提取",
                # 云引擎：状态行必须显示自己的名字，否则任务会被标成 MinerU
                "xf-ocr": "讯飞 MaaS（逐页）",
                # 自动分发卡：真实落库名是它选中的引擎，这里只在状态行显示编排层
                "auto": "自动分发（云端主导）", "auto-ocr": "自动分发（云端主导）",
                # GLM-OCR 已退役（额度耗尽）；保留键仅用于历史记录展示
                "glm": "GLM云端（已退役）", "glm-ocr": "GLM云端（已退役）",
            }
            eng_text = eng_names.get(engine, engine)
            err_text = f" · ⚠{err_count}错" if err_count else ""
            # 文档级引擎上传 PDF 原件、不过本机渲染，显示 DPI 是假信息
            # （gui 别处对 mineru-ocr 已标「不适用」，这里要一致）
            doc_level = engine in ("mineru", "mineru-ocr", "auto", "auto-ocr")
            dpi_text = "" if doc_level else (f" · {dpi}dpi" if dpi else "")
            sec = data.get("page_sec")
            sec_text = f" · {sec}s" if sec else ""
            self._append_log(
                f"  📖 {pages} 页 · {eng_text}{sec_text}{err_text}{dpi_text}\n", "progress")
            return

        # ── 文档生成 ──
        if stage == "文档生成":
            step = data.get("step", "")
            self._append_log(f"  📦 生成: {step or pages}\n", "progress")
            return

        # ── 完成 ──
        if stage == "完成":
            elapsed = data.get("elapsed", "")
            self._append_log(f"  ✔ 完成 {filename} · {elapsed}\n", "success")
            return

        # ── 跳过 ──
        if stage == "跳过":
            reason = data.get("reason", "")
            self._append_log(f"  ⏭ 跳过: {filename} {reason}\n", "dim")
            return

        # ── 暂停/继续 ──
        if stage in ("暂停中", "暂停", "继续"):
            text = {"暂停中": "收到暂停请求，等待当前书完成（不打断在传的块）",
                    "暂停": "已暂停：当前书已完成，未开始新书",
                    "继续": "已继续：从未完成的书接着跑，已完成的不重传"}[stage]
            tag = "warning" if stage != "继续" else "info"
            self._append_log(f"  ⏸ {text}\n", tag)
            return

        # ── 其他未知stage ──
        parts = [f"  [{stage}]"]
        if filename:
            parts.append(filename)
        if pages:
            parts.append(pages)
        self._append_log(" ".join(parts) + "\n", "dim")

    # ═══════════════════════════════════════════════════════
    #  历史
    # ═══════════════════════════════════════════════════════

    def _load_history(self):
        if os.path.exists(HISTORY_FILE):
            try:
                with open(HISTORY_FILE, "r", encoding="utf-8") as f: return json.load(f)
            except Exception: pass
        return []

    HISTORY_RETAIN_DAYS = 7
    HISTORY_MAX_KEEP = 20

    def _prune_old_history(self):
        if not self.history: return
        try:
            cutoff = time.time() - self.HISTORY_RETAIN_DAYS * 86400
            kept = []
            for e in self.history:
                t = e.get("time", "")
                try:
                    ts = time.mktime(time.strptime(t, "%Y-%m-%d %H:%M:%S"))
                except Exception:
                    kept.append(e); continue
                if ts >= cutoff:
                    kept.append(e)
            if not kept and self.history:
                kept = [self.history[-1]]
            if len(kept) != len(self.history):
                self.history = kept[-self.HISTORY_MAX_KEEP:]
                self._save_history()
        except Exception:
            pass

    def _save_history(self):
        try:
            payload = json.dumps(
                self.history[-self.HISTORY_MAX_KEEP:], ensure_ascii=False, indent=2
            )
            atomic_write_text(HISTORY_FILE, payload)
        except Exception:
            logger.warning("保存历史记录失败", exc_info=True)

    @staticmethod
    def _entry_stages(entry):
        """历史条目 → 本次环节列表。兼容 2026-10-11 之前只存 mode 的旧记录：
        旧记录没有环节明细，一律还原成默认全流程，绝不还原成「一个都没勾」
        ——那会让「重新入队」一点就报「请至少选择一个环节」。"""
        st = entry.get("stages")
        if isinstance(st, list) and st:
            return list(st)
        return ["recognize", "output"]

    @staticmethod
    def _stages_label(stages):
        names = {"recognize": "识别", "output": "生成"}
        return " + ".join(names.get(s, s) for s in stages)

    def _add_history(self, status, stages=None):
        self.history.append({
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "input": self.input_var.get(), "output": self.output_var.get(),
            "stages": list(stages or []), "pages": 0, "status": status})
        self._save_history()
        self.root.after(0, self._history_refresh)

    def _history_refresh(self):
        if not hasattr(self, "history_tree"): return
        self.history_tree.delete(*self.history_tree.get_children())
        for e in reversed(self.history[-self.HISTORY_MAX_KEEP:]):
            self.history_tree.insert("", "end", values=(
                e.get("time", ""), os.path.basename(e.get("input", "")),
                self._stages_label(self._entry_stages(e)),
                e.get("pages", ""), e.get("status", "")))

    def _history_rerun(self):
        sel = self.history_tree.selection()
        if not sel: return messagebox.showinfo("提示", "请先选择一条历史记录")
        e = list(reversed(self.history[-self.HISTORY_MAX_KEEP:]))[self.history_tree.index(sel[0])]
        self.input_var.set(e.get("input", "")); self.output_var.set(e.get("output", ""))
        self._refresh_file_list()
        st = self._entry_stages(e)
        self.recognize_var.set("recognize" in st)
        self.output_var_stage.set("output" in st)
        # 程序化改勾选不会触发 Checkbutton 的 command，重跑区得手动刷一遍，
        # 否则置灰状态与效果预告还停在上一条历史的组合上。
        self._refresh_rerun_state()
        self.notebook.select(0)

    def _history_clear(self):
        if messagebox.askyesno("确认", "确定清空所有历史记录？"):
            self.history = []; self._save_history(); self._history_refresh()

    # ── 处理历史台账（每本书一行，只读 DB + 旧 JSON 兼容）──────────
    def _ledger_db_path(self):
        out = (self.output_var.get() or os.path.abspath("output")).strip()
        return os.path.join(out, "batch_ocr.db")

    def _ledger_output_root(self):
        return os.path.dirname(self._ledger_db_path())

    def _ledger_index_path(self):
        return os.path.join(self._ledger_output_root(), ".output-ownership", "index.json")

    def _ledger_load(self):
        """后台只读查库，结果回主线程渲染；不阻塞界面。"""
        if not hasattr(self, "ledger_tree"):
            return
        status = (self.ledger_status_var.get() if hasattr(self, "ledger_status_var")
                  else "全部")
        query = (self.ledger_query_var.get() if hasattr(self, "ledger_query_var")
                 else "")
        page = getattr(self, "_ledger_page", 1)
        # tkinter 变量与可变列表只在主线程取快照，worker 线程不碰控件/共享状态
        db_path = self._ledger_db_path()
        legacy_entries = (list(reversed(self.history or []))
                          if status == "旧批次" else None)
        # 请求序号：只渲染最后一次请求的结果，避免慢查询回填覆盖新筛选
        self._ledger_seq = getattr(self, "_ledger_seq", 0) + 1
        seq = self._ledger_seq
        self._ledger_set_state("loading")
        # 结果经 queue 回主线程轮询：构造函数里起的线程可能在 mainloop 启动前
        # 就完成，直接 root.after 会撞 "main thread is not in main loop"，
        # 让历史页永远停在 loading。
        result_q = queue.Queue()

        def work():
            try:
                if legacy_entries is not None:
                    all_rows = history_legacy_rows(legacy_entries)
                    rows = history_filter(all_rows, query, "旧批次")
                    matched, total_all = len(rows), len(all_rows)
                    page_rows, total_pages = history_page(rows, page)
                else:
                    page_rows, matched, total_all = history_read_ledger(
                        db_path, query=query, status=status, page=page)
                    total_pages = max(
                        1, (matched + HISTORY_PAGE_SIZE - 1) // HISTORY_PAGE_SIZE)
                # 钳制页码：越过末页时不能显示 9/8 或继续累积。
                # 注意用新名字 eff_page——在闭包里重新给 page 赋值会把它变成局部变量，
                # 前面的 page=page 立即 UnboundLocalError。
                eff_page = max(1, min(int(page or 1), total_pages))
                result_q.put((page_rows, matched, total_all, total_pages, eff_page, None))
            except Exception as exc:
                result_q.put(([], 0, 0, 1, 1, str(exc)))

        def poll():
            if seq != getattr(self, "_ledger_seq", 0):
                return
            try:
                result = result_q.get_nowait()
            except queue.Empty:
                self.root.after(30, poll)
                return
            self._ledger_render(*result)

        threading.Thread(target=work, daemon=True).start()
        self.root.after(0, poll)

    def _ledger_set_state(self, state):
        """四态提示：loading / empty / filtered-empty / error。"""
        if not hasattr(self, "ledger_hint_var"):
            return
        hints = {
            "loading": "正在读取台账…",
            "empty": "还没有处理记录",
            "filtered-empty": "没有匹配的书，试试清空搜索或切换筛选",
            "error": "读取台账失败，请检查输出目录与文件权限",
        }
        self.ledger_hint_var.set(hints.get(state, ""))

    def _ledger_render(self, rows, matched, total_all, total_pages, page, error):
        if not hasattr(self, "ledger_tree"):
            return
        self.ledger_tree.delete(*self.ledger_tree.get_children())
        self._ledger_rows = rows or []
        self._ledger_page = page
        if error:
            self._ledger_set_state("error")
            self.ledger_hint_var.set(f"读取台账失败：{error}")
        elif not rows:
            filtering = (self.ledger_query_var.get().strip()
                         or self.ledger_status_var.get() != "全部")
            self._ledger_set_state("filtered-empty" if total_all and filtering else "empty")
        else:
            self.ledger_hint_var.set("")
            for r in rows:
                tag = "fail" if r.get("status") == "error" else (
                    "done" if r.get("status") == "done" else "pending")
                self.ledger_tree.insert("", "end", values=(
                    r["title"], r["source_dir"],
                    _history_state_label(r["recognize_state"]),
                    _history_state_label(r["output_state"]),
                    r["pages"], r["batch"], r["time"], r["reason"],
                ), tags=(tag,))
        self.ledger_count_var.set(f"命中 {matched} / 共 {total_all}")
        self.ledger_page_var.set(f"{page} / {total_pages}")
        self._ledger_show_detail(None)

    def _ledger_on_search(self, *_):
        """搜索框防抖：250ms 后从第 1 页重查。"""
        if getattr(self, "_ledger_search_job", None):
            self.root.after_cancel(self._ledger_search_job)
        self._ledger_search_job = self.root.after(250, self._ledger_reset_page)

    def _ledger_reset_page(self):
        self._ledger_page = 1
        self._ledger_search_job = None
        self._ledger_load()

    def _ledger_turn(self, delta):
        self._ledger_page = max(1, (getattr(self, "_ledger_page", 1) or 1) + delta)
        self._ledger_load()

    def _ledger_show_detail(self, _event=None):
        if not hasattr(self, "ledger_detail_var"):
            return
        sel = self.ledger_tree.selection()
        if not sel:
            self.ledger_detail_var.set("选中一行查看来源路径、输出与日志")
            self.ledger_logs_var.set("")
            return
        idx = self.ledger_tree.index(sel[0])
        rows = getattr(self, "_ledger_rows", [])
        if idx >= len(rows):
            return
        row = rows[idx]
        lines = [f"来源：{row.get('source_path') or '—'}"]
        if row.get("status") == "旧批次":
            lines.append("类型：旧批次记录（只读，来自 .gui_history.json）")
            self.ledger_logs_var.set("")   # 别把上一条 DB 行的日志残留过来
        else:
            info = history_output_info(
                self._ledger_index_path(), row.get("source_path") or "")
            if info["warning"]:
                lines.append(f"输出：{info['warning']}")
            else:
                lines.append(f"输出：{info['output_name'] or '—'} "
                             f"[{', '.join(info['formats']) or '无'}]")
            try:
                logs = history_read_logs(self._ledger_db_path(), row["file_id"])
                self.ledger_logs_var.set("\n".join(
                    f"[{l['created_at']}] {l['level']} {l['message']}" for l in logs))
            except Exception as exc:
                self.ledger_logs_var.set(f"日志读取失败：{exc}")
        self.ledger_detail_var.set("\n".join(lines))

    def _ledger_selected_row(self):
        """当前选中行 → 台账行 dict；未选中/索引越界返回 None。"""
        sel = self.ledger_tree.selection()
        if not sel:
            return None
        idx = self.ledger_tree.index(sel[0])
        rows = getattr(self, "_ledger_rows", [])
        return rows[idx] if idx < len(rows) else None

    def _ledger_open_output(self):
        row = self._ledger_selected_row()
        if not row:
            return messagebox.showinfo("提示", "请先选择一本书")
        info = history_output_info(
            self._ledger_index_path(), row.get("source_path") or "")
        if info["warning"] or not info["output_name"]:
            return messagebox.showinfo(
                "打开输出目录", info["warning"] or "该书的产出索引不可用")
        candidates = history_output_paths(
            self._ledger_output_root(), info["output_name"], info["formats"])
        target = next((p for p in candidates if os.path.isfile(p)), None)
        if not target:
            return messagebox.showinfo("打开输出目录", "未找到该书的产出文件")
        try:
            os.startfile(os.path.dirname(target))
        except Exception as exc:
            messagebox.showerror("打开失败", str(exc))

    def _ledger_copy_path(self):
        row = self._ledger_selected_row()
        if not row:
            return messagebox.showinfo("提示", "请先选择一本书")
        self.root.clipboard_clear()
        self.root.clipboard_append(row.get("source_path") or "")
        self.ledger_detail_var.set("已复制来源路径到剪贴板")

    def _ledger_view_logs(self):
        """独立日志窗：按 file_id 只读查 logs，最近 50 条。"""
        row = self._ledger_selected_row()
        if not row:
            return messagebox.showinfo("提示", "请先选择一本书")
        if row.get("status") == "旧批次":
            return messagebox.showinfo("查看日志", "旧批次记录没有日志")
        try:
            logs = history_read_logs(self._ledger_db_path(), row["file_id"], limit=50)
        except Exception as exc:
            return messagebox.showerror("查看日志", f"日志读取失败：{exc}")
        win = tk.Toplevel(self.root)
        win.title(f"日志 · {row.get('title') or ''}")
        win.configure(bg=T.SURFACE)
        win.transient(self.root)
        box = scrolledtext.ScrolledText(
            win, width=90, height=20, bg=T.SURFACE_2, fg=T.INK, relief="flat",
            font=self._font(9), wrap="word")
        box.pack(fill="both", expand=True, padx=12, pady=(12, 6))
        box.insert("end", "\n".join(
            f"[{l['created_at']}] {l['level']} {l['message']}" for l in logs)
            or "（无日志）")
        box.configure(state="disabled")
        self._btn(win, "关闭", win.destroy, "ghost").pack(anchor="e", padx=12, pady=(0, 12))

    def _ledger_export(self):
        """导出当前搜索/筛选命中的全部台账行（不限本页 50 条）到 CSV。"""
        if getattr(self, "_ledger_export_busy", False):
            self._update_status("正在导出历史清单，请稍候")
            return
        status = self.ledger_status_var.get()
        query = self.ledger_query_var.get()
        path = filedialog.asksaveasfilename(
            parent=self.root, title="导出处理历史 CSV", defaultextension=".csv",
            initialfile=f"books_export_{time.strftime('%Y%m%d_%H%M%S')}.csv",
            filetypes=(("CSV 文件", "*.csv"), ("所有文件", "*.*")))
        if not path:
            return
        self._ledger_export_busy = True
        db_path = self._ledger_db_path()
        output_root = self._ledger_output_root()
        index_path = self._ledger_index_path()
        legacy_entries = (list(reversed(self.history or []))
                          if status == "旧批次" else None)

        def work():
            try:
                if legacy_entries is not None:
                    rows = history_filter(
                        history_legacy_rows(legacy_entries), query, "旧批次")
                else:
                    rows = history_read_export_rows(
                        db_path, query=query, status=status)
                records = [history_export_row(r, output_root, index_path) for r in rows]
                with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                    fh.write(history_export_csv_text(records))
                self.root.after(
                    0, lambda: self._ledger_export_done(path, len(records), None))
            except Exception as exc:
                logger.exception("导出历史台账失败")
                self.root.after(0, lambda err=exc: self._ledger_export_done(path, 0, err))

        threading.Thread(target=work, daemon=True).start()

    def _ledger_export_done(self, path, count, error):
        self._ledger_export_busy = False
        if error:
            messagebox.showerror("导出失败", f"写入 CSV 失败：{error}", parent=self.root)
            self.ledger_hint_var.set(f"导出失败：{error}")
            return
        self._update_status(f"已导出 {count} 行 → {path}")
        messagebox.showinfo(
            "导出完成",
            f"已导出 {count} 行：\n{path}" if count else "没有匹配的书，已导出空清单",
            parent=self.root)

    # ── 工具：项目体检 / 全书检索（只读，后台线程不阻塞界面）──
    def _run_health_check(self):
        """跑只读体检（scripts/health_report.py），完成后给结论并可打开报告。"""
        if is_frozen():
            messagebox.showinfo(
                "项目体检", "打包版不含源码体检脚本；请在源码目录运行 scripts/health_report.py")
            return
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "scripts", "health_report.py")
        if not os.path.exists(script):
            messagebox.showerror("项目体检", f"找不到体检脚本：\n{script}")
            return
        self.btn_health.configure(state="disabled")

        def work():
            try:
                proc = subprocess.run(
                    [sys.executable, script], capture_output=True, text=True,
                    timeout=180, encoding="utf-8", errors="replace")
                report = ""
                for line in reversed((proc.stdout or "").splitlines()):
                    if "报告已写入" in line:
                        report = line.split("：", 1)[-1].strip()
                        break
                self.root.after(0, lambda: self._show_health_result(
                    proc.returncode, report, (proc.stderr or "").strip()))
            except Exception as exc:   # 体检自身失败不能连坐界面
                self.root.after(0, lambda err=exc: (
                    self.btn_health.configure(state="normal"),
                    messagebox.showerror("项目体检", f"运行失败：\n{err}")))

        threading.Thread(target=work, daemon=True).start()

    def _show_health_result(self, code, report, stderr):
        self.btn_health.configure(state="normal")
        summary = ""
        if report and os.path.exists(report):
            try:
                with open(report, encoding="utf-8") as fh:
                    for line in fh:
                        if line.startswith("- 结论"):
                            summary = line.split("：", 1)[-1].strip()
                            break
            except OSError:
                pass
        text = summary or ("体检完成" if code == 0 else "体检发现问题")
        if stderr:
            text += f"\n\n错误输出：\n{stderr[:400]}"
        if report and os.path.exists(report):
            if messagebox.askyesno("项目体检", f"{text}\n\n是否打开报告看修复建议？"):
                try:
                    os.startfile(report)
                except Exception as exc:
                    messagebox.showerror("打开失败", str(exc))
        else:
            messagebox.showinfo("项目体检", text)

    def _ask_search(self):
        kw = simpledialog.askstring(
            "全书检索", "关键词（≥3 字走索引，2 字自动短词回退）：", parent=self.root)
        if not kw or not kw.strip():
            return
        kw = kw.strip()
        out_dir = self.output_var.get() or os.path.abspath("output")
        self.btn_search.configure(state="disabled")

        def work():
            try:
                from scripts.search_books import search
                hits = search(Path(out_dir), kw, limit=30)
                self.root.after(0, lambda: self._show_search_results(kw, hits, out_dir))
            except Exception as exc:
                self.root.after(0, lambda err=exc: (
                    self.btn_search.configure(state="normal"),
                    messagebox.showerror("全书检索", f"检索失败：\n{err}")))

        threading.Thread(target=work, daemon=True).start()

    def _show_search_results(self, kw, hits, out_dir):
        self.btn_search.configure(state="normal")
        if not hits:
            if messagebox.askyesno(
                    "全书检索",
                    f"没有找到「{kw}」。\n\n若刚加过书，索引可能还没建——现在重建？"):
                self._reindex_search_async(out_dir)
            return
        w = tk.Toplevel(self.root)
        w.title(f"全书检索 · {kw}")
        w.configure(bg=T.SURFACE)
        w.transient(self.root)
        try:
            w.iconbitmap(WINDOW_ICON_FILE)
        except Exception:
            pass
        tk.Label(w, text=f"「{kw}」命中 {len(hits)} 段", bg=T.SURFACE, fg=T.INK,
                 font=self._font(11, bold=True), anchor="w").pack(
            fill="x", padx=14, pady=(12, 4))
        box = scrolledtext.ScrolledText(
            w, width=76, height=22, bg=T.SURFACE_2, fg=T.INK, relief="flat",
            font=self._font(9), wrap="word")
        box.pack(fill="both", expand=True, padx=14, pady=(0, 8))
        for hit in hits:
            box.insert("end", f"{hit['book']}\n  {hit['chapter']}\n  {hit['snippet']}\n\n")
        box.configure(state="disabled")
        self._btn(w, "关闭", w.destroy, "ghost").pack(anchor="e", padx=14, pady=(0, 12))

    def _reindex_search_async(self, out_dir):
        self.btn_search.configure(state="disabled")

        def work():
            try:
                from scripts.search_books import reindex
                books, segs = reindex(Path(out_dir))
                self.root.after(0, lambda: (
                    self.btn_search.configure(state="normal"),
                    messagebox.showinfo("全书检索",
                                        f"索引已重建：{books} 本 / {segs} 段")))
            except Exception as exc:
                self.root.after(0, lambda err=exc: (
                    self.btn_search.configure(state="normal"),
                    messagebox.showerror("全书检索", f"重建索引失败：\n{err}")))

        threading.Thread(target=work, daemon=True).start()

    # ── 从缓存重输出 ──
    def _open_cache_db(self):
        if not HAS_OUTPUT_LIBS:
            messagebox.showerror("错误", "Markdown 输出依赖未就绪，请检查项目环境")
            return None
        out = self.output_var.get() or os.path.abspath("output")
        db_path = os.path.join(out, "batch_ocr.db")
        if not os.path.exists(db_path):
            messagebox.showinfo("提示", f"未找到缓存数据库：\n{db_path}\n请先处理一次文件后再来重输出。")
            return None
        try:
            return Database(db_path)
        except Exception as e:
            messagebox.showerror("错误", f"打开缓存数据库失败：\n{e}")
            return None

    def _refresh_cache_tree(self):
        if not hasattr(self, "cache_tree"): return
        self.cache_tree.delete(*self.cache_tree.get_children())
        db = self._open_cache_db()
        if db is None:
            self.ro_status_var.set("无可用缓存")
            return
        try:
            try:
                files = db.list_done_files()
            except AttributeError:
                files = db._exec("SELECT * FROM files WHERE status='done' ORDER BY id DESC").fetchall()
                files = [dict(r) for r in files]
            if not files:
                self.ro_status_var.set("缓存中无已完成文件")
                return
            from core.output_identity import book_path, migrate_legacy_layout
            out_dir = self.output_var.get() or os.path.abspath("output")
            # 成品统一在 <out>/books/{markdown,txt,epub}/；旧布局先就地迁移（进程内只扫一次）
            migrate_legacy_layout(out_dir)
            for r in files:
                existing = []
                stem = r.get("filename", "")
                if book_path(out_dir, stem, "md").exists():
                    existing.append("md")
                if book_path(out_dir, stem, "txt").exists():
                    existing.append("txt")
                self.cache_tree.insert("", "end", iid=str(r["id"]), values=(
                    r.get("filename", "")[:60],
                    r.get("processed_pages", 0) or r.get("total_pages", 0),
                    r.get("updated_at", "")[:19] if r.get("updated_at") else "",
                    " ".join(existing) or "—"
                ))
            self.ro_status_var.set(f"共 {len(files)} 个文件")
        finally:
            try: db.close()
            except Exception: pass

    def _reoutput_from_cache(self):
        if not HAS_OUTPUT_LIBS:
            messagebox.showerror("错误", "输出依赖未就绪")
            return
        if self.running:
            messagebox.showwarning("提示", "正在处理中，无法同时重输出")
            return
        sel = self.cache_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在上方列表勾选要重输出的文件")
            return

        # 重输出格式：按勾选构建，至少保一种
        formats = set()
        if self.ro_md_var.get():
            formats.add("md")
        if self.ro_txt_var.get():
            formats.add("txt")
        if not formats:
            formats.add("md")
            self.ro_md_var.set(True)

        fids = [int(s) for s in sel]
        out_dir = self.output_var.get() or os.path.abspath("output")

        self.btn_reoutput.config(state="disabled")
        self.ro_status_var.set(f"正在重输出 {len(fids)} 个文件 ...")

        def _run():
            db = None
            try:
                db = Database(os.path.join(out_dir, "batch_ocr.db"))
                total_ok, total_fail, total_files = 0, 0, len(fids)
                for i, fid in enumerate(fids, 1):
                    f_row = db.get_file_by_id(fid) if hasattr(db, "get_file_by_id") else None
                    if f_row is None:
                        f_row = dict(db._exec("SELECT * FROM files WHERE id=?", (fid,)).fetchone())
                    filename = f_row.get("filename", "") or f"file_{fid}"
                    filepath = f_row.get("path", "")
                    self.root.after(0, lambda fn=filename, ii=i: self.ro_status_var.set(
                        f"({ii}/{total_files}) 正在生成：{fn}"))

                    ok, msg = self._reoutput_one(db, fid, filepath, filename,
                                                  out_dir, formats)
                    if ok: total_ok += 1
                    else:  total_fail += 1
                    self._append_log(f"[重输出] {filename}: {msg}\n",
                                     "success" if ok else "error")

                self.root.after(0, lambda: self.ro_status_var.set(
                    f"完成：成功 {total_ok}，失败 {total_fail}"))
                self.root.after(0, lambda: messagebox.showinfo(
                    "完成", f"从缓存重输出完成\n成功：{total_ok}\n失败：{total_fail}\n输出目录：{out_dir}"))
            except Exception as e:
                self.root.after(0, lambda err=e: (
                    self.ro_status_var.set(f"失败：{err}"),
                    messagebox.showerror("错误", f"重输出失败：\n{err}")))
            finally:
                if db:
                    try: db.close()
                    except Exception: pass
                self.root.after(0, lambda: self.btn_reoutput.config(state="normal"))
                self.root.after(50, self._refresh_cache_tree)

        threading.Thread(target=_run, daemon=True).start()

    def _reoutput_one(self, db, fid, filepath, filename, out_dir, formats):
        from pathlib import Path

        dps = db.get_all_pages(fid) if hasattr(db, "get_all_pages") else db.get_done_pages(fid)
        if not dps:
            return False, "缓存中无 OCR 完成的页面，无法生成输出"

        stem = Path(filepath).stem if filepath else (filename or f"file_{fid}")

        # 半成品护栏：pending/error 页会被渲染成整本的 ⚠️ 块，而这条路径
        # 不检查文件整体状态（93 页没识别的书照样"重输出成功"并标
        # output=done，用户拿到一本缺九成的书还以为是完整的）。
        # 已完成的页不参与统计——只数没识别成的。
        try:
            _all = db.get_all_pages(fid) if hasattr(db, "get_all_pages") else dps
            _fr = db.get_file_by_id(fid) or {}
            _total = int(_fr.get("total_pages") or 0)
            _pending = sum(1 for p in _all if p.get("ocr_status") == "pending")
            _error = sum(1 for p in _all if p.get("ocr_status") == "error")
        except Exception:
            _all, _total = dps, 0
            _pending = _error = 0
        if _pending or _error:
            return False, (f"该书仍有 {_pending + _error} 页未识别完成"
                           f"（pending={_pending}, error={_error}），"
                           f"重输出会得到一本带 ⚠️ 缺页的书；请先重跑识别")
        # 漏页护栏：页记录缺行时管线只渲染「有的行」，成品静默少页
        if _total and len(_all) < _total:
            return False, (f"该书页记录不全（库里 {len(_all)} 页 / 应 {_total} 页），"
                           f"重输出会得到缺页书；请先重跑识别补齐页记录")

        want_md, want_txt = "md" in formats, "txt" in formats

        # v2 管线一次跑六阶段，md/txt 共享同一份结构切章结果——
        # 逐格式各跑一次 = LLM 结构恢复 ×format 次数（最多 3 轮×N 层/次）
        try:
            from core.generation.pipeline import GenerateOptions
            from core.output_identity import output_target
            selected = [fmt for fmt, wanted in (("md", want_md), ("txt", want_txt))
                        if wanted]
            source = filepath or str(Path(out_dir) / f"file_{fid}")
            with output_target(out_dir, source, stem) as target:
                result = target.generate(dps, selected,
                                         GenerateOptions(file_path=str(filepath or "")))

            # 假成品防线：无章可交时 render 只剩书名标题行——空壳拒绝落盘
            report = result.get("report") or {}
            if not (report.get("chapters") or []):
                db.mark_stage(fid, "output", "error")
                db.add_log(fid, "ERROR", "从缓存重输出拒绝：识别页无有效内容（全空白/被排除）")
                return False, "无有效内容（识别页全空白），未写出文件"

            generated = []
            if want_md:
                if result.get("md"):
                    generated.append("md")
            if want_txt:
                if result.get("txt"):
                    generated.append("txt")

            if not generated:
                db.mark_stage(fid, "output", "error")
                db.add_log(fid, "ERROR", "从缓存重输出失败：所有选中格式均未产出")
                return False, "无格式产出成功"
            db.mark_stage(fid, "output", "done")
            db.add_log(fid, "INFO", f"从缓存重输出: {', '.join(generated)}")
            return True, f"生成 {', '.join(generated)}"
        except Exception as e:
            db.mark_stage(fid, "output", "error")
            db.add_log(fid, "ERROR", f"从缓存重输出失败: {e}")
            return False, f"异常: {e}"


    def _build_history_tab(self):
        tab = self.tab_history
        tab.configure(bg=T.BG)
        tk.Label(
            tab, text="处理历史", bg=T.BG, fg=T.INK_SOFT, font=self._font(10, bold=True),
        ).pack(anchor="w", pady=(0, 1))
        self.ledger_count_var = tk.StringVar(value="命中 0 / 共 0")
        tk.Label(
            tab, textvariable=self.ledger_count_var, bg=T.BG, fg=T.MUTED,
            font=self._font(8),
        ).pack(anchor="w", pady=(0, 6))

        # 工具栏：搜索（防抖）+ 状态筛选 + 翻页，全部只读操作
        tb = tk.Frame(tab, bg=T.BG); tb.pack(fill="x", pady=(0, 6))
        self.ledger_query_var = tk.StringVar()
        self.ledger_query_var.trace_add("write", self._ledger_on_search)
        tk.Entry(tb, textvariable=self.ledger_query_var, width=26,
                 font=self._font(9)).pack(side="left", padx=(0, 6))
        self.ledger_status_var = tk.StringVar(value="全部")
        status_box = ttk.Combobox(
            tb, textvariable=self.ledger_status_var, state="readonly", width=9,
            values=("全部", "完成", "失败", "待处理", "旧批次"),
        )
        status_box.pack(side="left", padx=(0, 6))
        status_box.bind("<<ComboboxSelected>>", lambda _e: self._ledger_reset_page())
        self._btn(tb, "上一页", lambda: self._ledger_turn(-1), "ghost").pack(side="left", padx=2)
        self.ledger_page_var = tk.StringVar(value="1 / 1")
        tk.Label(tb, textvariable=self.ledger_page_var, bg=T.BG, fg=T.INK_SOFT,
                 font=self._font(9)).pack(side="left", padx=4)
        self._btn(tb, "下一页", lambda: self._ledger_turn(1), "ghost").pack(side="left", padx=2)
        self._btn(tb, "刷新", self._ledger_load, "ghost", icon="refresh").pack(side="left", padx=6)
        self._btn(tb, "导出 CSV", self._ledger_export, "ghost", icon="download").pack(
            side="left", padx=2)

        tree_wrap = tk.Frame(
            tab, bg=T.SURFACE, highlightthickness=1, highlightbackground=T.LINE, bd=0,
        )
        tree_wrap.pack(fill="both", expand=True)
        cols = ("title", "source_dir", "recognize", "output", "pages",
                "batch", "time", "reason")
        heads = ("书名", "来源目录", "识别", "生成", "页数", "批次", "时间", "失败原因")
        widths = (180, 100, 60, 60, 70, 90, 130, 180)
        self.ledger_tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", height=10)
        for key, head, width in zip(cols, heads, widths):
            self.ledger_tree.heading(key, text=head)
            self.ledger_tree.column(key, width=width)
        self.ledger_tree.tag_configure("done", foreground=T.SUCCESS)
        self.ledger_tree.tag_configure("fail", foreground=T.DANGER)
        self.ledger_tree.tag_configure("pending", foreground=T.MUTED)
        sb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.ledger_tree.yview)
        self.ledger_tree.configure(yscrollcommand=sb.set)
        self.ledger_tree.pack(side="left", fill="both", expand=True, padx=1, pady=1)
        sb.pack(side="right", fill="y")
        self.ledger_tree.bind("<<TreeviewSelect>>", self._ledger_show_detail)

        # 状态提示 + 详情面板（完整路径 / 输出 / 日志）+ 只读三件套
        self.ledger_hint_var = tk.StringVar(value="")
        tk.Label(tab, textvariable=self.ledger_hint_var, bg=T.BG, fg=T.WARN,
                 font=self._font(8), anchor="w").pack(fill="x", pady=(3, 0))
        detail = self._section(tab, "书籍详情", icon="list", pady=(6, 4))
        self.ledger_detail_var = tk.StringVar(value="选中一行查看来源路径、输出与日志")
        tk.Label(detail, textvariable=self.ledger_detail_var, bg=T.SURFACE, fg=T.INK,
                 font=self._font(8), justify="left", anchor="w", wraplength=720,
                 ).pack(fill="x", pady=(0, 4))
        self.ledger_logs_var = tk.StringVar(value="")
        tk.Label(detail, textvariable=self.ledger_logs_var, bg=T.SURFACE, fg=T.MUTED,
                 font=self._font(8), justify="left", anchor="w", wraplength=720,
                 ).pack(fill="x", pady=(0, 4))
        actions = tk.Frame(detail, bg=T.SURFACE); actions.pack(fill="x", pady=(0, 4))
        self._btn(actions, "打开输出目录", self._ledger_open_output, "ghost").pack(
            side="left", padx=(0, 4))
        self._btn(actions, "复制来源路径", self._ledger_copy_path, "ghost").pack(side="left", padx=4)
        self._btn(actions, "查看日志", self._ledger_view_logs, "ghost").pack(side="left", padx=4)
        self._ledger_page = 1
        self._ledger_load()

        body = self._section(tab, "从缓存重新输出", icon="refresh", pady=(14, 4))
        tk.Label(
            body,
            text="列出缓存中 OCR 已完成的文件，勾选后可秒级重生成 Markdown，无需再跑识别。",
            bg=T.SURFACE, fg=T.MUTED, font=self._font(8), anchor="w", justify="left",
            wraplength=720,
        ).pack(fill="x", pady=(0, 8))

        list_row = tk.Frame(body, bg=T.SURFACE); list_row.pack(fill="x", pady=2)
        cache_cols = ("fname", "pages", "done_at", "existing")
        self.cache_tree = ttk.Treeview(
            list_row, columns=cache_cols, show="headings", height=8, selectmode="extended",
        )
        self.cache_tree.heading("fname", text="文件名"); self.cache_tree.column("fname", width=320)
        self.cache_tree.heading("pages", text="页数"); self.cache_tree.column("pages", width=60)
        self.cache_tree.heading("done_at", text="完成时间"); self.cache_tree.column("done_at", width=140)
        self.cache_tree.heading("existing", text="已有输出"); self.cache_tree.column("existing", width=200)
        csb = ttk.Scrollbar(list_row, orient="vertical", command=self.cache_tree.yview)
        self.cache_tree.configure(yscrollcommand=csb.set)
        self.cache_tree.pack(side="left", fill="both", expand=True)
        csb.pack(side="right", fill="y")

        fmt_row = tk.Frame(body, bg=T.SURFACE); fmt_row.pack(fill="x", pady=(10, 4))
        tk.Label(fmt_row, text="格式", bg=T.SURFACE, fg=T.MUTED, font=self._font(9)).pack(
            side="left", padx=(0, 8)
        )
        self.ro_md_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            fmt_row, text="Markdown", variable=self.ro_md_var,
            bg=T.SURFACE, fg=T.INK, selectcolor=T.SURFACE, activebackground=T.SURFACE,
            font=self._font(9),
        ).pack(side="left")
        # 与主流程默认对齐：重输出默认也勾 MD + TXT
        self.ro_txt_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            fmt_row, text="TXT", variable=self.ro_txt_var,
            bg=T.SURFACE, fg=T.INK, selectcolor=T.SURFACE, activebackground=T.SURFACE,
            font=self._font(9),
        ).pack(side="left", padx=(12, 0))

        btn_row = tk.Frame(body, bg=T.SURFACE); btn_row.pack(fill="x", pady=(8, 0))
        self.btn_reoutput = self._btn(btn_row, " 开始重新输出 ", self._reoutput_from_cache,
                                      "primary", icon="refresh")
        self.btn_reoutput.pack(side="left", padx=(0, 8))
        self._btn(btn_row, "刷新列表", self._refresh_cache_tree, "ghost",
                  icon="refresh").pack(side="left", padx=4)
        self.ro_status_var = tk.StringVar(value="")
        tk.Label(
            btn_row, textvariable=self.ro_status_var, bg=T.SURFACE, fg=T.MUTED, font=self._font(9),
        ).pack(side="left", padx=10)

        self._prune_old_history()
        self._refresh_cache_tree()


    # ═══════════════════════════════════════════════════════
    #  资源用量 tab
    # ═══════════════════════════════════════════════════════

    def _build_usage_tab(self):
        tab = self.tab_usage
        tab.configure(bg=T.BG)

        tk.Label(
            tab, text="资源用量", bg=T.BG, fg=T.INK_SOFT, font=self._font(10, bold=True),
        ).pack(anchor="w", pady=(0, 1))
        tk.Label(
            tab,
            text="历次运行的 token / 耗时 / 调用次数。选中一行可查看明细；「打开报告」查看 Markdown。",
            bg=T.BG, fg=T.MUTED, font=self._font(8), anchor="w", justify="left", wraplength=760,
        ).pack(anchor="w", pady=(0, 6))

        list_row = tk.Frame(
            tab, bg=T.SURFACE, highlightthickness=1, highlightbackground=T.LINE, bd=0,
        )
        list_row.pack(fill="x", pady=(0, 8))

        run_cols = ("rid", "started", "elapsed", "files", "pages", "status", "engines")
        self.usage_tree = ttk.Treeview(list_row, columns=run_cols, show="headings",
                                        height=10, selectmode="browse")
        self.usage_tree.heading("rid", text="运行 ID"); self.usage_tree.column("rid", width=110)
        self.usage_tree.heading("started", text="开始时间"); self.usage_tree.column("started", width=145)
        self.usage_tree.heading("elapsed", text="耗时"); self.usage_tree.column("elapsed", width=80)
        self.usage_tree.heading("files", text="文件"); self.usage_tree.column("files", width=50)
        self.usage_tree.heading("pages", text="页数"); self.usage_tree.column("pages", width=60)
        self.usage_tree.heading("status", text="状态"); self.usage_tree.column("status", width=70)
        self.usage_tree.heading("engines", text="引擎用量摘要"); self.usage_tree.column("engines", width=380)
        rsb = ttk.Scrollbar(list_row, orient="vertical", command=self.usage_tree.yview)
        self.usage_tree.configure(yscrollcommand=rsb.set)
        self.usage_tree.pack(side="left", fill="both", expand=True, padx=1, pady=1)
        rsb.pack(side="right", fill="y")
        self.usage_tree.bind("<<TreeviewSelect>>", self._on_usage_run_select)

        btn_row = tk.Frame(tab, bg=T.BG); btn_row.pack(fill="x", pady=(0, 10))
        self._btn(btn_row, "刷新", self._refresh_usage_tree, "ghost",
                  icon="refresh").pack(side="left", padx=(0, 6))
        self._btn(btn_row, "打开报告", self._open_usage_report, "accent",
                  icon="doc-lines").pack(side="left", padx=4)
        self._btn(btn_row, "删除记录", self._delete_usage_run, "ghost",
                  icon="trash").pack(side="left", padx=4)
        self.usage_status_var = tk.StringVar(value="")
        tk.Label(
            btn_row, textvariable=self.usage_status_var, bg=T.BG, fg=T.MUTED, font=self._font(9),
        ).pack(side="left", padx=10)
        # 当日 MinerU 额度（免费 5000 份文件/天）——整本切不切 MinerU 的决策依据
        self.mineru_quota_var = tk.StringVar(value="")
        self.mineru_quota_label = tk.Label(
            btn_row, textvariable=self.mineru_quota_var,
            bg=T.BG, fg=T.MUTED, font=self._font(9, bold=True),
        )
        self.mineru_quota_label.pack(side="right")

        det_frame = self._titled_box(tab, "本次各引擎用量明细", "chart",
                                     padx=12, pady=10,
                                     bg=T.SURFACE, fg=T.INK, font=self._font(9, bold=True),
                                     bd=1, relief="solid", highlightbackground=T.LINE)
        det_frame.pack(fill="x", pady=(0, 4))
        det_cols = ("engine", "calls", "ok", "err", "elapsed", "prompt", "completion", "total", "token_src")
        self.usage_detail_tree = ttk.Treeview(det_frame, columns=det_cols, show="headings",
                                              height=6, selectmode="browse")
        self.usage_detail_tree.heading("engine", text="引擎"); self.usage_detail_tree.column("engine", width=90)
        self.usage_detail_tree.heading("calls", text="调用次数"); self.usage_detail_tree.column("calls", width=80)
        self.usage_detail_tree.heading("ok", text="成功"); self.usage_detail_tree.column("ok", width=60)
        self.usage_detail_tree.heading("err", text="失败"); self.usage_detail_tree.column("err", width=60)
        self.usage_detail_tree.heading("elapsed", text="耗时"); self.usage_detail_tree.column("elapsed", width=90)
        self.usage_detail_tree.heading("prompt", text="prompt"); self.usage_detail_tree.column("prompt", width=110)
        self.usage_detail_tree.heading("completion", text="completion"); self.usage_detail_tree.column("completion", width=110)
        self.usage_detail_tree.heading("total", text="total"); self.usage_detail_tree.column("total", width=110)
        self.usage_detail_tree.heading("token_src", text="token 来源"); self.usage_detail_tree.column("token_src", width=110)
        dsb = ttk.Scrollbar(det_frame, orient="vertical", command=self.usage_detail_tree.yview)
        self.usage_detail_tree.configure(yscrollcommand=dsb.set)
        self.usage_detail_tree.pack(side="left", fill="both", expand=True); dsb.pack(side="right", fill="y")

        err_frame = self._titled_box(tab, "失败 / 兜底调用（前 50 条）", "warning",
                                     padx=12, pady=10,
                                     bg=T.SURFACE, fg=T.INK, font=self._font(9, bold=True),
                                     bd=1, relief="solid", highlightbackground=T.LINE)
        err_frame.pack(fill="both", expand=True, pady=(0, 4))
        err_cols = ("time", "engine", "page", "elapsed", "error_type", "extra")
        self.usage_err_tree = ttk.Treeview(err_frame, columns=err_cols, show="headings",
                                           height=6, selectmode="browse")
        self.usage_err_tree.heading("time", text="时间"); self.usage_err_tree.column("time", width=145)
        self.usage_err_tree.heading("engine", text="引擎"); self.usage_err_tree.column("engine", width=80)
        self.usage_err_tree.heading("page", text="页号"); self.usage_err_tree.column("page", width=60)
        self.usage_err_tree.heading("elapsed", text="耗时"); self.usage_err_tree.column("elapsed", width=70)
        self.usage_err_tree.heading("error_type", text="错误类型"); self.usage_err_tree.column("error_type", width=140)
        self.usage_err_tree.heading("extra", text="备注"); self.usage_err_tree.column("extra", width=320)
        esb = ttk.Scrollbar(err_frame, orient="vertical", command=self.usage_err_tree.yview)
        self.usage_err_tree.configure(yscrollcommand=esb.set)
        self.usage_err_tree.pack(side="left", fill="both", expand=True); esb.pack(side="right", fill="y")

        self._refresh_usage_tree()

    @staticmethod
    def _fmt_seconds(sec):
        try: s = float(sec or 0)
        except Exception: return "0s"
        if s < 60: return f"{s:.1f}s"
        m = int(s // 60); sl = int(s % 60)
        if m < 60: return f"{m}m{sl:02d}s"
        h = int(m // 60); ml = int(m % 60)
        return f"{h}h{ml:02d}m"

    @staticmethod
    def _fmt_int(n):
        if n is None: return "-"
        try: return f"{int(n):,}"
        except Exception: return str(n)

    def _refresh_usage_tree(self):
        if not hasattr(self, "usage_tree"): return
        self.usage_tree.delete(*self.usage_tree.get_children())
        self.usage_detail_tree.delete(*self.usage_detail_tree.get_children())
        self.usage_err_tree.delete(*self.usage_err_tree.get_children())
        db = self._open_cache_db()
        if db is None:
            self.usage_status_var.set("无可用缓存")
            return
        try:
            runs = db.list_runs(limit=200)
        except AttributeError:
            self.usage_status_var.set("数据库版本过旧，没有 usage_runs 表")
            db.close(); return
        except Exception as e:
            self.usage_status_var.set(f"读取失败: {e}")
            db.close(); return
        for r in runs:
            rid = r.get("run_id", "")
            started = (r.get("started_at") or "")[:19].replace("T", " ")
            elapsed = self._fmt_seconds(r.get("elapsed_sec"))
            files = r.get("file_count", 0)
            pages = r.get("total_pages", 0)
            status = r.get("status", "")
            try:
                summ = db.get_run_summary(rid) or {}
                by_engine = summ.get("by_engine", []) or []
                if by_engine:
                    parts = []
                    for e in by_engine:
                        tok = self._fmt_int(e.get("total"))
                        parts.append(f"{e['engine']}:{e['calls']}次/{tok}tok")
                    engines_str = "  ".join(parts)
                else:
                    engines_str = "(无调用记录)"
            except Exception:
                engines_str = "(无法读取明细)"
            self.usage_tree.insert("", "end", iid=rid, values=(
                rid, started, elapsed, files, pages, status, engines_str))
        self.usage_status_var.set(f"共 {len(runs)} 次运行")
        try:
            self._update_mineru_quota(db)
        except Exception as e:
            self.usage_status_var.set(f"共 {len(runs)} 次运行；MinerU 额度读取失败: {e}")
        db.close()

    def _update_mineru_quota(self, db):
        """刷新用量页的当日云引擎额度提示（MinerU 份 / Paddle 页 / 讯飞 页）。"""
        text, level = cloud_quota_text(db.get_cloud_daily_usage())
        self.mineru_quota_var.set(text)
        self.mineru_quota_label.configure(
            fg=MINERU_QUOTA_COLORS.get(level, T.MUTED))

    def _on_usage_run_select(self, event=None):
        sel = self.usage_tree.selection()
        if not sel: return
        rid = sel[0]
        db = self._open_cache_db()
        if db is None: return
        try:
            summ = db.get_run_summary(rid) or {}
            by_engine = summ.get("by_engine", []) or []
            calls = db.get_run_calls(rid) or []
        except Exception as e:
            self.usage_status_var.set(f"读取明细失败: {e}")
            db.close(); return

        self.usage_detail_tree.delete(*self.usage_detail_tree.get_children())
        err_count = {}
        for c in calls:
            if c.get("status") == "error":
                err_count[c.get("engine")] = err_count.get(c.get("engine"), 0) + 1
        for e in by_engine:
            eng = e.get("engine", "")
            calls_n = e.get("calls", 0)
            ok = calls_n - err_count.get(eng, 0)
            err = err_count.get(eng, 0)
            elapsed = self._fmt_seconds(e.get("total_elapsed"))
            token_src = "API 报告" if e.get("total") is not None else "API 未提供"
            self.usage_detail_tree.insert("", "end", values=(
                eng, calls_n, ok, err, elapsed,
                self._fmt_int(e.get("prompt")),
                self._fmt_int(e.get("completion")),
                self._fmt_int(e.get("total")),
                token_src))

        self.usage_err_tree.delete(*self.usage_err_tree.get_children())
        errs = [c for c in calls if c.get("status") == "error"][:50]
        for c in errs:
            self.usage_err_tree.insert("", "end", values=(
                (c.get("created_at") or "")[:19].replace("T", " "),
                c.get("engine", ""),
                c.get("page_num") if c.get("page_num") is not None else "-",
                self._fmt_seconds(c.get("elapsed_sec")),
                c.get("error_type", ""),
                (c.get("extra") or "")[:200]))
        db.close()

    def _open_usage_report(self):
        sel = self.usage_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在上方选一次运行")
            return
        rid = sel[0]
        out = self.output_var.get() or os.path.abspath("output")
        path = os.path.join(out, "usage", f"{rid}.md")
        if not os.path.exists(path):
            messagebox.showinfo("提示", f"未找到报告文件：\n{path}\n\n该运行可能是旧版本生成的，没有报告。")
            return
        try:
            os.startfile(path)
        except Exception as e:
            messagebox.showerror("错误", f"打开失败：\n{e}")

    def _delete_usage_run(self):
        sel = self.usage_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在上方选一次运行")
            return
        rid = sel[0]
        if not messagebox.askyesno("确认", f"删除运行 {rid} 的全部用量记录？\n（不影响已生成的输出文件）"):
            return
        db = self._open_cache_db()
        if db is None: return
        try:
            db._exec("DELETE FROM usage_calls WHERE run_id=?", (rid,))
            db._exec("DELETE FROM usage_runs WHERE run_id=?", (rid,))
            messagebox.showinfo("完成", f"已删除运行 {rid}")
        except Exception as e:
            messagebox.showerror("错误", f"删除失败：\n{e}")
        finally:
            db.close()
        self._refresh_usage_tree()

    # ═══════════════════════════════════════════════════════
    #  模型配置（卡片化）
    # ═══════════════════════════════════════════════════════

    def _load_cards(self):
        if os.path.exists(MODEL_CARDS_FILE):
            try:
                with open(MODEL_CARDS_FILE, "r", encoding="utf-8") as f:
                    return self._ensure_builtin_cards(json.load(f))
            except Exception:
                pass
        return self._default_cards()

    def _default_cards(self):
        return {
            "slots": {"ocr": "xiaomi-ocr"},
            "visual_cards": [
                # 自动分发（编排层，不绑定具体引擎）：缺失时补回来，用户仍可在
                # 槽位/行级下拉里选回任一具体引擎覆盖。
                {"id": "auto-ocr", "name": "自动分发（云端主导）",
                 "provider": "编排层", "type": "visual", "builtin": True,
                 "note": "不选引擎：按书自动分派 MinerU 云；"
                         "失败页走本地 xiaomi→rapid",
                 "extra": {"auto_dispatch": True,
                           "document_order": ["mineru-ocr"]}},
                {"id": "rapid-ocr", "name": "RapidOCR（低档兜底）",
                 "provider": "本地引擎", "type": "visual",
                 "is_local": True, "builtin": True,
                 "extra": {"output_format": "md"}},
                {"id": "mineru-ocr", "name": "MinerU Cloud（文档级 / vlm）",
                 "provider": "MinerU 云", "type": "visual",
                 "model_id": "vlm", "base_url": "https://mineru.net",
                 "api_key": "", "builtin": False,
                 "note": "免费 5,000 份/天 · 190 页/块（按提交块计份，不是按本）",
                 "extra": {"model_version": "vlm", "chunk_pages": 190,
                           "qpm": 30, "max_concurrent": 1, "task_timeout": 1200}},
                {"id": "xf-ocr",
                 "name": "讯飞 MaaS OCR（逐页 / xoppaddleocrv16）· 限免至 12-31",
                 "provider": "讯飞星辰 MaaS", "type": "visual",
                 "model_id": "xoppaddleocrv16", "api_key": "", "builtin": True,
                 "note": "限时免费至 2026-12-31 10:00（过期按官方计费）· 逐页纯文本，无版面/无图",
                 "extra": {"base_url":
                           "https://maas-api.cn-huabei-1.xf-yun.com/v2/chat/completions"}},
            ],
            "text_cards": [],
            "judge_cards": [{
                "id": "jev-judge",
                "name": "MiniCPM-OCR-Jev（块级判分）",
                "provider": "ModelBest",
                "type": "judge",
                "model_id": "MiniCPM-OCR-Jev",
                "base_url": "https://api.modelbest.cn/v1/chat/completions",
                "api_key": "",
                "api_key_env": "MODELBEST_API_KEY",
                "builtin": True,
                "enabled": False,
                "extra": {"threshold": 0.5, "category": "text", "mode": "jev"},
            }, {
                "id": "page-review",
                "name": "整页复核（VLM）",
                "provider": "TokenRhythm",
                "type": "page_review",
                "model_id": "mimo-v2.6-flash",
                "base_url": "https://tokenrhythm.studio/v1/chat/completions",
                "api_key": "",
                "api_key_env": "TOKENRHYTHM_API_KEY",
                "builtin": True,
                "enabled": False,
                "note": "完结后整页复核，只出报告不改页；Key 只进 .env",
                "extra": {"pages": 10, "threshold": 0.3, "dpi": 150, "max_side": 1600},
            }],
        }

    def _ensure_builtin_cards(self, cards):
        """Add newly bundled cards without overwriting existing user edits."""
        if not isinstance(cards, dict):
            return self._default_cards()
        cards.setdefault("slots", {})
        cards.setdefault("visual_cards", [])
        cards.setdefault("text_cards", [])
        cards.setdefault("judge_cards", [])

        # GLM-OCR 于 2026-10-08 因额度耗尽退役：老配置槽位迁到本地 Xiaomi-OCR-0
        if cards["slots"].get("ocr") == "glm-ocr":
            cards["slots"]["ocr"] = "xiaomi-ocr"
        # 2026-12-01：本地 PaddleOCR / ModelBest 下线，旧槽位迁到本地小米
        if cards["slots"].get("ocr") in ("paddleocr", "modelbest-ocr"):
            cards["slots"]["ocr"] = "xiaomi-ocr"
        cards["visual_cards"] = [
            c for c in cards["visual_cards"]
            if c.get("id") not in ("paddleocr", "modelbest-ocr")
        ]

        # 退役卡：旧 VL 槽位、MinerU 槽位都迁到经典 PaddleOCR 中层
        retired = {"paddleocr-vl", "paddleocr-vl-1.5",
                   "mineru", "mineru-pipeline", "glm-ocr",
                   # 2026-11-26 下线：AI Studio 云端随机 500（同日 43 job 仅 4 成功），
                   # 客户端无重试即整块丢弃，已从引擎/卡片/配置移除
                   "paddle-cloud",
                   # 2026-11-26 下线：api.siliconflow.cn 旧逐页引擎单页 60s 读超时 →
                   # 冷却 → 熔断，接到的书会被甩给本地逐页兜底，整批拖成龟速。
                   # 注意：11-28 复评后接入的 deepseek-ocr 走新 id，不在此退役名单。
                   "siliconflow-ocr"}
        cards["visual_cards"] = [
            c for c in cards["visual_cards"]
            if c.get("id") not in retired
        ]
        if cards["slots"].get("ocr") in retired or not cards["slots"].get("ocr"):
            cards["slots"]["ocr"] = "xiaomi-ocr"
        if cards["slots"].get("ocr") == "rapid-ocr":
            # 若用户仍停在纯 Rapid，升级提示为中层默认（不强制改用户主动选择）
            pass
        cards["slots"].setdefault("ocr", "xiaomi-ocr")

        defaults = self._default_cards()
        # 用户删掉的内置卡（2026-11-26）：内置卡只当「首次安装模板」，
        # 删了就不再补回来——否则用户每删一次、下次启动又长出来。
        removed = {str(x) for x in (cards.get("removed_builtins") or []) if str(x)}
        existing = {card.get("id"): card for card in cards["visual_cards"]}
        for default_card in defaults["visual_cards"]:
            # 非内置默认卡（如 MinerU Cloud，builtin=false）：缺失不补、不强制存活，
            # 用户可像自定义卡一样删除/自由编辑
            if not default_card.get("builtin", True):
                continue
            if default_card["id"] in removed:
                continue
            current = existing.get(default_card["id"])
            if current is None:
                cards["visual_cards"].append(default_card)
                continue
            for key, value in default_card.items():
                if key == "extra":
                    current_extra = current.setdefault("extra", {})
                    for extra_key, extra_value in value.items():
                        current_extra.setdefault(extra_key, extra_value)
                else:
                    current.setdefault(key, value)

        # 2026-11-25：额度/限免信息上卡片（用户改过名字的不覆盖，只补一次旧默认名）
        legacy_names = {
            "xf-ocr": ("讯飞 MaaS OCR（逐页 / xoppaddleocrv16）",
                       "讯飞 MaaS OCR（逐页 / xoppaddleocrv16）· 限免至 12-31"),
        }
        # 决策卡同样按「首次安装模板」补齐：新卡（页级复核）能在旧配置上出现，
        # 用户主动删掉的卡靠 removed_builtins 保持删除（与视觉卡同一口径）。
        existing_judge = {c.get("id"): c for c in cards["judge_cards"]
                          if isinstance(c, dict)}
        for default_card in defaults.get("judge_cards", []):
            if default_card["id"] in removed:
                continue
            current = existing_judge.get(default_card["id"])
            if current is None:
                cards["judge_cards"].append(default_card)
                continue
            for key, value in default_card.items():
                if key == "extra":
                    current_extra = current.setdefault("extra", {})
                    for extra_key, extra_value in value.items():
                        current_extra.setdefault(extra_key, extra_value)
                elif key == "enabled":
                    # 老配置没有 enabled 字段 = 旧版「默认启用」语义：
                    # 不能因模板新默认 False 就把用户已有的卡静默关掉。
                    current.setdefault(key, True)
                else:
                    current.setdefault(key, value)

        for _card in cards["visual_cards"]:
            _hit = legacy_names.get(_card.get("id"))
            if _hit and (_card.get("name") or "").strip() == _hit[0]:
                _card["name"] = _hit[1]
        paddle = next((c for c in cards["visual_cards"] if c.get("id") == "paddleocr"), None)
        if paddle and paddle.get("builtin", True):
            paddle["name"] = "PaddleOCR（中层 / Markdown）"
            paddle.setdefault("extra", {})["output_format"] = "md"
        rapid = next((c for c in cards["visual_cards"] if c.get("id") == "rapid-ocr"), None)
        if rapid and rapid.get("builtin", True):
            rapid["name"] = "RapidOCR（低档兜底）"
        return cards

    def _on_ocr_slot_change(self):
        """OCR 槽位选择变化时保存配置。"""
        self._save_cards()

    def _primary_card_id(self):
        """当前主引擎卡片 id（槽位选择）。"""
        try:
            return (self.slot_vars["ocr"].get() or "").strip()
        except Exception:
            return ""

    def _effective_card_id(self):
        """本批实际会用的卡：用户显式选的「本批模型」优先，否则回全局槽位。

        界面摘要与批次行必须看这个值。只看槽位会出现「本批模型选了讯飞、
        下面却写自动分发」的错觉（2026-11-29 用户实测）。
        """
        try:
            label = (self.batch_card_var.get() or "").strip()
            cid = dict(self._task_card_options()).get(label, "")
            if cid:
                return cid
        except Exception:
            pass
        return self._primary_card_id()

    def _primary_is_doc_level(self):
        """主引擎是否「整本上传」的文档级云端（并发由引擎强制为 1）。"""
        cid = self._primary_card_id()
        if cid in self.PRECISION_DOC_LEVEL:
            return True
        if cid in ("auto", "auto-ocr"):
            return True
        return False

    def _on_conc_preset(self):
        """选场景 → 一次性写好三个旋钮。"""
        label = self.conc_preset_var.get()
        preset = next((p for p in _CONC_PRESETS if p["label"] == label),
                      _CONC_PRESETS[0])
        if preset["cloud_inflight"]:
            self.cloud_inflight_var.set(preset["cloud_inflight"])
            self.workers_var.set(preset["workers"])
            self.ocr_workers_var.set(preset["ocr_workers"])
        try:
            self._conc_hint.config(text=preset["hint"])
        except Exception:
            pass
        self._refresh_conc_summary()

    def _on_conc_knob_change(self):
        """手改任一旋钮 → 方案自动落回「自定义」（不再假装是某个预设）。"""
        if self.conc_preset_var.get() != "自定义":
            self.conc_preset_var.set("自定义")
        try:
            self._conc_hint.config(text=_CONC_PRESETS[-1]["hint"])
        except Exception:
            pass
        self._refresh_conc_summary()

    def _refresh_rerun_state(self):
        """处理流程联动：勾了哪几段 → 哪些开关真的有用 + 一行效果预告。

        几处置灰都不是砍功能，而是去掉「勾了也不生效」的开关（与并发区把文档
        级引擎的单页并发固定成 1 是同一套处理）。只置灰、不改值：切回文本识别
        后按用户原来的勾选恢复。
        """
        if not hasattr(self, "_rerun_effective"):
            return
        rec = bool(self.recognize_var.get())
        out = bool(self.output_var_stage.get())
        try:
            # 这两个开关都只作用于识别环节：不勾「文本识别」就都没有意义。
            self.cb_force_ocr.configure(state="normal" if rec else "disabled")
            self.cb_force.configure(state="normal" if rec else "disabled")
            for _cb in getattr(self, "_fmt_checks", []):
                _cb.configure(state="normal" if out else "disabled")
            self._force_ocr_hint.configure(
                text=("有文字层也渲染成图；图片等同强制重识别"
                      if rec else "未勾「文本识别」，本项不生效"))
        except tk.TclError:
            return
        text, level = rerun_plan(rec, out, bool(self.force_var.get()),
                                 bool(self.force_ocr_var.get()))
        try:
            self._rerun_effective.configure(
                text=text, fg=T.WARN if level == "warn" else T.MUTED)
        except tk.TclError:
            pass

    def _refresh_conc_summary(self):
        """底部「本次生效」：把真正会传给子进程的值写出来。"""
        if not hasattr(self, "_conc_effective"):
            return
        try:
            inflight = max(1, int(self.cloud_inflight_var.get() or 1))
        except Exception:
            inflight = 1
        try:
            workers = max(1, int(self.workers_var.get() or 1))
        except Exception:
            workers = 1
        try:
            ocr_w = max(1, int(self.ocr_workers_var.get() or 1))
        except Exception:
            ocr_w = 1
        primary_id = self._effective_card_id()
        doc_level = primary_id in self.PRECISION_DOC_LEVEL or primary_id in ("auto", "auto-ocr")
        if doc_level:
            ocr_text = "1（云端整本上传，固定）"
        else:
            ocr_text = str(ocr_w)
        upload_text = ("严格一收一出（一次只传 1 个）" if inflight <= 1
                       else f"每家最多 {inflight} 个在飞")
        lanes = 0
        try:
            if primary_id in ("auto", "auto-ocr"):
                lanes = min(workers, _auto_lane_count())
        except Exception:
            lanes = 0
        if lanes > 1:
            lane_text = f"自动分发 {lanes} 条 lane（每家云各领一本，跑完再领）"
        elif primary_id in ("auto", "auto-ocr"):
            lane_text = "自动分发（可用引擎不足，实际串行）"
        else:
            lane_text = f"同时跑 {workers} 本"
        try:
            self._ocr_workers_hint.config(
                text=("单个文件内同时识别几页  ·  当前主引擎整本上传，此项固定 1"
                      if doc_level else
                      "单个文件内同时识别几页  ·  当前主引擎逐页识别，可调"))
            self.ocr_workers_spin.configure(state="disabled" if doc_level else "normal")
        except Exception:
            pass
        try:
            self._conc_effective.config(
                text=f"本次生效：上传 {upload_text}  ·  {lane_text}  ·  "
                     f"单页并发 {ocr_text}")
        except Exception:
            pass

    def _refresh_conc_pool(self, order=None, lanes=None):
        """把自动分发池现况写成「处理」页的一行摘要。

        与模型页的 `_auto_dispatch_label` 是同一份 config.yaml 的两个视图：
        任一处保存后两边都要刷，否则会出现「这页改了、那页没变」。
        """
        if not hasattr(self, "_conc_pool_label"):
            return          # 页签尚未建到这一行（构建期回调可能先到）
        try:
            if order is None or lanes is None:
                order, lanes = _load_auto_dispatch()
            active, inert = _auto_dispatch_active(order, getattr(self, "cards", None))
            if not active:
                text = "未配置（自动分发不可用）"
            else:
                text = f"{' → '.join(active)}　·　最多同时 {lanes} 本"
                if lanes == 0:
                    text += "（单本串行）"
                if inert:
                    text += f"　·　⚠ 忽略 {len(inert)} 个无效项"
        except Exception as exc:
            logger.warning("读自动分发配置失败：%s", exc)
            text = f"读取 config.yaml 失败：{exc}"
        try:
            self._conc_pool_label.config(text=text)
        except Exception:
            pass

    def _sync_concurrency_defaults(self, *_args):
        """OCR 卡片切换时联动并发默认值：文档级→1，本地引擎→1，网络逐页引擎→2。

        ★文档级引擎（MinerU 云）声明 requires_single_worker，main.py 会把
        ocr_workers 无条件压回 1；这里同步把旋钮置灰并写出固定值，避免用户
        看到一个永远不生效的数字（旧版本正是这么白调一下午的）。
        """
        card_id = self._primary_card_id()
        is_local = False
        is_doc_level = self._primary_is_doc_level()
        for card in self.cards.get("visual_cards", []):
            if card.get("id") == card_id:
                is_local = card.get("is_local", False)
                break
        ocr_w = 2 if not (is_local or is_doc_level) else 1
        self.ocr_workers_var.set(ocr_w)
        self._refresh_conc_summary()

    def _save_cards(self):
        self.cards["slots"] = {
            "ocr": self.slot_ocr_var.get()
        }
        try:
            self._scrub_card_keys()
            self._write_cards_file()
            self._sync_env_file()
            self._update_status("模型配置已保存")
        except Exception as e:
            messagebox.showerror("错误", f"保存失败：{e}")

    def _sync_env_file(self):
        env_path = ENV_FILE
        env_lines = []
        if os.path.exists(env_path):
            env_lines = open(env_path, "r", encoding="utf-8").read().splitlines()

        def _set_env(key, value):
            nonlocal env_lines
            prefix = f"{key}="
            found = False
            for i, line in enumerate(env_lines):
                if line.strip().startswith(prefix) or line.strip().startswith(f"# {prefix}"):
                    env_lines[i] = f"{key}={value}"
                    found = True
                    break
            if not found and value:
                env_lines.append(f"{key}={value}")

        # 结构恢复层同步写 .env（空值跳过：Key 只存 .env，防 git 泄露时不能反向清空）
        layers = ((self.cards.get("struct_cards") or {}).get("layers")) or []
        if layers:
            l0 = layers[0]
            if l0.get("api_key"):
                _set_env("STRUCT_LLM_API_KEY", l0.get("api_key", ""))
            _set_env("STRUCT_LLM_BASE_URL", l0.get("base_url", ""))
            _set_env("STRUCT_LLM_MODEL", l0.get("model", ""))

        # MinerU 云卡：Key 只在卡片填了才写 .env（空值跳过，Key 只存 .env 防 git 泄露）
        mineru_card = next((c for c in self.cards.get("visual_cards", [])
                            if c.get("id") == "mineru-ocr"), None)
        if mineru_card and mineru_card.get("api_key"):
            new_key = mineru_card.get("api_key", "").strip()
            pooled = self._env_value("MINERU_API_KEYS")
            if pooled:
                # 池优先于单 key：界面改的 key 必须落到池的第一位，否则 MINERU_API_KEYS
                # 存在时这次修改会被静默忽略（2026-11-25 对齐客户端取 key 的优先级）
                rest = [k.strip() for k in pooled.split(",")
                        if k.strip() and k.strip() != new_key]
                _set_env("MINERU_API_KEYS", ",".join([new_key] + rest))
            _set_env("MINERU_API_KEY", new_key)

        # TeleOCR 云卡（2026-12-13 双 Key 池）：与 MinerU 同口径——池存在时
        # 界面改的 Key 必须落到池第一位，否则 TELEOCR_API_KEYS 会覆盖掉这次修改。
        teleocr_card = next((c for c in self.cards.get("visual_cards", [])
                             if c.get("id") == "teleocr-parse"), None)
        if teleocr_card and teleocr_card.get("api_key"):
            new_key = teleocr_card.get("api_key", "").strip()
            pooled = self._env_value("TELEOCR_API_KEYS")
            if pooled:
                rest = [k.strip() for k in pooled.split(",")
                        if k.strip() and k.strip() != new_key]
                _set_env("TELEOCR_API_KEYS", ",".join([new_key] + rest))
            _set_env("TELEOCR_API_KEY", new_key)

        atomic_write_text(
            env_path,
            "\n".join(env_lines) + "\n",
            backup_path=f"{env_path}.bak",
        )

    def _find_card(self, card_id, pool_type):
        key = "visual_cards" if pool_type == "visual" else "text_cards"
        for c in self.cards.get(key, []):
            if c.get("id") == card_id:
                return c
        return None

    def _all_visual_ids(self):
        return [c["id"] for c in self.cards.get("visual_cards", [])]

    # 卡片 id → .env 变量名（Key 只存 .env，卡片 api_key 留空时凭此判定"已配置"）
    # 值为元组时按顺序取第一个非空：池卡（MinerU / TeleOCR）池变量优先于单 key
    _ENV_KEY_FOR_CARD = {
        "mineru-ocr": ("MINERU_API_KEYS", "MINERU_API_KEY"),
        "teleocr-parse": ("TELEOCR_API_KEYS", "TELEOCR_API_KEY"),
        "xf-ocr": ("XF_MAAS_API_KEY",),
        # 可插拔云引擎（config.yaml ocr.engines.*）：运行期只读 env，
        # 不映射的话卡片里的明文 Key 会被保存进 git 跟踪的 model_cards.json。
        "modelbest-ocr": ("MODELBEST_API_KEY",),
        "paddleocr-vl-1.8": ("PADDLE_AISTUDIO_TOKEN",),
        "somark-ocr": ("SOMARK_API_KEY",),
    }

    def _env_value(self, name):
        """从 .env 读取单个变量的值；文件缺失/读取失败返回空串。"""
        try:
            env_path = ENV_FILE
            if not os.path.exists(env_path):
                return ""
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        if k.strip() == name:
                            return v.strip().strip('"').strip("'")
        except Exception:
            pass
        return ""

    def _card_env_names(self, card):
        """卡片对应的 .env 变量名（有序：池变量在前，单 Key 兜底在后）。

        静态表没有的卡按卡片自带的 `api_key_env`（顶层或 extra）兜底：
        漏了这条，保存时既不会写 .env、也不会清空卡片，明文 Key 直接进 git
        （2026-11-29 deepseek-ocr 实测被写回明文）。
        """
        from core.engine_lanes import canonical_card_id
        names = self._ENV_KEY_FOR_CARD.get(canonical_card_id(card.get("id"))) or ()
        if names:
            return (names,) if isinstance(names, str) else tuple(names)
        own = (card.get("api_key_env")
               or (card.get("extra") or {}).get("api_key_env") or "")
        return (str(own).strip(),) if str(own).strip() else ()

    @staticmethod
    def _derived_env_name(card_id):
        """卡片没声明 api_key_env 时，按 id 派生一个稳定的 .env 变量名。"""
        slug = re.sub(r"[^A-Za-z0-9]+", "_", str(card_id or "")).strip("_").upper()
        return f"CARD_KEY_{slug or 'DEFAULT'}"

    def _card_key_env_name(self, card, create=False):
        """这张卡的 Key 该写进哪个 .env 变量。

        顺序：声明的单 Key 变量（池卡取兜底单 Key）→ 派生名。
        `create=True` 时把派生名写进卡片 extra.api_key_env（只是变量名，
        不含 Key），下次保存不必再猜，界面上也能看出 Key 从哪来。
        """
        names = self._card_env_names(card)
        if names:
            return self._pool_fallback_env(card) or names[0]
        if not create:
            return ""
        name = self._derived_env_name(card.get("id"))
        # 顶层 api_key_env：结构层（providers.load_struct_layers）只认这一层，
        # 视觉卡两处都认，统一写顶层最不容易漏。
        card["api_key_env"] = name
        return name

    def _scrub_card_keys(self):
        """落盘前兜底：把卡片里任何残留明文 Key 搬进 .env 并清空。

        不依赖对话框路径——历史文件、手工编辑、旧版本写回的值都在这里被清掉，
        保证 model_cards.json（git 跟踪）里永远没有 Key。
        """
        moved = []
        groups = (
            ("CARD_KEY_", self.cards.get("visual_cards") or []),
            ("CARD_KEY_", self.cards.get("text_cards") or []),
            ("JUDGE_KEY_", self.cards.get("judge_cards") or []),
            ("STRUCT_LLM_KEY_",
             (self.cards.get("struct_cards") or {}).get("layers") or []),
        )
        for prefix, cards in groups:
            for card in cards:
                if not isinstance(card, dict):
                    continue
                secret = str(card.get("api_key") or "").strip()
                if not secret:
                    continue
                names = self._card_env_names(card)
                env_name = (self._pool_fallback_env(card) or names[0]
                            if names else "")
                if not env_name:
                    slug = re.sub(r"[^A-Za-z0-9]+", "_",
                                  str(card.get("id") or card.get("name") or "")
                                  ).strip("_").upper()
                    env_name = f"{prefix}{slug or 'DEFAULT'}"
                    card["api_key_env"] = env_name
                self._write_env({env_name: secret})
                card["api_key"] = ""
                moved.append(env_name)
        if moved:
            logger.warning("已把卡片里的明文 Key 搬到 .env：%s",
                           ", ".join(sorted(set(moved))))

    def _pool_env_for_card(self, card):
        """卡片支持 Key 池时返回池变量名，否则空串（MinerU / TeleOCR）。"""
        for name in self._card_env_names(card):
            if name.endswith("_KEYS"):
                return name
        return ""

    def _pool_fallback_env(self, card):
        """池为空时回落的单 Key 变量名（旧配置兼容），无则空串。"""
        names = self._card_env_names(card)
        return names[1] if len(names) > 1 else ""

    def _card_env_key(self, card):
        """卡片在 .env 中对应的 API Key（无映射则为空串）。

        池优先：MINERU_API_KEYS 有值就直接返回原始池串，调用方按需再拆。
        """
        for name in self._card_env_names(card):
            value = self._env_value(name)
            if value:
                return value
        return ""

    def _write_env(self, updates):
        """把 {变量名: 值} 写进项目根 .env：其它行与注释原样保留，命中则原地替换。

        Key 只存 .env：.env 不入 Git，model_cards.json 是 git 跟踪文件，
        把 Key 写进卡片等于把它提交了（2026-11-25 之前的明文 Key 事故）。
        """
        env_path = ENV_FILE
        for name, value in (updates or {}).items():
            if not isinstance(name, str) or not name.strip() \
                    or any(c in name for c in "\r\n="):
                raise ValueError("非法环境变量名")
            if any(c in str(value) for c in "\r\n"):
                raise ValueError("环境变量值不能包含换行")
        lines = []
        if os.path.exists(env_path):
            with open(env_path, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()
        for name, value in updates.items():
            prefix = f"{name}="
            for i, line in enumerate(lines):
                stripped = line.strip()
                if stripped.startswith(prefix) or stripped.startswith(f"# {prefix}"):
                    lines[i] = f"{name}={value}"
                    break
            else:
                lines.append(f"{name}={value}")
        atomic_write_text(
            env_path,
            "\n".join(lines) + "\n",
            backup_path=f"{env_path}.bak",
        )
        if sys.platform == "win32":
            # 收紧 ACL 到当前用户，避免安装目录 ACL 较宽时其他本地账户读到 Key
            user = os.environ.get("USERNAME")
            if user:
                try:
                    subprocess.run(
                        ["icacls", env_path, "/inheritance:r",
                         "/grant:r", f"{user}:(F)"],
                        capture_output=True, timeout=5)
                except Exception:
                    logger.warning("收紧 .env 权限失败", exc_info=True)
        # 本进程 os.environ 同步：否则「测试连接」判定仍看启动时的旧值
        for name, value in updates.items():
            if value:
                os.environ[name] = value
            else:
                os.environ.pop(name, None)

    def _card_has_key(self, card):
        """卡片是否已配置 Key：本地引擎恒有；卡片 api_key 或 .env 中命中即算已配置。"""
        if card.get("is_local"):
            return True
        # 自动分发卡是编排层：自己没有 Key，可用性取决于它背后的云端引擎，
        # 这里不放行会让卡片在槽位下拉里被标成「未填 Key」而实际能跑。
        if (card.get("extra") or {}).get("auto_dispatch"):
            return True
        if card.get("api_key"):
            return True
        return bool(self._card_env_key(card))

    def _usable_ids(self, pool_type):
        key = "visual_cards" if pool_type == "visual" else "text_cards"
        return [c["id"] for c in self.cards.get(key, [])
                if self._card_has_key(c)]

    def _card_display_name(self, card):
        name = card.get("name", card.get("id", "?"))
        provider = card.get("provider", "")
        return f"{name} ({provider})" if provider else name

    def _build_model_tab(self):
        tab = self.tab_model
        tab.configure(bg=T.BG)
        tk.Label(
            tab, text="模型配置", bg=T.BG, fg=T.INK_SOFT, font=self._font(10, bold=True),
        ).pack(anchor="w", pady=(0, 1))
        tk.Label(
            tab, text="选择 OCR 引擎；卡片可编辑端点与参数。本地引擎无需 API Key。",
            bg=T.BG, fg=T.MUTED, font=self._font(8),
        ).pack(anchor="w", pady=(0, 6))

        # ── 工作槽位 ──
        slot_frame = self._titled_box(
            tab, "工作槽位", "sliders", padx=14, pady=12,
            bg=T.SURFACE, fg=T.INK, font=self._font(9, bold=True),
            bd=1, relief="solid", highlightbackground=T.LINE,
        )
        slot_frame.pack(fill="x", pady=(0, 8))

        slots_data = [
            ("OCR引擎", "ocr", "visual", self._all_visual_ids),
        ]

        self.slot_vars = {}          # 存 card_id（下游 20+ 处依赖，契约不变）
        self.slot_label_vars = {}    # 存显示名（Combobox 的 textvariable）
        self.slot_label_maps = {}    # {显示名: card_id}
        self.slot_combos = {}
        self.slot_hints = {}
        for label, slot_key, pool_type, id_func in slots_data:
            row = tk.Frame(slot_frame, bg=T.SURFACE); row.pack(fill="x", pady=4)
            tk.Label(
                row, text=f"{label}", width=10, anchor="e", bg=T.SURFACE, fg=T.MUTED,
                font=self._font(9),
            ).pack(side="left")

            pool_key = "visual_cards" if pool_type == "visual" else "text_cards"
            options = card_display_options(self.cards, pool_key)
            labels = [lab for lab, _ in options]
            label2id = dict(options)
            current_id = self.cards["slots"].get(
                slot_key, options[0][1] if options else "")
            # 卡片被删/改名导致 id 不在选项里时保留原 id，不静默改选
            current_label = next(
                (lab for lab, cid in options if cid == current_id), current_id)
            var = tk.StringVar(value=current_id)
            label_var = tk.StringVar(value=current_label)
            cb = ttk.Combobox(row, textvariable=label_var, values=labels,
                              state="readonly", width=26)
            cb.pack(side="left", padx=8)

            def _on_selected(_e, k=slot_key, v=var, lv=label_var):
                # 运行时读当前映射：_render_card_pools 会在增删/改名卡片后
                # 重建 dict，闭包捕获初始对象会漏掉新增卡片（审查发现）。
                cid = slot_id_for_label(self.slot_label_maps, k, lv.get())
                if cid:
                    v.set(cid)
                self._save_cards()

            cb.bind("<<ComboboxSelected>>", _on_selected)
            self.slot_vars[slot_key] = var
            self.slot_label_vars[slot_key] = label_var
            self.slot_label_maps[slot_key] = label2id
            self.slot_combos[slot_key] = cb

            # 外部代码（fallback/删卡）改 slot_vars 时同步显示名
            # 同样运行时读当前映射（避免刷新后用到旧 dict）
            def _sync_label(*_a, k=slot_key, v=var, lv=label_var):
                cid = v.get()
                current = self.slot_label_maps.get(k, {})
                lv.set(next((lab for lab, c in current.items() if c == cid), cid))
            var.trace_add("write", _sync_label)

            hint = tk.Label(row, text="", font=self._font(8), fg=T.WARN, anchor="w", bg=T.SURFACE)
            hint.pack(side="left", padx=4)
            self.slot_hints[slot_key] = hint

            self._btn(
                row, "编辑", lambda k=slot_key, p=pool_type: self._edit_slot_card(k, p), "ghost",
                icon="edit",
            ).pack(side="left", padx=4)
            self._btn(
                row, "测试", lambda k=slot_key, p=pool_type: self._test_slot(k, p), "accent",
                icon="globe",
            ).pack(side="left", padx=2)

        setattr(self, "slot_ocr_var", self.slot_vars["ocr"])

        # OCR 卡片切换时联动并发默认值
        self.slot_vars["ocr"].trace_add("write", self._sync_concurrency_defaults)
        self._sync_concurrency_defaults()

        # 绑定 OCR 槽位变化事件
        cb.bind("<<ComboboxSelected>>", lambda e: self._on_ocr_slot_change(), add="+")

        # ── 决策模型（Jev 判分 + 整页复核）──
        # 2026-12-04：并回模型页，紧跟工作槽位之后、精度设置之前。
        # 12-04 曾因埋在结构层下方导致「前台其实没见」；实测只放到结构层之前
        # 仍把整页复核挤出 860px 第一屏（槽位+精度占满），故再上移一层。
        self._build_decision_tab(tab)

        # OCR 精度（模型通用：自动跟随当前选中的 OCR 引擎卡片）
        self.slot_vars["ocr"].trace_add("write", lambda *_: self._render_precision_section())
        self._build_precision_section(tab)

        # ── 卡片池 ──

        # ── F3：结构恢复层（v2 章节大纲 LLM cascade，可选）──
        self._build_struct_section(tab)

        # 自动分发池（auto-ocr）：顺序即质量/速度优先级，直接写 config.yaml
        self._build_auto_dispatch_section(tab)

        pools_frame = tk.Frame(tab, bg=T.BG); pools_frame.pack(fill="both", expand=True, pady=4)

        self.visual_pool_frame = self._titled_box(
            pools_frame, "视觉模型池", "chip", padx=10, pady=8,
            bg=T.SURFACE, fg=T.INK, font=self._font(9, bold=True),
            bd=1, relief="solid", highlightbackground=T.LINE,
        )
        self.visual_pool_frame.pack(side="left", fill="both", expand=True)

        self._render_card_pools()

        btn_frame = tk.Frame(tab, bg=T.BG); btn_frame.pack(fill="x", pady=12)
        self._btn(btn_frame, " 保存配置 ", self._save_cards, "primary",
                  icon="save").pack(side="left", padx=(0, 8))
        self._btn(btn_frame, "测试全部连接", self._test_all_connections, "accent",
                  icon="globe").pack(side="left", padx=4)
        self._btn(btn_frame, "从 .env 重新加载", self._reload_from_env, "ghost",
                  icon="download").pack(side="left", padx=4)

    # ═══════════════════════════════════════════════════════
    #  自动分发池（前端可管理）
    # ═══════════════════════════════════════════════════════
    def _build_auto_dispatch_section(self, tab):
        """自动分发池的管理区：显示当前顺序 + 弹窗编辑，写回 config.yaml。

        单人自用场景，只暴露「哪些引擎参与、什么顺序、几本并行」三件事；
        权重/退役名单这类调度策略不出现在界面（调坏代价大于收益）。
        """
        box = self._titled_box(
            tab, "自动分发（云端主导）", "sliders", padx=14, pady=10,
            bg=T.SURFACE, fg=T.INK, font=self._font(9, bold=True),
            bd=1, relief="solid", highlightbackground=T.LINE,
        )
        box.pack(fill="x", pady=(0, 8))
        row = tk.Frame(box, bg=T.SURFACE); row.pack(fill="x")
        # 读配置失败只让这一行显示错误，不能抛出去把整个模型页建崩
        # （显示层拖垮主流程那一类坑）。
        try:
            order, lanes = _load_auto_dispatch()
            _text = self._auto_dispatch_text(order, lanes, getattr(self, "cards", None))
        except Exception as exc:
            logger.warning("读自动分发配置失败：%s", exc)
            _text = f"读取 config.yaml 失败：{exc}"
        self._auto_dispatch_label = tk.Label(
            row, text=_text, anchor="w",
            bg=T.SURFACE, fg=T.MUTED, font=self._font(8), justify="left",
        )
        self._auto_dispatch_label.pack(side="left", fill="x", expand=True)
        self._btn(row, "引擎链管理", self._edit_engine_chains, "ghost",
                  icon="edit").pack(side="left", padx=4)

    def _edit_engine_chains(self):
        """引擎链管理：分发池 / 救援链 / 开关策略 / 生效预览，四处一屏一次保存。

        保留旧 `_edit_auto_dispatch` 供既有调用；按钮改走这里。所有配置通过
        core.ocr_chains 读写，GUI 不复制链判定逻辑。
        """
        global _local_ocr_cache
        try:
            spec = load_chain_config(_GUI_CONFIG_FILE)
        except Exception as exc:  # noqa: BLE001 — 读失败弹错误，不拖垮界面
            messagebox.showerror("引擎链管理", f"读取 config.yaml 失败：{exc}",
                                 parent=self.root)
            return

        cards = getattr(self, "cards", None) or {}
        names = {c.get("id"): c.get("name", c.get("id"))
                 for c in cards.get("visual_cards", []) if c.get("id")}
        dispatch_pool = [cid for cid in _auto_pool_adapters(cards) if cid in names]
        dispatch_stale = [c for c in spec.dispatch_order if c not in dispatch_pool]
        fallback_pool = [cid for cid in names if cid not in ("auto-ocr", "auto")]
        fallback_stale = [c for c in spec.fallback_order if c not in fallback_pool]

        w = tk.Toplevel(self.root)
        w.title("引擎链管理")
        w.geometry("760x620")
        w.transient(self.root)
        w.grab_set()

        state = {
            "dispatch": [c for c in spec.dispatch_order if c in dispatch_pool],
            "fallback": [c for c in spec.fallback_order if c in fallback_pool],
            "enabled": dict(spec.enabled),
            "mineru_fallback": spec.mineru_fallback,
            "policy": spec.policy,
        }

        def _order_pane(parent, title, chosen, pool, stale):
            """可勾选/上移下移的顺序列表；返回 frame。"""
            frame = tk.Frame(parent, bg=T.BG)
            tk.Label(frame, text=title, font=("Microsoft YaHei", 9, "bold"),
                     anchor="w", bg=T.BG, fg=T.INK).pack(fill="x", padx=10, pady=(10, 4))
            lf = tk.Frame(frame, bg=T.BG); lf.pack(fill="both", expand=True, padx=10)
            lb = tk.Listbox(lf, selectmode="extended", height=9,
                            font=("Microsoft YaHei", 9), exportselection=False)
            sb = tk.Scrollbar(lf, orient="vertical", command=lb.yview)
            lb.config(yscrollcommand=sb.set)
            lb.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            row_ids: list[str] = []

            def _refresh():
                nonlocal row_ids
                lb.delete(0, "end"); row_ids = []
                for cid in chosen:
                    lb.insert("end", f"☑ {names.get(cid, cid)}")
                    row_ids.append(cid)
                for cid in pool:
                    if cid not in chosen:
                        lb.insert("end", f"☐ {names.get(cid, cid)}")
                        row_ids.append(cid)
                for cid in stale:
                    lb.insert("end", f"⚠ {cid}（无效，保存后移除）")
                    row_ids.append(cid)
                    lb.itemconfig(len(row_ids) - 1, foreground=T.WARN)

            def _toggle(_e=None):
                for idx in lb.curselection():
                    if idx >= len(row_ids):
                        continue
                    cid = row_ids[idx]
                    if cid not in pool:
                        continue
                    if cid in chosen:
                        chosen.remove(cid)
                    else:
                        chosen.append(cid)
                _refresh()

            def _move(delta):
                sel = list(lb.curselection())
                if not sel or sel[0] >= len(chosen):
                    return
                i = sel[0]; j = i + delta
                if 0 <= j < len(chosen):
                    chosen[i], chosen[j] = chosen[j], chosen[i]
                    _refresh(); lb.selection_set(j)

            lb.bind("<Double-Button-1>", _toggle)
            ops = tk.Frame(frame, bg=T.BG); ops.pack(fill="x", padx=10, pady=6)
            self._plain_btn(ops, "上移", icon="prev", width=6,
                            command=lambda: _move(-1)).pack(side="left", padx=2)
            self._plain_btn(ops, "下移", icon="next", width=6,
                            command=lambda: _move(1)).pack(side="left", padx=2)
            self._plain_btn(ops, "勾选/取消", width=10,
                            command=_toggle).pack(side="left", padx=2)
            _refresh()
            return frame

        nb = ttk.Notebook(w); nb.pack(fill="both", expand=True, padx=10, pady=10)
        nb.add(_order_pane(nb, "自动分发顺序（云端文档级；上=优先）",
                           state["dispatch"], dispatch_pool, dispatch_stale),
               text="分发池")
        nb.add(_order_pane(nb, "救援顺序（文档级→前置救援，逐页→本地救援）",
                           state["fallback"], fallback_pool, fallback_stale),
               text="救援链")

        page_policy = tk.Frame(nb, bg=T.BG); nb.add(page_policy, text="开关与策略")
        tk.Label(page_policy, text="引擎开关（仅列配置里已存在的 enabled 键）",
                 font=("Microsoft YaHei", 9, "bold"), anchor="w",
                 bg=T.BG, fg=T.INK).pack(fill="x", padx=12, pady=(10, 4))
        for key, value in state["enabled"].items():
            var = tk.BooleanVar(value=bool(value))
            state[f"enabled_var_{key}"] = var
            tk.Checkbutton(page_policy, text=key, variable=var, bg=T.BG, fg=T.INK,
                           selectcolor=T.SURFACE,
                           font=("Microsoft YaHei", 9)).pack(anchor="w", padx=16)
        kb = tk.Frame(page_policy, bg=T.BG); kb.pack(fill="x", padx=12, pady=6)
        mf_var = tk.BooleanVar(value=bool(state["mineru_fallback"]))
        qg_var = tk.BooleanVar(value=bool(state["policy"].quality_gate_enabled))
        tk.Checkbutton(kb, text="mineru.fallback（后置文档兜底）", variable=mf_var,
                       bg=T.BG, fg=T.INK, selectcolor=T.SURFACE,
                       font=("Microsoft YaHei", 9)).pack(side="left", padx=(0, 16))
        tk.Checkbutton(kb, text="质量门（乱码页走兜底）", variable=qg_var,
                       bg=T.BG, fg=T.INK, selectcolor=T.SURFACE,
                       font=("Microsoft YaHei", 9)).pack(side="left")

        entries: dict[str, tk.StringVar] = {}
        pol = state["policy"]
        fields = (
            ("max_lanes", "最多同时几本（0=单本串行）", spec.max_lanes),
            ("failure_threshold", "熔断失败次数", pol.failure_threshold),
            ("cooldown_seconds", "熔断冷却秒", pol.cooldown_seconds),
            ("max_cooldown_seconds", "冷却封顶秒", pol.max_cooldown_seconds),
            ("quality_failure_limit", "质检失败熔断阈值", pol.quality_failure_limit),
            ("document_fallback_wait_seconds", "主引擎恢复等待秒", pol.document_fallback_wait_seconds),
            ("document_fallback_min_pages", "文档兜底最小页数", pol.document_fallback_min_pages),
        )
        grid = tk.Frame(page_policy, bg=T.BG); grid.pack(fill="x", padx=12, pady=8)
        for row, (key, label, value) in enumerate(fields):
            tk.Label(grid, text=label, font=("Microsoft YaHei", 9), anchor="w",
                     bg=T.BG, fg=T.MUTED).grid(row=row, column=0, sticky="w", pady=2)
            var = tk.StringVar(value=str(value)); entries[key] = var
            tk.Entry(grid, textvariable=var, width=10,
                     font=("Microsoft YaHei", 9)).grid(row=row, column=1, sticky="w",
                                                       padx=8, pady=2)

        page_preview = tk.Frame(nb, bg=T.BG); nb.add(page_preview, text="生效预览")
        preview = scrolledtext.ScrolledText(
            page_preview, height=18, font=("Microsoft YaHei", 9),
            bg=T.SURFACE, fg=T.INK, wrap="word")
        preview.pack(fill="both", expand=True, padx=10, pady=10)
        preview.configure(state="disabled")

        def _build_spec():
            enabled = {}
            for k, v in state.items():
                if k.startswith("enabled_var_"):
                    enabled[k[len("enabled_var_"):]] = bool(v.get())
            return ChainConfig(
                fallback_order=tuple(state["fallback"]),
                dispatch_order=tuple(state["dispatch"]),
                max_lanes=max(0, int(entries["max_lanes"].get() or 0)),
                enabled=enabled,
                mineru_fallback=bool(mf_var.get()),
                policy=pol.__class__(
                    failure_threshold=max(1, int(entries["failure_threshold"].get() or 5)),
                    cooldown_seconds=max(0.0, float(entries["cooldown_seconds"].get() or 30)),
                    max_cooldown_seconds=max(0.0, float(entries["max_cooldown_seconds"].get() or 300)),
                    quality_failure_limit=max(1, int(entries["quality_failure_limit"].get() or 20)),
                    document_fallback_wait_seconds=max(
                        0.0, float(entries["document_fallback_wait_seconds"].get() or 120)),
                    document_fallback_min_pages=max(
                        0, int(entries["document_fallback_min_pages"].get() or 50)),
                    quality_gate_enabled=bool(qg_var.get()),
                ),
            )

        def _show_preview():
            try:
                resolved = resolve_chains(_build_spec(), cards=cards)
                lines = [
                    f"自动分发：{' → '.join(resolved.ids('dispatch')) or '（空）'}",
                    f"前置文档：{' → '.join(resolved.ids('early_document')) or '（空）'}",
                    f"本地逐页：{' → '.join(resolved.ids('local_page')) or '（空）'}",
                    f"后置文档：{' → '.join(resolved.ids('post_document')) or '（空）'}",
                    "",
                ]
                if resolved.inert:
                    lines.append("忽略项：" + "；".join(
                        f"{i.card_id}（{i.reason}）" for i in resolved.inert))
                for d in resolved.diagnostics:
                    lines.append(f"提示：{d.message}")
                lines.append("（预览：未构建引擎实例，实际批次以 CLI 解析为准）")
                text = "\n".join(lines)
            except Exception as exc:  # noqa: BLE001 — 预览失败只显示文字
                text = f"预览失败：{exc}"
            preview.configure(state="normal")
            preview.delete("1.0", "end"); preview.insert("1.0", text)
            preview.configure(state="disabled")

        nb.bind("<<NotebookTabChanged>>", lambda _e: _show_preview())
        _show_preview()

        def _save():
            try:
                new = _build_spec()
            except (TypeError, ValueError) as exc:
                messagebox.showerror("引擎链管理", f"参数不是合法数字：{exc}", parent=w)
                return
            result = save_chain_config(new, _GUI_CONFIG_FILE)
            if not result.ok:
                messagebox.showerror("写入失败", result.message, parent=w)
                return
            _local_ocr_cache = None
            self._auto_dispatch_label.config(
                text=self._auto_dispatch_text(new.dispatch_order, new.max_lanes, cards))
            self._refresh_conc_pool(new.dispatch_order, new.max_lanes)
            self._update_status("引擎链配置已保存")
            w.destroy()

        btn_row = tk.Frame(w, bg=T.BG); btn_row.pack(fill="x", padx=12, pady=8)
        self._plain_btn(btn_row, "保存", icon="save", width=10,
                        command=_save).pack(side="right", padx=4)
        self._plain_btn(btn_row, "取消", width=10,
                        command=w.destroy).pack(side="right", padx=4)

    @staticmethod
    def _auto_dispatch_text(order, lanes, cards=None):
        active, inert = _auto_dispatch_active(order, cards)
        if not active:
            return "未配置（自动分发不可用）"
        text = f"参与引擎（顺序即优先级）：{' → '.join(active)}　·　最多同时 {lanes} 本"
        # main.py:4251/4265 是「探测 max_lanes+1 个候选，补满 max_lanes 家即停」。
        if lanes >= 1 and len(active) > lanes:
            text += f"\n（探测 {lanes + 1} 个候选，补满 {lanes} 家即停）"
        elif lanes == 0:
            text += "\n（max_lanes=0：单本串行，仍按分发顺序选引擎）"
        if inert:
            text += (f"\n⚠ 已忽略无效项：{', '.join(inert)}"
                     "（无适配器，主流程不会路由到它）")
        return text

    def _edit_auto_dispatch(self):
        """弹窗：勾选参与引擎、调整顺序、设置并行上限。"""
        try:
            order, lanes = _load_auto_dispatch()
        except Exception as exc:
            messagebox.showerror("自动分发池", f"读取 config.yaml 失败：{exc}",
                                 parent=self.root)
            return
        # 候选池：只给「有真实适配器」的云端卡。自建卡/已下线卡即使写进
        # lane_order，main.py 也查不到适配器，会静默退回本地 PaddleOCR。
        adapters = _auto_pool_adapters(self.cards)
        names = {c.get("id"): c.get("name", c.get("id"))
                 for c in self.cards.get("visual_cards", []) if c.get("id")}
        pool = [cid for cid in adapters if cid in names]
        # 有适配器但卡片已删：不能勾选（选了也必然跑不通），只在说明里列出
        missing = [cid for cid in adapters if cid not in names]

        w = tk.Toplevel(self.root)
        w.title("自动分发池")
        w.geometry("480x540")
        w.transient(self.root)
        w.grab_set()

        tk.Label(w, text="勾选参与自动分发的引擎；列表顺序即优先级（上=优先）。",
                 font=("Microsoft YaHei", 9), anchor="w").pack(
            fill="x", padx=12, pady=(10, 6))

        list_frame = tk.Frame(w); list_frame.pack(fill="both", expand=True, padx=12)
        lb = tk.Listbox(list_frame, selectmode="extended", height=10,
                        font=("Microsoft YaHei", 9), exportselection=False)
        sb = tk.Scrollbar(list_frame, orient="vertical", command=lb.yview)
        lb.config(yscrollcommand=sb.set)
        lb.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        # 已选的排前面（按原顺序），未选的排后面；无效项（旧配置残留、自建卡）
        # 单独列在最后并标黄——静默丢掉它们会让用户以为「保存后什么都没变」
        chosen = [c for c in order if c in pool]
        stale = [c for c in order if c not in pool]

        def _stale_reason(cid):
            return "卡片已删除" if cid in missing else "无适配器"

        # 行号 → card_id 的显式映射（不靠显示名反查，避免重名/后缀误匹配）
        row_ids = []
        state = {"order": chosen}

        def _refresh():
            nonlocal row_ids
            lb.delete(0, "end")
            row_ids = []
            for cid in state["order"]:
                lb.insert("end", f"☑ {names.get(cid, cid)}")
                row_ids.append(cid)
            for cid in pool:
                if cid not in state["order"]:
                    lb.insert("end", f"☐ {names.get(cid, cid)}")
                    row_ids.append(cid)
            for cid in stale:
                lb.insert("end", f"⚠ {cid}（{_stale_reason(cid)}，保存后移除）")
                row_ids.append(cid)
                lb.itemconfig(len(row_ids) - 1, foreground=T.WARN)

        def _toggle(_e=None):
            sel = list(lb.curselection())
            for idx in sel:
                if idx >= len(row_ids):
                    continue
                cid = row_ids[idx]
                if cid not in pool:
                    continue        # 无效项不可勾选，只能由保存时清理
                if cid in state["order"]:
                    state["order"].remove(cid)
                else:
                    state["order"].append(cid)
            _refresh()

        _refresh()

        lb.bind("<Double-Button-1>", _toggle)

        def _move(delta):
            sel = list(lb.curselection())
            if not sel:
                return
            i = sel[0]
            # 只有「已勾选段」（前 len(order) 行）可调序；点未勾选行时不动，
            # 否则 i 会越过 order 长度导致 IndexError（复审 P1）。
            if i >= len(state["order"]):
                return
            j = i + delta
            if 0 <= j < len(state["order"]):
                state["order"][i], state["order"][j] = (
                    state["order"][j], state["order"][i])
                _refresh()
                lb.selection_set(j)

        if stale or missing:
            _hint = []
            if stale:
                _hint.append("⚠ 带警示的项没有可用适配器（主流程不会把书分给它），"
                             "保存时会从池中移除。")
            if missing:
                _hint.append(f"⚠ 以下引擎的卡片已删除，池里无法勾选：{', '.join(missing)}")
            tk.Label(w, text="\n".join(_hint), font=("Microsoft YaHei", 8),
                     fg=T.WARN, justify="left", anchor="w", wraplength=420).pack(
                fill="x", padx=12)

        ops = tk.Frame(w); ops.pack(fill="x", padx=12, pady=6)
        self._plain_btn(ops, "上移", icon="prev", width=6,
                        command=lambda: _move(-1)).pack(side="left", padx=2)
        self._plain_btn(ops, "下移", icon="next", width=6,
                        command=lambda: _move(1)).pack(side="left", padx=2)
        self._plain_btn(ops, "勾选/取消", width=10,
                        command=_toggle).pack(side="left", padx=2)

        lane_row = tk.Frame(w); lane_row.pack(fill="x", padx=12, pady=6)
        tk.Label(lane_row, text="最多同时几本：", font=("Microsoft YaHei", 9)).pack(side="left")
        lanes_var = tk.StringVar(value=str(lanes))
        tk.Spinbox(lane_row, from_=1, to=8, width=4,
                   textvariable=lanes_var, font=("Microsoft YaHei", 9)).pack(
            side="left", padx=6)
        tk.Label(lane_row, text="（实际并发 = min(此值, 可用引擎数)）",
                 font=("Microsoft YaHei", 8), fg=T.MUTED).pack(side="left")

        def _save():
            new_order = list(state["order"])
            if not new_order:
                messagebox.showwarning("自动分发池", "至少要选一个引擎", parent=w)
                return
            if stale and not messagebox.askyesno(
                    "自动分发池",
                    "以下项没有可用适配器，保存后会从池中移除：\n"
                    + "\n".join(f"· {cid}（{_stale_reason(cid)}）" for cid in stale)
                    + "\n\n继续保存？", parent=w):
                return
            try:
                new_lanes = max(1, int(lanes_var.get()))
            except ValueError:
                new_lanes = 4
            err = _save_auto_dispatch(new_order, new_lanes)
            if err:
                messagebox.showerror("写入失败", err, parent=w)
                return
            self._auto_dispatch_label.config(
                text=self._auto_dispatch_text(new_order, new_lanes, self.cards))
            self._refresh_conc_pool(new_order, new_lanes)
            self._update_status("自动分发池已保存")
            w.destroy()

        btn_row = tk.Frame(w); btn_row.pack(fill="x", padx=12, pady=12)
        self._plain_btn(btn_row, "保存", icon="save", width=8,
                        command=_save).pack(side="right", padx=4)
        self._plain_btn(btn_row, "取消", width=8,
                        command=w.destroy).pack(side="right", padx=4)

    # ═══════════════════════════════════════════════════════
    #  OCR 精度（模型通用）
    # ═══════════════════════════════════════════════════════
    DPI_AUTO_LABEL = "自动（引擎默认）"
    DPI_CHOICES = ["120", "150", "200", "240", "300"]
    IMG_QUALITY_CHOICES = ["90", "92", "95", "98"]
    # 送图编码由卡片控制的引擎（其余引擎本地直接读原图，编码设置无意义）
    IMG_QUALITY_ENGINES = {"xiaomi-ocr"}
    # 文档级引擎：整 PDF 上传解析，不经过本机页面渲染
    # auto-ocr = 自动分发卡，主路径是云端文档级（逐页兜底才渲染）
    PRECISION_DOC_LEVEL = {"mineru-ocr", "auto-ocr"}
    # 各引擎内置默认渲染 DPI（未在卡片里覆盖时的实际值，仅用于界面提示/自检）
    DEFAULT_DPI_TEXT = {
        "xiaomi-ocr": "120 DPI",
        "paddleocr": "150 DPI",
        "rapid-ocr": "150~200 DPI",
        "mineru-ocr": "不适用",
        "auto-ocr": "不适用（云端主导）",
    }
    DEFAULT_DPI_VALUE = {
        "xiaomi-ocr": 120,
        "paddleocr": 150,
        "rapid-ocr": 150,
    }

    def _build_precision_section(self, tab):
        """模型配置页「OCR 精度」区（工作槽位下方，模型通用、常驻可见）。

        作用于当前 OCR 引擎对应的卡片：设置写进 model_cards.json 卡片 extra，
        下一批次由 main.py 注入引擎（render_dpi 由 router 读取，图片编码在
        GLM / Xiaomi 适配器内生效）。
        """
        frame = self._titled_box(
            tab, "OCR 精度（模型通用 · 作用于当前 OCR 引擎）", "settings",
            padx=14, pady=10,
            bg=T.SURFACE, fg=T.INK, font=self._font(9, bold=True),
            bd=1, relief="solid", highlightbackground=T.LINE,
        )
        frame.pack(fill="x", pady=(0, 8))
        self._precision_frame = frame
        self._render_precision_section()

    def _precision_card(self):
        """当前 OCR 槽位对应的视觉卡片；未选择/卡片不存在返回 None。"""
        if not hasattr(self, "slot_vars") or "ocr" not in self.slot_vars:
            return None
        return self._find_card(self.slot_vars["ocr"].get(), "visual")

    @staticmethod
    def _extra_int(extra, key, default=0):
        try:
            return int((extra or {}).get(key) or default)
        except (TypeError, ValueError):
            return default

    def _render_precision_section(self):
        frame = getattr(self, "_precision_frame", None)
        if frame is None or not frame.winfo_exists():
            return
        for w in frame.winfo_children():
            w.destroy()

        card = self._precision_card()
        if card is None:
            self._label(frame, "（未选择 OCR 引擎）", muted=True, size=8).pack(anchor="w")
            return

        card_id = card.get("id", "")
        extra = card.get("extra") or {}
        doc_level = card_id in self.PRECISION_DOC_LEVEL
        img_ok = card_id in self.IMG_QUALITY_ENGINES and not doc_level
        dpi_now = self._extra_int(extra, "render_dpi", 0)

        head = tk.Frame(frame, bg=T.SURFACE); head.pack(fill="x")
        self._label(head, f"当前引擎：{card.get('name', card_id)}",
                    bold=True, size=9).pack(side="left")
        self._label(head, f"默认 {self.DEFAULT_DPI_TEXT.get(card_id, '引擎内置默认')}",
                    muted=True, size=8).pack(side="left", padx=8)

        row = tk.Frame(frame, bg=T.SURFACE); row.pack(fill="x", pady=(6, 2))

        self._label(row, "渲染 DPI：", muted=True, size=9).pack(side="left")
        dpi_values = [self.DPI_AUTO_LABEL] + list(self.DPI_CHOICES)
        self._dpi_var = tk.StringVar(value=str(dpi_now) if dpi_now > 0 else self.DPI_AUTO_LABEL)
        if self._dpi_var.get() not in dpi_values:
            self._dpi_var.set(self.DPI_AUTO_LABEL)
        dpi_cb = ttk.Combobox(row, textvariable=self._dpi_var, values=dpi_values,
                              state="readonly", width=16)
        dpi_cb.pack(side="left", padx=(0, 14))
        dpi_cb.bind("<<ComboboxSelected>>", lambda e: self._update_precision_hint())

        self._label(row, "图片编码：", muted=True, size=9).pack(side="left")
        self._img_quality_var = tk.StringVar(
            value=str(self._extra_int(extra, "image_quality", 95)))
        img_cb = ttk.Combobox(row, textvariable=self._img_quality_var,
                              values=list(self.IMG_QUALITY_CHOICES),
                              state="readonly", width=5)
        img_cb.pack(side="left", padx=(0, 6))
        self._label(row, "质量", muted=True, size=8).pack(side="left", padx=(0, 12))

        self._lossless_var = tk.BooleanVar(
            value=str(extra.get("image_format") or "").lower() == "png")
        lossless_cb = tk.Checkbutton(
            row, text="无损 PNG", variable=self._lossless_var,
            font=self._font(8), bg=T.SURFACE, fg=T.INK_SOFT,
            activebackground=T.SURFACE, selectcolor=T.SURFACE,
            command=self._update_precision_hint,
        )
        lossless_cb.pack(side="left")

        if doc_level:
            dpi_cb.config(state="disabled")
        if not img_ok:
            img_cb.config(state="disabled")
            lossless_cb.config(state="disabled")

        self._precision_hint = self._label(
            frame, "", muted=True, size=8, anchor="w", justify="left", wraplength=620)
        self._precision_hint.pack(fill="x", pady=(6, 0))
        self._update_precision_hint()

        btn_row = tk.Frame(frame, bg=T.SURFACE); btn_row.pack(fill="x", pady=(8, 0))
        self._btn(btn_row, "保存精度设置", self._save_precision_settings, "primary",
                  icon="save").pack(side="left")
        self._btn(btn_row, "恢复默认", self._reset_precision_settings, "ghost",
                  icon="undo").pack(side="left", padx=6)
        self._btn(btn_row, "自检送图规格", self._precision_selfcheck, "ghost",
                  icon="check-circle").pack(side="left", padx=6)

    def _update_precision_hint(self):
        hint = getattr(self, "_precision_hint", None)
        if hint is None or not hint.winfo_exists():
            return
        card = self._precision_card()
        if card is None:
            return
        card_id = card.get("id", "")
        parts = []
        if card_id in self.PRECISION_DOC_LEVEL:
            parts.append("文档级引擎整 PDF 上传解析，不经过本机页面渲染，渲染参数对它是空操作。")
        else:
            sel = getattr(self, "_dpi_var", None)
            sel = sel.get() if sel is not None else self.DPI_AUTO_LABEL
            if sel == self.DPI_AUTO_LABEL:
                parts.append(f"自动 = 用引擎内置默认（{self.DEFAULT_DPI_TEXT.get(card_id, '内置默认')}）。")
            else:
                try:
                    parts.append(
                        f"相对 120 DPI，送图像素数/耗时约 {(int(sel) / 120.0) ** 2:.1f}×"
                        "（云端引擎按像素计 token，越高越贵）。")
                except (TypeError, ValueError):
                    pass
            if card_id in self.IMG_QUALITY_ENGINES:
                if self._lossless_var.get():
                    parts.append("无损 PNG：文字边缘零压缩伪影，体积明显更大（扫描书页约 3~5 倍）。")
                else:
                    parts.append("JPEG 质量越高，小字边缘伪影越少；98 接近无损。")
            else:
                parts.append("该引擎在本地直接读取原图，图片编码设置不适用。")
        hint.config(text="  ".join(parts))

    def _save_precision_settings(self):
        card = self._precision_card()
        if card is None:
            messagebox.showinfo("提示", "请先选择 OCR 引擎")
            return
        card_id = card.get("id", "")
        if card_id in self.PRECISION_DOC_LEVEL:
            messagebox.showinfo("提示", "文档级引擎整 PDF 上传解析，暂无可调精度参数")
            return

        extra = card.setdefault("extra", {})
        sel = self._dpi_var.get()
        if sel == self.DPI_AUTO_LABEL:
            extra.pop("render_dpi", None)
        else:
            try:
                extra["render_dpi"] = int(sel)
            except (TypeError, ValueError):
                extra.pop("render_dpi", None)

        if card_id in self.IMG_QUALITY_ENGINES:
            try:
                extra["image_quality"] = int(self._img_quality_var.get())
            except (TypeError, ValueError):
                extra.pop("image_quality", None)
            if self._lossless_var.get():
                extra["image_format"] = "png"
            else:
                extra.pop("image_format", None)

        try:
            self._write_cards_file()
        except Exception as e:
            messagebox.showerror("错误", f"保存失败：{e}")
            return
        self._render_card_pools()
        self._update_status("OCR 精度设置已保存（下一批次生效）")

    def _reset_precision_settings(self):
        card = self._precision_card()
        if card is None:
            return
        extra = card.setdefault("extra", {})
        for key in ("render_dpi", "image_quality", "image_format"):
            extra.pop(key, None)
        try:
            self._write_cards_file()
        except Exception as e:
            messagebox.showerror("错误", f"保存失败：{e}")
            return
        self._render_card_pools()
        self._update_status("已恢复引擎默认精度（下一批次生效）")

    def _precision_selfcheck(self):
        """精度自检：本机按两种 DPI 渲染+编码同一页，列出送图规格差异。

        全程不调用模型、不耗额度——精度的生效点（fitz 渲染、PIL 编码）本来就在
        本机，规格差异即「参数已生效」的直接证据；模型侧识别增益需实测对照。
        """
        card = self._precision_card()
        if card is None:
            messagebox.showinfo("提示", "请先选择 OCR 引擎")
            return
        path = next((p for p in (x.strip() for x in self.input_var.get().split("|"))
                     if p and os.path.isfile(p)), None)
        if not path:
            messagebox.showinfo("精度自检", "请先在主界面导入一个 PDF 或图片，再执行自检")
            return

        card_id = card.get("id", "")
        extra = card.get("extra") or {}
        cur_dpi = self._extra_int(extra, "render_dpi", 0)
        base_dpi = self.DEFAULT_DPI_VALUE.get(card_id, 150)
        quality = self._extra_int(extra, "image_quality", 95)
        lossless = str(extra.get("image_format") or "").lower() == "png"
        self._update_status("精度自检中（仅本机渲染，不调用模型）...")

        def _run():
            try:
                if cur_dpi <= 0 or cur_dpi == base_dpi:
                    dpi_list = [cur_dpi if cur_dpi > 0 else base_dpi]
                else:
                    dpi_list = [cur_dpi, base_dpi]
                specs = [self._precision_probe(path, d, card_id, quality, lossless)
                         for d in dpi_list]
                text = self._format_precision_report(
                    path, card, specs, cur_dpi, base_dpi, quality, lossless)
                self.root.after(0, lambda t=text: (
                    self._update_status("精度自检完成"),
                    self._show_test_result(True, "精度自检", t)))
            except Exception as e:
                self.root.after(0, lambda err=e: (
                    self._update_status("精度自检失败"),
                    self._show_test_result(False, "精度自检", f"自检失败：{err}")))

        threading.Thread(target=_run, daemon=True, name="precision-selfcheck").start()

    @staticmethod
    def _precision_probe(path, dpi, card_id, quality, lossless):
        """渲染样张 + 按卡片编码参数生成送图 → {dpi,width,height,bytes,fmt}。"""
        img = render_precision_sample(path, dpi)
        spec = {"dpi": dpi, "width": img.width, "height": img.height,
                "bytes": None, "fmt": None}
        if card_id not in BatchOCRGUI.IMG_QUALITY_ENGINES:
            return spec  # 本地引擎直读原图 / 文档级上传 PDF 原件：无送图编码环节
        # 本地 llama.cpp 送图引擎（Xiaomi-OCR-0）：卡片级编码参数
        eng = BatchOCRGUI._build_local_server_engine(
            {"id": card_id,
             "extra": {"image_quality": quality,
                       "image_format": "png" if lossless else "jpeg"}})
        b64 = eng._image_to_base64(img)
        spec["bytes"] = len(b64) * 3 // 4  # base64 还原为原始字节量级
        spec["fmt"] = "PNG" if lossless else "JPEG"
        return spec

    @staticmethod
    def _format_precision_report(path, card, specs, cur_dpi, base_dpi, quality, lossless):
        fmt_text = "无损 PNG" if lossless else f"JPEG q{quality}"
        lines = [f"样张：{os.path.basename(path)}（第 1 页）",
                 f"引擎：{card.get('name', card.get('id', ''))}", ""]
        for spec in specs:
            if cur_dpi <= 0:
                tag = f"当前=自动 → 引擎默认 {spec['dpi']} DPI"
            elif spec["dpi"] == cur_dpi:
                tag = f"当前设置   {spec['dpi']} DPI"
            else:
                tag = f"引擎默认   {spec['dpi']} DPI"
            line = f"  {tag} · {fmt_text}\n    渲染 {spec['width']}×{spec['height']} px"
            if spec["bytes"]:
                line += f" · 送图 {spec['bytes'] / 1024:.0f} KB（{spec['fmt']}）"
            lines.append(line)
        if len(specs) == 2 and specs[1]["width"] and specs[1]["height"]:
            ratio = ((specs[0]["width"] * specs[0]["height"])
                     / (specs[1]["width"] * specs[1]["height"]))
            lines += ["", f"  → 送图像素 {ratio:.2f}×（云端按图片计 token，成本同比例）"]
        lines += [
            "",
            "说明：",
            "· 渲染（fitz）与图片编码（JPEG/PNG）都在本机完成，模型只接收最终图片——",
            "  上面两组尺寸/体积不同，就是参数已生效的直接证据，不存在「模型不支持」。",
            "· 模型侧是否真的识别更准，只能对照实测：同一页用两种 DPI 各跑一次比识别文本。",
            "· 混合 PDF（文本层页占比 >30%）会自动把 OCR 页 DPI 压到 ≤144，",
            "  实际值以运行日志里的 <N>dpi 为准。",
            "· 改完 DPI 重跑要勾「已有结果也重新识别」（或「强制走 OCR」），否则已缓存页不会重新识别。",
        ]
        return "\n".join(lines)

    def _build_struct_section(self, tab):
        """F3：结构恢复层编辑器——有序层列表（启用/排序/编辑/测试）。

        未配置层时明确告知「跳过 LLM 结构恢复，仍会出书」（C4 预期管理）。
        """
        frame = self._titled_box(
            tab, "结构恢复（v2 章节大纲 LLM 层，可选）", "flow",
            bg=T.SURFACE, fg=T.INK_SOFT, font=self._font(9, bold=True), padx=6, pady=4)
        frame.pack(fill="x", pady=(0, 8))
        self._struct_frame = frame
        self._btn(frame, "添加层", self._add_struct_layer, "ghost", icon="add").pack(
            anchor="e", padx=4, pady=(2, 0))
        self._render_struct_layers()

    def _build_decision_tab(self, tab=None):
        """决策模型区块（Jev 判分 + 整页复核），现挂在「模型」页第一屏。

        方法名保留兼容外部引用；2026-12-04 取消独立页签后由
        ``_build_model_tab`` 显式传入 tab_model。这里只放管理/测试，
        不改变「不接逐页热路径」的边界。
        """
        tab = tab if tab is not None else self.tab_model
        tab.configure(bg=T.BG)
        tk.Label(
            tab, text="决策模型", bg=T.BG, fg=T.INK_SOFT,
            font=self._font(10, bold=True),
        ).pack(anchor="w", pady=(0, 1))
        tk.Label(
            tab,
            text="自选 LLM：Jev 块级判分 + 整页复核。可拉模型列表、切卡、改端点与阈值。",
            bg=T.BG, fg=T.MUTED, font=self._font(8),
        ).pack(anchor="w", pady=(0, 6))
        self._build_judge_section(tab)
        self._build_review_section(tab)
        tk.Label(
            tab,
            text=("配置落 model_cards.json → judge_cards；Key 只进 .env。"
                  "脚本 scripts/jev_score.py 复用同一张判分卡。"),
            bg=T.BG, fg=T.MUTED, font=self._font(8),
            anchor="w", justify="left",
        ).pack(fill="x", pady=(4, 0))

    # ── 决策模型（Jev 块级质检）──────────────────────────────────
    def _build_judge_section(self, tab):
        frame = self._titled_box(
            tab, "Jev 块级判分（模型可选）", "chip",
            bg=T.SURFACE, fg=T.INK, font=self._font(9, bold=True),
            padx=12, pady=8, bd=1, relief="solid", highlightbackground=T.LINE)
        frame.pack(fill="x", pady=(0, 8))
        self._judge_frame = frame
        self._judge_body = tk.Frame(frame, bg=T.SURFACE)
        self._judge_body.pack(fill="x")
        self._render_judge_section()

    def _judge_cards(self):
        cards = self.cards.get("judge_cards")
        if not isinstance(cards, list):
            cards = self.cards["judge_cards"] = []
        return cards

    def _judge_card(self):
        """当前生效的 Jev 卡 = 第一张启用的非页级复核卡（与 core 同口径）。"""
        for card in self._judge_cards():
            if not isinstance(card, dict) or not card.get("enabled", True):
                continue
            if card.get("id") == "page-review" or card.get("type") == "page_review":
                continue
            return card
        return None

    def _review_card(self):
        for card in self._judge_cards():
            if isinstance(card, dict) and (
                    card.get("id") == "page-review"
                    or card.get("type") == "page_review"):
                return card
        return None

    def _resolve_card(self, card):
        """把 judge_cards 的 ref 解析成显示用合并视图（core 同款口径）。"""
        from core.ocr_judge import resolve_card_ref
        return resolve_card_ref(card, self.cards)

    def _judge_key_source(self, card):
        """返回 (card|env|None, env 变量名)。Key 只允许进 .env。"""
        if (card.get("api_key") or "").strip():
            return "card", None
        env_name = (card.get("api_key_env")
                    or (card.get("extra") or {}).get("api_key_env") or "")
        if env_name and self._struct_env_value(env_name):
            return "env", env_name
        return None, env_name or None

    def _render_judge_section(self):
        body = getattr(self, "_judge_body", None)
        if body is None:
            return
        for child in body.winfo_children():
            child.destroy()
        tk.Label(
            body,
            text="这里不是 OCR 引擎：只对「bbox 裁剪块 + 该块文本」评分，"
                 "整页图会误判，因此不接逐页热路径。可新增多张卡并切换当前生效卡。",
            font=self._font(8), fg=T.MUTED, bg=T.SURFACE,
            anchor="w", justify="left").pack(fill="x", padx=8, pady=(2, 5))
        cards = [c for c in self._judge_cards()
                 if isinstance(c, dict) and c.get("id") != "page-review"
                 and c.get("type") != "page_review"]
        if not cards:
            tk.Label(body, text="未配置判分卡。", font=self._font(8),
                     fg=T.MUTED, bg=T.SURFACE, anchor="w").pack(
                fill="x", padx=8, pady=4)
        current = self._judge_card()
        for card in cards:
            row = tk.Frame(body, bg=T.SURFACE)
            row.pack(fill="x", padx=8, pady=2)
            enabled = tk.BooleanVar(value=bool(card.get("enabled", True)))
            tk.Checkbutton(
                row, text="启用", variable=enabled,
                command=lambda v=enabled, c=card: (
                    self._toggle_judge(c, v), self._render_judge_section()),
                font=self._font(8), bg=T.SURFACE).pack(side="left")
            key_src, env_name = self._judge_key_source(self._resolve_card(card))
            # 短标记：完整的环境变量名在「编辑」里看。卡片行加了模型下拉后，
            # 再写「Key 来自 .env(XXXX)」会把右侧按钮挤出 860px 窗口。
            key_text = "Key✓" if key_src == "env" else (
                "卡内Key" if key_src == "card" else "⚠️无Key")
            mark = "【当前生效】" if card is current else ""
            shown = self._resolve_card(card)
            # 模型下拉直接放卡片行（与整页复核一致）：换模型不用进「编辑」。
            model_var = tk.StringVar(
                value=str(shown.get("model_id") or card.get("model_id") or ""))
            combo = ttk.Combobox(
                row, textvariable=model_var, state="readonly", width=20,
                values=self._llm_model_options(model_var.get()))
            combo.pack(side="left", padx=(6, 4))
            combo.bind("<<ComboboxSelected>>",
                       lambda _e, c=card, v=model_var: self._set_card_model(
                           c, v.get(), self._render_judge_section))
            # URL 只显示主机名：完整地址太长，加下拉后会把「设为当前/编辑/删除」
            # 挤出窗口（860px 第一屏实测截断）。完整值仍可在「编辑」里看。
            info = (f"{mark}{card.get('name') or card.get('id')} · {key_text}")
            if card.get("type") == "judge":
                # 协议是模型能力，不是卡片偏好：显示实际生效值，避免「以为在跑 jev」
                from core.ocr_judge import resolve_judge_mode
                _mode, _src = resolve_judge_mode(
                    shown.get("model_id") or card.get("model_id") or "",
                    (card.get("extra") or {}).get("mode"))
                info += f" · 协议={_mode}"
            # 按钮先占右侧：长文本 + expand 的 Label 会把 side="left" 的按钮挤出窗口
            self._btn(row, "删除", lambda c=card: self._delete_judge_card(c),
                      "ghost").pack(side="right", padx=2)
            self._btn(row, "编辑", lambda c=card: self._edit_judge_card(c),
                      "ghost", icon="edit").pack(side="right", padx=2)
            if card is not current and card.get("enabled", True):
                self._btn(row, "设为当前",
                          lambda c=card: self._set_current_judge(c),
                          "ghost").pack(side="right", padx=2)
            tk.Label(row, text=info, font=self._font(8), fg=T.INK_SOFT,
                     bg=T.SURFACE, anchor="w", justify="left").pack(
                side="left", padx=6, fill="x", expand=True)
            if card is current:
                row2 = tk.Frame(body, bg=T.SURFACE)
                row2.pack(fill="x", padx=8, pady=(0, 4))
                tk.Label(row2, text="通过阈值", font=self._font(8), fg=T.MUTED,
                         bg=T.SURFACE).pack(side="left")
                threshold = tk.DoubleVar(value=float(
                    (card.get("extra") or {}).get("threshold", 0.5)))
                tk.Spinbox(
                    row2, from_=0.0, to=1.0, increment=0.05, width=5,
                    textvariable=threshold, font=self._font(8),
                    command=lambda c=card, v=threshold: self._set_judge_threshold(c, v)
                ).pack(side="left", padx=5)
                tk.Label(row2, text="(prob_yes ≥ 阈值判通过)", font=self._font(8),
                         fg=T.MUTED, bg=T.SURFACE).pack(side="left", padx=(0, 10))
                self._btn(row2, "测试", self._test_judge_card, "accent",
                          icon="globe").pack(side="left", padx=2)

        self._btn(body, "添加判分卡", self._add_judge_card, "ghost",
                  icon="add").pack(anchor="w", padx=8, pady=(2, 6))

    def _set_card_model(self, card, model_id, rerender):
        """主界面直接切判分/复核模型：写卡 + 自动带出结构层连接配置。

        只改 model_id / base_url / api_key_env 三要素，不替用户做模态判断
        （判分卡选文本模型是用户自己的事）；保存后重绘该区块。

        例外：判分卡的 ``extra.mode`` 跟着模型能力走——通用 VLM 不支持
        ``minicpm_ocr_jev`` 扩展，必须同步切 generic，否则每次判分都拿到
        自由文本、报 ``invalid_response``（2026-12-08 事故面）。
        """
        mid = str(model_id or "").strip()
        if not mid or mid == str(card.get("model_id") or ""):
            return
        card["model_id"] = mid
        layer = self._struct_model_by_id(mid)
        if layer is not None:
            card["base_url"] = str(layer.get("base_url") or "").strip()
            card["api_key_env"] = str(layer.get("api_key_env") or "").strip()
        if str(card.get("type") or "") == "judge":
            from core.ocr_judge import resolve_judge_mode
            mode, _source = resolve_judge_mode(
                mid, (card.get("extra") or {}).get("mode"))
            card.setdefault("extra", {})["mode"] = mode
        self._save_cards_quiet()
        rerender()

    def _toggle_judge(self, card, enabled):
        card["enabled"] = bool(enabled.get())
        self._save_cards_quiet()

    def _set_judge_threshold(self, card, value):
        try:
            val = float(value.get())
        except (TypeError, ValueError):
            return
        card.setdefault("extra", {})["threshold"] = round(
            min(1.0, max(0.0, val)), 2)
        self._save_cards_quiet()

    def _add_judge_card(self):
        used = {str(c.get("id")) for c in self._judge_cards() if isinstance(c, dict)}
        idx = 2
        while f"jev-judge-{idx}" in used:
            idx += 1
        self._judge_cards().append({
            "id": f"jev-judge-{idx}",
            "name": f"判分卡 {idx}（OpenAI 兼容）",
            "provider": "自定义",
            "type": "judge",
            "model_id": "",
            "base_url": "https://api.modelbest.cn/v1/chat/completions",
            "api_key": "",
            "api_key_env": "MODELBEST_API_KEY",
            "builtin": False,
            "enabled": True,
            "extra": {"threshold": 0.5, "category": "text", "mode": "generic"},
        })
        self._save_cards_quiet()
        self._render_judge_section()

    def _set_current_judge(self, card):
        """设为当前 = 移到首位并启用；core 仍取第一张启用的判分卡。"""
        cards = self._judge_cards()
        if card in cards:
            cards.remove(card)
            cards.insert(0, card)
        card["enabled"] = True
        self._save_cards_quiet()
        self._render_judge_section()

    def _delete_judge_card(self, card):
        cards = self._judge_cards()
        if card not in cards:
            return
        if not messagebox.askyesno("删除判分卡",
                                   f"确定删除「{card.get('name') or card.get('id')}」？",
                                   parent=self.root):
            return
        cards.remove(card)
        removed = self.cards.setdefault("removed_builtins", [])
        if card.get("builtin") and card.get("id") and card["id"] not in removed:
            removed.append(card["id"])
        self._save_cards_quiet()
        self._render_judge_section()

    def _llm_model_options(self, current=""):
        """结构层已配模型 + 当前卡模型，供判分/复核编辑下拉直接选用。"""
        ids = []
        for layer in self._struct_layers():
            if not isinstance(layer, dict) or layer.get("enabled", False) is False:
                continue
            m = str(layer.get("model") or "").strip()
            if m and m not in ids:
                ids.append(m)
        if current and current not in ids:
            ids.insert(0, current)
        return ids

    def _struct_model_by_id(self, model_id):
        """按模型 ID 找第一张结构层卡，用来自动带出 Base URL 与 Key 环境变量。"""
        for layer in self._struct_layers():
            if isinstance(layer, dict) and str(layer.get("model") or "").strip() == model_id:
                return layer
        return None

    def _edit_judge_card(self, card):
        w = tk.Toplevel(self.root)
        w.title("编辑判分模型")
        w.geometry("640x500")
        w.transient(self.root)
        w.grab_set()
        fields = {}
        specs = (
            ("显示名称", "name", None),
            ("Base URL", "base_url", None),
            ("Key 环境变量", "api_key_env", None),
            ("API Key（留空保持 .env 现有）", "api_key", "*"),
        )
        for r, (label, key, show) in enumerate(specs):
            tk.Label(w, text=label, font=self._font(9),
                     anchor="e").grid(row=r, column=0, sticky="e", padx=8, pady=5)
            var = tk.StringVar(value=("" if key == "api_key" else card.get(key, "")))
            tk.Entry(w, textvariable=var, font=self._font(9), show=show).grid(
                row=r, column=1, columnspan=2, sticky="we", padx=8, pady=5)
            fields[key] = var

        tk.Label(w, text="模型 ID", font=self._font(9), anchor="e").grid(
            row=4, column=0, sticky="e", padx=8, pady=5)
        model_var = tk.StringVar(value=str(card.get("model_id") or ""))
        model = ttk.Combobox(
            w, textvariable=model_var,
            values=self._llm_model_options(str(card.get("model_id") or "")),
            state="normal", width=42)
        model.grid(row=4, column=1, sticky="we", padx=8, pady=5)
        fields["model_id"] = model_var

        def _on_model_picked(*_a):
            # 选结构层已配的模型 → 自动带出它的 Base URL 与 Key 环境变量，
            # 不用重新填；手输的模型不触发（保持原有手填能力）。
            mid = model_var.get().strip()
            layer = self._struct_model_by_id(mid)
            if layer is None:
                return
            fields["base_url"].set(str(layer.get("base_url") or "").strip())
            fields["api_key_env"].set(str(layer.get("api_key_env") or "").strip())

        model.bind("<<ComboboxSelected>>", _on_model_picked)

        def _fetch_models():
            base = fields["base_url"].get().strip()
            env = fields["api_key_env"].get().strip()
            from core.ocr_judge import JevError, list_models

            def _run():
                try:
                    ids = list_models(base, api_key_env=env)
                except JevError as exc:
                    # 默认参数绑定：exc 在 except 块结束后被 CPython 删除，
                    # w.after 延迟执行的 lambda 若闭包引用会 F821/NameError。
                    w.after(0, lambda e=exc: messagebox.showerror(
                        "拉取模型失败", f"{e.error_type}: {e}", parent=w))
                except Exception as exc:  # noqa: BLE001 — UI 线程外必须兜住
                    w.after(0, lambda e=exc: messagebox.showerror(
                        "拉取模型失败", str(e), parent=w))
                else:
                    def _fill():
                        model["values"] = ids
                        messagebox.showinfo(
                            "拉取模型", f"可用模型 {len(ids)} 个，已填入下拉", parent=w)
                    w.after(0, _fill)

            threading.Thread(target=_run, daemon=True, name="fetch-models").start()

        self._btn(w, "拉取模型", _fetch_models, "ghost").grid(
            row=4, column=2, padx=4, pady=5)
        tk.Label(w, text="判分协议", font=self._font(9), anchor="e").grid(
            row=5, column=0, sticky="e", padx=8, pady=5)
        mode = tk.StringVar(value=(card.get("extra") or {}).get("mode", "jev"))
        ttk.Combobox(w, textvariable=mode, values=["jev", "generic"],
                     state="readonly").grid(row=5, column=1, sticky="we", padx=8, pady=5)
        tk.Label(w, text="jev=ModelBest 专用扩展；generic=标准 VLM + JSON 判分",
                 font=self._font(8), fg=T.MUTED, bg=T.SURFACE).grid(
            row=5, column=2, sticky="w")
        tk.Label(w, text="通过阈值", font=self._font(9), anchor="e").grid(
            row=6, column=0, sticky="e", padx=8, pady=5)
        threshold = tk.StringVar(value=str(
            (card.get("extra") or {}).get("threshold", 0.5)))
        tk.Entry(w, textvariable=threshold, font=self._font(9)).grid(
            row=6, column=1, sticky="we", padx=8, pady=5)
        tk.Label(w, text="类别", font=self._font(9), anchor="e").grid(
            row=7, column=0, sticky="e", padx=8, pady=5)
        category = tk.StringVar(value=(card.get("extra") or {}).get("category", "text"))
        ttk.Combobox(w, textvariable=category, values=["text", "formula", "table"],
                     state="readonly").grid(row=7, column=1, sticky="we", padx=8, pady=5)
        enabled = tk.BooleanVar(value=bool(card.get("enabled", True)))
        tk.Checkbutton(w, text="启用", variable=enabled).grid(
            row=8, column=1, sticky="w", padx=8, pady=5)
        w.columnconfigure(1, weight=1)

        def _save():
            try:
                val = min(1.0, max(0.0, float(threshold.get())))
            except ValueError:
                messagebox.showerror("参数错误", "阈值必须是 0~1 的数字", parent=w)
                return
            card.update({
                "name": fields["name"].get().strip() or card.get("name"),
                "base_url": fields["base_url"].get().strip(),
                "model_id": fields["model_id"].get().strip(),
                "api_key_env": fields["api_key_env"].get().strip(),
                "enabled": bool(enabled.get()),
            })
            card.setdefault("extra", {}).update({
                "threshold": round(val, 2),
                "category": category.get() or "text",
                "mode": mode.get() if mode.get() in ("jev", "generic") else "jev",
            })
            key = fields["api_key"].get().strip()
            if key:
                card["api_key"] = key
            self._scrub_card_keys()
            self._save_cards()
            self._render_judge_section()
            w.destroy()

        btns = tk.Frame(w)
        btns.grid(row=10, column=0, columnspan=3, pady=12)
        self._btn(btns, "保存", _save, "primary", icon="save").pack(side="left", padx=5)
        self._btn(btns, "取消", w.destroy, "ghost").pack(side="left", padx=5)

    def _test_judge_card(self):
        from core.ocr_judge import build_judge_client, JevError
        card = self._judge_card()
        if card is None:
            messagebox.showwarning("决策模型", "尚未配置决策模型卡片")
            return
        try:
            client = build_judge_client(self.cards)
            if not client.available:
                messagebox.showwarning(
                    "决策模型", f"缺少 {client.api_key_env}，请先在 .env 配置 Key")
                return
            from PIL import Image, ImageDraw, ImageFont
            import io
            text = "价值哲学对犯罪论的影响"
            img = Image.new("RGB", (1000, 300), "white")
            draw = ImageDraw.Draw(img)
            font = None
            for path in ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf"):
                try:
                    font = ImageFont.truetype(path, 36)
                    break
                except OSError:
                    continue
            draw.text((30, 100), text, fill="black", font=font)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            category = (card.get("extra") or {}).get("category", "text")
            res = client.score(buf.getvalue(), text, category=category)
            messagebox.showinfo(
                "决策模型测试",
                f"prob_yes = {res['prob_yes']:.6f}\n"
                f"verdict = {res['verdict']}\n"
                f"阈值 = {client.threshold:.2f}")
        except JevError as exc:
            messagebox.showerror("决策模型测试失败", f"{exc.error_type}: {exc}")
        except Exception as exc:
            messagebox.showerror("决策模型测试失败", str(exc))

    def _fetch_models_into(self, parent, combo, base_get, env_get):
        """后台拉取 OpenAI 兼容 /v1/models，成功回填下拉，失败只提示不改卡片。"""
        from core.ocr_judge import JevError, list_models

        def _run():
            try:
                ids = list_models(base_get(), api_key_env=env_get())
            except JevError as exc:
                # 默认参数绑定：exc 在 except 块结束后被删除，after 延迟执行
                # 的 lambda 闭包会 F821（verify.ps1 抓到，2026-12-04）。
                parent.after(0, lambda e=exc: messagebox.showerror(
                    "拉取模型失败", f"{e.error_type}: {e}", parent=parent))
            except Exception as exc:  # noqa: BLE001 — 后台线程必须兜住
                parent.after(0, lambda e=exc: messagebox.showerror(
                    "拉取模型失败", str(e), parent=parent))
            else:
                def _fill():
                    combo["values"] = ids
                    messagebox.showinfo(
                        "拉取模型", f"可用模型 {len(ids)} 个，已填入下拉", parent=parent)
                parent.after(0, _fill)

        threading.Thread(target=_run, daemon=True, name="fetch-models").start()

    def _build_review_section(self, tab):
        frame = self._titled_box(
            tab, "整页复核（完结后 VLM，只出报告）", "chip",
            bg=T.SURFACE, fg=T.INK, font=self._font(9, bold=True),
            padx=12, pady=8, bd=1, relief="solid", highlightbackground=T.LINE)
        frame.pack(fill="x", pady=(0, 8))
        self._review_body = tk.Frame(frame, bg=T.SURFACE)
        self._review_body.pack(fill="x")
        self._render_review_section()

    def _render_review_section(self):
        body = getattr(self, "_review_body", None)
        if body is None:
            return
        for child in body.winfo_children():
            child.destroy()
        card = self._review_card()
        tk.Label(
            body,
            text="每本书完结后抽正文页，把整页图与存库文字交给 VLM 对照；"
                 "不写库、不改交付结论。配置落 model_cards.json，不写 config.yaml。",
            font=self._font(8), fg=T.MUTED, bg=T.SURFACE,
            anchor="w", justify="left").pack(fill="x", padx=8, pady=(2, 5))
        judge_card = self._judge_card()
        jev_on = judge_card is not None

        def _card_model(c):
            """生效卡实际用的模型名（ref 卡要解析后再取）。"""
            if not isinstance(c, dict):
                return ""
            return str(self._resolve_card(c).get("model_id")
                       or c.get("model_id") or "")

        rv_on = bool(card and card.get("enabled", False))
        _jm, _rm = _card_model(judge_card), _card_model(card)
        jev_desc = f"开（{_jm}）" if jev_on and _jm else ("开" if jev_on else "关")
        rv_desc = f"开（{_rm}）" if rv_on and _rm else ("开" if rv_on else "关")
        tk.Label(
            body,
            text=(f"当前生效：Jev 判分 {jev_desc}"
                  f" · 完结复核 {rv_desc}"
                  f"（改动下次批次生效）"),
            font=self._font(8), fg=T.INK_SOFT, bg=T.SURFACE,
            anchor="w", justify="left").pack(fill="x", padx=8, pady=(0, 3))
        if card is None:
            tk.Label(body, text="未配置整页复核卡。", font=self._font(8),
                     fg=T.MUTED, bg=T.SURFACE, anchor="w").pack(
                fill="x", padx=8, pady=4)
            self._btn(body, "添加整页复核卡", self._add_review_card,
                      "ghost", icon="add").pack(anchor="w", padx=8, pady=(0, 6))
            return
        row = tk.Frame(body, bg=T.SURFACE)
        row.pack(fill="x", padx=8, pady=2)
        # 默认关与上面状态行、core 的 fail-closed 一致：缺 enabled 字段时
        # 勾选框不能显示「已启用」而状态行写「关」。
        enabled = tk.BooleanVar(value=bool(card.get("enabled", False)))
        tk.Checkbutton(
            row, text="启用", variable=enabled,
            command=lambda v=enabled: (
                self._toggle_judge(card, v), self._render_review_section()),
            font=self._font(8), bg=T.SURFACE).pack(side="left")
        extra = card.get("extra") or {}
        shown = self._resolve_card(card)
        # 模型下拉直接放卡片行：换模型不必再点「编辑」进对话框（用户 2026-12-04
        # 反馈「整页复核不能选择现成 LLM」——功能其实在编辑框里，是入口太深）。
        tk.Label(row, text="模型", font=self._font(8), fg=T.MUTED,
                 bg=T.SURFACE).pack(side="left", padx=(8, 2))
        model_var = tk.StringVar(
            value=str(shown.get("model_id") or card.get("model_id") or ""))
        combo = ttk.Combobox(
            row, textvariable=model_var, state="readonly", width=22,
            values=self._llm_model_options(model_var.get()))
        combo.pack(side="left", padx=(0, 6))
        combo.bind("<<ComboboxSelected>>",
                   lambda _e, c=card, v=model_var: self._set_card_model(
                       c, v.get(), self._render_review_section))
        self._btn(row, "编辑", lambda: self._edit_review_card(card),
                  "ghost", icon="edit").pack(side="right", padx=2)
        # 详细配置单独一行：与下拉同行会被挤出窗口（860px 第一屏实测截断）
        detail = tk.Frame(body, bg=T.SURFACE)
        detail.pack(fill="x", padx=8, pady=(0, 3))
        from urllib.parse import urlparse
        _base = str(shown.get("base_url") or "")
        _host = urlparse(_base).netloc or _base
        info = (f"@ {_host}"
                f" · 抽 {extra.get('pages', 10)} 页 · 阈值 {extra.get('threshold', 0.3)}"
                f" · Key 环境变量 {shown.get('api_key_env') or ''}"
                f" · 改动下次批次生效")
        tk.Label(detail, text=info, font=self._font(8), fg=T.INK_SOFT,
                 bg=T.SURFACE, anchor="w", justify="left").pack(
            side="left", padx=(26, 0))

    def _add_review_card(self):
        self._judge_cards().append({
            "id": "page-review", "name": "整页复核（VLM）", "type": "page_review",
            "model_id": "mimo-v2.6-flash",
            "base_url": "https://tokenrhythm.studio/v1/chat/completions",
            "api_key": "", "api_key_env": "TOKENRHYTHM_API_KEY",
            "builtin": True, "enabled": True,
            "extra": {"pages": 10, "threshold": 0.3, "dpi": 150, "max_side": 1600},
        })
        self._save_cards_quiet()
        self._render_review_section()

    def _edit_review_card(self, card):
        w = tk.Toplevel(self.root)
        w.title("编辑整页复核模型")
        w.geometry("640x400")
        w.transient(self.root)
        w.grab_set()
        fields = {}
        specs = (
            ("显示名称", "name"), ("Base URL", "base_url"),
            ("Key 环境变量", "api_key_env"),
            ("API Key（留空保持 .env 现有）", "api_key"),
        )
        for r, (label, key) in enumerate(specs):
            tk.Label(w, text=label, font=self._font(9), anchor="e").grid(
                row=r, column=0, sticky="e", padx=8, pady=5)
            var = tk.StringVar(value=("" if key == "api_key" else str(card.get(key) or "")))
            tk.Entry(w, textvariable=var, font=self._font(9),
                     show="*" if key == "api_key" else None).grid(
                row=r, column=1, columnspan=2, sticky="we", padx=8, pady=5)
            fields[key] = var
        tk.Label(w, text="模型 ID", font=self._font(9), anchor="e").grid(
            row=4, column=0, sticky="e", padx=8, pady=5)
        model_var = tk.StringVar(value=str(card.get("model_id") or ""))
        combo = ttk.Combobox(w, textvariable=model_var, state="normal", width=42,
                             values=self._llm_model_options(str(card.get("model_id") or "")))
        combo.grid(row=4, column=1, sticky="we", padx=8, pady=5)

        def _on_model_picked(*_a):
            mid = model_var.get().strip()
            layer = self._struct_model_by_id(mid)
            if layer is None:
                return
            fields["base_url"].set(str(layer.get("base_url") or "").strip())
            fields["api_key_env"].set(str(layer.get("api_key_env") or "").strip())

        combo.bind("<<ComboboxSelected>>", _on_model_picked)
        self._btn(w, "拉取模型",
                  lambda: self._fetch_models_into(
                      w, combo, lambda: fields["base_url"].get().strip(),
                      lambda: fields["api_key_env"].get().strip()),
                  "ghost").grid(row=4, column=2, padx=4, pady=5)
        extra = card.get("extra") or {}
        tk.Label(w, text="抽页数 (1~30)", font=self._font(9), anchor="e").grid(
            row=5, column=0, sticky="e", padx=8, pady=5)
        pages = tk.StringVar(value=str(extra.get("pages", 10)))
        tk.Entry(w, textvariable=pages, font=self._font(9)).grid(
            row=5, column=1, sticky="we", padx=8, pady=5)
        tk.Label(w, text="疑似阈值 (0~1)", font=self._font(9), anchor="e").grid(
            row=6, column=0, sticky="e", padx=8, pady=5)
        threshold = tk.StringVar(value=str(extra.get("threshold", 0.3)))
        tk.Entry(w, textvariable=threshold, font=self._font(9)).grid(
            row=6, column=1, sticky="we", padx=8, pady=5)
        enabled = tk.BooleanVar(value=bool(card.get("enabled", True)))
        tk.Checkbutton(w, text="启用", variable=enabled).grid(
            row=7, column=1, sticky="w", padx=8, pady=5)
        w.columnconfigure(1, weight=1)

        def _save():
            try:
                n = min(30, max(1, int(pages.get())))
                val = min(1.0, max(0.0, float(threshold.get())))
            except ValueError:
                messagebox.showerror("参数错误", "抽页数需整数、阈值需 0~1 数字", parent=w)
                return
            card.update({
                "name": fields["name"].get().strip() or card.get("name"),
                "model_id": model_var.get().strip(),
                "base_url": fields["base_url"].get().strip(),
                "api_key_env": fields["api_key_env"].get().strip(),
                "enabled": bool(enabled.get()),
            })
            card.setdefault("extra", {}).update({
                "pages": n, "threshold": round(val, 2),
                "dpi": extra.get("dpi", 150), "max_side": extra.get("max_side", 1600),
            })
            key = fields["api_key"].get().strip()
            if key:
                card["api_key"] = key
            self._scrub_card_keys()
            self._save_cards()
            self._render_review_section()
            w.destroy()

        btns = tk.Frame(w)
        btns.grid(row=9, column=0, columnspan=3, pady=12)
        self._btn(btns, "保存", _save, "primary", icon="save").pack(side="left", padx=5)
        self._btn(btns, "取消", w.destroy, "ghost").pack(side="left", padx=5)

    def _struct_layers(self):
        sc = self.cards.get("struct_cards")
        if not isinstance(sc, dict):
            sc = self.cards["struct_cards"] = {"layers": []}
        if not isinstance(sc.get("layers"), list):
            sc["layers"] = []
        return sc["layers"]

    def _struct_env_value(self, name):
        """结构层用的 .env 取值：os.environ 优先，缺失时回落文件直读（_env_value）。

        双通道是刻意的：os.environ 依赖 load_env() 已被调用，文件直读不依赖；
        两者都查可避免界面/测试因加载时序问题误判成「无 Key」。
        """
        if not name:
            return ""
        return (os.getenv(name) or "").strip() or self._env_value(name)

    def _struct_layer_key(self, layer):
        """按 load_struct_layers 的口径解析该层实际生效的 Key。

        顺序与 core.generation.providers.load_struct_layers 一致：
        层内 api_key > 层指定 api_key_env 的环境变量 > 全局 STRUCT_LLM_API_KEY。
        GUI 的「测试」按钮必须走这个口径，否则 Key 只存 .env 时测试必然误报失败。
        """
        card_key = (layer.get("api_key") or "").strip()
        if card_key:
            return card_key
        var = (layer.get("api_key_env") or "").strip()
        if var:
            env_key = self._struct_env_value(var)
            if env_key:
                return env_key
        return self._struct_env_value("STRUCT_LLM_API_KEY")

    def _struct_key_source(self, layer):
        """结构层 Key 的来源：("card", None) / ("env", 变量名) / (None, None)。

        与 load_struct_layers 的解析顺序保持一致：层内显式 api_key >
        api_key_env 指定变量 > 全局 STRUCT_LLM_API_KEY。
        卡片里不再放 Key 时（Key 存 .env），这里仍能正确显示「已配置」，
        避免界面显示「无 Key」诱导用户把 Key 重抄回卡片。
        """
        if (layer.get("api_key") or "").strip():
            return "card", None
        var = (layer.get("api_key_env") or "").strip()
        if var and self._struct_env_value(var):
            return "env", var
        if self._struct_env_value("STRUCT_LLM_API_KEY"):
            return "env", "STRUCT_LLM_API_KEY"
        return None, None

    def _render_struct_layers(self):
        frame = getattr(self, "_struct_frame", None)
        if frame is None:
            return
        for child in frame.winfo_children():
            if isinstance(child, tk.Button):
                continue
            child.destroy()
        # UI 层说明：这块最容易被误认成 OCR 引擎，必须常驻讲清楚（用户 09-18 反馈）
        tk.Label(
            frame,
            text="这里不是 OCR 引擎，别和上面的「工作槽位」搞混：\n"
                 "· OCR 只负责把每一页变成文字；下面这几层是「结构恢复」——把前 40 页里"
                 "筛出的标题行、目录页与正文开头交给 LLM，推断「第几章在第几页」，"
                 "成品才有目录和章节划分（不改写正文）。\n"
                 "· 按 L1 → L2 → L3 顺序逐层尝试：上层失败自动换下层，全失败就降级出书"
                 "（用标题硬切或整本一章，并标「需复核」），不会假装成品。\n"
                 "· 每本书只调 1 次左右（不是每页），成本远低于 OCR。不配也能出书，配了章节质量更好。",
            font=self._font(8), fg=T.MUTED, bg=T.SURFACE,
            anchor="w", justify="left").pack(fill="x", padx=8, pady=(4, 6))
        layers = self._struct_layers()
        if not layers:
            tk.Label(
                frame,
                text="未配置结构恢复层：跳过 LLM 结构恢复，章节将依赖引擎标题或整本一章（仍会出书）。\n"
                     "配置后每本书约 1 次文本调用（非每页），成本远低于 OCR。",
                font=self._font(8), fg=T.MUTED, bg=T.SURFACE,
                anchor="w", justify="left").pack(fill="x", padx=8, pady=6)
            return
        for i, l in enumerate(layers):
            row = tk.Frame(frame, bg=T.SURFACE)
            row.pack(fill="x", padx=6, pady=2)
            enabled = tk.BooleanVar(value=bool(l.get("enabled", True)))

            def _toggle(v=enabled, idx=i):
                self._struct_layers()[idx]["enabled"] = v.get()
                self._save_cards_quiet()

            tk.Checkbutton(row, text=f"L{i + 1}", variable=enabled, command=_toggle,
                           font=self._font(8), bg=T.SURFACE).pack(side="left")
            info = f"{l.get('name') or f'L{i + 1}'} · {l.get('model', '')} @ {l.get('base_url', '')}"
            key_src, key_var = self._struct_key_source(l)
            has_key = key_src is not None
            key_img = self._icon("key" if has_key else "warning", 12,
                                 T.SUCCESS if has_key else T.WARN)
            if key_src == "env":
                # Key 在 .env，不在卡片：明确标出来源，避免误判「无Key」而重抄
                info += f" · Key 来自 .env({key_var})"
            elif key_img is not None:
                tk.Label(row, image=key_img, bg=T.SURFACE).pack(side="left", padx=(6, 2))
            else:
                info += " · 🔑" if has_key else " · ⚠️无Key"
            tk.Label(row, text=info, font=self._font(8), fg=T.INK_SOFT,
                     bg=T.SURFACE, anchor="w").pack(side="left", padx=6, fill="x",
                                                    expand=True)
            for text, cmd, icon in (
                    ("↑", lambda idx=i: self._move_struct_layer(idx, -1), "upload"),
                    ("↓", lambda idx=i: self._move_struct_layer(idx, 1), "download"),
                    ("编辑", lambda idx=i: self._edit_struct_layer(idx), "edit"),
                    ("测试", lambda idx=i: self._test_struct_layer(idx), "globe"),
                    ("删除", lambda idx=i: self._del_struct_layer(idx), "trash")):
                self._plain_btn(row, text, icon=icon, font=self._font(8),
                                width=4 if len(text) > 1 else 2,
                                command=cmd).pack(side="left", padx=1)

    def _write_cards_file(self):
        """原子写：同目录临时文件 + fsync + os.replace，避免子进程读到半截 JSON。"""
        payload = json.dumps(self.cards, ensure_ascii=False, indent=2)
        atomic_write_text(MODEL_CARDS_FILE, payload)

    def _save_cards_quiet(self):
        self._scrub_card_keys()
        self._write_cards_file()
        self._sync_env_file()

    def _add_struct_layer(self):
        self._struct_layers().append({
            "base_url": "https://open.bigmodel.cn/api/paas/v4",
            "api_key": "", "model": "", "enabled": True, "name": "",
        })
        self._save_cards_quiet()
        self._render_struct_layers()
        self._edit_struct_layer(len(self._struct_layers()) - 1)

    def _del_struct_layer(self, idx):
        layers = self._struct_layers()
        if 0 <= idx < len(layers):
            layers.pop(idx)
            self._save_cards_quiet()
            self._render_struct_layers()

    def _move_struct_layer(self, idx, delta):
        layers = self._struct_layers()
        j = idx + delta
        if 0 <= idx < len(layers) and 0 <= j < len(layers):
            layers[idx], layers[j] = layers[j], layers[idx]
            self._save_cards_quiet()
            self._render_struct_layers()

    def _edit_struct_layer(self, idx):
        layer = self._struct_layers()[idx]
        w = tk.Toplevel(self.root)
        w.title(f"编辑结构恢复层 L{idx + 1}")
        w.geometry("520x300")
        w.transient(self.root)
        w.grab_set()
        fields = {}
        for r, (label, key, show) in enumerate((
                ("名称(可选)", "name", None),
                ("Base URL", "base_url", None),
                ("模型ID", "model", None),
                ("API Key", "api_key", "*"))):
            tk.Label(w, text=f"{label}：", font=("Microsoft YaHei", 9),
                     anchor="e").grid(row=r, column=0, padx=8, pady=6, sticky="e")
            fields[key] = tk.StringVar(value=layer.get(key, ""))
            tk.Entry(w, textvariable=fields[key], width=36,
                     show=show).grid(row=r, column=1, padx=8, pady=6, sticky="w")

        # Key 来源提示：Key 存 .env 时输入框本就是空的，必须讲清楚
        # 「留空 = 继续用 .env」，否则用户会以为 Key 丢了而重抄回卡片。
        _src, _var = self._struct_key_source(layer)
        if _src == "env":
            _hint = f"Key 已配置好（来源：.env 的 {_var}）。留空即继续使用，无需重填。"
        else:
            _hint = "留空 = 该层无 Key，调用时会跳过本层。"
        tk.Label(w, text=_hint, font=("Microsoft YaHei", 8), fg=T.MUTED,
                 anchor="w", justify="left", wraplength=430).grid(
            row=4, column=0, columnspan=2, padx=8, sticky="w")

        def _save():
            for k, v in fields.items():
                val = v.get().strip()
                if k == "api_key" and not val:
                    # 留空 → 保持「无卡片 Key」，继续走 .env 解析
                    # （api_key_env / STRUCT_LLM_API_KEY），不动 api_key_env 字段
                    layer["api_key"] = ""
                    continue
                layer[k] = val
            self._save_cards_quiet()
            self._render_struct_layers()
            w.destroy()

        tk.Button(w, text="保存", command=_save, bg=T.PRIMARY, fg=T.PRIMARY_FG,
                  font=("Microsoft YaHei", 9), width=10).grid(row=5, column=0,
                                                              columnspan=2, pady=12)

    def _test_struct_layer(self, idx):
        layer = self._struct_layers()[idx]

        def _run():
            import requests as _req
            base = _normalize_url(layer.get("base_url"))
            endpoint = base if base.endswith("/chat/completions") \
                else base + "/chat/completions"
            key = self._struct_layer_key(layer)
            model = layer.get("model") or ""
            name = f"结构层 L{idx + 1}"
            if not (key and model and base):
                self.root.after(0, lambda: self._show_test_result(
                    False, name, "配置不全（Base URL / 模型 / API Key）", None))
                return
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": "回复：OK"}],
                # 256 而非 8：推理模型即使不关思考也要先把思考写完才出正文，
                # 额度给太小会把「其实能通」的层误判成失败（09-18 实测 L3：
                # max_tokens=8 恒空、256 正常返回，正式管线实际用 8192）
                "max_tokens": 256, "temperature": 0,
            }
            # 层里配了关思考开关才传（不支持的端点传了会 400）；没配就按正式
            # 调用口径原样测——测出来的才是这层实际出书时的真实表现。
            effort = layer.get("reasoning_effort")
            if effort:
                payload["reasoning_effort"] = effort
            try:
                resp = _req.post(endpoint, json=payload,
                                 headers={"Authorization": f"Bearer {key}",
                                          "Content-Type": "application/json"},
                                 timeout=(10, 30), proxies={"http": None, "https": None})
                if resp.status_code == 200:
                    data = resp.json() if resp.text else {}
                    ch = (data.get("choices") or [])
                    msg = (ch[0].get("message") or {}) if ch else {}
                    content = (msg.get("content") or "").strip()
                    reasoning = (msg.get("reasoning_content") or "").strip()
                    if content:
                        self.root.after(0, lambda: self._show_test_result(
                            True, name,
                            f"端点: {endpoint}\n模型: {model}\n返回: {content[:60]}", None))
                    elif reasoning:
                        # 坑点 7 经典症状：推理模型把 token 全烧在思考里 → 正文恒空。
                        # 端点其实连通，笼统报「连接失败」会让人查错方向。
                        if not effort:
                            hint = ("端点连通，但正文为空：该模型把 token 全用在思考"
                                    "(reasoning)上。\n结构恢复要求严格 JSON，正文恒空 → "
                                    "这一层实际永远失败。\n修复：点「编辑」把 "
                                    "reasoning_effort 设为 none。")
                        else:
                            hint = ("端点连通，但正文为空：思考仍未被关掉。\n"
                                    "修复：确认该端点支持 reasoning_effort=none，"
                                    "或改用非推理模型。")
                        self.root.after(0, lambda: self._show_test_result(
                            False, name, hint, None))
                    else:
                        self.root.after(0, lambda: self._show_test_result(
                            False, name,
                            f"端点: {endpoint}\n模型: {model}\n返回 200 但正文为空",
                            None))
                else:
                    self.root.after(0, lambda: self._show_test_result(
                        False, name,
                        f"端点: {endpoint}\nHTTP {resp.status_code}\n{resp.text[:200]}",
                        None))
            except Exception as e:
                # except 变量在块结束即被清理，而 after(0, lambda) 是延迟回调：
                # 直接在 lambda 里读 e 会抛 NameError（ruff F821 抓到）。先取值。
                err = str(e)[:200]
                self.root.after(0, lambda: self._show_test_result(
                    False, name, f"端点: {endpoint}\n连接失败: {err}", None))

        threading.Thread(target=_run, daemon=True).start()

    def _render_card_pools(self):
        if hasattr(self, "slot_combos") and "ocr" in self.slot_combos:
            for slot_key, pool_type in [("ocr", "visual")]:
                usable_ids = self._usable_ids(pool_type)
                # 只展示有 Key/本地可用的卡片，显示名与 id 的映射同步刷新
                pool_key = "visual_cards" if pool_type == "visual" else "text_cards"
                all_options = card_display_options(self.cards, pool_key)
                options = [(lab, cid) for lab, cid in all_options if cid in usable_ids]
                labels = [lab for lab, _ in options]
                label2id = dict(options)
                self.slot_combos[slot_key]["values"] = labels
                self.slot_label_maps[slot_key] = label2id
                label_var = self.slot_label_vars.get(slot_key)
                if label_var is not None:
                    cid_now = self.slot_vars[slot_key].get()
                    label_var.set(next(
                        (lab for lab, c in options if c == cid_now), cid_now))

                current_id = self.slot_vars[slot_key].get()
                current_card = self._find_card(current_id, pool_type)
                if current_card and not self._card_has_key(current_card):
                    fallback = options[0][1] if options else ""
                    if fallback and fallback != current_id:
                        self.slot_vars[slot_key].set(fallback)

                if hasattr(self, "slot_hints") and slot_key in self.slot_hints:
                    hint = self.slot_hints[slot_key]
                    if not usable_ids:
                        hint.config(text=" 无可用卡片（请到下方卡片池填 API Key）")
                        self._inline_icon(hint, "warning", T.WARN)
                    else:
                        self._inline_icon(hint, None)
                        hint.config(text="")

        for frame in [self.visual_pool_frame]:
            for w in frame.winfo_children():
                w.destroy()

        active_ocr = self.slot_vars["ocr"].get()

        self._render_pool(self.visual_pool_frame, "visual_cards",
                          active_ids={active_ocr}, is_visual=True)

        # 卡片池重渲染后同步精度区（槽位/卡片参数可能已变）
        self._render_precision_section()

    def _render_pool(self, parent, pool_key, active_ids, is_visual):
        cards = self.cards.get(pool_key, [])

        legend = tk.Frame(parent, bg=T.SURFACE)
        legend.pack(fill="x", pady=(0, 2), padx=2)
        for icon_name, text, color in (("check-circle", "已填 Key", T.SUCCESS),
                                       ("warning", "未填 Key", T.WARN),
                                       ("chip", "本地引擎（免 Key）", T.SUCCESS)):
            item = tk.Frame(legend, bg=T.SURFACE)
            item.pack(side="left", padx=(0, 14))
            img = self._icon(icon_name, 12, color)
            if img is not None:
                tk.Label(item, image=img, bg=T.SURFACE).pack(side="left", padx=(0, 4))
            tk.Label(item, text=text, font=self._font(8), bg=T.SURFACE,
                     fg=T.MUTED, anchor="w").pack(side="left")

        for card in cards:
            card_id = card["id"]
            is_active = card_id in active_ids
            is_local = card.get("is_local", False)
            has_key = self._card_has_key(card)

            # 池卡多把 Key 时状态直接写「池 N 把」：只显示「已填」会掩盖轮换过期
            pool_n = 0
            if not is_local:
                _pe = self._pool_env_for_card(card)
                if _pe:
                    pool_n = len(normalize_key_pool(self._env_value(_pe)))

            if is_active:
                bg, fg_active, border = T.ACTIVE, T.INK, T.ACCENT
            elif is_local:
                bg, fg_active, border = T.LOCAL_CARD, T.INK_SOFT, T.LINE
            else:
                bg, fg_active, border = T.IDLE_CARD, T.INK_SOFT, T.LINE

            card_frame = tk.Frame(
                parent, bg=bg, bd=0, relief="flat", padx=12, pady=10,
                highlightthickness=1, highlightbackground=border, highlightcolor=T.ACCENT,
            )
            card_frame.pack(fill="x", pady=4, padx=2)

            # 卡片状态标识与图例同源：已填 Key / 未填 Key / 本地引擎
            # 自动分发卡是编排层：自己没有 Key，用的是背后云端引擎的 Key，
            # 显示「已填 API Key」会让人以为要在它上面填一把。
            is_auto = bool((card.get("extra") or {}).get("auto_dispatch"))
            if is_auto or is_local:
                mark_icon, mark_color = "chip", T.SUCCESS
            elif has_key:
                mark_icon, mark_color = "check-circle", T.SUCCESS
            else:
                mark_icon, mark_color = "warning", T.WARN

            name_row = tk.Frame(card_frame, bg=bg)
            name_row.pack(fill="x")
            mark_img = self._icon(mark_icon, 13, mark_color)
            if mark_img is not None:
                tk.Label(name_row, image=mark_img, bg=bg).pack(side="left", padx=(0, 5))

            if is_auto:
                status_text, status_color = "编排层 · 用云端引擎的 Key", T.SUCCESS
            elif is_local:
                status_text, status_color = "本地引擎 · 免 Key", T.SUCCESS
            elif has_key:
                status_text = f"API Key 池 {pool_n} 把" if pool_n > 1 else "已填 API Key"
                status_color = T.SUCCESS
            else:
                status_text, status_color = " 未填 API Key", T.WARN
            status_label = tk.Label(
                name_row, text=status_text, font=self._font(8, bold=True),
                bg=bg, fg=status_color, anchor="e", compound="left",
            )
            status_label.pack(side="right")
            if not (is_local or has_key):
                self._inline_icon(status_label, "warning", T.WARN)
            if self._is_local_server_card(card):
                # 本地 llama-server 真实状态：后台探测（health 1.5s 超时），
                # 不阻塞 UI；可手动「拉起服务」（_launch_local_server），
                # 批次装配时 main.py 仍会自动预热
                self._refresh_local_server_status_async(card, status_label, bg)

            slot_tags = []
            if card_id == self.slot_vars["ocr"].get():
                slot_tags.append("[OCR]")
            tag_text = " " + " ".join(slot_tags) if slot_tags else ""

            name_text = f"{card['name']}{tag_text}"
            if mark_img is None:      # 图标不可用时退回字符标识
                name_text = f"{'◆' if is_local else ('●' if has_key else '○')}  {name_text}"
            tk.Label(
                name_row, text=name_text, font=self._font(10, bold=True),
                bg=bg, fg=fg_active, anchor="w",
            ).pack(side="left")

            sub_row = tk.Frame(card_frame, bg=bg)
            sub_row.pack(fill="x", pady=(2, 0))
            sub_text = card.get("model_id", "")
            if is_local:
                sub_text = "本地免配置"
            elif card.get("provider"):
                sub_text = f"{card['provider']} · {sub_text}"
            # 精度覆盖可见化（卡片池一眼看到是否被改过默认渲染参数）
            _extra = card.get("extra") or {}
            _bits = []
            _dpi = self._extra_int(_extra, "render_dpi", 0)
            if _dpi > 0:
                _bits.append(f"{_dpi} DPI")
            if _dpi > 0 and str(_extra.get("image_format") or "").lower() == "png":
                _bits.append("无损 PNG")
            elif _dpi > 0:
                _bits.append(f"JPEG q{self._extra_int(_extra, 'image_quality', 95)}")
            if _bits:
                sub_text = f"{sub_text} · {' · '.join(_bits)}" if sub_text else " · ".join(_bits)
            tk.Label(
                sub_row, text=sub_text, font=self._font(8),
                bg=bg, fg=T.MUTED, anchor="w",
            ).pack(side="left")

            # 额度/优惠备注：三个云引擎各有各的计费方式（按份/按页/限免），
            # 写在卡片上，避免"以为都是按本算"（2026-11-25 计费口径事故）。
            note_text = (card.get("note") or "").strip()
            if note_text:
                note_row = tk.Frame(card_frame, bg=bg)
                note_row.pack(fill="x", pady=(1, 0))
                promo = ("免费" in note_text or "限免" in note_text)
                tk.Label(
                    note_row, text=f"※ {note_text}", font=self._font(8),
                    bg=bg, fg=(T.WARN if promo else T.MUTED), anchor="w",
                    justify="left", wraplength=520,
                ).pack(side="left")

            btn_row = tk.Frame(card_frame, bg=bg)
            btn_row.pack(fill="x", pady=(8, 0))
            if self._is_local_server_card(card):
                # 手动拉起本地 llama-server（default-arg 绑定当前卡片的 card 与
                # status_label，防循环变量晚绑定串卡）
                ls_btn = self._btn(btn_row, "拉起服务", None, "ghost", icon="power")
                ls_btn.config(command=lambda b=ls_btn, sl=status_label, c=card:
                              self._launch_local_server(c, b, sl))
                ls_btn.pack(side="left", padx=(0, 4))
            self._btn(btn_row, "编辑", lambda c=card: self._edit_card_dialog(c), "ghost",
                      icon="edit").pack(side="left", padx=(0, 4))

            # 内置卡也能删（只当首次安装模板），删除后记入 removed_builtins
            self._btn(btn_row, "删除", lambda c=card: self._delete_card(c), "ghost",
                      icon="trash").pack(side="left", padx=4)

            if not is_local:
                self._btn(btn_row, "测试", lambda c=card: self._test_card(c), "ghost",
                          icon="globe").pack(side="left", padx=4)
            if not is_local:
                self._btn(btn_row, "模型列表", lambda c=card: self._list_models(c), "ghost",
                          icon="list").pack(side="left", padx=4)

        self._btn(parent, "添加模型", lambda v=is_visual: self._add_card(v), "ghost",
                  icon="add").pack(fill="x", pady=8, padx=2)

    # ── 本地常驻服务引擎（llama.cpp llama-server 一类）通用逻辑 ──────────
    # 一律从卡片数据判定，不再按引擎 id 硬编码：以后新增本地服务引擎
    # （Xiaomi-OCR-0 之后还会有别的）无需再改 GUI。

    @staticmethod
    def _is_local_server_card(card):
        """卡片是否代表「本地常驻服务」引擎（需要真实状态探测 + 手动拉起按钮）。

        判据（数据驱动）：卡片 extra 显式声明 local_server，
        或给出了 server_exe（旧 hunyuan 卡片的口径）。
        """
        if not isinstance(card, dict):
            return False
        extra = card.get("extra") or {}
        return bool(extra.get("local_server")) or bool(extra.get("server_exe"))

    @staticmethod
    def _build_local_server_engine(card, **overrides):
        """按卡片 id 构造本地常驻服务引擎实例（GUI 探测/拉起/自检共用）。"""
        card_id = (card or {}).get("id") if isinstance(card, dict) else None
        if card_id == "hunyuan-ocr":
            # 已退役，仅保留旧卡片仍可用（权重备份在 vendor/models/hunyuan-ocr-1.5）
            from core.hunyuan_ocr_adapter import HunyuanOCREngine
            return HunyuanOCREngine(card=card or {}, **overrides)
        from core.xiaomi_ocr_adapter import XiaomiOCREngine
        return XiaomiOCREngine(card=card or {}, **overrides)

    def _refresh_local_server_status_async(self, card, status_label, bg):
        """后台探测本地 llama-server 状态并刷新卡片文字。

        探测（health 1.5s 超时，adapter 内部 30s 缓存）在 daemon 线程做，
        不阻塞 UI；卡片重渲染后旧 label 已销毁，回 UI 前用 winfo_exists 防护。
        生命周期规则：服务跟随宿主进程退出，不留常驻；批次装配时自动预热
        （main.py preheat）；手动拉起走卡片「拉起服务」按钮（_launch_local_server）。
        """
        def _probe():
            try:
                eng = self._build_local_server_engine(card)
                if not (eng.server_exe.is_file() and eng.model_path.is_file()):
                    text, color, icon = " 本地服务文件缺失", T.WARN, "warning"
                elif eng.available:
                    text, color, icon = " 服务运行中 · 免 Key", T.SUCCESS, "check-circle"
                else:
                    text, color, icon = (
                        "未运行 · 点「拉起服务」或批次开始自动拉起（约 3~12s）",
                        T.MUTED, None,
                    )
            except Exception:
                return

            def _apply():
                try:
                    if status_label.winfo_exists():
                        status_label.config(text=text, fg=color)
                        self._inline_icon(status_label, icon, color)
                except tk.TclError:
                    pass
            # after() 从后台线程调用，窗口已销毁时抛 RuntimeError（非 TclError）——
            # 退出瞬间这条探测线程还在飞，不挡住就会往 stderr 刷一段无意义栈。
            try:
                self.root.after(0, _apply)
            except (tk.TclError, RuntimeError):
                pass
        threading.Thread(target=_probe, daemon=True, name="local-server-status").start()

    def _local_server_engine(self, card):
        """GUI 进程内按卡片共享的本地服务引擎实例（拉起按钮专用）。

        必须常驻复用而非每次新建：_start_lock 串行化并发点击防双拉，
        _proc 挂在实例上，atexit close() 在 GUI 退出时回收自己拉起的
        llama-server（与批次子进程同口径——服务跟随宿主进程退出）。
        """
        if not hasattr(self, "_local_server_engine_objs"):
            self._local_server_engine_objs = {}
        card_id = (card or {}).get("id") or "default"
        eng = self._local_server_engine_objs.get(card_id)
        if eng is None:
            eng = self._build_local_server_engine(card)
            self._local_server_engine_objs[card_id] = eng
        return eng

    def _launch_local_server(self, card, btn, status_label):
        """手动拉起本地 llama-server（后台线程，冷启动约 3~12s）。

        单飞防抖（按卡片）：拉起期间禁用按钮，重复点击直接忽略；已在运行的实例
        （含批次子进程拉起的）经 ensure_server 首步 health 直接复用，
        不会二次拉起。结果只改当前卡片状态行，不弹窗。
        """
        card_id = (card or {}).get("id") or "default"
        if not hasattr(self, "_local_server_launching"):
            self._local_server_launching = set()
        if card_id in self._local_server_launching:
            return
        self._local_server_launching.add(card_id)
        try:
            btn.config(state="disabled", text=" 拉起中…")
            status_label.config(text="拉起中 · 模型加载约 3~12s", fg=T.WARN)
            self._inline_icon(status_label, "sync", T.WARN)
        except tk.TclError:
            self._local_server_launching.discard(card_id)
            return

        def _run():
            eng = self._local_server_engine(card)
            ok = eng.ensure_server()
            missing = not (eng.server_exe.is_file() and eng.model_path.is_file())
            log_name = f"{getattr(eng, 'engine_id', 'xiaomi')}_server.log"

            def _apply():
                self._local_server_launching.discard(card_id)
                try:
                    if not btn.winfo_exists():
                        return
                    btn.config(state="normal", text=" 拉起服务")
                    if not status_label.winfo_exists():
                        return
                    if ok:
                        status_label.config(text=" 服务运行中 · 免 Key", fg=T.SUCCESS)
                        self._inline_icon(status_label, "check-circle", T.SUCCESS)
                    elif missing:
                        status_label.config(text=" 本地服务文件缺失", fg=T.WARN)
                        self._inline_icon(status_label, "warning", T.WARN)
                    else:
                        status_label.config(
                            text=f"拉起失败 · 详见 output/logs/{log_name}", fg=T.WARN)
                        self._inline_icon(status_label, "error", T.WARN)
                except tk.TclError:
                    pass
            self.root.after(0, _apply)

        threading.Thread(target=_run, daemon=True, name="local-server-launch").start()

    def _edit_slot_card(self, slot_key, pool_type):
        card_id = self.slot_vars[slot_key].get()
        card = self._find_card(card_id, pool_type)
        if card:
            self._edit_card_dialog(card)
        else:
            messagebox.showinfo("提示", "请先选择一个模型")

    def _test_slot(self, slot_key, pool_type):
        card_id = self.slot_vars[slot_key].get()
        card = self._find_card(card_id, pool_type)
        if card:
            self._test_card(card)
        else:
            messagebox.showinfo("提示", "请先选择一个模型")

    def _edit_card_dialog(self, card):
        w = tk.Toplevel(self.root)
        w.title(f"编辑模型 - {card.get('name', card['id'])}")
        is_local = card.get("is_local", False)
        is_visual = card.get("type") == "visual"
        pool_env = self._pool_env_for_card(card)
        w.geometry("480x560" if pool_env else "480x420")
        w.transient(self.root)
        w.grab_set()

        pool_rows = []          # [(StringVar, Frame, Entry)]，顺序即轮换顺序
        key_var = tk.StringVar(value=card.get("api_key", ""))   # 非池卡的单 Key

        fields = {}
        row = 0
        # 仅「视觉云卡」才有的提示词输入（下面按条件创建），保存时要与开窗时的
        # 值比较，判断改动是否会影响引擎构建（只在下一批生效）。
        prompt_var = None
        orig_prompt = ""

        def _add_field(label, key, default="", show=None, width=36):
            nonlocal row
            tk.Label(w, text=f"{label}：", font=("Microsoft YaHei", 9),
                     anchor="e").grid(row=row, column=0, padx=8, pady=5, sticky="e")
            var = tk.StringVar(value=card.get(key, default))
            entry = tk.Entry(w, textvariable=var, width=width, font=("Microsoft YaHei", 9))
            if show == "*":
                entry.config(show="*")
            entry.grid(row=row, column=1, padx=8, pady=5, columnspan=2, sticky="w")
            row += 1
            return var, entry

        fields["name"], _ = _add_field("显示名称", "name")
        if not is_local:
            fields["provider"], _ = _add_field("提供商", "provider")
            fields["model_id"], model_id_entry = _add_field("模型ID", "model_id")
            model_row = row - 1
            fields["base_url"], _ = _add_field("Base URL", "base_url")

            self._plain_btn(w, "获取", icon="download", font=("Microsoft YaHei", 8),
                            width=8,
                            command=lambda d=w, mv=fields["model_id"]:
                                self._list_models_from_dialog(_snapshot_card(), _current_key(), d, mv)
                            ).grid(row=model_row, column=3, padx=2, sticky="w")

            if pool_env:
                # Key 池（MinerU 多 Key 轮换）：一个池写多把 Key，顺序即优先级。
                # Key 只进 .env——卡片 api_key 恒为空，否则会随 model_cards.json 提交。
                tk.Label(w, text=f"Key 池（{pool_env}，顺序即轮换顺序、第一位为主）：",
                         font=("Microsoft YaHei", 9), anchor="w").grid(
                    row=row, column=0, columnspan=4, padx=8, pady=(6, 2), sticky="w")
                row += 1
                pool_frame = tk.Frame(w)
                pool_frame.grid(row=row, column=0, columnspan=4, padx=8, sticky="we")
                row += 1

                def _repack_pool():
                    for _v, fr, _e in pool_rows:
                        fr.pack_forget()
                    for _v, fr, _e in pool_rows:
                        fr.pack(fill="x", pady=1)

                def _pool_remove(fr):
                    for i, (_v, f, _e) in enumerate(pool_rows):
                        if f is fr:
                            pool_rows.pop(i)
                            break
                    fr.destroy()
                    _repack_pool()

                def _pool_move(fr, delta):
                    frames = [f for _v, f, _e in pool_rows]
                    if fr not in frames:
                        return
                    i = frames.index(fr)
                    j = i + delta
                    if 0 <= j < len(pool_rows):
                        pool_rows[i], pool_rows[j] = pool_rows[j], pool_rows[i]
                        _repack_pool()

                def _pool_add(value=""):
                    fr = tk.Frame(pool_frame)
                    var = tk.StringVar(value=value)
                    ent = tk.Entry(fr, textvariable=var, width=32,
                                   font=("Microsoft YaHei", 9), show="*")
                    ent.pack(side="left")
                    # 池顺序 = 轮换顺序，所以给上下移动；删掉的行不回收 Key
                    for text, delta in (("↑", -1), ("↓", 1)):
                        tk.Button(fr, text=text, width=2, font=("Microsoft YaHei", 8),
                                  command=lambda f=fr, d=delta: _pool_move(f, d)
                                  ).pack(side="left", padx=(2, 0))
                    tk.Button(fr, text="删", width=2, font=("Microsoft YaHei", 8),
                              command=lambda f=fr: _pool_remove(f)
                              ).pack(side="left", padx=(2, 0))
                    pool_rows.append((var, fr, ent))
                    _repack_pool()
                    return var

                existing_keys = normalize_key_pool(self._env_value(pool_env))
                if not existing_keys:
                    # 旧配置迁移：单 Key 变量 / 卡片里残留的明文 Key
                    existing_keys = normalize_key_pool(
                        self._env_value(self._pool_fallback_env(card))
                        or card.get("api_key", ""))
                for key in existing_keys:
                    _pool_add(key)
                if not existing_keys:
                    _pool_add("")

                pool_actions = tk.Frame(w)
                pool_actions.grid(row=row, column=0, columnspan=4,
                                  padx=8, pady=(3, 0), sticky="w")
                row += 1
                tk.Button(pool_actions, text="＋ 添加 Key", font=("Microsoft YaHei", 8),
                          command=lambda: _pool_add("")).pack(side="left")
                show_pool_var = tk.BooleanVar(value=False)

                def _toggle_pool():
                    for _v, _fr, ent in pool_rows:
                        ent.config(show="" if show_pool_var.get() else "*")

                tk.Checkbutton(pool_actions, text="显示", variable=show_pool_var,
                               command=_toggle_pool,
                               font=("Microsoft YaHei", 8)).pack(side="left", padx=6)
                tk.Label(pool_actions, text="只写 .env（不进 Git）",
                         font=("Microsoft YaHei", 8), fg="#888").pack(side="left")
            else:
                key_var, key_entry = _add_field("API Key", "api_key", show="*")

                show_key_var = tk.BooleanVar(value=False)
                def _toggle_key():
                    key_entry.config(show="" if show_key_var.get() else "*")
                tk.Checkbutton(w, text="显示", variable=show_key_var, command=_toggle_key,
                               font=("Microsoft YaHei", 8)).grid(row=row-1, column=3, padx=2)

        if (card.get("note") or "").strip():
            tk.Label(w, text=f"※ {card['note']}", font=("Microsoft YaHei", 8),
                     fg="#8a6d00", anchor="w", justify="left",
                     wraplength=440).grid(row=row, column=0, columnspan=4,
                                          padx=8, pady=(8, 0), sticky="w")
            row += 1

        def _current_key():
            """测试连接 / 取模型列表用：池里第一把非空 Key（非池卡用单 Key 输入框）。"""
            for var, _fr, _ent in pool_rows:
                key = var.get().strip()
                if key:
                    return key
            return key_var.get().strip()

        tk.Label(w, text="── 高级参数 ──", font=("Microsoft YaHei", 9, "bold"),
                 fg="#888").grid(row=row, column=0, columnspan=3, pady=(10, 4), sticky="w")
        row += 1

        extra = card.get("extra", {})
        if is_visual and not is_local:
            qpm_var = tk.StringVar(value=str(extra.get("qpm", 60)))
            tk.Label(w, text="QPM限速：", font=("Microsoft YaHei", 9)).grid(row=row, column=0, padx=8, pady=3, sticky="e")
            tk.Entry(w, textvariable=qpm_var, width=8).grid(row=row, column=1, padx=8, pady=3, sticky="w")
            conc_var = tk.StringVar(value=str(extra.get("max_concurrent", 2)))
            tk.Label(w, text="最大并发：", font=("Microsoft YaHei", 9)).grid(row=row, column=2, padx=8, pady=3, sticky="e")
            tk.Entry(w, textvariable=conc_var, width=8).grid(row=row, column=3, padx=8, pady=3, sticky="w")
            row += 1

            # 识别提示词（仅 OpenAI 兼容类云卡有意义）：写入 extra.prompt，
            # 引擎构建时优先读它（config.yaml 里同名字段只作缺省）。
            # 显示时把真换行转义成字面 \n：Entry 是单行控件，真换行会被挤掉
            # （<image>\nFree OCR. 看不出换行位置），保存时再还原成真换行。
            orig_prompt = str(extra.get("prompt", ""))
            prompt_var = tk.StringVar(value=orig_prompt.replace("\n", "\\n"))
            tk.Label(w, text="识别提示词：", font=("Microsoft YaHei", 9)).grid(
                row=row, column=0, padx=8, pady=3, sticky="e")
            prompt_entry = tk.Entry(w, textvariable=prompt_var, width=44,
                                    font=("Microsoft YaHei", 8))
            prompt_entry.grid(row=row, column=1, columnspan=3, padx=8, pady=3, sticky="w")
            row += 1
            tk.Label(w, text="留空用引擎默认；换行可写 \\n（如 <image>\\nFree OCR.）",
                     font=("Microsoft YaHei", 8), fg=T.MUTED, justify="left").grid(
                row=row, column=0, columnspan=4, padx=8, pady=(0, 4), sticky="w")
            row += 1
            # 这张卡的并发与批次面板「同时上传」的关系（用户实测问过）：
            # 这里填的是「块内并行/单客户端并发上限」，实际会不会同时传多个文件
            # 由批次面板的「同一账号同时上传任务数」（--cloud-inflight，默认 1）
            # 在运行时封顶——填大于它是无效的，不是 bug。
            tk.Label(w, text="※ 这里只影响块内并行；是否同时上传多个文件由"
                             "「并发方案」里的「同时上传」决定（默认 1=严格串行）",
                     font=("Microsoft YaHei", 8), fg=T.MUTED,
                     justify="left").grid(row=row, column=0, columnspan=4,
                                          padx=8, pady=(0, 4), sticky="w")
            row += 1

        # 保存时判断「影响引擎构建」的字段是否改动：批次启动时构建并缓存 router，
        # 改模型/地址/提示词对已起的批次无效（与 Key 池同一条规则）。
        orig_core = {k: (fields[k].get() if k in fields else "")
                     for k in ("model_id", "base_url")}
        # 输入框里的 Key 只在这里暂存：落盘前写 .env，卡片永远保持空串
        # （model_cards.json 是 git 跟踪文件，明文 Key 会直接被提交）。
        pending_key = {"value": ""}

        def _apply_fields(target, keep_typed_key=False):
            target["name"] = fields["name"].get()
            if not is_local:
                target["provider"] = fields.get("provider", tk.StringVar(value="")).get()
                target["model_id"] = fields.get("model_id", tk.StringVar(value="")).get()
                target["base_url"] = fields.get("base_url", tk.StringVar(value="")).get()
                typed = "" if pool_env else key_var.get().strip()
                pending_key["value"] = typed
                # 正式保存（keep_typed_key=False）时卡片恒为空；
                # 只有「测试连接/取模型列表」的内存快照才带上输入值，好让
                # 用户刚敲的 Key 能立刻被试到（不落盘）。
                target["api_key"] = typed if keep_typed_key else ""
                # 保留卡片 extra 的其它键（如「OCR 精度」的 render_dpi / image_quality /
                # image_format），只覆盖本对话框负责的 qpm / max_concurrent
                new_extra = dict(target.get("extra") or {})
                # 与输入框的创建条件保持一致（`is_visual and not is_local`）：
                # 本地卡不建这两个输入框，无条件读取会 UnboundLocalError。
                # 本地卡的 qpm / max_concurrent 由 new_extra 原样保留，不清空。
                if is_visual and not is_local:
                    try: new_extra["qpm"] = int(qpm_var.get())
                    except ValueError: pass
                    try: new_extra["max_concurrent"] = int(conc_var.get())
                    except ValueError: pass
                    # 提示词：输入框里的字面 \n 还原成真换行；留空则删键回退默认
                    raw_prompt = prompt_var.get().replace("\\n", "\n").strip()
                    if raw_prompt:
                        new_extra["prompt"] = raw_prompt
                    else:
                        new_extra.pop("prompt", None)
                target["extra"] = new_extra

        def _snapshot_card():
            """测试/取列表用「当前输入框」的值，而不是上次保存的卡片。

            用户改了 Base URL 直接点「测试连接」时，旧代码测的还是空/旧地址，
            于是出现 Invalid URL '/layout_parsing' 这种假网络故障。
            刚输入的 Key 也要带上（只在内存里，不落盘）。
            """
            temp = dict(card)
            temp["extra"] = dict(card.get("extra") or {})
            _apply_fields(temp, keep_typed_key=True)
            return temp

        def _save():
            _apply_fields(card)
            if not pool_env and not is_local:
                # 非池云卡：输入的 Key 只进 .env，卡片恒为空。
                # 变量名按「静态映射 → 卡片 api_key_env → 派生 CARD_KEY_<id>」解析，
                # 所以新加的自定义卡也不会把 Key 留在 model_cards.json 里。
                typed = pending_key["value"]
                if typed:
                    env_name = self._card_key_env_name(card, create=True)
                    if env_name:
                        self._write_env({env_name: typed})
                card["api_key"] = ""
            self.cards["slots"] = {
                "ocr": self.slot_vars["ocr"].get()
            }
            self._scrub_card_keys()
            self._write_cards_file()
            msg = f"已保存 {card['name']}"
            if pool_env:
                keys = normalize_key_pool([v.get() for v, _fr, _ent in pool_rows])
                updates = {pool_env: ",".join(keys)}
                fallback = self._pool_fallback_env(card)
                if fallback:
                    # 单 Key 变量同步成池首位：老代码/老配置只读这一个
                    updates[fallback] = keys[0] if keys else ""
                self._write_env(updates)
                # .env 只在进程启动时读一次：正在跑的批次用不到刚改的池
                # （2026-11-25：15:58 加了 Key，15:45 起的批次一直看不到）
                try:
                    if is_busy(batch_mutex_name(self.output_var.get())):
                        msg += "；当前有批次在跑，新 Key 从下一批生效"
                        self._append_log(
                            "Key 池已写入 .env；正在运行的批次读的是启动时的配置，"
                            "新 Key 需重启批次才生效。\n", "warning")
                except Exception:
                    pass
            # 模型/地址/提示词是引擎构建参数（main._ROUTER_CACHE 在批次启动时缓存），
            # 正在跑的批次用的是旧值：与 Key 池同一条规则，也明说一句。
            try:
                changed = [label for label, key in
                           (("模型", "model_id"), ("Base URL", "base_url"))
                           if key in fields
                           and fields[key].get().strip() != orig_core.get(key, "").strip()]
                if prompt_var is not None and \
                        prompt_var.get().replace("\\n", "\n").strip() != orig_prompt.strip():
                    changed.append("提示词")
                if changed and is_busy(batch_mutex_name(self.output_var.get())):
                    joined = "/".join(changed)
                    msg += f"；{joined}已改，从下一批生效"
                    self._append_log(
                        f"{joined}已写入卡片；正在运行的批次用的是启动时构建的引擎，"
                        "改动需重启批次才生效。\n", "warning")
            except Exception:
                pass
            self._render_card_pools()
            self._update_status(msg)
            w.destroy()

        btn_row = tk.Frame(w); btn_row.grid(row=row, column=0, columnspan=4, pady=14)
        if not is_local:
            self._plain_btn(btn_row, "测试连接", icon="globe",
                            command=lambda d=w:
                                self._test_card_from_dialog(_snapshot_card(), _current_key(), d),
                            font=("Microsoft YaHei", 9), width=12).pack(side="left", padx=4)
            self._plain_btn(btn_row, "获取模型列表", icon="list",
                            command=lambda d=w:
                                self._list_models_from_dialog(_snapshot_card(), _current_key(), d),
                            font=("Microsoft YaHei", 9), width=16).pack(side="left", padx=4)
        tk.Button(btn_row, text="保存", command=_save,
                  bg=T.PRIMARY, fg=T.PRIMARY_FG, font=("Microsoft YaHei", 9),
                  width=10).pack(side="left", padx=4)
        tk.Button(btn_row, text="取消", command=w.destroy,
                  font=("Microsoft YaHei", 9), width=8).pack(side="left", padx=4)

    def _add_card(self, is_visual):
        pool_key = "visual_cards" if is_visual else "text_cards"
        card_id = f"custom_{int(time.time())}"
        new_card = {
            "id": card_id, "name": "新模型",
            "provider": "", "type": "visual" if is_visual else "text",
            "model_id": "", "base_url": "https://",
            "api_key": "", "builtin": False, "extra": {}
        }
        self.cards[pool_key].append(new_card)
        self._render_card_pools()
        self._edit_card_dialog(new_card)

    def _delete_card(self, card):
        """删除卡片（内置卡也可删）。

        内置卡只承担「首次安装填一份模板」的职责，不是不可变基础设施：
        用户不想再看到某张卡（例如已下线的云引擎）就该能删掉。删除后记入
        `removed_builtins`，下次启动不再自动补回；需要恢复时手工加卡即可。
        """
        is_builtin = bool(card.get("builtin"))
        if len(self.cards.get("visual_cards") or []) <= 1:
            messagebox.showinfo("提示", "至少要保留一个识别模型，否则无法开始处理")
            return
        warning = ("\n\n这是内置模板卡：删掉后不会自动恢复（可重新「添加模型」建回来）。"
                   if is_builtin else "")
        if not messagebox.askyesno("确认删除", f"确定删除「{card['name']}」？{warning}"):
            return

        for key in ["visual_cards", "text_cards"]:
            self.cards[key] = [c for c in self.cards.get(key, []) if c["id"] != card["id"]]
        if is_builtin:
            removed = [str(x) for x in (self.cards.get("removed_builtins") or [])]
            if card["id"] not in removed:
                removed.append(card["id"])
            self.cards["removed_builtins"] = removed

        for slot_key in ["ocr"]:
            if self.slot_vars[slot_key].get() == card["id"]:
                pool = "visual"
                fallback = self._all_visual_ids() if pool == "visual" else []
                self.slot_vars[slot_key].set(fallback[0] if fallback else "")

        self._save_cards()
        self._render_card_pools()
        self._update_status(f"已删除 {card['name']}")

    def _test_card(self, card):
        self._do_test_connection(card)

    def _test_card_from_dialog(self, card, api_key, dialog):
        self._do_test_connection(card, api_key_override=api_key, dialog=dialog)

    def _list_models_from_dialog(self, card, api_key, dialog, model_id_entry_var=None):
        temp_card = dict(card)
        temp_card["api_key"] = api_key
        self._list_models(temp_card, dialog=dialog, on_apply_callback=model_id_entry_var)

    def _list_models(self, card, dialog=None, on_apply_callback=None):
        is_local = card.get("is_local", False)
        if is_local:
            messagebox.showinfo("模型列表", f"{card['name']}\n本地引擎，无需获取模型列表", parent=dialog)
            return

        # 与 _card_has_key 同口径：卡片 Key 优先，缺失时回落 .env（Key 只存 .env 时也能用）
        api_key = (card.get("api_key") or "").strip() or self._card_env_key(card)
        if not api_key:
            messagebox.showwarning("提示", f"{card['name']}\n请先填写 API Key", parent=dialog)
            return
        if self._pool_env_for_card(card):
            # 池变量 "k1,k2" 不能整串进 Authorization（同 _do_test_connection）
            api_key = (normalize_key_pool(api_key) or [""])[0]
            if not api_key:
                messagebox.showwarning("提示", f"{card['name']}\nKey 池为空", parent=dialog)
                return

        # 这两家只有固定任务端点，没有 OpenAI 风格的 /models
        if card.get("id") in ("mineru-ocr",):
            messagebox.showinfo(
                "模型列表",
                f"{card['name']}\n该引擎不提供 /models 模型列表接口，请用「测试连接」验证 Key/端点",
                parent=dialog)
            return

        sdk_base = _api_root(_card_base_url(card))
        if not sdk_base:
            messagebox.showwarning(
                "提示",
                f"{card['name']}\n未配置 Base URL，无法获取模型列表\n"
                "请先在「编辑模型」里填写 Base URL（形如 https://api.example.com/v1）",
                parent=dialog)
            return

        self._update_status(f"正在获取 {card['name']} 模型列表...")

        def _run():
            import socket
            from urllib.parse import urlparse

            lines = [f"🔍 {card['name']} 诊断报告", "=" * 40, ""]

            try:
                parsed = urlparse(sdk_base)
                host = parsed.hostname
                if not host:
                    raise RuntimeError(f"Base URL 缺少主机名: {sdk_base}")
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                lines.append(f"[1] DNS 解析 {host}")
                ip = socket.gethostbyname(host)
                lines.append(f"    → {ip}")
                lines.append(f"[2] TCP 连接 {host}:{port}")
                sock = socket.create_connection((host, port), timeout=5)
                sock.close()
                lines.append(f"    → 连接成功")
            except Exception as e:
                lines.append(f"    ❌ 网络不通: {e}")
                lines.append("")
                lines.append("建议：检查 Base URL（须含主机名）/ 网络 / 代理 / VPN")
                self.root.after(0, lambda: self._show_test_result(
                    False, card['name'], "\n".join(lines), dialog))
                return

            lines.append(f"[3] 获取模型列表 (GET {sdk_base}/models)")
            model_ids = []
            try:
                import requests as _req
                r = _req.get(f"{sdk_base}/models",
                             headers={"Authorization": f"Bearer {api_key}"},
                             timeout=15,
                             proxies={"http": None, "https": None})
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
                data = r.json()
                items = data.get("data") if isinstance(data, dict) else None

                if items is None and isinstance(data, list):
                    items = data
                if items is None:
                    items = data.get("models") if isinstance(data, dict) else []
                for m in items or []:
                    mid = m.get("id") if isinstance(m, dict) else str(m)
                    if mid:
                        model_ids.append(mid)
            except Exception as e:
                lines.append(f"    ❌ 获取失败: {e}")
                lines.append("")
                lines.append("💡 提示：")
                lines.append(f"   · 确认 Base URL 正确（SDK 根目录，不含 /chat/completions 等）：{sdk_base}")
                lines.append(f"   · 视觉模型供应商可能不提供 /models 端点，可手动填 model_id")
                self.root.after(0, lambda: self._show_test_result(
                    False, card['name'], "\n".join(lines), dialog))
                return

            if not model_ids:
                lines.append("    ⚠ 返回数据中未找到模型 id")
                lines.append("    可能该供应商不提供模型列表，请手动填 model_id")
                self.root.after(0, lambda: self._show_test_result(
                    False, card['name'], "\n".join(lines), dialog))
                return

            lines.append(f"    → 成功！共 {len(model_ids)} 个模型")
            self.root.after(0, lambda: self._show_model_picker(
                card, model_ids, on_apply_callback, dialog, "\n".join(lines)))
            self._update_status(f"{card['name']}：找到 {len(model_ids)} 个模型，请选择")

        threading.Thread(target=_run, daemon=True).start()

    def _show_model_picker(self, card, model_ids, on_apply_callback, parent_dialog, diag_text):
        w = tk.Toplevel(self.root)
        w.title(f"选择模型 - {card.get('name', '')}")
        w.geometry("480x460")
        w.transient(self.root)
        if parent_dialog:
            w.transient(parent_dialog)
        w.grab_set()

        tk.Label(w, text=f"供应商：{card.get('provider', '')}    共 {len(model_ids)} 个模型",
                 font=("Microsoft YaHei", 9), fg="#555").pack(anchor="w", padx=10, pady=(8, 2))
        tk.Label(w, text="选中一项后点「应用」，会把该 model_id 写回当前卡片。",
                 font=("Microsoft YaHei", 8), fg="#888").pack(anchor="w", padx=10, pady=(0, 6))

        list_frame = tk.Frame(w); list_frame.pack(fill="both", expand=True, padx=10, pady=4)
        lb = tk.Listbox(list_frame, font=("Consolas", 9), selectmode="single",
                        activestyle="dotbox")
        current_mid = card.get("model_id", "")
        for i, mid in enumerate(model_ids):
            lb.insert(tk.END, mid)
            if mid == current_mid:
                lb.selection_set(i)
                lb.activate(i)
        sb = ttk.Scrollbar(list_frame, orient="vertical", command=lb.yview)
        lb.configure(yscrollcommand=sb.set)
        lb.pack(side="left", fill="both", expand=True); sb.pack(side="right", fill="y")

        status_var = tk.StringVar(value="")
        tk.Label(w, textvariable=status_var, font=("Microsoft YaHei", 8),
                 fg="#1677ff").pack(anchor="w", padx=10, pady=(2, 4))

        def _apply():
            sel = lb.curselection()
            if not sel:
                status_var.set("请先在列表中选中一项")
                return
            chosen = lb.get(sel[0])

            card["model_id"] = chosen
            try:
                self._write_cards_file()
            except Exception as e:
                status_var.set(f"保存失败：{e}")
                return

            if on_apply_callback is not None:
                try:
                    if hasattr(on_apply_callback, "set"):
                        on_apply_callback.set(chosen)
                    elif callable(on_apply_callback):
                        on_apply_callback(chosen)
                except Exception:
                    pass

            self._render_card_pools()
            self._update_status(f"{card['name']} model_id 已切换为 {chosen}")
            status_var.set(f"已应用：{chosen}")
            w.destroy()

        btn_row = tk.Frame(w); btn_row.pack(fill="x", padx=10, pady=(4, 10))
        self._plain_btn(btn_row, "应用", icon="check", command=_apply,
                        bg=T.PRIMARY, fg=T.PRIMARY_FG,
                        font=("Microsoft YaHei", 9, "bold"),
                        width=12).pack(side="left", padx=4)
        tk.Button(btn_row, text="复制模型ID", width=12,
                  font=("Microsoft YaHei", 9),
                  command=lambda: (self.root.clipboard_clear(),
                                   self.root.clipboard_append(lb.get(lb.curselection()[0]) if lb.curselection() else ""),
                                   status_var.set("已复制到剪贴板"))).pack(side="left", padx=4)
        tk.Button(btn_row, text="关闭", command=w.destroy,
                  font=("Microsoft YaHei", 9), width=8).pack(side="right", padx=4)

    def _test_all_connections(self):
        for slot_key, pool_type in [("ocr", "visual")]:
            card_id = self.slot_vars[slot_key].get()
            card = self._find_card(card_id, pool_type)
            if card:
                self._do_test_connection(card)

    def _do_test_connection(self, card, api_key_override=None, dialog=None):
        is_local = card.get("is_local", False)
        if is_local:
            messagebox.showinfo("测试结果", f"✅ {card['name']}\n本地引擎，无需网络连接", parent=dialog)
            return

        api_key = api_key_override or card.get("api_key", "") or self._card_env_key(card)
        if not api_key:
            msg = f"⚠️ {card['name']}\nAPI Key 未填写（卡片与 .env 均无），跳过测试"
            if dialog:
                messagebox.showwarning("提示", msg, parent=dialog)
            else:
                self._update_status(msg)
            return
        if self._pool_env_for_card(card):
            # 池变量是 "k1,k2,k3"：直接塞进 Authorization 会 401，
            # 与运行期「第一把 Key 为主」同口径，只测第一把。
            api_key = (normalize_key_pool(api_key) or [""])[0]
            if not api_key:
                self._update_status(f"{card['name']} 的 Key 池为空，跳过测试")
                return

        is_visual = card.get("type") == "visual"
        card_id = str(card.get("id") or "")
        base_url = _card_base_url(card)
        model_id = card.get("model_id", "")
        extra = card.get("extra") or {}
        engines = _ocr_engine_cfg()

        kind, endpoint, note = card_probe_plan(card)

        if kind == "local":
            messagebox.showinfo("测试结果", f"✅ {card['name']}\n本地引擎，无需网络连接",
                                parent=dialog)
            return

        if kind == "orchestrator":
            self._update_status(f"正在检查 {card['name']}（编排层，不发请求）...")
            self._test_orchestrator_card(card, dialog)
            return

        if card_id == "modelbest-ocr":
            # 退役卡（已从卡片池移除）：保留旧 document-parse 探针，不新造协议
            cfg = engines.get("modelbest") or {}
            mb_endpoint = _normalize_url(cfg.get("base_url") or base_url)
            if mb_endpoint.endswith("/chat/completions"):
                mb_endpoint = mb_endpoint[: -len("/chat/completions")]
            if mb_endpoint and not mb_endpoint.endswith("/document-parse"):
                mb_endpoint = mb_endpoint.rstrip("/") + "/document-parse"
            model = cfg.get("model") or model_id or "MiniCPM-OCR-1.0"
            if not mb_endpoint:
                self._show_missing_base(card, dialog, "ModelBest 文档解析端点")
                return
            self._update_status(f"正在测试 {card['name']}（document-parse 接口）...")
            self._test_modelbest_card(card, api_key, mb_endpoint, model, dialog)
            return

        if kind == "mineru":
            # MinerU 走 /api/v4 批量上传契约，不是 OpenAI 风格 layout_parsing
            self._update_status(f"正在测试 {card['name']}（MinerU 上传接口）...")
            self._test_mineru_card(card, api_key, endpoint or base_url, dialog)
        elif kind == "paddle":
            self._update_status(f"正在测试 {card['name']}（PaddleOCR-VL 任务接口）...")
            self._test_paddle_card(card, api_key, endpoint or base_url, dialog)
        elif kind == "somark":
            self._update_status(f"正在测试 {card['name']}（SoMark 额度接口）...")
            self._test_somark_card(card, api_key, endpoint or base_url, dialog)
        elif kind == "teleocr":
            self._update_status(f"正在测试 {card['name']}（TeleOCR-Parse 查询接口）...")
            self._test_teleocr_card(card, api_key, endpoint or base_url, dialog)
        elif kind == "unisound":
            # 云知声 u2-ocr：上传 → 建任务 → 轮询，不是同步 layout_parsing
            self._update_status(f"正在测试 {card['name']}（云知声异步文档解析接口）...")
            self._test_unisound_async_card(
                card, api_key, endpoint or base_url, model_id, dialog)
        elif kind == "openai_chat":
            self._update_status(f"正在测试 {card['name']}（chat/completions 接口）...")
            self._test_openai_vision_card(
                card, api_key, endpoint, model_id or extra.get("model"), dialog,
                "讯飞 MaaS" if card_id == "xf-ocr" else "")
        elif kind == "layout_parsing":
            # 只有显式声明该协议的卡才走同步探针（历史遗留）
            if not endpoint:
                self._show_missing_base(card, dialog, "layout_parsing 端点")
                return
            self._update_status(f"正在测试 {card['name']}（layout_parsing 接口）...")
            self._test_visual_card(card, api_key, endpoint, model_id, dialog)
        elif not is_visual:
            if not base_url:
                self._show_missing_base(card, dialog, "文本模型 Base URL")
                return
            self._update_status(f"正在测试 {card['name']} ...")
            self._test_text_card(card, api_key, base_url, model_id, dialog)
        else:
            self._show_unknown_protocol(card, note, dialog)

    def _show_missing_base(self, card, dialog, what):
        """缺 Base URL 时立刻给出可执行提示，不发请求（避免 Invalid URL 误报网络故障）。"""
        detail = "\n".join([
            f"❌ 未配置可用的{what}",
            "   → 打开「编辑模型」填写 Base URL（形如 https://api.example.com/v1）",
            "   → 历史卡片也可能把地址只写在 extra.base_url，请确认字段没填错位置",
        ])
        self._show_test_result(False, card.get("name") or card.get("id", "模型"),
                               detail, dialog)

    def _show_unknown_protocol(self, card, note, dialog):
        """判不出协议：不发请求，直接教用户补字段（避免又拿 layout_parsing 去试）。"""
        detail = "\n".join([
            "❌ 无法判定这张卡的接口协议，未发任何请求",
            f"   {note}" if note else "   → 卡片缺少可识别的地址或引擎绑定",
            "   → 打开「编辑模型」把 Base URL 填完整（形如 https://host/v1）",
            "   → 或在该卡 extra.api_protocol 显式声明："
            "doc_async / openai_chat / layout_parsing",
        ])
        self._show_test_result(False, card.get("name") or card.get("id", "模型"),
                               detail, dialog)

    def _test_orchestrator_card(self, card, dialog):
        """编排层没有自己的端点：只列池内引擎与协议，不发任何请求。"""
        from core.engine_lanes import card_api_protocol, card_has_adapter

        lanes = _auto_lane_order()
        lines = [f"🔍 {card['name']} 连接测试（编排层，不发请求）", ""]
        lines.append("自动分发卡本身没有端点：按书把任务分给下列引擎。")
        if not lanes:
            lines.append("❌ lane_order 为空：自动分发没有可用的云端引擎")
        ok = bool(lanes)
        for cid in lanes:
            found = self._find_card(cid, "visual") or {}
            proto = card_api_protocol(found) if found else "unknown"
            has_adapter = card_has_adapter(cid, found)
            good = bool(found) and proto == "doc_async" and has_adapter
            lines.append(f"{'✅' if good else '⚠'} {found.get('name') or cid}")
            lines.append(f"     协议={proto} · 适配器={'有' if has_adapter else '无'}")
            if proto != "doc_async":
                lines.append("     → 不是文档级引擎，启动时会被忽略，建议从分发池移除")
        self._show_test_result(ok, card['name'], "\n".join(lines), dialog)

    def _test_paddle_card(self, card, api_key, base_url, dialog):
        """PaddleOCR-VL：GET 一个不存在的 jobId 验鉴权，零解析额度。

        实测契约：有效 Key → ``404 + code=11001``（jobId 不存在，属预期）；
        无效 Key → ``401 Unauthorized``。比「提交一页 PDF 再放弃」省额度，
        也不占云端排队位。
        """
        def _run():
            import requests as _req
            from core.engine_lanes import card_has_adapter

            root = _normalize_url(base_url).rstrip("/")
            probe = f"{root}/probe-not-exist"
            lines = [f"🔍 {card['name']} 连接测试（PaddleOCR-VL 任务接口）", ""]
            lines.append(f"   端点: {probe}")
            lines.append(f"   模型: {card.get('model_id') or '（卡片未填）'}")
            if not card_has_adapter(card.get("id"), card):
                lines.append("   ⚠ 这张卡没有引擎适配器，测试通过也不能用于识别")
            if not root:
                self.root.after(0, lambda: self._show_test_result(
                    False, card['name'], "❌ 未配置 Base URL", dialog))
                return
            ok = False
            try:
                resp = _req.get(
                    probe, headers={"Authorization": f"bearer {api_key}"},
                    timeout=20, proxies={"http": None, "https": None})
                code = resp.status_code
                try:
                    body = resp.json() if resp.text else {}
                except ValueError:
                    body = {}
                biz = body.get("code") if isinstance(body, dict) else None
                if code == 401:
                    lines.append("❌ 鉴权失败（HTTP 401）：Key 无效或已过期")
                elif code == 403:
                    lines.append("❌ 无权限（HTTP 403）")
                elif code == 404 and biz in (11001, "11001"):
                    lines.append("✅ 鉴权通过、服务可达（假 jobId 返回 11001，属预期）")
                    lines.append("   → 该探针不消耗解析额度")
                    ok = True
                elif code == 404:
                    lines.append("✅ 端点可达（HTTP 404，但没返回 11001）")
                    lines.append(f"   详情: {str(resp.text)[:160]}")
                    ok = True
                else:
                    lines.append(f"⚠ 返回 HTTP {code}，未按预期响应")
                    lines.append(f"   详情: {str(resp.text)[:200]}")
            except Exception as exc:  # noqa: BLE001 — 探针失败只回报，不连坐
                lines.append(f"❌ 网络异常: {exc}")
                lines.append("   → 检查代理/VPN/网络")
            self.root.after(0, lambda: self._show_test_result(
                ok, card['name'], "\n".join(lines), dialog))

        threading.Thread(target=_run, daemon=True).start()

    def _test_teleocr_card(self, card, api_key, base_url, dialog):
        """TeleOCR-Parse：GET 一个不存在的 requestId 验鉴权，零解析额度。"""
        def _run():
            import requests as _req
            from core.teleocr_cloud import QUERY_PATH, _classify, _code_of, normalize_base_url

            root = normalize_base_url(base_url)
            probe = f"{root}{QUERY_PATH}"
            lines = [f"🔍 {card['name']} 连接测试（TeleOCR-Parse 查询接口）", ""]
            lines.append(f"   端点: {probe}")
            lines.append(f"   模型: {card.get('model_id') or '8000400022'}")
            ok = False
            try:
                resp = _req.get(
                    probe,
                    headers={"Authorization": f"Bearer {api_key}",
                             "Content-Type": "application/json"},
                    params={"requestId": "probe-not-exist"},
                    timeout=20,
                    proxies={"http": None, "https": None},
                )
                code = resp.status_code
                try:
                    body = resp.json() if resp.text else {}
                except ValueError:
                    body = {}
                biz = _code_of(body) if isinstance(body, dict) else None
                msg = str(body.get("message") or "") if isinstance(body, dict) else ""
                etype = _classify(biz, code, msg)
                if code in (401, 403) or etype == "auth_error":
                    lines.append(f"❌ 鉴权失败（HTTP {code}，code={biz}）：Key 无效或已过期")
                elif etype == "quota_error":
                    lines.append(f"❌ 额度不足（HTTP {code}，code={biz}）：{msg[:160]}")
                elif code in (200, 404):
                    lines.append(f"✅ 鉴权通过、服务可达（HTTP {code}，假 requestId 返回 code={biz}）")
                    lines.append("   → 该探针不消耗解析额度")
                    ok = True
                else:
                    lines.append(f"⚠ 返回 HTTP {code}（code={biz}）：{msg[:160] or str(resp.text)[:160]}")
            except Exception as exc:  # noqa: BLE001 — 探针失败只回报，不连坐
                lines.append(f"❌ 网络异常: {exc}")
                lines.append("   → 检查代理/VPN/网络")
            self.root.after(0, lambda: self._show_test_result(
                ok, card['name'], "\n".join(lines), dialog))

        threading.Thread(target=_run, daemon=True).start()

    def _test_somark_card(self, card, api_key, base_url, dialog):
        """SoMark：POST /usage 验 Key 并读剩余页数，零额度消耗。

        该接口只认**表单** ``api_key``（不读 Bearer，JSON body 会报
        ``body.api_key: Field required``）。实测：有效 → ``code=0`` + 剩余页数，
        无效 → ``code=1107``。
        """
        def _run():
            import requests as _req
            from core.engine_lanes import card_has_adapter

            url = _api_root(base_url).rstrip("/") + "/usage"
            lines = [f"🔍 {card['name']} 连接测试（SoMark 额度接口）", ""]
            lines.append(f"   端点: {url}")
            if not card_has_adapter(card.get("id"), card):
                lines.append("   ⚠ 这张卡没有引擎适配器，测试通过也不能用于识别")
            ok = False
            try:
                resp = _req.post(url, data={"api_key": api_key}, timeout=20,
                                 proxies={"http": None, "https": None})
                code = resp.status_code
                try:
                    body = resp.json() if resp.text else {}
                except ValueError:
                    body = {}
                biz = body.get("code") if isinstance(body, dict) else None
                if code == 200 and biz in (0, "0"):
                    data = (body.get("data") or {}) if isinstance(body, dict) else {}
                    lines.append("✅ 鉴权通过（该探针不消耗解析额度）")
                    lines.append(f"   剩余付费页: {data.get('remaining_paid_pages')}")
                    lines.append(f"   今日免费剩余: {data.get('remaining_free_pages_today')}")
                    ok = True
                elif biz in (1107, "1107"):
                    lines.append("❌ Key 无效（1107）：去控制台重新生成")
                elif code == 422:
                    lines.append("⚠ 请求格式变了（HTTP 422）：/usage 可能改了参数名")
                    lines.append(f"   详情: {str(resp.text)[:200]}")
                else:
                    lines.append(f"⚠ 返回 HTTP {code}，未按预期响应")
                    lines.append(f"   详情: {str(resp.text)[:200]}")
            except Exception as exc:  # noqa: BLE001 — 探针失败只回报，不连坐
                lines.append(f"❌ 网络异常: {exc}")
                lines.append("   → 检查代理/VPN/网络")
            self.root.after(0, lambda: self._show_test_result(
                ok, card['name'], "\n".join(lines), dialog))

        threading.Thread(target=_run, daemon=True).start()

    def _test_text_card(self, card, api_key, base_url, model_id, dialog):
        sdk_base = _api_root(base_url)

        def _run():
            from openai import OpenAI
            import httpx

            lines = [f"🔍 {card['name']} 连接测试", ""]
            try:
                client = OpenAI(api_key=api_key, base_url=sdk_base, max_retries=0,
                                timeout=httpx.Timeout(15.0, connect=5.0))
                resp = client.chat.completions.create(
                    model=model_id,
                    messages=[{"role": "user", "content": "hi"}],
                    max_tokens=5
                )
                reply = resp.choices[0].message.content[:60]
                lines.append(f"✅ 连接成功！")
                lines.append(f"   Base URL: {sdk_base}")
                lines.append(f"   模型: {model_id}")
                lines.append(f"   回复: {reply}")
                self.root.after(0, lambda: self._show_test_result(
                    True, card['name'], "\n".join(lines), dialog))
            except Exception as e:
                err_str = str(e)
                lines.append(f"❌ 连接失败")
                lines.append(f"   Base URL: {sdk_base}")
                lines.append(f"   模型: {model_id}")
                lines.append(f"   错误: {err_str[:300]}")
                lines.append("")
                lines.append("💡 试试「获取模型列表」做全面诊断")
                self.root.after(0, lambda: self._show_test_result(
                    False, card['name'], "\n".join(lines), dialog))

        threading.Thread(target=_run, daemon=True).start()

    @staticmethod
    def _test_image_data_uri():
        """生成 32x32 空白 JPEG 的 data URI；Pillow 缺失时抛 ImportError。"""
        import base64 as _b64
        import io
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (32, 32), (255, 255, 255)).save(buf, format="JPEG", quality=90)
        return "data:image/jpeg;base64," + _b64.b64encode(buf.getvalue()).decode("ascii")

    def _test_visual_card(self, card, api_key, base_url, model_id, dialog):
        def _run():
            import requests as _req
            try:
                data_uri = self._test_image_data_uri()
            except ImportError:
                self.root.after(0, lambda: self._show_test_result(
                    False, card['name'], "Pillow 未安装，无法生成测试图", dialog))
                return

            endpoint = _normalize_url(base_url)
            if not endpoint.endswith("/layout_parsing"):
                endpoint = endpoint.rstrip("/") + "/layout_parsing"

            lines = [f"🔍 {card['name']} 连接测试（layout_parsing 接口）", ""]
            lines.append(f"   端点: {endpoint}")
            lines.append(f"   模型: {model_id}")
            try:
                from core.engine_lanes import card_has_adapter
                if not card_has_adapter(card.get("id"), card):
                    lines.append("   ⚠ 这张卡没有引擎适配器：测试通过也不能用于识别")
            except Exception:
                pass
            try:
                resp = _req.post(
                    endpoint,
                    json={"model": model_id, "file": data_uri},
                    headers={"Authorization": f"Bearer {api_key}",
                             "Content-Type": "application/json"},
                    timeout=30,
                    proxies={"http": None, "https": None},
                )
                code = resp.status_code
                if code == 200:
                    try:
                        body = resp.json() if resp.text else {}
                    except ValueError:
                        body = {}
                    md = (body.get("md_results") or "") if isinstance(body, dict) else ""
                    if md.strip():
                        lines.append(f"✅ 连接成功！OCR 接口可正常调用")
                        lines.append(f"   返回文本前 60 字: {md[:60]}")
                        ok = True
                    else:
                        lines.append(f"✅ 端点可达（HTTP 200，但测试图为空白，无 OCR 内容）")
                        lines.append(f"   → 端点和 Key 正常，正式图能识别")
                        ok = True
                elif code in (400, 422):
                    lines.append(f"✅ 端点可达（HTTP {code}，测试图被模型拒收，属正常）")
                    lines.append(f"   详情: {resp.text[:200]}")
                    ok = True
                elif code == 404:
                    lines.append(f"❌ 端点不存在（HTTP 404）")
                    lines.append(f"   详情: {resp.text[:200]}")
                    lines.append("   → 先确认这张卡是不是 layout_parsing 同步接口"
                                 "（异步任务型接口，如云知声 u2-ocr，会恒 404）；"
                                 "再检查 Base URL 的路径段")
                    ok = False
                elif code in (401, 403):
                    lines.append(f"❌ 鉴权失败（HTTP {code}）")
                    lines.append(f"   详情: {resp.text[:200]}")
                    lines.append("   → API Key 无效或权限不足")
                    ok = False
                elif code == 429:
                    lines.append(f"✅ Key 有效，但当前被限流（HTTP 429），稍后重试")
                    lines.append(f"   详情: {resp.text[:200]}")
                    ok = True
                else:
                    lines.append(f"❌ HTTP {code}")
                    lines.append(f"   详情: {resp.text[:200]}")
                    ok = False
            except Exception as e:
                err = str(e)
                if "No scheme" in err or "Invalid URL" in err:
                    lines.append(f"❌ Base URL 无效: {base_url}")
                    lines.append("   → 需要形如 https://host/v1 的完整地址")
                else:
                    lines.append(f"❌ 网络异常: {err}")
                    lines.append("   → 检查代理/VPN/网络")
                ok = False

            self.root.after(0, lambda: self._show_test_result(
                ok, card['name'], "\n".join(lines), dialog))

        threading.Thread(target=_run, daemon=True).start()

    def _test_unisound_async_card(self, card, api_key, base_url, model_id, dialog):
        """云知声 MaaS 异步文档解析探针：上传 → 建任务 → 轮询一次状态。

        三步都按官方文档：`POST /v1/files/upload`（purpose=ocr_async_input）→
        `POST /v1/files/parser/tasks` → `GET /v1/files/parser/tasks/{task_id}`。
        真实错误码直接翻译成人话（100105 = 模型未开通），不再笼统提示
        「检查 Base URL」（2026-11-29 实测：路径根本不存在时才是 100301）。
        """
        def _run():
            import requests as _req
            from core.engine_lanes import card_has_adapter
            from core.unisound_async_adapter import endpoint_urls, normalize_model

            try:
                from PIL import Image
                import io as _io
                buf = _io.BytesIO()
                Image.new("RGB", (64, 64), (255, 255, 255)).save(buf, format="PNG")
                png = buf.getvalue()
            except ImportError:
                self.root.after(0, lambda: self._show_test_result(
                    False, card['name'], "Pillow 未安装，无法生成测试图", dialog))
                return

            # 与真实适配器同口径：/v1 由 endpoint_urls 统一补，探针不自己拼路径。
            upload_url, task_url = endpoint_urls(base_url)
            # 卡片写 U2-OCR 是订阅权益名，适配器统一归一到官方文档的 u2-ocr。
            model = normalize_model(model_id)
            lines = [f"🔍 {card['name']} 连接测试（云知声异步文档解析）", ""]
            lines.append(f"   上传: {upload_url}")
            lines.append(f"   建任务: {task_url}")
            lines.append(f"   模型: {model}")
            if not card_has_adapter(card.get("id"), card):
                lines.append("   ⚠ 这张卡还没有绑定引擎（extra.engine 或云知声端点），即使接口通也不能用于识别")
            lines.append("")
            headers = {"Authorization": f"Bearer {api_key}"}
            ok = False
            try:
                r = _req.post(
                    upload_url, headers=headers,
                    files={"file": ("probe.png", png, "image/png")},
                    data={"purpose": "ocr_async_input"},
                    timeout=60, proxies={"http": None, "https": None})
                payload = {}
                try:
                    payload = r.json() if r.text else {}
                except ValueError:
                    payload = {}
                file_id = ((payload or {}).get("file") or {}).get("file_id")
                if r.status_code != 200 or not file_id:
                    ok_upload, title, hint = _unisound_probe_verdict(payload)
                    lines.append(f"❌ 文件上传失败（HTTP {r.status_code}）")
                    lines.append(f"   {title}")
                    if hint:
                        lines.append(f"   → {hint}")
                    lines.append(f"   详情: {r.text[:200]}")
                    ok = False
                else:
                    lines.append(f"① 上传成功：file_id={file_id}")
                    t0 = time.time()
                    r2 = _req.post(
                        task_url,
                        headers={**headers, "Content-Type": "application/json"},
                        json={"file_id": file_id, "model": model},
                        timeout=60, proxies={"http": None, "https": None})
                    try:
                        body2 = r2.json() if r2.text else {}
                    except ValueError:
                        body2 = {}
                    ok2, title2, hint2 = _unisound_probe_verdict(body2)
                    lines.append(f"② 建任务（HTTP {r2.status_code}，"
                                 f"{time.time() - t0:.1f}s）：{title2}")
                    if hint2:
                        lines.append(f"   → {hint2}")
                    if not ok2:
                        lines.append(f"   详情: {r2.text[:300]}")
                    task_id = (body2 or {}).get("task_id")
                    if ok2 and task_id:
                        lines.append(f"   task_id={task_id}")
                        # 只探一次状态：能读到 status 就说明查询链也通，
                        # 不必等整份文档解析完（测试图也在消耗额度）
                        r3 = _req.get(f"{task_url}/{task_id}",
                                      headers=headers, timeout=60,
                                      proxies={"http": None, "https": None})
                        try:
                            body3 = r3.json() if r3.text else {}
                        except ValueError:
                            body3 = {}
                        st = (body3 or {}).get("status") or "（未返回）"
                        ok3, title3, hint3 = _unisound_probe_verdict(body3)
                        lines.append(f"③ 查询（HTTP {r3.status_code}）status={st} {title3}")
                        if hint3:
                            lines.append(f"   → {hint3}")
                        ok = ok3
                    else:
                        ok = ok2
            except Exception as e:  # noqa: BLE001 — 诊断按钮不能把界面打断
                lines.append(f"❌ 网络异常: {str(e)[:200]}")
                lines.append("   → 检查代理/VPN/网络")
                ok = False

            self.root.after(0, lambda: self._show_test_result(
                ok, card['name'], "\n".join(lines), dialog))

        threading.Thread(target=_run, daemon=True).start()

    def _test_openai_vision_card(self, card, api_key, endpoint, model_id, dialog,
                                 engine_label=""):
        """OpenAI 兼容 chat/completions + 图片（硅基流动 / 讯飞 / 自定义视觉卡）。"""
        def _run():
            import requests as _req
            try:
                data_uri = self._test_image_data_uri()
            except ImportError:
                self.root.after(0, lambda: self._show_test_result(
                    False, card['name'], "Pillow 未安装，无法生成测试图", dialog))
                return

            title = "连接测试"
            if engine_label:
                title += f"（{engine_label} chat/completions 接口）"
            lines = [f"🔍 {card['name']} {title}", ""]
            lines.append(f"   端点: {endpoint}")
            lines.append(f"   模型: {model_id or '（未填写）'}")
            body = {
                "model": model_id,
                "messages": [{"role": "user", "content": [
                    {"type": "text", "text": "OCR:"},
                    {"type": "image_url", "image_url": {"url": data_uri}},
                ]}],
                "max_tokens": 64,
                "temperature": 0,
                "stream": False,
            }
            try:
                resp = _req.post(
                    endpoint, json=body,
                    headers={"Authorization": f"Bearer {api_key}",
                             "Content-Type": "application/json"},
                    timeout=30,
                    proxies={"http": None, "https": None},
                )
                code = resp.status_code
                if code == 200:
                    text = ""
                    try:
                        payload = resp.json()
                        choice = (payload.get("choices") or [{}])[0]
                        text = ((choice.get("message") or {}).get("content") or "").strip()
                    except Exception:
                        pass
                    if text:
                        lines.append("✅ 连接成功！模型返回了识别内容")
                        lines.append(f"   返回前 60 字: {text[:60]}")
                    else:
                        lines.append("✅ 端点与 Key 正常（HTTP 200，测试图为空白，无 OCR 内容）")
                    ok = True
                elif code in (401, 403):
                    lines.append(f"❌ 鉴权失败（HTTP {code}）")
                    lines.append(f"   详情: {resp.text[:200]}")
                    lines.append("   → API Key 无效或权限不足")
                    ok = False
                elif code == 404:
                    lines.append(f"❌ 端点不存在（HTTP 404）")
                    lines.append(f"   详情: {resp.text[:200]}")
                    lines.append("   → Base URL 应填 SDK 根地址（如 .../v1），不要漏 / 或写错路径")
                    ok = False
                elif code == 429:
                    lines.append("✅ Key 有效，但当前被限流（HTTP 429），稍后重试")
                    lines.append(f"   详情: {resp.text[:200]}")
                    ok = True
                elif code in (400, 422):
                    detail = resp.text[:200]
                    low = detail.lower()
                    if "model" in low and any(
                            k in low for k in ("not found", "not exist", "invalid", "unknown")):
                        lines.append(f"❌ 模型 ID 可能无效（HTTP {code}）")
                        lines.append(f"   详情: {detail}")
                        lines.append("   → 检查模型 ID 是否与供应商一致")
                        ok = False
                    else:
                        lines.append(f"✅ 端点可达（HTTP {code}，测试图被模型拒收，属正常）")
                        lines.append(f"   详情: {detail}")
                        ok = True
                else:
                    lines.append(f"❌ HTTP {code}")
                    lines.append(f"   详情: {resp.text[:200]}")
                    ok = False
            except Exception as e:
                err = str(e)
                if "No scheme" in err or "Invalid URL" in err:
                    lines.append(f"❌ 端点地址无效: {endpoint}")
                    lines.append("   → 需要形如 https://host/v1/chat/completions 的完整地址")
                else:
                    lines.append(f"❌ 网络异常: {err}")
                    lines.append("   → 检查代理/VPN/网络")
                ok = False

            self.root.after(0, lambda: self._show_test_result(
                ok, card['name'], "\n".join(lines), dialog))

        threading.Thread(target=_run, daemon=True).start()

    def _test_modelbest_card(self, card, api_key, endpoint, model_id, dialog):
        """ModelBest 文档解析：POST /v1/document-parse（body 是 image，不是 messages）。"""
        def _run():
            import requests as _req
            try:
                data_uri = self._test_image_data_uri()
            except ImportError:
                self.root.after(0, lambda: self._show_test_result(
                    False, card['name'], "Pillow 未安装，无法生成测试图", dialog))
                return

            lines = [f"🔍 {card['name']} 连接测试（document-parse 接口）", ""]
            lines.append(f"   端点: {endpoint}")
            lines.append(f"   模型: {model_id}")
            body = {"model": model_id, "image": data_uri,
                    "upright": True, "recognize_seal": False}
            try:
                resp = _req.post(
                    endpoint, json=body,
                    headers={"Authorization": f"Bearer {api_key}",
                             "Content-Type": "application/json"},
                    timeout=30,
                    proxies={"http": None, "https": None},
                )
                code = resp.status_code
                if code == 200:
                    text = ""
                    try:
                        payload = resp.json()
                        choice = (payload.get("choices") or [{}])[0]
                        text = ((choice.get("message") or {}).get("content") or "").strip()
                    except Exception:
                        pass
                    if text:
                        lines.append("✅ 连接成功！文档解析接口可正常调用")
                        lines.append(f"   返回前 60 字: {text[:60]}")
                    else:
                        lines.append("✅ 端点与 Key 正常（HTTP 200，测试图为空白，无识别内容）")
                    ok = True
                elif code in (401, 403):
                    lines.append(f"❌ 鉴权失败（HTTP {code}）")
                    lines.append(f"   详情: {resp.text[:200]}")
                    lines.append("   → API Key 无效或权限不足")
                    ok = False
                elif code == 404:
                    lines.append(f"❌ 端点不存在（HTTP 404）")
                    lines.append(f"   详情: {resp.text[:200]}")
                    lines.append("   → 运行期读 config.yaml ocr.engines.modelbest.base_url")
                    lines.append("     （应为 https://api.modelbest.cn/v1/document-parse）")
                    ok = False
                elif code == 429:
                    lines.append("✅ Key 有效，但当前被限流（HTTP 429），稍后重试")
                    lines.append(f"   详情: {resp.text[:200]}")
                    ok = True
                elif code in (400, 422):
                    detail = resp.text[:200]
                    low = detail.lower()
                    if "model" in low and any(
                            k in low for k in ("not found", "not exist", "invalid", "unknown")):
                        lines.append(f"❌ 模型 ID 可能无效（HTTP {code}）")
                        lines.append(f"   详情: {detail}")
                        lines.append("   → 检查模型 ID（默认 MiniCPM-OCR-1.0）")
                        ok = False
                    else:
                        lines.append(f"✅ 端点可达（HTTP {code}，测试图被模型拒收，属正常）")
                        lines.append(f"   详情: {detail}")
                        ok = True
                elif code >= 500:
                    lines.append(f"❌ 服务端错误（HTTP {code}）")
                    lines.append(f"   详情: {resp.text[:200]}")
                    ok = False
                else:
                    lines.append(f"❌ HTTP {code}")
                    lines.append(f"   详情: {resp.text[:200]}")
                    ok = False
            except Exception as e:
                err = str(e)
                if "No scheme" in err or "Invalid URL" in err:
                    lines.append(f"❌ 端点地址无效: {endpoint}")
                else:
                    lines.append(f"❌ 网络异常: {err}")
                    lines.append("   → 检查代理/VPN/网络")
                ok = False

            self.root.after(0, lambda: self._show_test_result(
                ok, card['name'], "\n".join(lines), dialog))

        threading.Thread(target=_run, daemon=True).start()

    def _test_mineru_card(self, card, api_key, base_url, dialog):
        """MinerU 云连接测试：POST /api/v4/file-urls/batch 探测 Key 有效性。

        （MinerU 是文档级引擎，没有 OpenAI 风格的 layout_parsing 接口；
        传空文件列表即可区分「Key 无效/401」与「端点可达/422 等校验拒绝」。）
        """
        def _run():
            import requests as _req

            endpoint = (_normalize_url(base_url) or "https://mineru.net")
            endpoint += "/api/v4/file-urls/batch"
            lines = [f"🔍 {card['name']} 连接测试（MinerU 批量上传接口）", ""]
            lines.append(f"   端点: {endpoint}")
            try:
                resp = _req.post(
                    endpoint,
                    json={"files": [],
                          "model_version": (card.get("extra") or {}).get("model_version", "vlm")},
                    headers={"Authorization": f"Bearer {api_key}",
                             "Content-Type": "application/json"},
                    timeout=30,
                    proxies={"http": None, "https": None},
                )
                code = resp.status_code
                if code in (401, 403):
                    lines.append(f"❌ 鉴权失败（HTTP {code}）")
                    lines.append(f"   详情: {resp.text[:200]}")
                    lines.append("   → API Key 无效或权限不足")
                    ok = False
                elif code in (200, 400, 422):
                    # 空文件列表被拒属正常，端点可达 + 非鉴权错误 = Key 有效
                    lines.append(f"✅ Key 有效，端点可达（HTTP {code}，空文件列表被拒属正常）")
                    lines.append(f"   详情: {resp.text[:200]}")
                    ok = True
                elif code == 429:
                    lines.append("✅ Key 有效，但当前被限流（HTTP 429），稍后重试")
                    ok = True
                elif code == 404:
                    lines.append("❌ 端点不存在（HTTP 404）")
                    lines.append(f"   详情: {resp.text[:200]}")
                    lines.append("   → Base URL 填 https://mineru.net 即可（路径由程序拼接）")
                    ok = False
                else:
                    lines.append(f"❌ HTTP {code}")
                    lines.append(f"   详情: {resp.text[:200]}")
                    ok = False
            except Exception as e:
                lines.append(f"❌ 网络异常: {e}")
                lines.append("   → 检查代理/VPN/网络")
                ok = False

            self.root.after(0, lambda: self._show_test_result(
                ok, card['name'], "\n".join(lines), dialog))

        threading.Thread(target=_run, daemon=True).start()

    def _show_test_result(self, ok, name, detail, dialog=None):
        if ok:
            msg = f"✅ {name}\n{detail}"
            self._update_status(f"{name} 连接成功")
        else:
            msg = f"❌ {name}\n{detail}"
            self._update_status(f"{name} 连接失败")
        if dialog:
            messagebox.showinfo("测试结果", msg, parent=dialog)
        else:
            messagebox.showinfo("测试结果", msg)

    def _reload_from_env(self):
        env_path = ENV_FILE
        if not os.path.exists(env_path):
            messagebox.showinfo("提示", "未找到 .env 文件")
            return

        # Key 只存 .env：只校验/提示，不写回卡片（写回会把 key 存进 git 跟踪的
        # model_cards.json，造成泄露；状态判定已由 _card_has_key 直接读 .env）
        missing = [card.get("name", card.get("id", "?"))
                   for card in self.cards.get("visual_cards", [])
                   if not card.get("is_local") and not self._card_has_key(card)]
        self._render_card_pools()
        if missing:
            self._update_status("已从 .env 重新加载；仍缺 Key：" + "、".join(missing))
        else:
            self._update_status("已从 .env 重新加载")


if __name__ == "__main__":
    # 单实例：已有进程在跑则唤起它的主窗口并退出，不另开新进程
    try:
        _first = is_first_instance()
    except OSError as exc:
        import tkinter.messagebox as _mb
        _mb.showerror("启动失败", f"无法创建单实例互斥体，请检查权限：{exc}")
        sys.exit(1)
    if not _first:
        signal_show_window()
        sys.exit(0)
    # 崩溃留痕：GUI 常由 pythonw 启动，stdout/stderr 无处可去——C 层硬崩与
    # Tk 回调 Python 异常全部无声消失，闪退查无现场（2026-08-27 排查
    # 「容易闪退」时确认无任何痕迹）。三类都追加落 output/logs/gui_crash.log：
    #   faulthandler          → 段错误/access violation 自动 dump 全线程栈
    #   sys/threading.excepthook → 非主线程未捕获异常（默认也只进 stderr）
    #   root.report_callback_exception → Tk 回调异常（Tkinter 默认只打 stderr）
    try:
        _log_dir = os.path.join(str(writable_root()),
                                "output", "logs")
        os.makedirs(_log_dir, exist_ok=True)
        import faulthandler
        import traceback as _tb
        _crash_log = open(os.path.join(_log_dir, "gui_crash.log"),
                          "a", encoding="utf-8", buffering=1)
        faulthandler.enable(_crash_log)

        def _write_exc(prefix, et, ev, tb):
            _crash_log.write(
                f"\n==== {prefix} {time.strftime('%Y-%m-%d %H:%M:%S')} ====\n")
            _tb.print_exception(et, ev, tb, file=_crash_log)

        # 注意签名差异：sys.excepthook 按三位置参数调用，
        # threading.excepthook 按单个 ExcInfoArgs 调用，Tk 回调按三元组
        sys.excepthook = lambda et, ev, tb: _write_exc("sys", et, ev, tb)
        threading.excepthook = lambda a: _write_exc(
            "thread", a.exc_type, a.exc_value, a.exc_traceback)

        if HAS_DND:
            root = TkinterDnD.Tk()
        else:
            root = tk.Tk()
        root.report_callback_exception = (
            lambda et, ev, tb: _write_exc("tk-callback", et, ev, tb))
    except Exception:
        # 留痕失败不拦启动（如日志目录不可写），回退默认行为
        if HAS_DND:
            root = TkinterDnD.Tk()
        else:
            root = tk.Tk()
    BatchOCRGUI(root)
    root.mainloop()
