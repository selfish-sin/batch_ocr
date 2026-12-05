"""Classic PaddleOCR mid-tier adapter (no VL, no llama-server).

Uses an isolated Python (D:\\path\\python.exe) that already has paddleocr.
Persistent worker process: init once, then JSON-line page requests.

Role in the stack:
  high  = GLM (cloud)
  mid   = this engine  ← default local quality path
  low   = RapidOCR fallback
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional

from PIL import Image

from core.runtime_paths import writable_root
from core.text_utils import fix_ocr_punctuation, fix_ocr_spacing, words_to_markdown

logger = logging.getLogger(__name__)

# vendor/ 不入包：冻结态从 EXE 同目录找，源码态仍是项目根
_PROJECT_ROOT = writable_root()
# 项目内专用 worker 解释器（vendor/ 不入 git；重建脚本 vendor/scripts/setup_paddle_venv.ps1）
VENDORED_CLIENT_PYTHON = (
    _PROJECT_ROOT / "vendor" / "runtime" / "paddle-venv" / "Scripts" / "python.exe"
)
# 旧的外置解释器：仅当项目内环境缺失时兜底（保持向后兼容）
LEGACY_CLIENT_PYTHON = Path(r"D:\path\python.exe")
DEFAULT_CLIENT_PYTHON = VENDORED_CLIENT_PYTHON
DEFAULT_WORKER_SCRIPT = Path(__file__).with_name("paddleocr_worker.py")
DEFAULT_DET_MODEL = "PP-OCRv5_mobile_det"
DEFAULT_REC_MODEL = "PP-OCRv5_mobile_rec"
DEFAULT_LANG = "ch"
DEFAULT_STARTUP_TIMEOUT = 180.0
DEFAULT_REQUEST_TIMEOUT = 120.0
_EOF = object()  # reader thread sentinel: worker stdout closed


def _discover_client_python(preferred: Optional[Path] = None) -> Optional[Path]:
    env = (os.getenv("PADDLEOCR_CLIENT_PYTHON") or "").strip()
    if env:
        p = Path(env)
        if p.is_file():
            return p
    if preferred is not None and preferred.is_file():
        return preferred
    if DEFAULT_CLIENT_PYTHON.is_file():
        return DEFAULT_CLIENT_PYTHON
    if LEGACY_CLIENT_PYTHON.is_file():
        return LEGACY_CLIENT_PYTHON
    return preferred if preferred and preferred.is_file() else None


class PaddleOCREngine:
    """Mid-tier local OCR: classic PP-OCRv5 mobile via isolated worker."""

    def __init__(self, card: Optional[dict[str, Any]] = None, **overrides: Any) -> None:
        card = card or {}
        extra = card.get("extra") if isinstance(card.get("extra"), dict) else {}

        self.engine_id = "paddleocr"
        self.requires_single_worker = True  # 共享一个常驻 worker
        self.model = str(
            card.get("model_id")
            or extra.get("rec_model")
            or DEFAULT_REC_MODEL
        )
        configured_python = Path(
            overrides.get("client_python")
            or extra.get("client_python")
            or DEFAULT_CLIENT_PYTHON
        )
        resolved = _discover_client_python(configured_python)
        self.client_python = resolved or configured_python
        self.worker_script = Path(
            overrides.get("worker_script")
            or extra.get("worker_script")
            or DEFAULT_WORKER_SCRIPT
        )
        self.det_model = str(
            overrides.get("det_model") or extra.get("det_model") or DEFAULT_DET_MODEL
        )
        self.rec_model = str(
            overrides.get("rec_model") or extra.get("rec_model") or DEFAULT_REC_MODEL
        )
        self.lang = str(overrides.get("lang") or extra.get("lang") or DEFAULT_LANG)
        self.startup_timeout = self._as_float(
            overrides.get("startup_timeout", extra.get("startup_timeout")),
            DEFAULT_STARTUP_TIMEOUT,
        )
        self.request_timeout = self._as_float(
            overrides.get("request_timeout", extra.get("request_timeout")),
            DEFAULT_REQUEST_TIMEOUT,
        )
        self.auto_start = self._as_bool(
            overrides.get("auto_start", extra.get("auto_start", True))
        )

        self.available = False
        self.init_error: Optional[tuple[str, str]] = None
        self._process: Optional[subprocess.Popen[Any]] = None
        self._lock = threading.Lock()
        self._usage: list[dict[str, Any]] = []
        self._usage_lock = threading.Lock()
        self._ready = False
        # 常驻读线程：避免“超时后丢弃已读行”的竞态
        self._out_queue: queue.Queue[Any] = queue.Queue()
        self._reader_thread: Optional[threading.Thread] = None
        self._stderr_fh: Any = None
        self._validate()
        atexit.register(self.close)

    @staticmethod
    def _as_bool(value: Any) -> bool:
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    @staticmethod
    def _as_float(value: Any, default: float) -> float:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return default
        return parsed if parsed > 0 else default

    def _validate(self) -> None:
        missing = []
        if not self.client_python.is_file():
            missing.append(str(self.client_python))
        if not self.worker_script.is_file():
            missing.append(str(self.worker_script))
        if missing:
            self.init_error = (
                "missing_dependency",
                "PaddleOCR classic runtime missing: " + ", ".join(missing),
            )
            logger.error(self.init_error[1])
            self.available = False
            return
        self.available = True

    def _error_result(
        self, error_type: str, error: str, elapsed_sec: float = 0.0
    ) -> dict[str, Any]:
        return {
            "text": "",
            "md_raw": "",
            "confidence": 0,
            "words": [],
            "engine": self.engine_id,
            "elapsed_sec": elapsed_sec,
            "error_type": error_type,
            "error": error,
        }

    def _start_reader(self, stream: Any) -> None:
        """Background thread continuously feeds stdout lines into _out_queue."""

        def _loop() -> None:
            try:
                while True:
                    line = stream.readline()
                    if line == "" or line is None:
                        self._out_queue.put(_EOF)
                        break
                    self._out_queue.put(line)
            except Exception:
                self._out_queue.put(_EOF)

        self._reader_thread = threading.Thread(target=_loop, daemon=True, name="paddleocr-reader")
        self._reader_thread.start()

    def _read_line(self, timeout: float) -> Any:
        """Return line str, None on timeout, or _EOF if worker closed stdout."""
        try:
            return self._out_queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def _drain_queue(self) -> None:
        while True:
            try:
                self._out_queue.get_nowait()
            except queue.Empty:
                break

    def _start_worker(self) -> Optional[dict[str, Any]]:
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            env = os.environ.copy()
            env["FLAGS_use_mkldnn"] = "0"
            env["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"
            # worker 经 stdout 走 JSON 行（ensure_ascii=False 的原始中文），
            # 父进程按 UTF-8 解码（encoding="utf-8"）。子进程不设这两项时
            # stdout 用系统 locale——中文 Windows = GBK，中文被写成 GBK 字节，
            # 父进程解不出 → 全变 U+FFFD 替换符，质量门（replacement_char）
            # 把每一页判乱码拒掉。此前只在 PYTHONUTF8=1 的 shell 里才正常，
            # 属隐式环境依赖（本地实测 777/1029 字符是替换符），这里显式钉死。
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            log_dir = Path(tempfile.gettempdir()) / "batch_ocr_paddleocr"
            log_dir.mkdir(parents=True, exist_ok=True)
            stderr_path = log_dir / "worker.stderr.log"
            self._stderr_fh = open(stderr_path, "ab", buffering=0)
            self._drain_queue()
            self._process = subprocess.Popen(
                [
                    str(self.client_python),
                    "-u",
                    str(self.worker_script),
                    "--lang",
                    self.lang,
                    "--det-model",
                    self.det_model,
                    "--rec-model",
                    self.rec_model,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self._stderr_fh,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=creationflags,
                bufsize=1,
            )
        except Exception as exc:
            return self._error_result(
                "service_unavailable",
                f"PaddleOCR worker start failed: {type(exc).__name__}: {exc}",
            )

        if self._process.stdout is None:
            return self._error_result("service_unavailable", "PaddleOCR worker has no stdout")

        self._start_reader(self._process.stdout)

        # Wait for {"ready": true} — model load can take tens of seconds first time
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                return self._error_result(
                    "service_unavailable",
                    f"PaddleOCR worker exited during init (code={self._process.returncode}). "
                    f"See {stderr_path}",
                )
            remaining = max(0.2, deadline - time.monotonic())
            line = self._read_line(min(5.0, remaining))
            if line is None:
                continue  # timeout slice
            if line is _EOF:
                return self._error_result(
                    "service_unavailable",
                    f"PaddleOCR worker closed stdout during init. See {stderr_path}",
                )
            if not isinstance(line, str) or not line.strip():
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                logger.debug("PaddleOCR worker non-json during init: %s", line[:200])
                continue
            if msg.get("ready"):
                self._ready = True
                logger.info(
                    "PaddleOCR classic worker ready pid=%s det=%s rec=%s",
                    self._process.pid,
                    self.det_model,
                    self.rec_model,
                )
                return None
            if msg.get("error"):
                return self._error_result(
                    msg.get("error_type") or "init_failed",
                    str(msg.get("error")),
                )
        self._stop_worker()
        return self._error_result("timeout", "PaddleOCR worker startup timed out")

    def _ensure_started(self) -> Optional[dict[str, Any]]:
        if not self.available:
            rediscovered = _discover_client_python(self.client_python)
            if rediscovered and rediscovered != self.client_python:
                self.client_python = rediscovered
            self._validate()
        if not self.available:
            et, em = self.init_error or (
                "missing_dependency",
                "PaddleOCR classic runtime unavailable",
            )
            return self._error_result(et, em)
        if self._process is not None and self._process.poll() is None and self._ready:
            return None
        if not self.auto_start:
            return self._error_result(
                "service_unavailable", "PaddleOCR worker not running and auto_start=false"
            )
        self._stop_worker()
        return self._start_worker()

    def ensure_ready(self) -> Optional[dict[str, Any]]:
        """Public warmup for batch start."""
        with self._lock:
            return self._ensure_started()

    @staticmethod
    def _save_image(image: Any) -> str:
        if isinstance(image, Image.Image):
            converted = image.convert("RGB")
        else:
            converted = Image.fromarray(image).convert("RGB")
        handle = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        handle.close()
        converted.save(handle.name, format="PNG")
        return handle.name

    def _push_usage(self, result: dict[str, Any], elapsed_sec: float) -> None:
        success = bool(result.get("text")) and not result.get("error")
        with self._usage_lock:
            self._usage.append(
                {
                    "engine": self.engine_id,
                    "model": self.model,
                    "stage": "recognize",
                    "elapsed_sec": elapsed_sec,
                    "prompt_tokens": None,
                    "completion_tokens": None,
                    "total_tokens": None,
                    "status": "ok" if success else "error",
                    "error_type": None if success else result.get("error_type"),
                    "extra": {
                        "local_engine": True,
                        "backend": "ppocr-classic",
                        "det_model": self.det_model,
                        "rec_model": self.rec_model,
                    },
                    "_thread_id": threading.get_ident(),
                }
            )

    def take_usage(self) -> list[dict[str, Any]]:
        with self._usage_lock:
            items = self._usage
            self._usage = []
            return items

    def _enrich_markdown(self, result: dict[str, Any]) -> dict[str, Any]:
        """Fill md_raw from words when worker only returned plain text."""
        words = result.get("words") or []
        plain = (result.get("text") or "").strip()
        md = (result.get("md_raw") or "").strip()
        if words:
            built = words_to_markdown(words)
            if built:
                md = fix_ocr_punctuation(fix_ocr_spacing(built))
        if not plain and md:
            plain = md
        if plain:
            plain = fix_ocr_punctuation(fix_ocr_spacing(plain))
        if not md:
            md = plain
        result["text"] = plain
        result["md_raw"] = md
        return result

    def ocr_image(self, image: Any) -> dict[str, Any]:
        started = time.monotonic()
        with self._lock:
            start_error = self._ensure_started()
            if start_error:
                start_error["elapsed_sec"] = time.monotonic() - started
                self._push_usage(start_error, float(start_error["elapsed_sec"]))
                return start_error

            image_path = self._save_image(image)
            try:
                process = self._process
                if process is None or process.stdin is None:
                    result = self._error_result(
                        "service_unavailable", "PaddleOCR worker is not running"
                    )
                else:
                    process.stdin.write(
                        json.dumps({"image_path": image_path}, ensure_ascii=False) + "\n"
                    )
                    process.stdin.flush()
                    line = self._read_line(self.request_timeout)
                    if line is None:
                        self._stop_worker()
                        result = self._error_result(
                            "timeout", "PaddleOCR worker request timed out"
                        )
                    elif line is _EOF:
                        self._stop_worker()
                        result = self._error_result(
                            "service_unavailable", "PaddleOCR worker exited"
                        )
                    elif not isinstance(line, str) or not line.strip():
                        result = self._error_result(
                            "service_unavailable", "PaddleOCR worker returned empty line"
                        )
                    else:
                        try:
                            result = json.loads(line)
                        except json.JSONDecodeError as exc:
                            result = self._error_result(
                                "invalid_response",
                                f"Invalid PaddleOCR response: {exc}",
                            )
                if not result.get("error"):
                    result = self._enrich_markdown(result)
                result.setdefault("engine", self.engine_id)
                result["elapsed_sec"] = time.monotonic() - started
            except Exception as exc:
                result = self._error_result(
                    "internal_error",
                    f"PaddleOCR request failed: {type(exc).__name__}: {exc}",
                    time.monotonic() - started,
                )
            finally:
                try:
                    os.unlink(image_path)
                except OSError:
                    pass

        self._push_usage(result, float(result.get("elapsed_sec") or 0.0))
        return result

    def _stop_worker(self) -> None:
        process = self._process
        self._process = None
        self._ready = False
        self._reader_thread = None
        if process is not None:
            try:
                if process.stdin:
                    process.stdin.close()
            except Exception:
                pass
            if process.poll() is None:
                try:
                    process.terminate()
                    process.wait(timeout=5)
                except Exception:
                    try:
                        process.kill()
                    except Exception:
                        pass
        if self._stderr_fh is not None:
            try:
                self._stderr_fh.close()
            except Exception:
                pass
            self._stderr_fh = None
        self._drain_queue()

    def close(self) -> None:
        with self._lock:
            self._stop_worker()
