"""PaddleOCR-VL adapter using an isolated PaddleOCR client and llama-server."""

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
from urllib.parse import urlparse

from PIL import Image

try:
    import requests
except ImportError:  # pragma: no cover - availability is tested through the result path
    requests = None


logger = logging.getLogger(__name__)

DEFAULT_MODEL_PATH = Path(r"D:\Games\paddleocr\PaddleOCR-VL-1.5.gguf")
DEFAULT_MMPROJ_PATH = Path(r"D:\Games\paddleocr\PaddleOCR-VL-1.5-mmproj.gguf")
# 版本目录会升级；启动时若此路径不存在会自动扫描 D:\Games\QClaw 下最新 llama-server.exe
DEFAULT_SERVER_EXE = Path(
    r"D:\Games\QClaw\v0.2.34.621\resources\llama-server\win-x64\llama-server.exe"
)
DEFAULT_CLIENT_PYTHON = Path(r"D:\path\python.exe")
DEFAULT_WORKER_SCRIPT = Path(__file__).with_name("paddleocr_vl_worker.py")
DEFAULT_BASE_URL = "http://127.0.0.1:8091/v1"
DEFAULT_PORT = 8091
DEFAULT_MODEL_ALIAS = "paddleocr-vl-1.5"
DEFAULT_CONTEXT_SIZE = 8192
DEFAULT_MAX_PIXELS = 1003520
DEFAULT_MIN_PIXELS = 112896
DEFAULT_MAX_NEW_TOKENS = 4096
DEFAULT_STARTUP_TIMEOUT = 300.0
DEFAULT_REQUEST_TIMEOUT = 900.0
DEFAULT_HEALTH_TIMEOUT = 2.0
DEFAULT_POLL_INTERVAL = 1.0

_QCLAW_ROOT = Path(r"D:\Games\QClaw")
_startup_locks_guard = threading.Lock()
_startup_locks: dict[str, threading.Lock] = {}


def _discover_llama_server(preferred: Optional[Path] = None) -> Optional[Path]:
    """Resolve llama-server.exe: explicit path → env → preferred → scan QClaw."""
    env = (os.getenv("PADDLEOCR_LLAMA_SERVER") or "").strip()
    if env:
        p = Path(env)
        if p.is_file():
            return p
    if preferred is not None and preferred.is_file():
        return preferred
    if DEFAULT_SERVER_EXE.is_file():
        return DEFAULT_SERVER_EXE
    if not _QCLAW_ROOT.is_dir():
        return preferred if preferred and preferred.is_file() else None
    found: list[Path] = []
    try:
        for p in _QCLAW_ROOT.glob("**/llama-server/win-x64/llama-server.exe"):
            if p.is_file():
                found.append(p)
    except OSError as exc:
        logger.debug("scan QClaw for llama-server failed: %s", exc)
    if not found:
        return None
    # 优先修改时间最新（通常对应最新 QClaw 版本）
    found.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return found[0]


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
    return preferred if preferred and preferred.is_file() else None


class PaddleOCRVLEngine:
    """Run PaddleOCR-VL through isolated processes without importing its packages."""

    def __init__(self, card: Optional[dict[str, Any]] = None, **overrides: Any) -> None:
        card = card or {}
        extra = card.get("extra") if isinstance(card.get("extra"), dict) else {}

        self.engine_id = "paddleocr-vl"
        self.requires_single_worker = True
        self.model = str(card.get("model_id") or DEFAULT_MODEL_ALIAS)
        self.base_url = str(
            overrides.get("base_url") or card.get("base_url") or DEFAULT_BASE_URL
        ).rstrip("/")
        self.model_path = Path(
            overrides.get("model_path")
            or extra.get("model_path")
            or DEFAULT_MODEL_PATH
        )
        self.mmproj_path = Path(
            overrides.get("mmproj_path")
            or extra.get("mmproj_path")
            or DEFAULT_MMPROJ_PATH
        )
        configured_server = Path(
            overrides.get("server_executable")
            or extra.get("server_executable")
            or DEFAULT_SERVER_EXE
        )
        resolved_server = _discover_llama_server(configured_server)
        self.server_executable = resolved_server or configured_server
        if resolved_server and resolved_server != configured_server:
            logger.info(
                "PaddleOCR-VL llama-server 路径自动解析: configured=%s resolved=%s",
                configured_server,
                resolved_server,
            )
        configured_python = Path(
            overrides.get("client_python")
            or extra.get("client_python")
            or DEFAULT_CLIENT_PYTHON
        )
        resolved_python = _discover_client_python(configured_python)
        self.client_python = resolved_python or configured_python
        self.worker_script = Path(
            overrides.get("worker_script")
            or extra.get("worker_script")
            or DEFAULT_WORKER_SCRIPT
        )
        self.context_size = self._as_int(
            overrides.get("context_size", extra.get("context_size")),
            DEFAULT_CONTEXT_SIZE,
        )
        self.max_pixels = self._as_int(
            overrides.get("max_pixels", extra.get("max_pixels")), DEFAULT_MAX_PIXELS
        )
        self.min_pixels = self._as_int(
            overrides.get("min_pixels", extra.get("min_pixels")), DEFAULT_MIN_PIXELS
        )
        self.max_new_tokens = self._as_int(
            overrides.get("max_new_tokens", extra.get("max_new_tokens")),
            DEFAULT_MAX_NEW_TOKENS,
        )
        self.startup_timeout = self._as_float(
            overrides.get("startup_timeout", extra.get("startup_timeout")),
            DEFAULT_STARTUP_TIMEOUT,
        )
        self.request_timeout = self._as_float(
            overrides.get("request_timeout", extra.get("request_timeout")),
            DEFAULT_REQUEST_TIMEOUT,
        )
        self.health_timeout = self._as_float(
            overrides.get("health_timeout", extra.get("health_timeout")),
            DEFAULT_HEALTH_TIMEOUT,
        )
        self.gpu_layers = overrides.get("gpu_layers", extra.get("gpu_layers"))
        self.auto_start = self._as_bool(
            overrides.get("auto_start", extra.get("auto_start", True))
        )

        self.available = False
        self.init_error: Optional[tuple[str, str]] = None
        self._server_process: Optional[subprocess.Popen[Any]] = None
        self._client_process: Optional[subprocess.Popen[Any]] = None
        self._started_server = False
        self._lock = threading.Lock()
        self._usage: list[dict[str, Any]] = []
        self._usage_lock = threading.Lock()
        self._validate_configuration()
        atexit.register(self.close)

    @staticmethod
    def _as_bool(value: Any) -> bool:
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    @staticmethod
    def _as_int(value: Any, default: int) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return default
        return parsed if parsed > 0 else default

    @staticmethod
    def _as_float(value: Any, default: float) -> float:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return default
        return parsed if parsed > 0 else default

    def _validate_configuration(self) -> None:
        missing = [
            str(path)
            for path in (
                self.model_path,
                self.mmproj_path,
                self.server_executable,
                self.client_python,
                self.worker_script,
            )
            if not path.is_file()
        ]
        if requests is None:
            missing.append("requests")
        if missing:
            self.init_error = (
                "missing_dependency",
                "PaddleOCR-VL runtime files missing: " + ", ".join(missing),
            )
            logger.error(self.init_error[1])
            return
        self.available = True

    @property
    def api_url(self) -> str:
        return self.base_url

    def check_health(self) -> dict[str, Any]:
        """Return a diagnostic for the llama-server without starting it."""
        if requests is None:
            return {"ok": False, "error_type": "missing_dependency", "error": "requests missing"}
        try:
            response = requests.get(
                f"{self.base_url.rsplit('/v1', 1)[0]}/health",
                timeout=self.health_timeout,
                proxies={"http": None, "https": None},
            )
            return {
                "ok": response.status_code == 200,
                "reachable": True,
                "status_code": response.status_code,
                "error_type": None if response.status_code == 200 else "service_unavailable",
            }
        except Exception as exc:
            return {
                "ok": False,
                "reachable": False,
                "error_type": "network_error",
                "error": f"{type(exc).__name__}: {exc}",
            }

    def _server_command(self) -> list[str]:
        parsed = urlparse(self.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or DEFAULT_PORT
        command = [
            str(self.server_executable),
            "--model",
            str(self.model_path),
            "--mmproj",
            str(self.mmproj_path),
            "--host",
            host,
            "--port",
            str(port),
            "--parallel",
            "1",
            "--ctx-size",
            str(self.context_size),
            "--alias",
            self.model,
            "--no-webui",
        ]
        if self.gpu_layers not in (None, ""):
            command.extend(["--n-gpu-layers", str(self.gpu_layers)])
        return command

    def _error_result(self, error_type: str, error: str, elapsed_sec: float = 0.0) -> dict[str, Any]:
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

    def _wait_for_health(self) -> Optional[dict[str, Any]]:
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            health = self.check_health()
            if health.get("ok"):
                return None
            if self._server_process is not None and self._server_process.poll() is not None:
                return self._error_result(
                    "service_unavailable",
                    f"llama-server exited with code {self._server_process.returncode}",
                )
            time.sleep(DEFAULT_POLL_INTERVAL)
        return self._error_result("timeout", "llama-server startup timed out")

    def _start_server(self) -> Optional[dict[str, Any]]:
        # 若配置路径失效，启动前再发现一次（QClaw 版本目录升级时常见）
        discovered = _discover_llama_server(self.server_executable)
        if discovered is not None:
            self.server_executable = discovered
        if not self.server_executable.is_file():
            return self._error_result(
                "missing_dependency",
                f"llama-server not found: {self.server_executable}",
            )
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            log_dir = Path(tempfile.gettempdir()) / "batch_ocr_paddle"
            log_dir.mkdir(parents=True, exist_ok=True)
            stderr_path = log_dir / "llama-server.stderr.log"
            stderr_fh = open(stderr_path, "ab", buffering=0)
            self._server_process = subprocess.Popen(
                self._server_command(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr_fh,
                creationflags=creationflags,
            )
            self._started_server = True
            logger.info(
                "llama-server started pid=%s exe=%s stderr_log=%s",
                self._server_process.pid,
                self.server_executable,
                stderr_path,
            )
        except Exception as exc:
            return self._error_result(
                "service_unavailable",
                f"llama-server start failed: {type(exc).__name__}: {exc}",
            )
        return self._wait_for_health()

    @classmethod
    def _startup_lock_for(cls, base_url: str) -> threading.Lock:
        with _startup_locks_guard:
            return _startup_locks.setdefault(base_url, threading.Lock())

    def _ensure_server(self) -> Optional[dict[str, Any]]:
        health = self.check_health()
        if health.get("ok"):
            return None
        if not self.auto_start:
            return self._error_result("service_unavailable", "llama-server is unavailable")
        # 同 base_url 多实例并发启动时串行化，避免抢端口
        with self._startup_lock_for(self.base_url):
            health = self.check_health()
            if health.get("ok"):
                return None
            return self._start_server()

    def _start_client(self) -> Optional[dict[str, Any]]:
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._client_process = subprocess.Popen(
                [
                    str(self.client_python),
                    "-u",
                    str(self.worker_script),
                    "--server-url",
                    self.base_url,
                    "--model-name",
                    self.model,
                    "--max-pixels",
                    str(self.max_pixels),
                    "--min-pixels",
                    str(self.min_pixels),
                    "--max-new-tokens",
                    str(self.max_new_tokens),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
            )
        except Exception as exc:
            return self._error_result(
                "missing_dependency",
                f"PaddleOCR client start failed: {type(exc).__name__}: {exc}",
            )
        # 给 client 极短启动窗口，若秒退则带回 stderr
        time.sleep(0.3)
        if self._client_process.poll() is not None:
            err_out = ""
            try:
                if self._client_process.stderr is not None:
                    err_out = (self._client_process.stderr.read() or "")[:400]
            except Exception:
                pass
            code = self._client_process.returncode
            self._client_process = None
            return self._error_result(
                "service_unavailable",
                f"PaddleOCR client exited immediately (code={code}): {err_out or 'no stderr'}",
            )
        return None

    def _ensure_started(self) -> Optional[dict[str, Any]]:
        if not self.available:
            # 再试一次路径发现（卡片路径过期时）
            rediscovered = _discover_llama_server(self.server_executable)
            if rediscovered and rediscovered != self.server_executable:
                self.server_executable = rediscovered
                logger.info("PaddleOCR-VL 重新发现 llama-server: %s", rediscovered)
            rediscovered_py = _discover_client_python(self.client_python)
            if rediscovered_py and rediscovered_py != self.client_python:
                self.client_python = rediscovered_py
            self._validate_configuration()
        if not self.available:
            error_type, message = self.init_error or (
                "missing_dependency",
                "PaddleOCR-VL runtime is unavailable",
            )
            return self._error_result(error_type, message)
        server_error = self._ensure_server()
        if server_error:
            return server_error
        if self._client_process is None or self._client_process.poll() is not None:
            return self._start_client()
        return None

    def ensure_ready(self) -> Optional[dict[str, Any]]:
        """公开预热入口：拉起 llama-server + client，供批量开始前调用。"""
        with self._lock:
            return self._ensure_started()

    @staticmethod
    def _readline_with_timeout(stream: Any, timeout: float) -> Optional[str]:
        result: queue.Queue[str] = queue.Queue(maxsize=1)

        def read() -> None:
            try:
                result.put(stream.readline())
            except Exception:
                result.put("")

        threading.Thread(target=read, daemon=True).start()
        try:
            return result.get(timeout=timeout)
        except queue.Empty:
            return None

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
                        "backend": "llama-cpp-server",
                        "server_url": self.base_url,
                        "max_pixels": self.max_pixels,
                    },
                    "_thread_id": threading.get_ident(),
                }
            )

    def take_usage(self) -> list[dict[str, Any]]:
        """Return and clear adapter usage records."""
        with self._usage_lock:
            items = self._usage
            self._usage = []
            return items

    def ocr_image(self, image: Any) -> dict[str, Any]:
        """Recognize one image through PaddleOCR layout parsing."""
        started = time.monotonic()
        with self._lock:
            start_error = self._ensure_started()
            if start_error:
                start_error["elapsed_sec"] = time.monotonic() - started
                self._push_usage(start_error, float(start_error["elapsed_sec"]))
                return start_error

            image_path = self._save_image(image)
            try:
                request = {"image_path": image_path}
                process = self._client_process
                if process is None or process.stdin is None or process.stdout is None:
                    result = self._error_result("service_unavailable", "PaddleOCR client is not running")
                else:
                    process.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
                    process.stdin.flush()
                    line = self._readline_with_timeout(process.stdout, self.request_timeout)
                    if line is None:
                        self._stop_client()
                        result = self._error_result("timeout", "PaddleOCR client request timed out")
                    elif not line.strip():
                        result = self._error_result("service_unavailable", "PaddleOCR client exited")
                    else:
                        try:
                            result = json.loads(line)
                        except json.JSONDecodeError as exc:
                            result = self._error_result(
                                "invalid_response", f"Invalid PaddleOCR response: {exc}"
                            )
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

    def _stop_client(self) -> None:
        process = self._client_process
        self._client_process = None
        if process is None or process.poll() is not None:
            return
        try:
            process.terminate()
            process.wait(timeout=3)
        except Exception:
            process.kill()

    def close(self) -> None:
        """Stop only processes owned by this adapter."""
        with self._lock:
            self._stop_client()
            process = self._server_process
            self._server_process = None
            if not self._started_server or process is None or process.poll() is not None:
                return
            try:
                process.terminate()
                process.wait(timeout=5)
            except Exception:
                process.kill()
