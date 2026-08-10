"""
GLM-OCR适配器
负责：调用智谱 GLM-OCR API (layout_parsing端点)。
作为主力OCR引擎，2亿token额度，最大并发2。
"""

import base64
import os
import time
import logging
import threading
from io import BytesIO
from typing import Dict

from PIL import Image

from core.rate_limiter import RateLimiter
from core.text_utils import clean_publish_markdown as _clean_ocr_markdown

logger = logging.getLogger(__name__)


def _build_retry_session() -> "requests.Session":
    """构建带自动重试的 requests Session（应对间歇性网络抖动）。"""
    import requests
    from requests.adapters import HTTPAdapter
    try:
        from urllib3.util.retry import Retry
    except ImportError:
        from requests.packages.urllib3.util.retry import Retry

    session = requests.Session()
    retry_strategy = Retry(
        total=3,
        backoff_factor=2,           # 1s → 2s → 4s
        status_forcelist=[502, 503, 504],
        allowed_methods=["POST"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(
        max_retries=retry_strategy,
        pool_connections=1,
        pool_maxsize=2,
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


class GLMOCREngine:
    """GLM-OCR API封装 - 主力OCR引擎 (2亿token额度, 并发2)

    v4.2.2 资源记账：self._usage_log 是线程安全列表，
    每次 ocr_image 调用后 push 一条 {engine, model, stage, elapsed_sec,
    prompt_tokens, completion_tokens, total_tokens, status, error_type, extra}。
    GLM layout_parsing 端点不返 token 字段，三列 token 永远 None，extra 标 no_token_info=true。
    """

    def __init__(self, api_key=None, base_url=None, qpm=60, max_concurrent=2, model=None):
        self.api_key = api_key or os.getenv("GLM_API_KEY")
        # GLM-OCR 卡片 base_url 现在约定写到 SDK 根（如 https://open.bigmodel.cn/api/paas/v4），
        # adapter 自动补 /layout_parsing。也兼容旧写法（直接写完整 layout_parsing URL）。
        raw = base_url or os.getenv("GLM_OCR_URL", "")
        if raw:
            self.base_url = raw if raw.endswith("/layout_parsing") else raw.rstrip("/") + "/layout_parsing"
            # 暴露给"获取模型列表"用：去掉 /layout_parsing 后缀
            self.sdk_base_url = raw.rstrip("/")
            if self.sdk_base_url.endswith("/layout_parsing"):
                self.sdk_base_url = self.sdk_base_url[: -len("/layout_parsing")]
        else:
            self.base_url = "https://open.bigmodel.cn/api/paas/v4/layout_parsing"
            self.sdk_base_url = "https://open.bigmodel.cn/api/paas/v4"
        # model_id 由卡片传入或环境变量；默认 glm-ocr
        self.model = (model or os.getenv("GLM_OCR_MODEL") or "glm-ocr")
        self.limiter = RateLimiter(qpm=qpm, max_concurrent=max_concurrent)
        self._429_count = 0
        self._429_lock = threading.Lock()
        self._cooldown_until = 0.0
        # 带自动重试的 Session（应对间歇性代理/网络抖动）
        self._session = _build_retry_session()
        # 资源记账
        self._usage_log = []
        self._usage_lock = threading.Lock()

    def take_usage(self):
        """取出并清空 usage_log（调用方持锁调用）。"""
        with self._usage_lock:
            items = self._usage_log
            self._usage_log = []
            return items

    def _push_usage(self, meta):
        with self._usage_lock:
            item = dict(meta)
            item.setdefault("_thread_id", threading.get_ident())
            self._usage_log.append(item)

    @property
    def available(self) -> bool:
        if not self.api_key:
            return False
        if time.time() < self._cooldown_until:
            return False
        return True

    def _record_429(self):
        with self._429_lock:
            self._429_count += 1
            wait = min(30 * (2 ** (self._429_count - 1)), 300)
            self._cooldown_until = time.time() + wait
            logger.warning(
                f"GLM-OCR 429限流，{wait}s冷静期 "
                f"(本批第{self._429_count}次)"
            )

    def _record_success(self):
        with self._429_lock:
            if self._429_count > 0:
                logger.info(f"GLM-OCR 恢复 (之前429了{self._429_count}次)")
            self._429_count = 0
            self._cooldown_until = 0.0

    def _classify_error(self, status_code=None, body="", exception=None) -> dict:
        """把GLM失败原因归类，方便日志/报告统计。"""
        text = (body or "")
        if exception is not None:
            text = f"{type(exception).__name__}: {exception}"
        low = text.lower()

        if not self.api_key:
            error_type = "missing_api_key"
        elif status_code == 429 or "429" in low or "rate" in low or "限流" in text:
            error_type = "rate_limited"
        elif status_code in (401, 403) or "unauthorized" in low or "forbidden" in low or "鉴权" in text or "权限" in text:
            error_type = "auth_error"
        elif status_code == 404:
            error_type = "endpoint_error"
        elif status_code and status_code >= 500:
            error_type = "server_error"
        elif any(k in low for k in ["sensitive", "violation", "illegal", "risk", "policy"] ) or any(k in text for k in ["敏感", "内容安全", "安全审核", "违规", "风险"]):
            error_type = "sensitive_content"
        elif any(k in low for k in ["timeout", "connection", "connectionreset", "ssl", "proxy"]):
            # SSL/代理/超时/连接重置都是网络层问题，不是敏感内容
            error_type = "network_error"
        elif any(k in low for k in ["quota", "balance", "insufficient"] ) or any(k in text for k in ["余额", "额度", "欠费"]):
            error_type = "quota_error"
        elif status_code and 400 <= status_code < 500:
            error_type = "bad_request"
        else:
            error_type = "unknown_glm_error"

        return {
            "error_type": error_type,
            "error_code": f"glm_{error_type}",
            "error": text[:200] if text else f"HTTP {status_code}" if status_code else error_type,
        }

    def _error_result(self, error_type, error_code, error):
        return {
            "text": "",
            "confidence": 0,
            "words": [],
            "error": error,
            "error_type": error_type,
            "error_code": error_code,
            "engine": "glm"
        }

    def ocr_image(self, image) -> Dict:
        """
        GLM-OCR识别 (layout_parsing端点)。

        Returns:
            成功: {"text": "...", "confidence": 0.95, "words": [...], "engine": "glm"}
            失败: {"text": "", ..., "error": "..."}

        v4.2.2: 成功/失败都往 self._usage_log push 一条记账记录。
        GLM layout_parsing 端点不返 token 字段，token 三列 None，extra.no_token_info=true。
        """
        if not self.api_key:
            err = self._classify_error()
            self._push_usage({
                "engine": "glm", "model": self.model, "stage": "recognize",
                "elapsed_sec": 0.0,
                "prompt_tokens": None, "completion_tokens": None, "total_tokens": None,
                "status": "error", "error_type": err["error_type"],
                "extra": {"no_token_info": True, "reason": "missing_api_key"},
            })
            return self._error_result(err["error_type"], err["error_code"], "missing GLM_API_KEY")

        if time.time() < self._cooldown_until:
            remaining = int(self._cooldown_until - time.time())
            self._push_usage({
                "engine": "glm", "model": self.model, "stage": "recognize",
                "elapsed_sec": 0.0,
                "prompt_tokens": None, "completion_tokens": None, "total_tokens": None,
                "status": "error", "error_type": "cooldown",
                "extra": {"no_token_info": True, "cooldown_remaining": remaining},
            })
            return self._error_result("cooldown", "glm_cooldown", f"cooldown_{remaining}s")

        try:
            import requests
        except ImportError:
            self._push_usage({
                "engine": "glm", "model": self.model, "stage": "recognize",
                "elapsed_sec": 0.0,
                "prompt_tokens": None, "completion_tokens": None, "total_tokens": None,
                "status": "error", "error_type": "missing_dependency",
                "extra": {"no_token_info": True, "reason": "requests not installed"},
            })
            return self._error_result("missing_dependency", "glm_missing_requests", "requests not installed")

        model = self.model
        image_b64 = self._image_to_base64(image)

        # 判断格式（JPEG小图更快，PNG保真）
        if isinstance(image, Image.Image):
            fmt = "jpeg" if image.mode == "RGB" else "png"
        else:
            fmt = "png"

        payload = {
            "model": model,
            "file": f"data:image/{fmt};base64,{image_b64}"
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

        self.limiter.acquire()
        resp = None
        t_start = time.time()
        try:
            resp = self._session.post(self.base_url, json=payload,
                                 headers=headers, timeout=(10, 60),
                                 proxies={"http": None, "https": None})

            elapsed = time.time() - t_start

            if resp.status_code == 429:
                self._record_429()
                err = self._classify_error(resp.status_code, resp.text)
                self._push_usage({
                    "engine": "glm", "model": self.model, "stage": "recognize",
                    "elapsed_sec": elapsed,
                    "prompt_tokens": None, "completion_tokens": None, "total_tokens": None,
                    "status": "error", "error_type": err["error_type"],
                    "extra": {"no_token_info": True, "http_status": 429},
                })
                return self._error_result(err["error_type"], err["error_code"], err["error"])

            if resp.status_code == 200:
                data = resp.json()
                text = data.get("md_results", "") or ""
                if not text.strip():
                    # md_results 为空时，尝试从 layout_details 提取文本兜底
                    layout_text = self._extract_layout_text(data)
                    if layout_text.strip():
                        logger.warning(
                            f"GLM-OCR md_results 为空，从 layout_details 提取了 "
                            f"{len(layout_text)} 字符作为兜底"
                        )
                        text = layout_text
                        md_raw = _clean_ocr_markdown(layout_text)  # 入库前清洗
                        words = self._extract_words_from_layout(data)
                        self._record_success()
                        self._push_usage({
                            "engine": "glm", "model": self.model, "stage": "recognize",
                            "elapsed_sec": elapsed,
                            "prompt_tokens": None, "completion_tokens": None, "total_tokens": None,
                            "status": "ok", "error_type": None,
                            "extra": {"no_token_info": True, "chars": len(md_raw),
                                      "layout_fallback": True},
                        })
                        return {
                            "text": md_raw,
                            "md_raw": md_raw,
                            "confidence": 0.90,
                            "words": words,
                            "engine": "glm"
                        }

                    err = self._classify_error(resp.status_code, resp.text)
                    logger.warning(
                        f"GLM-OCR 返回200但内容为空 [{err['error_type']}]: "
                        f"原始响应keys={list(data.keys()) if isinstance(data, dict) else 'non-dict'}"
                    )
                    self._push_usage({
                        "engine": "glm", "model": self.model, "stage": "recognize",
                        "elapsed_sec": elapsed,
                        "prompt_tokens": None, "completion_tokens": None, "total_tokens": None,
                        "status": "error",
                        "error_type": err["error_type"] if err["error_type"] != "unknown_glm_error" else "empty_response",
                        "extra": {"no_token_info": True, "empty_response": True},
                    })
                    return self._error_result(
                        err["error_type"] if err["error_type"] != "unknown_glm_error" else "empty_response",
                        err["error_code"],
                        "GLM returned 200 but both md_results and layout_details are empty"
                    )
                words = self._extract_words(data)
                md_raw = text.strip()  # GLM 的 md_results 本身就是 Markdown
                md_raw = _clean_ocr_markdown(md_raw)  # 入库前清洗：去元数据/死链/点引线/圈号转脚注
                self._record_success()
                self._push_usage({
                    "engine": "glm", "model": self.model, "stage": "recognize",
                    "elapsed_sec": elapsed,
                    "prompt_tokens": None, "completion_tokens": None, "total_tokens": None,
                    "status": "ok", "error_type": None,
                    "extra": {"no_token_info": True, "chars": len(md_raw)},
                })
                return {
                    "text": md_raw,  # 保留 Markdown 格式（标题/列表/表格等）
                    "md_raw": md_raw,  # 原始 MD 文本，供 MD 输出格式使用
                    "confidence": 0.95,
                    "words": words,
                    "engine": "glm"
                }

            error_msg = resp.text[:200] if resp.text else f"HTTP {resp.status_code}"
            err = self._classify_error(resp.status_code, error_msg)
            logger.warning(f"GLM-OCR 调用失败 [{err['error_type']}]: {err['error']}")
            self._push_usage({
                "engine": "glm", "model": self.model, "stage": "recognize",
                "elapsed_sec": elapsed,
                "prompt_tokens": None, "completion_tokens": None, "total_tokens": None,
                "status": "error", "error_type": err["error_type"],
                "extra": {"no_token_info": True, "http_status": resp.status_code},
            })
            return self._error_result(err["error_type"], err["error_code"], err["error"])

        except Exception as e:
            elapsed = time.time() - t_start
            if resp is not None and resp.status_code == 429:
                self._record_429()
            err = self._classify_error(getattr(resp, "status_code", None), getattr(resp, "text", ""), e)
            logger.warning(f"GLM-OCR 调用异常 [{err['error_type']}]: {err['error']}")
            self._push_usage({
                "engine": "glm", "model": self.model, "stage": "recognize",
                "elapsed_sec": elapsed,
                "prompt_tokens": None, "completion_tokens": None, "total_tokens": None,
                "status": "error", "error_type": err["error_type"],
                "extra": {"no_token_info": True, "exception": type(e).__name__},
            })
            return self._error_result(err["error_type"], err["error_code"], err["error"])
        finally:
            self.limiter.release()

    def _extract_layout_text(self, data: dict) -> str:
        """从 layout_details 提取纯文本（md_results 为空时的兜底方案）。

        layout_details 结构：[{item: {content, bbox_2d, label}, ...}, ...]
        按 label 类型适当分隔：标题换行、正文连排。

        header/footer label（印刷页眉页脚：书名/章节名/页码）是重复噪声，
        直接跳过不进 parts——真书正文不含这些。
        """
        parts = []
        for page_items in data.get("layout_details", []):
            if not isinstance(page_items, list):
                continue
            for item in page_items:
                if not isinstance(item, dict):
                    continue
                content = item.get("content", "")
                if not content or not isinstance(content, str) or not content.strip():
                    continue
                label = str(item.get("label", "")).lower()
                content_s = content.strip()
                # 页眉页脚：印刷噪声，直接丢
                if "header" in label or "footer" in label or "page_num" in label:
                    continue
                # 布局 label 只提示，最终是否标题交给 text_utils 结构规则（避免乱标）
                if any(tag in label for tag in ("title", "section", "heading")):
                    try:
                        from core.text_utils import classify_heading
                        is_h, level = classify_heading(content_s)
                    except Exception:
                        is_h, level = False, 0
                    if is_h:
                        parts.append(f"\n{'#' * level} {content_s}\n")
                    else:
                        # 不像结构标题：当普通段落，留给文档级大纲再提升
                        parts.append(content_s)
                elif "table" in label:
                    parts.append("\n" + content_s + "\n")
                else:
                    parts.append(content_s)
        return "\n\n".join(parts)

    def _extract_words_from_layout(self, data: dict) -> list:
        """从 layout_details 提取坐标信息（不含 bbox 时仍可用）。"""
        words = []
        for page_items in data.get("layout_details", []):
            if not isinstance(page_items, list):
                continue
            for item in page_items:
                if not isinstance(item, dict):
                    continue
                bbox = item.get("bbox_2d", [])
                words.append({
                    "text": item.get("content", ""),
                    "bbox": bbox if len(bbox) == 4 else [0, 0, 0, 0],
                    "confidence": 0.90,
                    "label": item.get("label", "")
                })
        return words

    def _extract_words(self, data: dict) -> list:
        """从 layout_details 提取坐标信息（仅保留有 bbox 的元素）。"""
        words = []
        for page_items in data.get("layout_details", []):
            if not isinstance(page_items, list):
                continue
            for item in page_items:
                if not isinstance(item, dict):
                    continue
                bbox = item.get("bbox_2d", [])
                if len(bbox) == 4:
                    words.append({
                        "text": item.get("content", ""),
                        "bbox": bbox,
                        "confidence": 0.95,
                        "label": item.get("label", "")
                    })
        return words

    def _image_to_base64(self, image) -> str:
        """PIL Image / numpy数组 → base64字符串"""
        if isinstance(image, Image.Image):
            pil_img = image
        else:
            pil_img = Image.fromarray(image)

        # JPEG格式更小更快（对OCR够用），非RGB先转
        if pil_img.mode in ("RGBA", "LA", "P"):
            pil_img = pil_img.convert("RGB")

        buf = BytesIO()
        if pil_img.mode == "RGB":
            pil_img.save(buf, format="JPEG", quality=90)
        else:
            pil_img.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode("utf-8")
