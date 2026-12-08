"""完结后页级复核（旁路，只出报告，不改页）。

为什么不是块级 Jev：判分需要 bbox，而当前 mineru / xf / somark / xiaomi /
unisound 都不落 words；页级不依赖 bbox，任何引擎出的书都能查。

约束（PRD 12-03-page-review-vlm）：
- 绝不修改 pages / files.status / 交付结论；
- 缺 Key、网络失败、解析失败只记 WARNING；
- 默认开启、抽 10 页、单本成本控制在分级钱。
"""

from __future__ import annotations

import io
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "mimo-v2.6-flash"
DEFAULT_BASE_URL = "https://tokenrhythm.studio/v1/chat/completions"
DEFAULT_KEY_ENV = "TOKENRHYTHM_API_KEY"
DEFAULT_PAGES = 10
DEFAULT_DPI = 150
DEFAULT_MAX_SIDE = 1600
DEFAULT_THRESHOLD = 0.3      # 疑似页占比达到这个值才提示人工
MIN_PAGE_CHARS = 200         # 太短的页（封面/目录/空白）不抽
MAX_ERRORS = 5               # 每页最多列 5 条，控制输出 token
MAX_CONCURRENCY = 3

PROMPT = """这是一页书的扫描图，以及它的 OCR 文字。找出文字与原图不一致的地方。

只报实质性差异：漏字、错字、多字、串行。
以下都不算错误，不要报：
- 脚注标记写法不同（[^3] 与 ③ 等价）
- 换行、空格、段落合并
- 标点全角/半角不同
- markdown 标记（#、**、$..$）与原图排版不同

不确定的不要报。最多 5 条，超过就把 truncated 置 true。
只输出 JSON：
{"verdict":"ok 或 bad","truncated":false,"errors":[{"ocr":"片段","correct":"正确文字","reason":"漏字/错字/多字/串行"}]}

OCR 文字：
"""


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _as_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return min(high, max(low, parsed))


def _as_float(value: Any, default: float, low: float, high: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return min(high, max(low, parsed))


def review_card(cards: Any) -> Dict[str, Any]:
    """从 judge_cards 里找页级复核卡；没有则空 dict。"""
    for card in ((cards or {}).get("judge_cards") or []):
        if not isinstance(card, dict):
            continue
        if card.get("id") == "page-review" or card.get("type") == "page_review":
            return card
    return {}


def review_settings(config: Any, cards: Any = None) -> Dict[str, Any]:
    """读配置；优先 `judge_cards[id=page-review]`，缺键回落 `ocr.page_review`。

    2026-12-04：前台「决策」页签管理这张卡，GUI 永不写 config.yaml，
    这样用户本地 lane 改动不会被覆盖。CLI 不传 cards 时行为与旧版一致。
    """
    from core.ocr_judge import resolve_card_ref

    ocr_cfg = config.get("ocr") if isinstance(config, dict) else None
    raw = ocr_cfg.get("page_review") if isinstance(ocr_cfg, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    card = resolve_card_ref(review_card(cards), cards)
    extra = card.get("extra") or {} if card else {}

    def _value(card_value, raw_key, default):
        if card_value is not None and card_value != "":
            return card_value
        value = raw.get(raw_key)
        return default if value is None or value == "" else value

    return {
        # 单源开关（2026-12-08）：卡片 enabled 唯一生效。旧实现让
        # config.yaml 的 `ocr.page_review.enabled` 优先，GUI 只写卡片 →
        # 用户关掉后批次仍跑复核（实测 13:33 关、13:34 批次、13:40 出报告）。
        # 无卡片时才回落到 config（CLI 旧配置兼容）；两者都没有 = 关闭（fail-closed）。
        "enabled": _as_bool(
            card.get("enabled") if card and "enabled" in card else (
                raw.get("enabled") if "enabled" in raw else False),
            False),
        "pages": _as_int(_value(extra.get("pages"), "pages", DEFAULT_PAGES),
                         DEFAULT_PAGES, 1, 30),
        "dpi": _as_int(_value(extra.get("dpi"), "dpi", DEFAULT_DPI),
                       DEFAULT_DPI, 100, 300),
        "max_side": _as_int(_value(extra.get("max_side"), "max_side", DEFAULT_MAX_SIDE),
                            DEFAULT_MAX_SIDE, 800, 2400),
        "threshold": _as_float(_value(extra.get("threshold"), "threshold",
                                      DEFAULT_THRESHOLD), DEFAULT_THRESHOLD, 0.0, 1.0),
        "model": str(_value(card.get("model_id") or card.get("model") if card else None,
                            "model", DEFAULT_MODEL)),
        "base_url": str(_value(card.get("base_url") if card else None,
                               "base_url", DEFAULT_BASE_URL)),
        "api_key_env": str(_value(card.get("api_key_env") if card else None,
                                  "api_key_env", DEFAULT_KEY_ENV)),
        "timeout": _as_float(raw.get("timeout"), 90.0, 10.0, 300.0),
    }


def pick_review_pages(pages: List[dict], count: int = DEFAULT_PAGES) -> List[dict]:
    """等距抽正文页：可复现、覆盖全书，封面/目录/空白自然被长度过滤掉。

    pages 是 `Database.get_all_pages()` 的行（dict 或 sqlite3.Row），只用
    page_num / ocr_text。不足 count 时全取。
    """
    usable: List[dict] = []
    for row in pages or []:
        try:
            text = (row["ocr_text"] if not isinstance(row, dict)
                    else row.get("ocr_text")) or ""
            page_num = int(row["page_num"] if not isinstance(row, dict)
                           else row.get("page_num") or 0)
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        text = str(text).strip()
        if page_num < 1 or len(text) < MIN_PAGE_CHARS:
            continue
        usable.append({"page_num": page_num, "text": text})
    usable.sort(key=lambda p: p["page_num"])
    if len(usable) <= count:
        return usable
    step = len(usable) / float(count)
    return [usable[min(len(usable) - 1, int(i * step))] for i in range(count)]


def _strip_fences(text: str) -> str:
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    return s


def threshold_exceeded(flagged: int, sampled: int, threshold: float) -> bool:
    """疑似页占比是否达到提示线；样本少于 3 页不下结论。"""
    if sampled < 3:
        return False
    return flagged / float(sampled) >= float(threshold)


_ALLOWED_REVIEW_REASONS = ("漏字", "错字", "多字", "串行")


def _norm_cmp(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def parse_verdict(content: str) -> Optional[dict]:
    """宽松解析：容忍 markdown 围栏和前后解释文字。解析失败返回 None。

    2026-12-08：模型会把「两边完全一样」的句子标成串行、把 reason 写成 "ok"
    也计入差异（实测 10 页全标疑似、20 处大量误报）。这里做三道校验：
    同串过滤、reason 白名单、去重；过滤后无有效差异则 verdict=ok。
    """
    s = _strip_fences(content)
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        data = json.loads(s[i:j + 1])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    raw_errors = data.get("errors")
    errors: list[dict] = []
    seen: set[tuple] = set()
    for e in (raw_errors if isinstance(raw_errors, list) else []):
        if not isinstance(e, dict):
            continue
        ocr = str(e.get("ocr") or "").strip()
        correct = str(e.get("correct") or "").strip()
        reason = str(e.get("reason") or "").strip()
        if not ocr and not correct:
            continue
        if _norm_cmp(ocr) == _norm_cmp(correct):
            continue  # 两边相同：模型误报
        if reason not in _ALLOWED_REVIEW_REASONS:
            continue  # reason="ok" / 其它非差异类型
        key = (_norm_cmp(ocr), _norm_cmp(correct), reason)
        if key in seen:
            continue
        seen.add(key)
        errors.append({"ocr": ocr, "correct": correct, "reason": reason})
    data["errors"] = errors
    data["verdict"] = "bad" if errors else "ok"
    return data


def chat_completions_url(base_url: str) -> str:
    """卡片/配置里的 base_url 归一成完整 chat 端点。

    模型下拉会把卡片的 `https://api.modelbest.cn/v1` 原样带进复核配置，
    而这里以前直接 POST base_url → 网关回「404 page not found」，整本
    复核逐页失败（2026-12-04 实测）。与 `core/generation/providers.py`
    同一口径：只给到根或 /v1 时补 `/chat/completions`。
    """
    url = str(base_url or "").strip().rstrip("/") or DEFAULT_BASE_URL
    if url.endswith("/chat/completions"):
        return url
    return url + "/chat/completions"


class PageReviewClient:
    """OpenAI 兼容 VLM 客户端；只管「一页图 + 一页文字」。"""

    def __init__(self, api_key: str = "", base_url: str = DEFAULT_BASE_URL,
                 model: str = DEFAULT_MODEL, timeout: float = 90.0):
        self.api_key = (api_key or "").strip()
        self.base_url = chat_completions_url(base_url)
        self.model = model or DEFAULT_MODEL
        self.timeout = max(10.0, float(timeout or 90.0))
        self._lock = threading.Lock()
        self.cost = 0.0

    @property
    def available(self) -> bool:
        return bool(self.api_key and self.base_url)

    def score(self, image_png: bytes, text: str) -> Dict[str, Any]:
        import base64

        import requests

        if not self.available:
            raise RuntimeError("缺少视觉模型 API Key")
        body = {
            "model": self.model,
            "messages": [{"role": "user", "content": [
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64,"
                                       + base64.b64encode(image_png).decode("ascii")}},
                {"type": "text", "text": PROMPT + text},
            ]}],
            "temperature": 0,
            "max_tokens": 1200,
            # 关思考：不关会把 token 全烧在 reasoning 上（mimo 实测 60s→5s）
            "reasoning_effort": "none",
        }
        resp = requests.post(
            self.base_url,
            headers={"Authorization": f"Bearer {self.api_key}",
                     "Content-Type": "application/json"},
            json=body, timeout=self.timeout,
            proxies={"http": None, "https": None})
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}: {(resp.text or '')[:180]}")
        payload = resp.json()
        message = ((payload.get("choices") or [{}])[0].get("message") or {})
        content = message.get("content") or ""
        try:
            with self._lock:
                self.cost += float(payload.get("cost_cny") or 0.0)
        except (TypeError, ValueError):
            pass
        return {"content": content, "cost": payload.get("cost_cny")}


def _render_page(pdf_path: str, page_num: int, dpi: int, max_side: int) -> bytes:
    import fitz
    from PIL import Image

    doc = fitz.open(pdf_path)
    try:
        pix = doc[page_num - 1].get_pixmap(dpi=dpi, alpha=False)
    finally:
        doc.close()
    image = Image.open(io.BytesIO(pix.tobytes("png")))
    if max(image.size) > max_side:
        scale = max_side / float(max(image.size))
        image = image.resize((int(image.width * scale), int(image.height * scale)),
                             Image.LANCZOS)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def review_book(pdf_path: str, pages: List[dict], settings: Dict[str, Any],
                client: Optional[PageReviewClient] = None) -> Dict[str, Any]:
    """抽页 -> 逐页判分 -> 汇总。任何单页失败只记下，不抛。"""
    result: Dict[str, Any] = {
        "sampled": 0, "flagged": 0, "failed": 0, "error_count": 0,
        "cost": 0.0, "threshold_exceeded": False, "records": [],
        "model": settings.get("model") or DEFAULT_MODEL,
    }
    picked = pick_review_pages(pages, int(settings.get("pages") or DEFAULT_PAGES))
    if not picked or client is None or not getattr(client, "available", False):
        return result

    def one(item: dict) -> Dict[str, Any]:
        t0 = time.time()
        try:
            blob = _render_page(pdf_path, item["page_num"],
                                int(settings.get("dpi") or DEFAULT_DPI),
                                int(settings.get("max_side") or DEFAULT_MAX_SIDE))
            res = client.score(blob, item["text"])
            parsed = parse_verdict(res.get("content") or "")
            if parsed is None:
                raise ValueError("判分结果不是 JSON")
            return {"page": item["page_num"], "verdict": parsed["verdict"],
                    "errors": parsed["errors"][:MAX_ERRORS],
                    "truncated": bool(parsed.get("truncated")),
                    "cost": res.get("cost"), "sec": round(time.time() - t0, 1)}
        except Exception as exc:  # noqa: BLE001 — 复核是旁路，绝不连坐交付
            logger.warning("页级复核失败 page=%s: %s", item["page_num"], exc)
            return {"page": item["page_num"], "error": str(exc)[:200],
                    "sec": round(time.time() - t0, 1)}

    workers = min(MAX_CONCURRENCY, len(picked))
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        records = list(pool.map(one, picked))

    result["records"] = records
    result["sampled"] = sum(1 for r in records if "error" not in r)
    result["failed"] = sum(1 for r in records if "error" in r)
    result["flagged"] = sum(1 for r in records if r.get("verdict") == "bad")
    result["error_count"] = sum(len(r.get("errors") or []) for r in records)
    result["cost"] = round(float(getattr(client, "cost", 0.0) or 0.0), 5)
    threshold = float(settings.get("threshold") or DEFAULT_THRESHOLD)
    result["threshold_exceeded"] = threshold_exceeded(
        result["flagged"], result["sampled"], threshold)
    return result


def report_path(book_root: str | Path, stem: str) -> Path:
    return Path(book_root) / "books" / "review" / f"{stem}.md"


def write_report(path: Path, filename: str, result: Dict[str, Any],
                 when: str = "") -> Path:
    """写 markdown 报告；写盘失败只记日志（不阻断）。"""
    lines = [f"# 完结复核 · {filename}", ""]
    verdict = "**疑似存在问题，建议翻看下列页**" if result.get("threshold_exceeded") \
        else ("**抽样未见明显问题**" if result.get("flagged") == 0
              else "**个别页有差异，可按需翻看**")
    lines += [
        f"- 时间：{when or time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 模型：`{result.get('model')}`（抽 {result.get('sampled')} 页"
        f"，失败 {result.get('failed')} 页）",
        f"- 疑似：{result.get('flagged')} 页 / {result.get('error_count')} 处",
        f"- 费用：¥{float(result.get('cost') or 0):.4f}",
        "",
        f"结论：{verdict}",
        "",
        "| 页 | 结论 | 差异数 |",
        "|---|---|---|",
    ]
    for r in result.get("records") or []:
        if "error" in r:
            lines.append(f"| {r['page']} | 调用失败 | - |")
        else:
            lines.append(f"| {r['page']} | {'有差异' if r['verdict'] == 'bad' else '未见差异'} "
                         f"| {len(r.get('errors') or [])} |")
    lines += ["", "## 明细", ""]
    for r in result.get("records") or []:
        if "error" in r:
            lines += [f"### 第 {r['page']} 页", "", f"调用失败：{r['error']}", ""]
            continue
        lines.append(f"### 第 {r['page']} 页")
        lines.append("")
        if not r.get("errors"):
            lines.append("未见明显差异。")
        for e in r.get("errors") or []:
            ocr = str(e.get("ocr") or "").strip()
            correct = str(e.get("correct") or "").strip()
            reason = str(e.get("reason") or "").strip()
            lines.append(f"- 「{ocr}」→「{correct}」（{reason}）")
        if r.get("truncated"):
            lines.append("- ……另有差异未列出（已截断）")
        lines.append("")
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines), encoding="utf-8")
    except OSError as exc:
        logger.warning("复核报告写入失败 %s: %s", path, exc)
    return path
