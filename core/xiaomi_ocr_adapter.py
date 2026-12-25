"""Xiaomi-OCR-0 本地适配器（llama.cpp llama-server 常驻服务）。

角色：逐页 fallback 链中的本地 VL 引擎，取代 HunyuanOCR-1.5 与已退役的
GLM-OCR（`xiaomi-ocr → paddleocr → rapid-ocr`，2026-10-08 起为首选）。

服务端 llama-server（OpenAI 兼容 /v1/chat/completions）由本适配器首次调用时
自动拉起，atexit 回收自己拉起的进程；外部已运行的实例直接复用、不回收。

权重与二进制位置（**已收进项目，不再依赖 D:\\tmp**）：
  vendor/llamacpp/llama-server.exe
  vendor/models/xiaomi-ocr-0/xiaomiocr0-Q8_0.gguf
  vendor/models/xiaomi-ocr-0/mmproj-xiaomiocr0-f16.gguf
两者都不入 git（.gitignore 的 vendor/）；重建方式见 docs/CUDA_ENV.md 与
docs/xiaomi_ocr0_feasibility.md §0.5。

Phase 0 实测（docs/xiaomi_ocr0_feasibility.md）：冷 4.37s / 热 2.72s 每页，
144.9 tok/s，显存 +1.43 GB；标点全角、圈码原生 ①②③，无需 LaTeX 残渣修复。
"""

import atexit
import base64
import io
import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

import requests
from PIL import Image

from core.runtime_paths import writable_root
from core.text_utils import clean_publish_markdown as _clean_ocr_markdown

logger = logging.getLogger(__name__)

# vendor/ 不入包：冻结态从 EXE 同目录找，源码态仍是项目根
_PROJECT_ROOT = writable_root()

DEFAULT_SERVER_EXE = _PROJECT_ROOT / "vendor" / "llamacpp" / "llama-server.exe"
DEFAULT_MODEL_PATH = (
    _PROJECT_ROOT / "vendor" / "models" / "xiaomi-ocr-0" / "xiaomiocr0-Q8_0.gguf"
)
DEFAULT_MMPROJ_PATH = (
    _PROJECT_ROOT / "vendor" / "models" / "xiaomi-ocr-0" / "mmproj-xiaomiocr0-f16.gguf"
)
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8124  # hunyuan 用 8123，避免冲突
DEFAULT_CTX = 8192
DEFAULT_NGL = 99
DEFAULT_STARTUP_TIMEOUT = 120.0
DEFAULT_REQUEST_TIMEOUT = 600.0
HEALTH_CACHE_SECONDS = 30.0
MAX_SERVER_LOG_BYTES = 10 * 1024 * 1024  # 10MB 轮转上限，防 xiaomi_server.log 无限膨胀


def _rotate_log_if_needed(log_path: Path, max_bytes: int = MAX_SERVER_LOG_BYTES) -> None:
    """超过体积阈值时将日志轮转为 .1（单份滚动，失败只记告警不阻断启动）。"""
    try:
        if log_path.exists() and log_path.stat().st_size >= max_bytes:
            rotated = log_path.with_name(f"{log_path.name}.1")
            os.replace(log_path, rotated)
    except OSError as exc:
        logger.warning("轮转本地模型日志失败 %s: %s", log_path, exc)

# Phase 0 实测：llama-server 启动时会警告 Qwen-VL 系模型「至少需要 1024 个图像 token，
# 否则 grounding 类任务精度下降」。全页 OCR 默认输出已正确，但这是遇到漏字/错位时
# 第一个要调整的开关，故默认给足。
DEFAULT_IMAGE_MIN_TOKENS = 1024

# 模型卡「整页 document」任务的官方 prompt（英文版），正文在 prompts/xiaomi_ocr.md
# （版本头 + 全文）。这是**唯一直接生成正文**的提示词，改动必须走评估/diff。
# 加载失败置空串：ocr_image 会带 error_type=missing_prompt 直接交兜底链，
# 不让一个资产文件缺失把整条识别链拖死（paddle/rapid 不需要提示词）。
try:
    from core.prompts import get as _get_prompt

    DOC_PARSE_PROMPT = _get_prompt("xiaomi_ocr")
except Exception as _exc:  # noqa: BLE001 - 资产缺失/格式错都要降级
    logger.error("Xiaomi-OCR 提示词加载失败（该引擎将跳过）: %s", _exc)
    DOC_PARSE_PROMPT = ""


class XiaomiOCREngine:
    """本地 OCR 引擎：Xiaomi-OCR-0 (0.8B) 经 llama-server 量化推理。

    与 HunyuanOCREngine 同构（同为 llama.cpp 常驻 HTTP 服务），差异：
    - 权重/二进制默认走项目内 vendor/（项目相对路径，不依赖外部绝对路径）
    - 服务端加 --image-min-tokens，保证视觉 token 充足
    - 官方英文整页 prompt
    - 输出已是全角标点 + 原生圈码，无需 LaTeX 圈码归一化
    """

    # GUI 据此识别"本地常驻服务"引擎（状态探测 + 拉起按钮），避免按引擎 id 硬编码
    local_server = True

    def __init__(self, card: Optional[dict[str, Any]] = None, **overrides: Any) -> None:
        card = card or {}
        extra = card.get("extra") if isinstance(card.get("extra"), dict) else {}

        self.engine_id = "xiaomi"
        self.model = str(card.get("model_id") or "Xiaomi-OCR-0-Q8_0")
        self.requires_single_worker = True  # 共享一个 llama-server 实例

        def _path(override_key: str, extra_key: str, env_key: str, default: Path) -> Path:
            raw = (
                overrides.get(override_key)
                or extra.get(extra_key)
                or os.getenv(env_key)
                or str(default)
            )
            return Path(str(raw))

        self.server_exe = _path(
            "server_exe", "server_exe", "XIAOMI_OCR_SERVER_EXE", DEFAULT_SERVER_EXE
        )
        self.model_path = _path(
            "model_path", "model_path", "XIAOMI_OCR_MODEL_PATH", DEFAULT_MODEL_PATH
        )
        self.mmproj_path = _path(
            "mmproj_path", "mmproj_path", "XIAOMI_OCR_MMPROJ_PATH", DEFAULT_MMPROJ_PATH
        )
        self.host = str(overrides.get("host") or extra.get("host") or DEFAULT_HOST)
        self.port = int(
            overrides.get("port")
            or extra.get("port")
            or os.getenv("XIAOMI_OCR_PORT")
            or DEFAULT_PORT
        )
        self.ctx = int(overrides.get("ctx") or extra.get("ctx") or DEFAULT_CTX)
        self.ngl = int(overrides.get("ngl") or extra.get("ngl") or DEFAULT_NGL)
        self.image_min_tokens = self._as_int(
            overrides.get("image_min_tokens", extra.get("image_min_tokens")),
            DEFAULT_IMAGE_MIN_TOKENS,
        )
        self.auto_start = self._as_bool(overrides.get("auto_start", extra.get("auto_start", True)))
        self.startup_timeout = self._as_float(
            overrides.get("startup_timeout", extra.get("startup_timeout")), DEFAULT_STARTUP_TIMEOUT
        )
        self.request_timeout = self._as_float(
            overrides.get("request_timeout", extra.get("request_timeout")), DEFAULT_REQUEST_TIMEOUT
        )
        # 卡片「OCR 精度」：render_dpi 由 router.get_recommended_dpi 读取
        # （0 = 用引擎内置默认 120），图片质量/格式控制送图编码
        self.render_dpi = self._as_int(overrides.get("render_dpi", extra.get("render_dpi")), 0)
        self.image_quality = self._as_int(
            overrides.get("image_quality", extra.get("image_quality")), 95
        )
        self.image_format = str(
            overrides.get("image_format", extra.get("image_format")) or ""
        ).strip().lower()
        self.base_url = f"http://{self.host}:{self.port}"

        self._session = requests.Session()
        self._session.trust_env = False  # 127.0.0.1 不走系统代理
        self._proc: Optional[subprocess.Popen] = None
        self._start_lock = threading.Lock()
        self._ocr_lock = threading.Lock()
        self._start_retry_after = 0.0
        self._avail_cached = False
        self._avail_until = 0.0
        self._usage: list[dict[str, Any]] = []
        self._usage_lock = threading.Lock()

        atexit.register(self.close)

    # ── 基础设施 ────────────────────────────────────────────

    @staticmethod
    def _as_bool(value: Any) -> bool:
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    @staticmethod
    def _as_float(value: Any, default: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _as_int(value: Any, default: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def _pick_format(self, image: Any) -> str:
        """送图编码格式：卡片「OCR 精度」指定优先，默认 PNG（无损，精度优先）。"""
        if self.image_format in ("jpeg", "jpg", "png"):
            return "png" if self.image_format == "png" else "jpeg"
        return "png"

    def _encode_image(self, image: Any) -> tuple[str, str]:
        """图片 → (base64, 格式)。

        输入类型必须与「主引擎/兜底链」调用口径对齐：accepts PIL Image、
        numpy 数组（fitz 渲染 / preprocess_image 产物）、bytes、文件路径。
        （hunyuan 曾因漏 numpy 分支导致 `open(ndarray)` 抛 TypeError → invalid_image，
        整条兜底链少一层；这里一次性覆盖全部分支。）
        """
        if isinstance(image, (bytes, bytearray)):
            return base64.b64encode(bytes(image)).decode(), "png"
        if isinstance(image, (str, os.PathLike)):
            with open(image, "rb") as f:
                return base64.b64encode(f.read()).decode(), "png"
        pil = image if isinstance(image, Image.Image) else Image.fromarray(image)
        fmt = self._pick_format(pil)
        buf = io.BytesIO()
        if fmt == "jpeg":
            img = pil if pil.mode == "RGB" else pil.convert("RGB")
            img.save(buf, format="JPEG", quality=self.image_quality)
        else:
            pil.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode(), fmt

    def _image_to_base64(self, image: Any) -> str:
        """兼容旧调用：只要 base64 部分。"""
        return self._encode_image(image)[0]

    def _health_check(self, timeout: float = 1.5) -> bool:
        try:
            resp = self._session.get(f"{self.base_url}/health", timeout=timeout)
            return resp.status_code == 200
        except requests.RequestException:
            return False

    @property
    def can_start(self) -> bool:
        """Cheap routing capability; never probes health or loads a model."""
        return (self.auto_start and time.monotonic() >= self._start_retry_after
                and self.server_exe.is_file() and self.model_path.is_file()
                and self.mmproj_path.is_file())

    @property
    def available(self) -> bool:
        """服务健康即 True（缓存 30s）。不在这里拉起服务——
        装配/GUI 线程会读这个属性，不能被 12s 的模型加载阻塞。"""
        if not (self.server_exe.is_file() and self.model_path.is_file()):
            return False
        now = time.time()
        if now < self._avail_until:
            return self._avail_cached
        self._avail_cached = self._health_check()
        self._avail_until = now + HEALTH_CACHE_SECONDS
        return self._avail_cached

    def ensure_server(self) -> bool:
        """确保 llama-server 就绪；必要时以子进程拉起并等待健康。

        生命周期：服务跟随宿主进程——宿主退出后 llama-server 数秒内自行退出，
        不留常驻/孤儿进程；外部已在跑的实例经 health_check 直接复用，不重复拉起。
        批处理子进程在装配 router 时会后台线程预热（main.py，可配
        ocr.engines.xiaomi.preheat=false 关闭）。
        """
        if self._health_check():
            return True
        if not self.auto_start:
            return False
        with self._start_lock:
            if self._health_check():
                return True
            if not self.can_start:
                logger.error(
                    "Xiaomi-OCR-0 无法启动：缺少资产或启动冷却中（exe=%s model=%s mmproj=%s）",
                    self.server_exe, self.model_path, self.mmproj_path,
                )
                return False
            cmd = [
                str(self.server_exe),
                "-m", str(self.model_path),
                "--mmproj", str(self.mmproj_path),
                "-ngl", str(self.ngl),
                "-c", str(self.ctx),
                "--image-min-tokens", str(self.image_min_tokens),
                "--host", self.host,
                "--port", str(self.port),
            ]
            log_dir = Path("output/logs")
            log_dir.mkdir(parents=True, exist_ok=True)
            kwargs: dict[str, Any] = {}
            if hasattr(subprocess, "CREATE_NO_WINDOW"):
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            try:
                # A slow startup may outlive our wait; don't launch a second server.
                if self._proc is None or self._proc.poll() is not None:
                    log_path = log_dir / "xiaomi_server.log"
                    _rotate_log_if_needed(log_path)
                    with open(log_path, "ab") as log_fh:
                        self._proc = subprocess.Popen(
                            cmd, cwd=str(self.server_exe.parent),
                            stdout=log_fh, stderr=subprocess.STDOUT, **kwargs,
                        )
            except OSError as exc:
                logger.error("Xiaomi-OCR-0 llama-server 拉起失败：%s", exc)
                self._start_retry_after = time.monotonic() + HEALTH_CACHE_SECONDS
                return False
            deadline = time.time() + self.startup_timeout
            while time.time() < deadline:
                if self._proc.poll() is not None:
                    logger.error(
                        "Xiaomi-OCR-0 llama-server 提前退出（code=%s），详见 output/logs/xiaomi_server.log",
                        self._proc.returncode,
                    )
                    self._start_retry_after = time.monotonic() + HEALTH_CACHE_SECONDS
                    return False
                if self._health_check(timeout=2.0):
                    logger.info(
                        "Xiaomi-OCR-0 llama-server 已就绪（port=%s，pid=%s）",
                        self.port, self._proc.pid,
                    )
                    self._avail_cached = True
                    self._start_retry_after = 0.0
                    self._avail_until = time.time() + HEALTH_CACHE_SECONDS
                    return True
                time.sleep(0.5)
            logger.error("Xiaomi-OCR-0 llama-server 启动超时（%.0fs）", self.startup_timeout)
            self._start_retry_after = time.monotonic() + HEALTH_CACHE_SECONDS
            return False

    def close(self) -> None:
        """只回收自己拉起的子进程。"""
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=10)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    # ── 记账（与 GLM / Hunyuan 适配器同构；token 为 llama-server 真实值）──

    def take_usage(self) -> list[dict[str, Any]]:
        with self._usage_lock:
            items = self._usage
            self._usage = []
            return items

    def _push_usage(self, meta: dict[str, Any]) -> None:
        with self._usage_lock:
            item = dict(meta)
            item.setdefault("_thread_id", threading.get_ident())
            self._usage.append(item)

    def _error_result(self, error_type: str, error_code: str, message: str) -> dict[str, Any]:
        return {
            "text": "",
            "confidence": 0,
            "words": [],
            "engine": self.engine_id,
            "error": message,
            "error_type": error_type,
            "error_code": error_code,
        }

    def _record_error(self, elapsed: float, error_type: str, extra: dict) -> None:
        self._push_usage({
            "engine": self.engine_id, "model": self.model, "stage": "recognize",
            "elapsed_sec": elapsed, "prompt_tokens": None, "completion_tokens": None,
            "total_tokens": None, "status": "error", "error_type": error_type,
            "extra": extra,
        })

    # ── 识别 ────────────────────────────────────────────────

    def ocr_image(self, image: Any) -> dict[str, Any]:
        """识别单页。成功: {text, md_raw, confidence, words, engine}；失败: text="" + error_type。"""
        # Fallback engines can be called concurrently even with a cloud primary.
        with self._ocr_lock:
            return self._ocr_image_serial(image)

    def _ocr_image_serial(self, image: Any) -> dict[str, Any]:
        if not DOC_PARSE_PROMPT:
            self._record_error(0.0, "missing_prompt",
                               {"asset": "prompts/xiaomi_ocr.md"})
            return self._error_result(
                "missing_prompt", "xm_missing_prompt",
                "提示词资产缺失：prompts/xiaomi_ocr.md（本引擎跳过，交 paddle/rapid）",
            )

        if not (self.server_exe.is_file() and self.model_path.is_file()):
            self._record_error(0.0, "engine_unavailable", {"reason": "binary_or_weights_missing"})
            return self._error_result(
                "engine_unavailable", "xm_missing_binary",
                f"llama-server/权重不存在: {self.server_exe}",
            )

        if not self.ensure_server():
            self._record_error(0.0, "engine_unavailable", {"reason": "server_not_ready"})
            return self._error_result(
                "engine_unavailable", "xm_server_down",
                f"llama-server 未就绪（port={self.port}）",
            )

        try:
            image_b64, img_fmt = self._encode_image(image)
        except Exception as exc:
            self._record_error(0.0, "invalid_image", {"reason": str(exc)[:200]})
            return self._error_result("invalid_image", "xm_bad_image", f"图像编码失败: {exc}")

        payload = {
            "model": self.model,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url",
                     "image_url": {"url": f"data:image/{img_fmt};base64," + image_b64}},
                    {"type": "text", "text": DOC_PARSE_PROMPT},
                ],
            }],
            "temperature": 0,
            "top_p": 1.0,
            "top_k": 0,  # llama.cpp：<=0 关闭；temp=0 本身即贪心
            "max_tokens": 4096,
        }

        t0 = time.time()
        try:
            resp = self._session.post(
                f"{self.base_url}/v1/chat/completions", json=payload,
                timeout=(10, self.request_timeout),
            )
        except requests.ConnectionError as exc:
            self._avail_until = 0.0
            self._record_error(time.time() - t0, "engine_unavailable",
                               {"reason": "connection_refused"})
            return self._error_result("engine_unavailable", "xm_conn_refused", str(exc))
        except requests.Timeout as exc:
            self._record_error(time.time() - t0, "timeout",
                               {"timeout_sec": self.request_timeout})
            return self._error_result(
                "timeout", "xm_timeout", f"llama-server 超时（>{self.request_timeout:.0f}s）"
            )
        except requests.RequestException as exc:
            self._record_error(time.time() - t0, "engine_error", {})
            return self._error_result("engine_error", "xm_request_failed", str(exc))

        elapsed = time.time() - t0
        if resp.status_code != 200:
            self._record_error(elapsed, "engine_error", {"http_status": resp.status_code})
            return self._error_result(
                "engine_error", "xm_http_error", f"HTTP {resp.status_code}: {resp.text[:200]}"
            )

        try:
            data = resp.json()
        except ValueError:
            self._record_error(elapsed, "invalid_response", {"reason": "bad_json"})
            return self._error_result("invalid_response", "xm_bad_json", "响应非 JSON")

        if not isinstance(data, dict):
            self._record_error(elapsed, "invalid_response", {"reason": "invalid_json_shape"})
            return self._error_result("invalid_response", "xm_bad_response", "响应结构无效")
        usage = data.get("usage") or {}
        if not isinstance(usage, dict):
            usage = {}
        pt = usage.get("prompt_tokens")
        ct = usage.get("completion_tokens")
        try:
            choice = data["choices"][0]
            finish_reason = choice.get("finish_reason")
            content = choice["message"]["content"] or ""
        except (KeyError, IndexError, TypeError, AttributeError):
            finish_reason, content = None, None

        # Valid-looking paragraphs can still be truncated; reject before cleanup.
        error_type, error_code, message = None, None, None
        if finish_reason == "length":
            error_type, error_code = "truncated_response", "xm_truncated"
            message = "识别输出达到 token/上下文上限，正文不完整，交给下一层兜底"
        elif finish_reason != "stop" or not isinstance(content, str):
            error_type, error_code = "invalid_response", "xm_bad_completion"
            message = f"响应未正常结束或正文结构无效（finish_reason={finish_reason!r}）"
        else:
            content = _clean_ocr_markdown(content)
            if not content.strip():
                error_type, error_code, message = "empty_response", "xm_empty", "识别结果为空"
        if error_type:
            self._push_usage({
                "engine": self.engine_id, "model": self.model, "stage": "recognize",
                "elapsed_sec": elapsed, "prompt_tokens": pt, "completion_tokens": ct,
                "total_tokens": usage.get("total_tokens"), "status": "error",
                "error_type": error_type, "extra": {"finish_reason": finish_reason},
            })
            return self._error_result(error_type, error_code, message)

        md = content
        self._push_usage({
            "engine": self.engine_id, "model": self.model, "stage": "recognize",
            "elapsed_sec": elapsed, "prompt_tokens": pt, "completion_tokens": ct,
            "total_tokens": usage.get("total_tokens"), "status": "ok",
            "error_type": None, "extra": {"chars": len(md)},
        })
        return {
            "text": md,
            "md_raw": md,
            "confidence": 0.95,
            "words": [],
            "engine": self.engine_id,
        }
