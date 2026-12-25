"""OCR engine router with a selectable primary and ordered local fallbacks."""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Optional


logger = logging.getLogger(__name__)

# 质量门白名单（宽口径）：ASCII 可打印 / Latin 扩展 / 希腊·西里尔 / 通用标点·数学·
# 制表符·几何符号 / CJK 标点·假名·注音 / CJK 扩展 A·基本区 / 谚文 / CJK 兼容 / 全角。
# 覆盖率低于阈值 → 该页文本冷僻符号过多，判乱码。
_KNOWN_OCR_CHARS = re.compile(
    r"[\u0020-\u007e\u00a0-\u024f\u0370-\u04ff\u2000-\u26ff\u3000-\u30ff"
    r"\u3100-\u312f\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff"
    r"\uff00-\uffef]"
)

# 模型推理残留高特异句式：MinerU 对空白页会回一段英文自述（2026-12-08 全库
# 78 页 / 32 本）。只认这几句，避免把正常英文正文误判。
_MODEL_LEAK_RE = re.compile(
    r"(?i)(The Ground Truth image|UNDERSCORE\s*&\s*LINE RULES|"
    r"OCR result must ignore|stylistic lines must be ignored)")

# 「复读机」页：自回归 VL 模型退化，同一小段在单页里重复几十上百次，有时还带
# 一个递增编号（「（105）试管体表面…（106）试管体表面…」）。这类页字符全合法、
# 既有门槛（替换符/单字符刷屏/冷僻符号）一条都不触发，于是当正常页入库，成品里
# 就是几千字车轱辘话——GLM 与 MinerU 云都有实例（见 tests/test_ocr_quality_gate.py）。
#
# 判据只用「同一 12 字窗的绝对出现次数」：全库 175683 页实测，合法页（含书目、
# 索引、数字表格这类天然高重复的页）最高只到 13 次，而机器复读页从 20 次起跳，
# 中间是空的——所以 20 次这条线两边各有余量。**不要**改用压缩比：数字多的正常页
# （数字表、CIP 页）归一化后压缩比低到 2%，照样会误报（实测 322/276、104/694）。
_REPEAT_WINDOW = 12            # 取 12 字滑窗
_REPEAT_MIN_PAGE_CHARS = 600   # 太短的页不判（本身无重复空间）
_REPEAT_MIN_COUNT = 20         # 同一窗口出现 20 次以上才算
_REPEAT_MIN_COVERAGE = 0.10    # 且至少盖住正文一成（防长篇页里零散重复被误判）
_REPEAT_MIN_LETTERS = 2        # 命中窗至少要含 2 个非数字字符（纯数字窗是页码/数字表）
_REPEAT_PROBE = 20             # 只看最高频的前 20 个窗，够用且省时间
# 噪声行：目录点引线、纯符号/数字/下划线行（**必须剔**，否则目录页与宽表格刷满误报）
_REPEAT_NOISE_LINE_RE = re.compile(r"^[\s·.…．。\-—_=*+|/\\\d\u3000]+$")
# 只留文字：标点/空白（目录引线、填空白点线）全丢——它们是排版痕迹不是正文复读
_REPEAT_KEEP_RE = re.compile(
    r"[^0-9A-Za-z\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")
# 数字归一化成 0：复读行常带递增编号，编号不同会让滑窗全部错位（「1. 2019年10月99日
# 2. 2019年10月99日」不去数字时一个重复窗都凑不出来），归一化后才能对齐。
_REPEAT_DIGIT_RE = re.compile(r"\d")


def _repetition_body(text: str) -> str:
    """剥噪声行、只留文字、数字归一化后的正文（复读机判据只看它）。"""
    keep = []
    for line in text.splitlines():
        s = line.strip()
        if not s or _REPEAT_NOISE_LINE_RE.match(s):
            continue
        # 表格行整行剔除：rowspan 展开后同一格值本就重复，宽表格列名也会重复
        low = s.lower()
        if s.startswith("|") or "<td" in low or "<tr" in low:
            continue
        keep.append(s)
    return _REPEAT_DIGIT_RE.sub("0", _REPEAT_KEEP_RE.sub("", "".join(keep)))


def is_repetition_loop(text: str) -> bool:
    """复读机页判定。真→该页视同识别失败，交给兜底链。

    判定见上面常量注释：归一化正文里同一 12 字窗出现 ≥20 次、盖住正文 ≥10%、
    且该窗含 ≥2 个非数字字符。全库 17.5 万页实测命中 14 页，逐页人工核对全部是
    机器复读；合法页（书目/索引/数字表）最高 13 次，无一命中。
    """
    if not text or len(text) < _REPEAT_MIN_PAGE_CHARS:
        return False
    body = _repetition_body(text)
    if len(body) < _REPEAT_MIN_PAGE_CHARS:
        return False
    counts = Counter(body[i:i + _REPEAT_WINDOW]
                     for i in range(0, len(body) - _REPEAT_WINDOW + 1, 2))
    for window, count in counts.most_common(_REPEAT_PROBE):
        if count < _REPEAT_MIN_COUNT:
            break
        if sum(1 for ch in window if not ch.isdigit()) < _REPEAT_MIN_LETTERS:
            continue
        # 计数降序 → 这个窗不过覆盖线，后面的窗计数更低，必然也过不了
        return count * _REPEAT_WINDOW >= _REPEAT_MIN_COVERAGE * len(body)
    return False


def assess_ocr_quality(text: str, image: Any = None) -> tuple[bool, str]:
    """保守的 OCR 文本质量检测：明显乱码 → (False, 原因)，正常 → (True, "")。

    只抓「一眼假」的烂文本：替换符/非法控制符、单字符刷屏、大面积冷僻符号；
    传入 image 时额外查「截断/漏识别」——页面文字密度明显偏高但输出字符极少。
    阈值刻意放宽——公式/表格/竖排等合法页面不能误伤，误伤 = 白烧一页 MinerU
    补漏额度。调用方（router）对全部引擎启用纯文本分支；只有 GLM 主引擎额外
    传 image 启用截断检测（见 ocr_image._gate_text_quality）。
    """
    if not text:
        return True, ""
    if "\ufffd" in text:
        return False, "replacement_char"
    bad_ctrl = [c for c in text if ord(c) < 32 and c not in "\n\t\r"]
    if bad_ctrl:
        return False, "control_char"
    body = "".join(text.split())  # 只看内容字符，空白不计
    if len(body) < 6:
        return True, ""  # 太短的页不判（章题页/插图页/扉页合法）
    # 模型推理残留：MinerU 对空白页会回一段英文自述（2026-12-08 全库 78 页 /
    # 32 本）。只在高特异句式 + 中文极少 + 英文主导时判，不误伤正常英文页。
    if _MODEL_LEAK_RE.search(text):
        zh = len(re.findall(r"[\u4e00-\u9fff]", body))
        letters = len(re.findall(r"[A-Za-z]", body))
        if zh / len(body) < 0.02 and letters / len(body) > 0.6:
            return False, "model_reasoning_leak"
    top_char, top_count = Counter(body).most_common(1)[0]
    if top_count / len(body) > 0.6:
        # 目录页点引线（...... / ······ / —— / __）常占整页非空字符 >60%：
        # 若剔除排版引线符后仍有足够正文且正文自身无单字符刷屏，则放行；
        # 纯符号刷屏页（无有效正文）照旧拦截。
        _leader_chars = frozenset(".·…．-—_")
        if top_char in _leader_chars:
            non_leader = "".join(c for c in body if c not in _leader_chars)
            if len(non_leader) >= 12:
                nl_char, nl_count = Counter(non_leader).most_common(1)[0]
                if nl_count / len(non_leader) > 0.6:
                    return False, f"repeated_char:{nl_char!r}"
            else:
                return False, f"repeated_char:{top_char!r}"
        else:
            return False, f"repeated_char:{top_char!r}"
    unknown = len(_KNOWN_OCR_CHARS.sub("", body))
    if unknown / len(body) > 0.15:
        return False, f"unknown_chars:{unknown}"
    # 复读机页：字符全合法、上面几条拦不住，但整页是同几句话的车轱辘重复
    if is_repetition_loop(text):
        return False, "repetition_loop"
    if image is not None:
        # 截断/漏识别：页面文字密度中等偏高（正文页典型区间）却只输出十几个字符。
        # 区间刻意收窄——暗密度 <0.08 是真稀疏页（章题/扉页），>0.40 多为整页
        # 插图/照片（GLM 只给图注也合法），都不判。
        ratio = _estimate_dark_ratio(image)
        if 0.08 <= ratio <= 0.40 and len(body) < 12:
            return False, f"truncated_page:dark={ratio:.2f}"
    return True, ""


def _estimate_dark_ratio(image: Any) -> float:
    """粗估页面暗像素占比（0~1），用于截断检测的文字密度信号。

    正文页典型值约 0.08~0.40；整页插图/照片通常更高。数值只做区间判据，
    不追求精确——误伤代价（白烧补漏额度）高于漏判代价。
    """
    try:
        import numpy as np
        if hasattr(image, "convert"):  # PIL Image
            arr = np.asarray(image.convert("L"))
        else:
            arr = np.asarray(image)
            if arr.ndim == 3:
                arr = (0.299 * arr[..., 0] + 0.587 * arr[..., 1] + 0.114 * arr[..., 2]).astype(np.uint8)
        if arr.ndim < 2 or arr.size == 0:
            return 0.0
        return float(np.count_nonzero(arr < 128)) / float(arr.size)
    except Exception:
        return 0.0


@dataclass
class _UsageState:
    records: list[dict[str, Any]] = field(default_factory=list)
    contexts: dict[int, Any] = field(default_factory=dict)
    engines: list[Any] = field(default_factory=list)
    lock: Any = field(default_factory=threading.RLock)


@dataclass
class _CircuitState:
    fail_count: int = 0
    open_count: int = 0
    open_until: float = 0.0
    half_open: bool = False
    # 「连续质检不过」独立计数：质量门失败是**页面**属性（复读/乱码），
    # 不能和基础设施故障（网络/鉴权/5xx）共用 fail_count，否则 1~3 张坏页
    # 就能打爆熔断、正常页被一起拖死（2026-11-25 实测）。
    quality_fails: int = 0
    # 单本书的退化计数/整本降级标记：DeepSeek 复读连续 3 页后，该书剩余页
    # 不再调用主引擎。随 _breaker 一起在线程镜像间共享，书边界由外部清零。
    degenerate_in_book: int = 0
    book_demoted: bool = False
    lock: Any = field(default_factory=threading.Lock)


class OCREngineRouter:
    """Run the selected primary engine and ordered local fallbacks."""

    # 截断检测（带图对比页面暗密度）适用的引擎：这些 VL 引擎成功时把
    # confidence 写死 0.95、不返回词级明细，没有真实质量信号，乱字/截断页
    # 只能靠质量门拦。GLM-OCR 已于 2026-10-08 因额度耗尽退役，保留在集合里
    # 仅兼容历史库回放；hunyuan 同为已退役的 llama.cpp VL，一并保留。
    _TRUNCATION_GATE_ENGINES = frozenset({"glm", "xiaomi", "hunyuan"})

    def __init__(
        self,
        rapid_engine: Any = None,
        glm_engine: Any = None,
        *,
        primary_engine: Any = None,
        primary_engine_id: Optional[str] = None,
        fallback_engines: Optional[list[tuple[str, Any]]] = None,
        document_fallback: Any = None,
        early_document_fallback: Any = None,
        local_server_engines: Optional[list[tuple[str, Any]]] = None,
        hunyuan_engine: Any = None,
        cb_failure_threshold: int = 5,
        cb_cooldown_sec: float = 30.0,
        cb_cooldown_cap: float = 300.0,
        cb_quality_failure_limit: int = 20,
        document_fallback_wait_seconds: float = 120.0,
        quality_gate_enabled: bool = True,
    ) -> None:
        # The first two positional arguments preserve the existing public contract.
        self.rapid = rapid_engine
        self.glm = glm_engine
        if primary_engine is None:
            if glm_engine is not None:
                primary_engine = glm_engine
                primary_engine_id = primary_engine_id or "glm"
            elif rapid_engine is not None:
                primary_engine = rapid_engine
                primary_engine_id = primary_engine_id or "rapid"
        self.primary = primary_engine
        self.primary_engine_id = primary_engine_id or self._infer_engine_id(primary_engine)
        if self.primary_engine_id == "glm" and self.glm is None:
            self.glm = primary_engine
        # 文档级兜底链（有序，如 [mineru]）：本地逐页链全败后
        # 由 run_recognize 按顺序整批救援。只当主引擎/文档级兜底用，不进 per-page 链。
        # 2026-11-25 重构：单槽位时 MinerU 事实上成了失败页的唯一出口；
        # 现改为列表，且**排在本地链之后**（顺序由 main 的收尾救援执行）。
        _raw_doc_fb = document_fallback
        if _raw_doc_fb is None:
            self.document_fallbacks: list[Any] = []
        elif isinstance(_raw_doc_fb, (list, tuple)):
            self.document_fallbacks = [e for e in _raw_doc_fb if e is not None]
        else:
            self.document_fallbacks = [_raw_doc_fb]
        # 兼容旧判据：任何「配了文档级兜底吗」的代码继续可用
        self.document_fallback = (
            self.document_fallbacks[0] if self.document_fallbacks else None)
        # 小米前文档替代链（SoMark）：文档级，不能进逐页链。
        # 有这条链时 router 暂缓本地逐页链，由 main 先把失败页整批交它救援，
        # 剩下仍失败的页再走 xiaomi/rapid。后置 MinerU 仍留在 document_fallbacks。
        _raw_early = early_document_fallback
        if _raw_early is None:
            self.early_document_fallbacks: list[Any] = []
        elif isinstance(_raw_early, (list, tuple)):
            self.early_document_fallbacks = [e for e in _raw_early if e is not None]
        else:
            self.early_document_fallbacks = [_raw_early]
        # 本地常驻服务引擎（llama.cpp llama-server 等），供 preheat_local_servers 预热；
        # 线程镜像路由克隆不传此项 → 预热自然只在主路由发生一次。
        # 泛化为列表：以后再加本地服务引擎（如已接入的 Xiaomi-OCR-0）不必再改 router 签名。
        self.local_server_engines: list[tuple[str, Any]] = [
            (str(eid), eng) for eid, eng in (local_server_engines or []) if eng is not None
        ]
        # 向后兼容：旧的 hunyuan_engine= 单参调用等价于本地服务列表加一项
        if hunyuan_engine is not None and all(
            eng is not hunyuan_engine for _, eng in self.local_server_engines
        ):
            self.local_server_engines.append(("hunyuan", hunyuan_engine))
        self.hunyuan_engine = hunyuan_engine

        self._fallbacks: list[tuple[str, Any]] = []
        seen: set[int] = set()
        for engine_id, engine in fallback_engines or []:
            if engine is None or id(engine) in seen or engine is self.primary:
                continue
            seen.add(id(engine))
            self._fallbacks.append((engine_id, engine))
        if rapid_engine is not None and id(rapid_engine) not in seen and rapid_engine is not self.primary:
            self._fallbacks.append(("rapid", rapid_engine))

        engines = ([self.primary] + [eng for _, eng in self._fallbacks]
                   + list(self.early_document_fallbacks)
                   + list(self.document_fallbacks))
        self._usage_state = _UsageState(engines=[eng for eng in engines
                                               if callable(getattr(eng, "take_usage", None))])
        self._breaker = _CircuitState()

        # ── 熔断器：主引擎连续失败后暂停，直接走 fallback ──
        # 阈值/冷却可配（config ocr.circuit_breaker，由 _create_ocr_router 透传）；
        # 反复熔断冷却指数退避（30→60→120→…封顶 cap），成功一次归零，
        # 避免「30s 不够」式反复熔断空转。
        self._cb_fail_count = 0
        self._cb_threshold = cb_failure_threshold
        self._cb_cooldown_sec = cb_cooldown_sec
        self._cb_cooldown_cap = cb_cooldown_cap
        # 连续多少页「质检不过」才按引擎整体不可用熔断（默认 20 次 ≈ 7 页重试穷尽）。
        # 单页复读只走兜底，不推熔断——见 _CircuitState.quality_fails 注释。
        self._cb_quality_limit = max(1, int(cb_quality_failure_limit or 20))
        # 「主引擎不提供逐页接口」只说一次：逐页路径每页都会撞上同一个结构性事实，
        # 每次都打一行会把真正的错误刷没（2026-10-11：162 页刷 162 行同样的字）
        self._per_page_skip_logged = False
        self._fallback_only_logged = set()
        self._cb_open_count = 0      # 熔断器累计打开次数（成功试探后归零）
        # 主引擎冷却/熔断时，run_recognize 等待恢复的上限（超过直接走文档级兜底）
        self.document_fallback_wait_seconds = document_fallback_wait_seconds
        # OCR 质量门：引擎返回文本但明显乱码 → 视同识别失败走兜底。
        # 纯文本分支全引擎生效（主/兜底各层都拦）；带图截断检测只对
        # _TRUNCATION_GATE_ENGINES（当前 glm/xiaomi/hunyuan，前两者历史兼容），
        # 这些引擎成功 confidence 高、缺质量信号，截断页需在这里拦下。
        self.quality_gate_enabled = quality_gate_enabled
        self._cb_open_until = 0.0       # 熔断恢复时间戳
        self._cb_half_open = False      # 半开状态标记：只放行一次试探
        self._cb_lock = self._breaker.lock

    # Compatibility accessors keep existing diagnostics/tests on the shared state.
    @property
    def _cb_fail_count(self) -> int:
        return self._breaker.fail_count

    @_cb_fail_count.setter
    def _cb_fail_count(self, value: int) -> None:
        self._breaker.fail_count = value

    @property
    def _cb_open_count(self) -> int:
        return self._breaker.open_count

    @_cb_open_count.setter
    def _cb_open_count(self, value: int) -> None:
        self._breaker.open_count = value

    @property
    def _cb_open_until(self) -> float:
        return self._breaker.open_until

    @_cb_open_until.setter
    def _cb_open_until(self, value: float) -> None:
        self._breaker.open_until = value

    @property
    def _cb_half_open(self) -> bool:
        return self._breaker.half_open

    @_cb_half_open.setter
    def _cb_half_open(self, value: bool) -> None:
        self._breaker.half_open = value

    @property
    def _cb_quality_fails(self) -> int:
        return self._breaker.quality_fails

    @_cb_quality_fails.setter
    def _cb_quality_fails(self, value: int) -> None:
        self._breaker.quality_fails = value

    def share_worker_state(self, base: "OCREngineRouter") -> None:
        """Share accounting and the breaker for a common primary engine."""
        with base._usage_state.lock:
            known = {id(eng) for eng in base._usage_state.engines}
            base._usage_state.engines.extend(eng for eng in self._usage_state.engines if id(eng) not in known)
            self._usage_state = base._usage_state
        if self.primary is base.primary:
            self._breaker = base._breaker
            self._cb_lock = base._cb_lock
            self._cb_quality_limit = base._cb_quality_limit

    def demote_primary_for_book(self) -> None:
        """当前书剩余页跳过主引擎（连续退化止损），只打一次日志。"""
        with self._cb_lock:
            if self._breaker.book_demoted:
                return
            self._breaker.book_demoted = True
        logger.warning("OCR 整本降级: engine=%s 连续 %d 页输出复读，本书剩余页直接走兜底",
                       self.primary_engine_id, self._breaker.degenerate_in_book)

    def clear_book_demotion(self) -> None:
        """书边界清位；下一本书重新给主引擎机会。"""
        with self._cb_lock:
            self._breaker.book_demoted = False
            self._breaker.degenerate_in_book = 0

    def preheat_local_servers(self) -> None:
        """后台预热本地常驻服务（Xiaomi-OCR-0 / 历史 HunyuanOCR 的 llama-server）。

        daemon 线程里逐个 ensure_server()：冷启动 ~3~12s 与主引擎前几页识别并行，
        轮到本地兜底时 0 等待。服务生命周期=跟随宿主进程（宿主退出服务即退，
        不留常驻/孤儿）；外部已跑的实例经 health_check 直接复用。
        无本地服务引擎（测试/线程镜像克隆）时是空操作。
        """
        targets = [
            (eid, eng) for eid, eng in self.local_server_engines if eng is not None
        ]
        if not targets:
            return

        def _run():
            for eid, eng in targets:
                try:
                    if eng.available:
                        logger.info("%s llama-server 已在运行，无需预热", eid)
                        continue
                    t0 = time.time()
                    if eng.ensure_server():
                        logger.info("%s llama-server 预热完成（%.1fs）",
                                    eid, time.time() - t0)
                except Exception as exc:
                    logger.warning("%s 预热失败（不影响兜底链）: %s", eid, exc)

        threading.Thread(target=_run, daemon=True, name="local-server-preheat").start()

    @staticmethod
    def _infer_engine_id(engine: Any) -> str:
        if engine is None:
            return "none"
        name = type(engine).__name__.lower()
        if "rapid" in name:
            return "rapid"
        if "glm" in name:
            return "glm"
        # 经典 PaddleOCR（中层）
        if "paddle" in name:
            return "paddleocr"
        return str(getattr(engine, "engine_id", "unknown"))

    @property
    def _rapid_ok(self) -> bool:
        return self.rapid is not None and getattr(self.rapid, "available", False)

    @property
    def _glm_ok(self) -> bool:
        return self.glm is not None and getattr(self.glm, "available", False)

    @property
    def primary_available(self) -> bool:
        return self.primary is not None and getattr(self.primary, "available", True)

    @property
    def primary_ok(self) -> bool:
        """主引擎当前是否健康可用（available 且熔断器未开）。

        document_fallback 前置钩子据此决定是否整本改走文档级 OCR。
        """
        if not self.primary_available:
            return False
        with self._cb_lock:
            return not self._cb_half_open and not (
                self._cb_open_until > 0 and time.monotonic() < self._cb_open_until)

    @property
    def primary_recovery_seconds(self) -> float:
        """主引擎预计还需等待秒数（0 = 已恢复或无恢复计划）。

        熔断冷却（monotonic 基准）与引擎自身 429 冷却（time 基准）分别折算剩余秒。
        run_recognize 据此「先等主引擎恢复，再决定是否整本走 MinerU」——省文档级额度。
        """
        cb = self._cb_open_until - time.monotonic()
        eng = self.primary
        cd = (getattr(eng, "cooldown_until", 0.0) or 0.0) - time.time()
        return max(0.0, cb, cd)

    def _cb_next_cooldown(self) -> float:
        """下一次熔断冷却时长：基础冷却随打开次数翻倍（30→60→120…），封顶 cap。"""
        return min(
            self._cb_cooldown_sec * (2 ** max(0, self._cb_open_count - 1)),
            self._cb_cooldown_cap,
        )

    @property
    def has_available_engine(self) -> bool:
        return (self.primary is not None and self._engine_routable(self.primary)) or any(
            self._engine_routable(engine) for _, engine in self._fallbacks
        )

    @staticmethod
    def _engine_routable(engine: Any) -> bool:
        """Health and cold-start capability are distinct from GUI availability."""
        return bool(getattr(engine, "available", True) or (
            getattr(engine, "local_server", False) and getattr(engine, "can_start", False)))

    @property
    def requires_single_worker(self) -> bool:
        """Return whether the PRIMARY engine must be serialized.
        
        Fallback engines are not considered — they only run when
        the primary fails, and in that path concurrency is already
        naturally limited by the primary's failure rate.
        """
        return bool(getattr(self.primary, "requires_single_worker", False))

    @property
    def document_level(self) -> bool:
        """主引擎是否为文档级（整文档进、按页出），run_recognize 据此走文档分支。"""
        return bool(getattr(self.primary, "document_level", False))

    @property
    def primary_has_per_page(self) -> bool:
        """公开判据：主引擎是否有逐页接口（main 的整本切换逻辑用）。"""
        return self._primary_has_per_page

    @property
    def _primary_has_per_page(self) -> bool:
        """主引擎是否提供可用的逐页接口。

        文档级引擎（MinerU 云）只有 ocr_document：它的 ocr_image 只是占位，
        恒返回 internal_error。逐页循环若照样去调，每页一次假失败会把熔断
        计数推爆，然后 30s→60s 冷却空转，整本几百页卡在半开试探里
        （2026-10-10 实测）。故默认「有」，由引擎显式声明 per_page_supported=False
        来豁免——不靠 document_level 推断：文档级 ≠ 不能逐页（测试替身即反例）。
        """
        return bool(getattr(self.primary, "per_page_supported", True))

    def get_recommended_dpi(self, total_pages: int) -> int:
        """Return the render DPI preferred by the selected primary engine.

        优先级：卡片「OCR 精度」显式覆盖 > 引擎内置默认。
        `primary.render_dpi > 0` 即覆盖（由 main._inject_card_precision 从
        model_cards.json 卡片 extra 注入，前端模型配置页「OCR 精度」区域可调）；
        0 / 缺失 / 非法值一律回落引擎内置默认，保持既有口径不变。
        """
        override = getattr(self.primary, "render_dpi", 0)
        try:
            dpi = int(override or 0)
        except (TypeError, ValueError):
            dpi = 0
        if dpi > 0:
            return dpi
        if self.primary_engine_id == "glm":
            # GLM-OCR 已退役（2026-10-08，额度耗尽）；此分支仅为历史库回放保留。
            # 120 DPI：token 成本与像素数成正比，120≈150 的 64%（省约 36%）；
            # A4 ≈ 992×1403，仍低于 GLM-OCR 原生分辨率上限（~2048）。
            return 120
        if self.primary_engine_id in ("xiaomi", "hunyuan"):
            # 本地 VL 引擎（llama.cpp）：120 DPI 实测满分质量（HunyuanOCR 08-31、
            # Xiaomi-OCR-0 09-30 可行性报告结论一致），服务端自动控制视觉 token；
            # 更高 DPI 只增提示词长度不减错误
            return 120
        if self.primary_engine_id == "paddleocr":
            # 中层：150 兼顾 CPU 速度与清晰度
            return 150
        if self.primary_engine_id == "mineru":
            # 文档级引擎不渲染；兜底到逐页引擎时 150 也够
            return 150
        if self.primary_engine_id == "rapid":
            return 150 if total_pages > 200 else 200
        return 150 if total_pages > 300 else (200 if total_pages > 100 else 300)

    def take_usage(self) -> list[dict[str, Any]]:
        """Return engine usage with file contexts attached."""
        with self._usage_state.lock:
            items = self._collect_engine_usage() + list(self._usage_state.records)
            self._usage_state.records.clear()
            return items

    def _collect_engine_usage(self) -> list[dict[str, Any]]:
        """Called under shared usage lock, before context replacement or drain."""
        items = []
        seen: set[int] = set()
        for engine in self._usage_state.engines:
            if id(engine) in seen:
                continue
            seen.add(id(engine))
            for meta in engine.take_usage():
                item = dict(meta)
                thread_id = item.pop("_thread_id", None)
                file_id = self._usage_state.contexts.get(thread_id)
                if file_id is not None:
                    item.setdefault("file_id", file_id)
                items.append(item)
        return items

    def set_usage_context(self, file_id: Any) -> None:
        with self._usage_state.lock:
            tid = threading.get_ident()
            if tid in self._usage_state.contexts and self._usage_state.contexts[tid] != file_id:
                # Engine queues carry thread IDs, so bind old calls BEFORE switching books.
                self._usage_state.records.extend(self._collect_engine_usage())
            self._usage_state.contexts[tid] = file_id

    def _push_fallback_usage(self, meta: dict[str, Any]) -> None:
        with self._usage_state.lock:
            item = dict(meta)
            file_id = self._usage_state.contexts.get(threading.get_ident())
            if file_id is not None:
                item.setdefault("file_id", file_id)
            self._usage_state.records.append(item)

    def _gate_text_quality(self, engine_id: str, text: str, image: Any) -> Optional[str]:
        """OCR 质量门：文本明显乱码 → 返回原因；合格/开关关闭/空文本 → None。

        纯文本分支全引擎启用（替换符/非法控制符/单字符刷屏/冷僻符号占比，
        不需要图）；截断检测（带图对比页面暗密度）只对「无词级 confidence」的
        VL 引擎生效——它们的成功 confidence 写死 0.95 没有真实质量信号，
        乱字/截断页需要在这里拦下；paddle/rapid 有词级 confidence 且短输出
        常合法（章题页等），误伤代价是白烧一页补漏额度。
        """
        if not self.quality_gate_enabled or not text:
            return None
        ok, reason = assess_ocr_quality(
            text, image if engine_id in self._TRUNCATION_GATE_ENGINES else None)
        return None if ok else reason

    @staticmethod
    def _call_engine(engine: Any, engine_id: str, image: Any) -> dict[str, Any]:
        try:
            result = engine.ocr_image(image)
        except Exception as exc:
            logger.error("OCR engine raised: engine=%s error=%s", engine_id, exc, exc_info=True)
            return {
                "text": "",
                "confidence": 0,
                "words": [],
                "engine": engine_id,
                "error": str(exc),
                "error_type": "internal_error",
            }
        if not isinstance(result, dict):
            return {
                "text": "",
                "confidence": 0,
                "words": [],
                "engine": engine_id,
                "error": "OCR engine returned a non-dict result",
                "error_type": "invalid_response",
            }
        result.setdefault("engine", engine_id)
        result.setdefault("confidence", 0)
        result.setdefault("words", [])
        return result

    def _record_fallback_usage(
        self,
        engine_id: str,
        result: dict[str, Any],
        elapsed_sec: float,
        *,
        fallback_from: Optional[str] = None,
        fallback_error_type: Optional[str] = None,
    ) -> None:
        success = bool(result.get("text")) and not result.get("error")
        extra: dict[str, Any] = {
            "no_token_info": True,
            "local_engine": True,
        }
        if fallback_from:
            extra.update(
                {
                    "fallback_from": fallback_from,
                    "fallback_reason": fallback_error_type or "unknown",
                }
            )
        else:
            extra["primary_engine"] = True
        self._push_fallback_usage(
            {
                "engine": engine_id,
                "model": result.get("model") or engine_id,
                "stage": "recognize",
                "elapsed_sec": elapsed_sec,
                "prompt_tokens": None,
                "completion_tokens": None,
                "total_tokens": None,
                "status": "ok" if success else "error",
                "error_type": None
                if success
                else result.get("error_type") or "rapid_empty",
                "extra": extra,
            }
        )

    def ocr_image(self, image: Any) -> dict[str, Any]:
        """Recognize one image using the primary and ordered fallback engines."""
        # 主引擎是否「结构上就没有逐页接口」——只有构造占位结果那条分支会置 True，
        # 其余路径（真调用成功/失败/熔断中）都是 False，即真降级，照常记账打日志。
        primary_structural_skip = False
        if self.primary is None:
            return {
                "text": "",
                "confidence": 0,
                "words": [],
                "engine": "none",
                "error": "No configured OCR primary engine",
                "error_type": "missing_dependency",
            }

        primary_id = self.primary_engine_id

        # ── 熔断器状态机 ──
        # closed: 正常运行，连续失败计数
        # open:   跳过主引擎，直接走 fallback，等待冷却
        # half_open: 冷却结束，只放行 1 个试探请求
        #
        # 文档级主引擎（MinerU 云）没有逐页接口：ocr_image 恒返回 internal_error，
        # 逐页路径再调它就是纯粹的假故障——连续 5 次就把熔断推爆，然后 30s→60s
        # 冷却空转，整本几百页全在「跳过主引擎/半开试探」里打转（2026-10-10 实测）。
        # 文档级主引擎只该由 run_recognize 的文档分支调，逐页一律直接走 fallback 链。
        # 主引擎没逐页接口时（如 MinerU 云的 ocr_image 只是占位）：逐页路径直接
        # 走 fallback 链。硬调它得到的是恒定的假失败，会把熔断计数推爆并陷入
        # 30s→60s 冷却空转（2026-10-10 实测）。此时不碰熔断状态机——结构上
        # 没这个接口不是引擎故障。
        skip_primary = not self._primary_has_per_page
        book_demoted = False
        half_open_probe = False
        if not skip_primary:
            with self._cb_lock:
                book_demoted = self._breaker.book_demoted
                if book_demoted:
                    skip_primary = True
                elif self._cb_half_open:
                    skip_primary = True
                elif self._cb_open_until > 0 and time.monotonic() < self._cb_open_until:
                    skip_primary = True
                elif self._cb_open_until > 0 and time.monotonic() >= self._cb_open_until:
                    # 冷却期结束 → 进入半开状态：允许一次试探
                    self._cb_open_until = 0.0
                    self._cb_half_open = True
                    half_open_probe = True
                    logger.info(
                        "OCR 熔断半开: engine=%s 冷却结束，放行一次试探", primary_id)

        if not skip_primary:
            primary_started = time.monotonic()
            primary_result = self._call_engine(self.primary, primary_id, image)
            primary_result.setdefault("elapsed_sec", time.monotonic() - primary_started)

            # 质量门：文本在但明显乱码 → 视同识别失败走兜底（MinerU 文档级补漏 /
            # paddle→rapid 逐页链）。全引擎启用纯文本分支；截断检测（带图）只对
            # GLM（成功 confidence 写死 0.95 无真实质量信号）。
            if primary_result.get("text") and not primary_result.get("error"):
                gate_reason = self._gate_text_quality(
                    primary_id, primary_result.get("text") or "", image)
                if gate_reason is not None:
                    logger.warning(
                        "OCR 质量门触发: engine=%s reason=%s 视同失败走兜底",
                        primary_id, gate_reason)
                    primary_result = {
                        "text": "",
                        "confidence": 0,
                        "words": [],
                        "engine": primary_id,
                        "error": f"low_quality_ocr: {gate_reason}",
                        "error_type": "low_quality",
                        "elapsed_sec": primary_result.get("elapsed_sec", 0.0),
                    }

            if primary_id == "rapid":
                # rapid 主引擎直通：成功/失败（含质量门拦截）记账后直接返回，
                # 无熔断、不进本地 fallback 链（历史行为）
                self._record_fallback_usage(
                    "rapid", primary_result, float(primary_result.get("elapsed_sec") or 0.0)
                )
                return primary_result

            if primary_result.get("text") and not primary_result.get("error"):
                # 主引擎成功 → 重置熔断计数与「连续质检不过」计数
                with self._cb_lock:
                    if self._cb_fail_count > 0 or self._cb_half_open:
                        logger.info(
                            "OCR 熔断恢复: engine=%s 试探成功，完全重置 (之前连续失败%d次)",
                            primary_id, self._cb_fail_count)
                    if half_open_probe or (not self._cb_half_open and not self._cb_open_until):
                        self._cb_fail_count = 0
                        self._cb_half_open = False
                        self._cb_open_count = 0
                    self._cb_quality_fails = 0
                    self._breaker.degenerate_in_book = 0
                return primary_result

            # 主引擎失败 → 更新熔断计数（内容拒绝不计入熔断）
            error_type = primary_result.get("error_type", "")
            with self._cb_lock:
                if error_type in ("sensitive_content", "empty_response", "empty_result"):
                    # 内容拒绝（敏感拦截/返回200但正文空）是页面内容问题，
                    # 不是引擎故障，不触发熔断——否则敏感书一页接一页被拒
                    # 会瞬间打满熔断，误判引擎挂了来回抖动（实测 30 次熔断/197 次探针）。
                    # empty_result：讯飞等逐页引擎「这页没吐字」也走同一口径
                    # （2026-11-25：xf-ocr 全标记输出已归到这里，别再算基础设施故障）。
                    if half_open_probe:
                        self._cb_half_open = False
                elif error_type in ("low_quality", "degenerate_output"):
                    # 质检不过（复读/乱码）首先是**页面**属性，不是基础设施故障：
                    # 2026-11-25 实测同一页 xiaomi/paddleocr/rapid 三个独立引擎全判
                    # repetition_loop——把它算进 fail_count 会让 1~3 张坏页打爆熔断，
                    # 后面正常页反而没机会识别（xf-ocr 15 秒 10 次质量门 → 2 次熔断，
                    # 最后为救 1 页又整本重烧 MinerU 额度）。
                    # 单列计数：连续 _cb_quality_limit 次仍不过，才判引擎整体不可用。
                    if half_open_probe:
                        # 半开试探拿到坏页：不能算「引擎已恢复」（保持熔断），
                        # 但页面问题不该让冷却翻倍——按基础冷却重开等待下一次试探。
                        self._cb_half_open = False
                        self._cb_open_until = time.monotonic() + self._cb_cooldown_sec
                    self._cb_quality_fails += 1
                    if self._cb_quality_fails >= self._cb_quality_limit:
                        self._cb_quality_fails = 0
                        self._cb_open_count += 1
                        self._cb_open_until = time.monotonic() + self._cb_next_cooldown()
                        logger.warning(
                            "OCR 质量熔断: engine=%s 连续 %d 次质检不过，"
                            "按引擎整体不可用处理，暂停%.0fs（第%d次熔断）",
                            primary_id, self._cb_quality_limit,
                            self._cb_next_cooldown(), self._cb_open_count)
                elif half_open_probe:
                    # 半开状态下试探失败 → 立即重新熔断，冷却翻倍（指数退避）
                    self._cb_half_open = False
                    self._cb_fail_count = self._cb_threshold
                    self._cb_open_count += 1
                    self._cb_open_until = time.monotonic() + self._cb_next_cooldown()
                    logger.warning(
                        "OCR 熔断重新触发(半开试探失败): engine=%s 暂停%.0fs（第%d次熔断）",
                        primary_id, self._cb_next_cooldown(), self._cb_open_count)
                elif not self._cb_open_until and not self._cb_half_open:
                    self._cb_fail_count += 1
                    if self._cb_fail_count >= self._cb_threshold:
                        self._cb_open_count += 1
                        self._cb_open_until = time.monotonic() + self._cb_next_cooldown()
                        logger.warning(
                            "OCR 熔断触发: engine=%s 连续失败%d次，暂停%.0fs 直接走fallback（第%d次熔断）",
                            primary_id,                             self._cb_fail_count, self._cb_next_cooldown(),
                            self._cb_open_count)

            if error_type == "degenerate_output":
                # 连续退化达到阈值后，本书剩余页不再调用主引擎；成功页会清零计数。
                demote_now = False
                with self._cb_lock:
                    self._breaker.degenerate_in_book += 1
                    demote_now = (self._breaker.degenerate_in_book >= 3
                                  and not self._breaker.book_demoted)
                if demote_now:
                    self.demote_primary_for_book()

        else:
            # 熔断中 / 整本降级 / 文档级主引擎，构造一个跳过结果
            primary_structural_skip = not self._primary_has_per_page
            if primary_structural_skip:
                # 主引擎没有逐页接口：这不是熔断、也不是「降级」——它压根没被调用过。
                # error_type 留 document_level_only，让调用方仍能认出这是结构问题；
                # error 用结构化 id，中文说明只出现在那唯一一条 info 日志里。
                primary_result = {
                    "text": "",
                    "confidence": 0,
                    "words": [],
                    "engine": primary_id,
                    "error": "primary_no_per_page_interface",
                    "error_type": "document_level_only",
                    "elapsed_sec": 0.0,
                }
            elif book_demoted:
                primary_result = {
                    "text": "",
                    "confidence": 0,
                    "words": [],
                    "engine": primary_id,
                    "error": "book_demoted: 本书已因连续复读降级，剩余页直接走兜底",
                    "error_type": "book_demoted",
                    "elapsed_sec": 0.0,
                }
            else:
                primary_result = {
                    "text": "",
                    "confidence": 0,
                    "words": [],
                    "engine": primary_id,
                    "error": f"circuit_breaker_open (连续失败{self._cb_fail_count}次)",
                    "error_type": "circuit_breaker",
                    "elapsed_sec": 0.0,
                }

        primary_error_type = primary_result.get("error_type") or None
        last_result = primary_result
        # 结构跳过不是降级：来源留空 → main._fb 不记「降级」账，
        # 否则每页多一条 db WARNING 和一条失败页记录，几百页全是并不存在的故障。
        failed_engine = None if primary_structural_skip else primary_id
        # 有「小米前文档替代」时，本地逐页链在**文档级主引擎**路径里暂缓：
        # main 会先把失败页整批交 SoMark，剩余页再调用 ocr_fallback_only 走
        # xiaomi/rapid。逐页主引擎（xf-ocr/deepseek 等）走逐页循环，main 没有
        # 那段整批救援，延后本地链会把质量门拦下的页直接标死
        # （2026-12-04 财政学 page 23/51/63 low_quality_ocr，engine 空）。
        _delay_local_chain = (bool(self.early_document_fallbacks)
                              and not self._primary_has_per_page)
        fallback_pairs = [] if _delay_local_chain else self._fallbacks
        if _delay_local_chain:
            logger.debug("前置文档替代启用，逐页本地链延后：%s", [
                getattr(e, "engine_id", "document")
                for e in self.early_document_fallbacks])
        # 本地链是否真的跑过（不是「配置里有没有」）：main 用它决定重试还是断出。
        _local_chain_ran = False
        for fallback_id, fallback_engine in fallback_pairs:
            if not self._engine_routable(fallback_engine):
                continue
            error = last_result.get("error") or "empty_ocr_text"
            error_type = last_result.get("error_type") or "empty_response"
            if primary_structural_skip:
                # 每页念同一句话只会淹没真正的错误，说一次即可（后续进 debug）
                if not self._per_page_skip_logged:
                    self._per_page_skip_logged = True
                    logger.info(
                        "逐页识别由兜底引擎 %s 承担：主引擎 %s 只支持整本解析，不提供逐页接口",
                        fallback_id, primary_id)
                else:
                    logger.debug("逐页路径：跳过主引擎 %s，改用 %s", primary_id, fallback_id)
            else:
                logger.info(
                    "OCR fallback: from=%s to=%s error_type=%s error=%s",
                    failed_engine,
                    fallback_id,
                    error_type,
                    (error[:120] if isinstance(error, str) else error),
                )
            fallback_started = time.monotonic()
            _local_chain_ran = True
            fallback_result = self._call_engine(fallback_engine, fallback_id, image)
            elapsed = float(
                fallback_result.get("elapsed_sec")
                or (time.monotonic() - fallback_started)
            )
            fallback_result["elapsed_sec"] = elapsed
            fallback_result["fallback_from"] = failed_engine
            fallback_result["fallback_reason"] = error
            fallback_result["fallback_error_type"] = error_type
            if fallback_id == "rapid":
                # Preserve legacy GLM-specific aliases for downstream compatibility.
                if primary_id == "glm":
                    fallback_result["glm_error"] = primary_result.get("error") or error
                    fallback_result["glm_error_type"] = primary_result.get("error_type") or error_type
                self._record_fallback_usage(
                    "rapid",
                    fallback_result,
                    elapsed,
                    fallback_from=failed_engine,
                    fallback_error_type=error_type,
                )
            fallback_result.setdefault("primary_error_type", primary_error_type)
            if fallback_result.get("text") and not fallback_result.get("error"):
                fb_gate = self._gate_text_quality(fallback_id, fallback_result["text"], image)
                if fb_gate is None:
                    return fallback_result
                logger.warning(
                    "OCR 质量门拦截兜底结果: engine=%s reason=%s 继续下一层",
                    fallback_id, fb_gate)
                fallback_result = {
                    "text": "",
                    "confidence": 0,
                    "words": [],
                    "engine": fallback_id,
                    "error": f"low_quality_ocr: {fb_gate}",
                    "error_type": "low_quality",
                    "elapsed_sec": fallback_result.get("elapsed_sec"),
                    "fallback_from": failed_engine,
                    "fallback_reason": error,
                    "fallback_error_type": error_type,
                }
                fallback_result.setdefault("primary_error_type", primary_error_type)
            # fallback 也失败了，记录错误详情
            fb_error = fallback_result.get("error") or "empty_ocr_text"
            logger.warning(
                "OCR fallback 失败: engine=%s error_type=%s error=%s",
                fallback_id,
                fallback_result.get("error_type") or "empty_response",
                (fb_error[:120] if isinstance(fb_error, str) else fb_error),
            )
            last_result = fallback_result
            failed_engine = fallback_id

        # ── 交给文档级云端链（run_recognize 的救援）──
        # 默认顺序（2026-11-25）：主引擎 → 本地逐页链 → MinerU。
        # 2026-12-01 用户要求 SoMark 替代 Xiaomi 并排在其前：文档级主引擎的
        # 本地链在 router 内暂缓，main 先整批救援，剩余页再走 xiaomi/rapid；
        # 逐页主引擎保留本地链（没有整批救援阶段），跑完仍失败才交给 main。
        if self.early_document_fallbacks or self.document_fallbacks:
            last_result = dict(last_result or {})
            # 保留 error_type="document_fallback_needed" 契约（main 多处据此进入
            # 文档级救援），同时把覆写前的真实类型单独透出，供永久错误止损消费。
            last_result["upstream_error_type"] = (
                last_result.get("error_type") or primary_error_type)
            last_result["error_type"] = "document_fallback_needed"
            last_result["document_fallback_needed"] = True
            # 原始失败类型透传：main 据此区分「永久错误」与「页面难页」
            last_result.setdefault("primary_error_type", primary_error_type)
            # 只有真的跑完 router 内联本地链才置 True；文档级主引擎场景下
            # 本地链还没跑，main 后续 _fallback_rescue_pages 必须保留。
            last_result["local_chain_failed"] = _local_chain_ran
            if self.early_document_fallbacks and not _local_chain_ran:
                last_result["early_document_fallback_needed"] = True
        if isinstance(last_result, dict):
            last_result.setdefault("primary_error_type", primary_error_type)
        return last_result

    def ocr_fallback_only(self, image: Any) -> dict[str, Any]:
        """只用本地 fallback 链识别，跳过主引擎与熔断状态。

        文档级兜底（MinerU 整本补漏）后仍失败的页，最后落 paddle→rapid。
        正常逐页路径不会走这里（主引擎失败页已由 ocr_image 交文档级补漏）。
        """
        last_result: Optional[dict[str, Any]] = None
        failed_engine = self.primary_engine_id or "primary"
        for fallback_id, fallback_engine in self._fallbacks:
            if not self._engine_routable(fallback_engine):
                continue
            error = (last_result or {}).get("error") or "document_rescue_empty"
            error_type = (last_result or {}).get("error_type") or "empty_response"
            # 同上：补漏后的逐页兜底每次都会走到，逐页刷同一句只会淹没真错误
            if fallback_id in self._fallback_only_logged:
                logger.debug("逐页兜底：继续用 %s", fallback_id)
            else:
                self._fallback_only_logged.add(fallback_id)
                logger.info("逐页兜底识别：%s（文档级补漏后剩余的页）", fallback_id)
            fallback_started = time.monotonic()
            fallback_result = self._call_engine(fallback_engine, fallback_id, image)
            elapsed = float(
                fallback_result.get("elapsed_sec") or (time.monotonic() - fallback_started)
            )
            fallback_result["elapsed_sec"] = elapsed
            fallback_result["fallback_from"] = failed_engine
            fallback_result["fallback_reason"] = error
            fallback_result["fallback_error_type"] = error_type
            if fallback_id == "rapid":
                self._record_fallback_usage(
                    "rapid", fallback_result, elapsed,
                    fallback_from=failed_engine, fallback_error_type=error_type,
                )
            if fallback_result.get("text") and not fallback_result.get("error"):
                fb_gate = self._gate_text_quality(fallback_id, fallback_result["text"], image)
                if fb_gate is None:
                    return fallback_result
                logger.warning(
                    "OCR 质量门拦截补漏结果: engine=%s reason=%s 继续下一层",
                    fallback_id, fb_gate)
                fallback_result = {
                    "text": "",
                    "confidence": 0,
                    "words": [],
                    "engine": fallback_id,
                    "error": f"low_quality_ocr: {fb_gate}",
                    "error_type": "low_quality",
                    "elapsed_sec": fallback_result.get("elapsed_sec"),
                    "fallback_from": failed_engine,
                    "fallback_reason": error,
                    "fallback_error_type": error_type,
                }
            logger.warning(
                "OCR fallback-only 失败: engine=%s error_type=%s error=%s",
                fallback_id,
                fallback_result.get("error_type") or "empty_response",
                (fallback_result.get("error") or "empty_ocr_text")[:120],
            )
            last_result = fallback_result
            failed_engine = fallback_id
        if last_result is None:
            return {
                "text": "",
                "confidence": 0,
                "words": [],
                "engine": "none",
                "error": "No available fallback engines",
                "error_type": "missing_dependency",
            }
        return last_result
