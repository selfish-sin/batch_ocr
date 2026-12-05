"""
HunyuanOCR-1.5 本地适配器（llama.cpp llama-server 常驻服务）。

角色：逐页 fallback 链中 PaddleOCR 之前的本地引擎（GLM → hunyuan → paddle → rapid）。
服务端 llama-server（OpenAI 兼容 /v1/chat/completions）由本适配器首次调用时自动拉起，
atexit 回收自己拉起的进程；外部已运行的实例直接复用、不回收。

可行性/提速依据：docs/hyocr15_feasibility.md（Q8_0 热态 3.6s/页 ≈104 tok/s，全尺寸
120 DPI 页由服务端控制视觉 token，无需客户端预缩放）。
"""

import atexit
import base64
import io
import logging
import os
import re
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

# 已退役（2026-09-30，被 Xiaomi-OCR-0 取代）：链路里不再构建本引擎，
# 权重与二进制备份在项目 vendor/ 内，需要时把卡片加回 model_cards.json 即可复活。
DEFAULT_SERVER_EXE = _PROJECT_ROOT / "vendor" / "llamacpp" / "llama-server.exe"
DEFAULT_MODEL_PATH = (
    _PROJECT_ROOT / "vendor" / "models" / "hunyuan-ocr-1.5" / "HunyuanOCR-Q8_0.gguf"
)
DEFAULT_MMPROJ_PATH = (
    _PROJECT_ROOT / "vendor" / "models" / "hunyuan-ocr-1.5" / "mmproj-HunyuanOCR-Q8_0.gguf"
)
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8123
DEFAULT_CTX = 8192
DEFAULT_NGL = 99
DEFAULT_STARTUP_TIMEOUT = 120.0
DEFAULT_REQUEST_TIMEOUT = 600.0
HEALTH_CACHE_SECONDS = 30.0

# 官方文档解析 prompt（与 GLM/基准脚本同口径，README/vLLM 对齐）
DOC_PARSE_PROMPT = (
    "提取文档图片中正文的所有信息用markdown格式表示，其中页眉、页脚部分忽略，"
    "表格用html格式表达，文档中公式用latex格式表示，按照阅读顺序组织进行解析。"
)

_CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"
_MATH_SPAN = re.compile(r"\$\s*([^$]*?)\s*\$")


def _normalize_circled(text: str) -> str:
    """把圈码脚注的 LaTeX 残渣还原成 ①②③（实测四种变体：
    `$ {}^{①} $`、`$ ^{\textcircled{1}} $`、`$ \textcircled{1} $`、`$ {\text{①}} $`）。
    非圈码数学 span（真公式）原样保留。"""

    def _repl(m: "re.Match[str]") -> str:
        inner = m.group(1)
        for ch in _CIRCLED:
            if ch in inner:
                return ch
        # 真实脏数据：JSON 把 "\t" 解码成 TAB 时会连反斜杠带字母 t 一起吃掉
        # （剩 "extcircled"），所以 t 可选、反斜杠可选。
        dm = re.search(r"\\?[\t ]{0,2}t?extcircled\{(\d{1,2})\}", inner) or re.search(
            r"\\?[\t ]{0,2}t?ext\{(\d{1,2})\}", inner
        )
        if dm:
            n = int(dm.group(1))
            if 1 <= n <= 20:
                return _CIRCLED[n - 1]
        return m.group(0)

    return _MATH_SPAN.sub(_repl, text)


class HunyuanOCREngine:
    """本地 OCR 引擎：HunyuanOCR-1.5 (1B) 经 llama-server 量化推理。"""

    def __init__(self, card: Optional[dict[str, Any]] = None, **overrides: Any) -> None:
        card = card or {}
        extra = card.get("extra") if isinstance(card.get("extra"), dict) else {}

        self.engine_id = "hunyuan"
        self.model = str(card.get("model_id") or "HunyuanOCR-1.5-Q8_0")
        self.requires_single_worker = True  # 共享一个 llama-server 实例

        def _path(override_key: str, extra_key: str, env_key: str, default: Path) -> Path:
            raw = (
                overrides.get(override_key)
                or extra.get(extra_key)
                or os.getenv(env_key)
                or str(default)
            )
            return Path(str(raw))

        self.server_exe = _path("server_exe", "server_exe", "HUNYUAN_SERVER_EXE", DEFAULT_SERVER_EXE)
        self.model_path = _path("model_path", "model_path", "HUNYUAN_MODEL_PATH", DEFAULT_MODEL_PATH)
        self.mmproj_path = _path("mmproj_path", "mmproj_path", "HUNYUAN_MMPROJ_PATH", DEFAULT_MMPROJ_PATH)
        self.host = str(overrides.get("host") or extra.get("host") or DEFAULT_HOST)
        self.port = int(
            overrides.get("port")
            or extra.get("port")
            or os.getenv("HUNYUAN_OCR_PORT")
            or DEFAULT_PORT
        )
        self.ctx = int(overrides.get("ctx") or extra.get("ctx") or DEFAULT_CTX)
        self.ngl = int(overrides.get("ngl") or extra.get("ngl") or DEFAULT_NGL)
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
        漏掉 numpy 分支会让 `open(ndarray)` 抛 TypeError → invalid_image，
        整条兜底链在 fallback-only 救援里少一层（2026-09-18 实测：paddle 能救
        回的页，hunyuan 每次都先失败一次再落 paddle，刷满日志）。

        默认 PNG 无损（llama.cpp 侧实测 120 DPI 满分质量）；用户在卡片
        「OCR 精度」里显式选 JPEG 时才走有损压缩（体积小，小字边缘有伪影）。
        """
        if isinstance(image, (bytes, bytearray)):
            return base64.b64encode(bytes(image)).decode(), "png"
        if isinstance(image, (str, os.PathLike)):
            with open(image, "rb") as f:
                return base64.b64encode(f.read()).decode(), "png"
        # PIL Image 直接用；其余（numpy ndarray 等）交给 PIL 转换——
        # 与 paddleocr_adapter._save_image 同口径。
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

        生命周期（2026-09-05 实测固化）：服务跟随宿主进程——宿主退出后
        llama-server 数秒内自行退出，不留常驻/孤儿进程（无需 Job Object）；
        外部已在跑的实例经 health_check 直接复用，不接管也不重复拉起。
        批处理子进程在装配 router 时会后台线程预热（main.py，可配
        ocr.engines.hunyuan.preheat=false 关闭），把 ~12s 冷启动藏进
        主引擎前几页的识别时间里。
        """
        if self._health_check():
            return True
        if not self.auto_start:
            return False
        with self._start_lock:
            if self._health_check():
                return True
            if not (self.server_exe.is_file() and self.model_path.is_file()):
                logger.error(
                    "HunyuanOCR 启动失败：llama-server 或权重不存在（exe=%s model=%s）",
                    self.server_exe, self.model_path,
                )
                return False
            cmd = [
                str(self.server_exe),
                "-m", str(self.model_path),
                "--mmproj", str(self.mmproj_path),
                "-ngl", str(self.ngl),
                "-c", str(self.ctx),
                "--host", self.host,
                "--port", str(self.port),
            ]
            log_dir = Path("output/logs")
            log_dir.mkdir(parents=True, exist_ok=True)
            log_fh = open(log_dir / "hunyuan_server.log", "ab")
            kwargs: dict[str, Any] = {}
            if hasattr(subprocess, "CREATE_NO_WINDOW"):
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            try:
                self._proc = subprocess.Popen(
                    cmd, cwd=str(self.server_exe.parent.parent),
                    stdout=log_fh, stderr=subprocess.STDOUT, **kwargs,
                )
            except OSError as exc:
                logger.error("HunyuanOCR llama-server 拉起失败：%s", exc)
                return False
            deadline = time.time() + self.startup_timeout
            while time.time() < deadline:
                if self._proc.poll() is not None:
                    logger.error(
                        "HunyuanOCR llama-server 提前退出（code=%s），详见 output/logs/hunyuan_server.log",
                        self._proc.returncode,
                    )
                    return False
                if self._health_check(timeout=2.0):
                    logger.info("HunyuanOCR llama-server 已就绪（port=%s，pid=%s）", self.port, self._proc.pid)
                    self._avail_cached = True
                    self._avail_until = time.time() + HEALTH_CACHE_SECONDS
                    return True
                time.sleep(0.5)
            logger.error("HunyuanOCR llama-server 启动超时（%.0fs）", self.startup_timeout)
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

    # ── 记账（与 GLM 适配器同构；token 为 llama-server 真实值）──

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

    # ── 识别 ────────────────────────────────────────────────

    def ocr_image(self, image: Any) -> dict[str, Any]:
        """识别单页。成功: {text, md_raw, confidence, words, engine}；失败: text="" + error_type。"""
        if not (self.server_exe.is_file() and self.model_path.is_file()):
            self._push_usage({
                "engine": self.engine_id, "model": self.model, "stage": "recognize",
                "elapsed_sec": 0.0, "prompt_tokens": None, "completion_tokens": None,
                "total_tokens": None, "status": "error", "error_type": "engine_unavailable",
                "extra": {"reason": "binary_or_weights_missing"},
            })
            return self._error_result("engine_unavailable", "hy_missing_binary",
                                      f"llama-server/权重不存在: {self.server_exe}")

        if not self.ensure_server():
            self._push_usage({
                "engine": self.engine_id, "model": self.model, "stage": "recognize",
                "elapsed_sec": 0.0, "prompt_tokens": None, "completion_tokens": None,
                "total_tokens": None, "status": "error", "error_type": "engine_unavailable",
                "extra": {"reason": "server_not_ready"},
            })
            return self._error_result("engine_unavailable", "hy_server_down",
                                      f"llama-server 未就绪（port={self.port}）")

        try:
            image_b64, img_fmt = self._encode_image(image)
        except Exception as exc:
            self._push_usage({
                "engine": self.engine_id, "model": self.model, "stage": "recognize",
                "elapsed_sec": 0.0, "prompt_tokens": None, "completion_tokens": None,
                "total_tokens": None, "status": "error", "error_type": "invalid_image",
                "extra": {"reason": str(exc)[:200]},
            })
            return self._error_result("invalid_image", "hy_bad_image",
                                      f"图像编码失败: {exc}")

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
            "repeat_penalty": 1.08,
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
            self._push_usage({
                "engine": self.engine_id, "model": self.model, "stage": "recognize",
                "elapsed_sec": time.time() - t0, "prompt_tokens": None,
                "completion_tokens": None, "total_tokens": None,
                "status": "error", "error_type": "engine_unavailable",
                "extra": {"reason": "connection_refused"},
            })
            return self._error_result("engine_unavailable", "hy_conn_refused", str(exc))
        except requests.Timeout as exc:
            self._push_usage({
                "engine": self.engine_id, "model": self.model, "stage": "recognize",
                "elapsed_sec": time.time() - t0, "prompt_tokens": None,
                "completion_tokens": None, "total_tokens": None,
                "status": "error", "error_type": "timeout",
                "extra": {"timeout_sec": self.request_timeout},
            })
            return self._error_result("timeout", "hy_timeout",
                                      f"llama-server 超时（>{self.request_timeout:.0f}s）")
        except requests.RequestException as exc:
            self._push_usage({
                "engine": self.engine_id, "model": self.model, "stage": "recognize",
                "elapsed_sec": time.time() - t0, "prompt_tokens": None,
                "completion_tokens": None, "total_tokens": None,
                "status": "error", "error_type": "engine_error",
                "extra": {},
            })
            return self._error_result("engine_error", "hy_request_failed", str(exc))

        elapsed = time.time() - t0
        if resp.status_code != 200:
            self._push_usage({
                "engine": self.engine_id, "model": self.model, "stage": "recognize",
                "elapsed_sec": elapsed, "prompt_tokens": None, "completion_tokens": None,
                "total_tokens": None, "status": "error", "error_type": "engine_error",
                "extra": {"http_status": resp.status_code},
            })
            return self._error_result("engine_error", "hy_http_error",
                                      f"HTTP {resp.status_code}: {resp.text[:200]}")

        try:
            data = resp.json()
        except ValueError:
            self._push_usage({
                "engine": self.engine_id, "model": self.model, "stage": "recognize",
                "elapsed_sec": elapsed, "prompt_tokens": None, "completion_tokens": None,
                "total_tokens": None, "status": "error", "error_type": "invalid_response",
                "extra": {"reason": "bad_json"},
            })
            return self._error_result("invalid_response", "hy_bad_json", "响应非 JSON")

        usage = data.get("usage") or {}
        pt = usage.get("prompt_tokens")
        ct = usage.get("completion_tokens")
        try:
            content = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            content = ""
        if not content.strip():
            self._push_usage({
                "engine": self.engine_id, "model": self.model, "stage": "recognize",
                "elapsed_sec": elapsed, "prompt_tokens": pt, "completion_tokens": ct,
                "total_tokens": usage.get("total_tokens"), "status": "error",
                "error_type": "empty_response", "extra": {},
            })
            return self._error_result("empty_response", "hy_empty", "识别结果为空")

        md = _clean_ocr_markdown(_normalize_circled(content))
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
