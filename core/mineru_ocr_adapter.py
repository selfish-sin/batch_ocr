"""MinerU OCR adapter backed by an isolated local FastAPI service."""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from PIL import Image

from core.text_utils import clean_publish_markdown as _clean_ocr_markdown

try:
    import requests
except ImportError:  # pragma: no cover - exercised through the availability path
    requests = None


logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_ROOT_DIR = r"D:\Games\MinerU"
DEFAULT_BACKEND = "hybrid-engine"
DEFAULT_EFFORT = "medium"
DEFAULT_PARSE_METHOD = "ocr"
DEFAULT_STARTUP_TIMEOUT = 300.0
DEFAULT_REQUEST_TIMEOUT = 600.0
DEFAULT_HEALTH_TIMEOUT = 2.0
DEFAULT_HEALTH_POLL_INTERVAL = 2.0
MAX_RESPONSE_SUMMARY = 200


class MinerUOCREngine:
    """Call MinerU without importing its Python environment or GPU packages."""

    _startup_locks_guard = threading.Lock()
    _startup_locks: dict[str, threading.Lock] = {}

    def __init__(self, card: Optional[dict[str, Any]] = None, **overrides: Any) -> None:
        card = card or {}
        extra = card.get("extra") if isinstance(card.get("extra"), dict) else {}

        self.base_url = str(
            overrides.get("base_url") or card.get("base_url") or DEFAULT_BASE_URL
        ).rstrip("/")
        self.root_dir = Path(
            overrides.get("root_dir") or extra.get("root_dir") or DEFAULT_ROOT_DIR
        )
        self.backend = str(
            overrides.get("backend") or card.get("model_id") or DEFAULT_BACKEND
        )
        self.effort = str(overrides.get("effort") or extra.get("effort") or DEFAULT_EFFORT)
        self.parse_method = str(
            overrides.get("parse_method")
            or extra.get("parse_method")
            or DEFAULT_PARSE_METHOD
        )
        self.auto_start = self._as_bool(
            overrides.get("auto_start", extra.get("auto_start", True))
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
        self.health_poll_interval = self._as_float(
            overrides.get("health_poll_interval", extra.get("health_poll_interval")),
            DEFAULT_HEALTH_POLL_INTERVAL,
        )

        self.model = self.backend
        self._process: Optional[subprocess.Popen[Any]] = None
        self._usage_log: list[dict[str, Any]] = []
        self._usage_lock = threading.Lock()
        self._backend_lock = threading.Lock()
        self._effective_backend = self.backend

        # 预检测 hybrid-engine 可用性：PyTorch 2.8+ 不再创建 torch/lib/bin 目录，
        # 而 MinerU hybrid-engine 模式需要该目录。如果不存在，直接降级到 pipeline。
        if self.backend == "hybrid-engine":
            self._check_hybrid_engine_compat()

    def _check_hybrid_engine_compat(self) -> None:
        """检查 hybrid-engine 模式是否可用。
        
        MinerU hybrid-engine 需要加载 ONNX Runtime GPU provider，
        而该 provider 需要 torch/lib/bin 目录中的 CUDA DLLs。
        PyTorch 2.8+ 不再创建该目录，导致 hybrid-engine 启动失败。
        
        通过检查 MinerU venv 的 torch 安装目录来判断，
        无需 import torch（adapter 运行在 batch_ocr venv 中）。
        """
        try:
            # MinerU venv 的 site-packages
            site_pkgs = self.root_dir / ".venv" / "Lib" / "site-packages"
            torch_lib = site_pkgs / "torch" / "lib"
            bin_dir = torch_lib / "bin"
            if torch_lib.is_dir() and not bin_dir.is_dir():
                self._effective_backend = "pipeline"
                logger.warning(
                    "MinerU backend 预降级: requested=hybrid-engine effective=pipeline "
                    "reason=torch/lib/bin not found (PyTorch 2.8+ compat)"
                )
        except Exception as e:
            logger.debug("MinerU hybrid-engine compat check failed: %s", e)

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

    @property
    def available(self) -> bool:
        """Return whether the adapter can attempt a request or automatic start."""
        if requests is None:
            return False
        if not self.auto_start:
            return True
        return self.api_executable.is_file() and self.gpu_env_script.is_file()

    def _ensure_cuda_path(self) -> None:
        """如果 CUDA_PATH 未设置，尝试自动检测常见安装路径。"""
        existing = os.environ.get("CUDA_PATH") or os.environ.get("CUDA_HOME")
        if existing and os.path.isdir(existing):
            return
        # 尝试常见 CUDA 安装路径
        candidates = [
            r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.6",
            r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.4",
            r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.2",
            r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v11.8",
        ]
        for path in candidates:
            if os.path.isdir(path):
                os.environ["CUDA_PATH"] = path
                logger.info("MinerU 自动设置 CUDA_PATH=%s", path)
                return
        logger.debug("MinerU 未找到 CUDA 安装路径，将使用 pipeline 模式")

    @property
    def api_executable(self) -> Path:
        return self.root_dir / ".venv" / "Scripts" / "mineru-api.exe"

    @property
    def gpu_env_script(self) -> Path:
        return self.root_dir / "gpu_env.bat"

    @classmethod
    def _startup_lock_for(cls, base_url: str) -> threading.Lock:
        with cls._startup_locks_guard:
            return cls._startup_locks.setdefault(base_url, threading.Lock())

    def take_usage(self) -> list[dict[str, Any]]:
        """Return and clear accumulated usage records."""
        with self._usage_lock:
            items = self._usage_log
            self._usage_log = []
            return items

    def _push_usage(self, meta: dict[str, Any]) -> None:
        with self._usage_lock:
            item = dict(meta)
            item.setdefault("_thread_id", threading.get_ident())
            self._usage_log.append(item)

    def _get_effective_backend(self) -> str:
        with self._backend_lock:
            return self._effective_backend

    def _switch_to_pipeline(self) -> bool:
        """Switch this adapter instance once; return whether this caller changed it."""
        with self._backend_lock:
            changed = self._effective_backend != "pipeline"
            self._effective_backend = "pipeline"
        if changed:
            logger.warning(
                "MinerU backend fallback: requested=%s effective=pipeline "
                "reason=missing_cuda_path",
                self.backend,
            )
        return changed

    @staticmethod
    def _is_missing_cuda_path(error: str, response_summary: str) -> bool:
        text = f"{error} {response_summary}".lower()
        return "cuda_path" in text and any(
            marker in text for marker in ("can not find", "cannot find", "missing")
        )

    @staticmethod
    def _response_summary(value: Any) -> str:
        text = " ".join(str(value or "").split())
        if len(text) <= MAX_RESPONSE_SUMMARY:
            return text
        return text[: MAX_RESPONSE_SUMMARY - 3] + "..."

    def _error_result(
        self,
        error_type: str,
        error: str,
        elapsed_sec: float = 0.0,
        **extra: Any,
    ) -> Dict[str, Any]:
        result = {
            "text": "",
            "md_raw": "",
            "confidence": 0,
            "words": [],
            "engine": "mineru",
            "elapsed_sec": elapsed_sec,
            "error_type": error_type,
            "error_code": f"mineru_{error_type}",
            "error": self._response_summary(error) or error_type,
        }
        result.update(extra)
        return result

    def _record_usage(
        self,
        result: dict[str, Any],
        *,
        http_status: Optional[int] = None,
        response_summary: str = "",
    ) -> None:
        success = bool(result.get("text")) and not result.get("error")
        extra: dict[str, Any] = {
            "no_token_info": True,
            "local_engine": True,
            "confidence_reported": False,
            "base_url": self.base_url,
            "requested_backend": self.backend,
            "effective_backend": result.get("effective_backend")
            or self._get_effective_backend(),
        }
        for key in ("backend_fallback_from", "backend_fallback_reason"):
            if result.get(key):
                extra[key] = result[key]
        if http_status is not None:
            extra["http_status"] = http_status
        if response_summary:
            extra["response_summary"] = self._response_summary(response_summary)
        self._push_usage(
            {
                "engine": "mineru",
                "model": extra["effective_backend"],
                "stage": "recognize",
                "elapsed_sec": float(result.get("elapsed_sec") or 0.0),
                "prompt_tokens": None,
                "completion_tokens": None,
                "total_tokens": None,
                "status": "ok" if success else "error",
                "error_type": None if success else result.get("error_type"),
                "extra": extra,
            }
        )

    def _probe_health(self) -> dict[str, Any]:
        if requests is None:
            return {
                "ok": False,
                "reachable": False,
                "error_type": "missing_dependency",
                "error": "requests not installed",
            }
        try:
            response = requests.get(
                f"{self.base_url}/health",
                timeout=self.health_timeout,
                proxies={"http": None, "https": None},
            )
        except Exception as exc:
            return {
                "ok": False,
                "reachable": False,
                "error_type": "network_error",
                "error": f"{type(exc).__name__}: {exc}",
            }

        try:
            payload = response.json()
        except Exception:
            payload = None
        status = payload.get("status") if isinstance(payload, dict) else None
        ok = response.status_code == 200 and status == "healthy"
        result = {
            "ok": ok,
            "reachable": True,
            "status_code": response.status_code,
            "status": status or "unknown",
            "details": payload if isinstance(payload, dict) else {},
        }
        if not ok:
            result.update(
                {
                    "error_type": "service_unavailable",
                    "error": self._response_summary(
                        response.text or f"MinerU health status={status or 'unknown'}"
                    ),
                }
            )
        return result

    def check_health(self) -> dict[str, Any]:
        """Return a GUI-friendly health diagnostic without starting the service."""
        return self._probe_health()

    def _start_command(self) -> list[str]:
        parsed = urlparse(self.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 8000)
        launch = (
            "call gpu_env.bat && "
            f".venv\\Scripts\\mineru-api.exe --host {host} --port {port}"
        )
        # Relative paths avoid cmd.exe /s quote rewriting when root_dir has spaces.
        return ["cmd.exe", "/d", "/c", launch]

    def _start_service(self) -> Optional[dict[str, Any]]:
        missing = [
            str(path)
            for path in (self.gpu_env_script, self.api_executable)
            if not path.is_file()
        ]
        if missing:
            return self._error_result(
                "missing_dependency",
                "MinerU startup file missing: " + ", ".join(missing),
            )

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            log_dir = Path(os.environ.get("TEMP") or os.environ.get("TMP") or ".") / "batch_ocr_mineru"
            log_dir.mkdir(parents=True, exist_ok=True)
            stderr_path = log_dir / "mineru-api.stderr.log"
            stderr_fh = open(stderr_path, "ab", buffering=0)
            self._process = subprocess.Popen(
                self._start_command(),
                cwd=str(self.root_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr_fh,
                creationflags=creationflags,
            )
            logger.info(
                "MinerU started pid=%s root=%s stderr_log=%s",
                self._process.pid,
                self.root_dir,
                stderr_path,
            )
        except Exception as exc:
            return self._error_result(
                "service_unavailable",
                f"MinerU process start failed: {type(exc).__name__}: {exc}",
            )
        return None

    def _ensure_service(self) -> Optional[dict[str, Any]]:
        # 尝试自动设置 CUDA_PATH（hybrid-engine 模式需要）
        self._ensure_cuda_path()

        health = self._probe_health()
        if health.get("ok"):
            return None
        if health.get("reachable"):
            return self._error_result(
                "service_unavailable", health.get("error") or "MinerU service is unhealthy"
            )
        if health.get("error_type") == "missing_dependency":
            return self._error_result("missing_dependency", health.get("error", "requests missing"))
        if not self.auto_start:
            return self._error_result(
                "service_unavailable",
                "MinerU service is unreachable and auto_start is disabled",
            )

        with self._startup_lock_for(self.base_url):
            health = self._probe_health()
            if health.get("ok"):
                return None
            if health.get("reachable"):
                return self._error_result(
                    "service_unavailable", health.get("error") or "MinerU service is unhealthy"
                )

            # 若上次拉起的进程还在但 health 仍不可达，先不重复拉起；已死则重启
            if self._process is not None and self._process.poll() is None:
                logger.info("MinerU process still running (pid=%s), waiting for health", self._process.pid)
            else:
                start_error = self._start_service()
                if start_error is not None:
                    return start_error

            deadline = time.monotonic() + self.startup_timeout
            last_error = health.get("error", "service unreachable")
            # 启动初期更频繁轮询，尽快从「无响应」变为可用
            poll = min(self.health_poll_interval, 1.0)
            while time.monotonic() < deadline:
                if self._process is not None and self._process.poll() is not None:
                    return self._error_result(
                        "service_unavailable",
                        f"MinerU process exited before healthy (code={self._process.returncode})",
                    )
                time.sleep(poll)
                # 健康后逐步放慢轮询，避免无意义打满
                poll = min(self.health_poll_interval, poll + 0.5)
                health = self._probe_health()
                if health.get("ok"):
                    logger.info("MinerU service healthy at %s", self.base_url)
                    return None
                last_error = health.get("error", last_error)

        return self._error_result(
            "service_unavailable",
            f"MinerU startup timed out after {self.startup_timeout:g}s: {last_error}",
        )

    def ensure_ready(self) -> Optional[dict[str, Any]]:
        """公开预热入口：检查/启动 MinerU API，供批量开始前调用。"""
        return self._ensure_service()

    @staticmethod
    def _encode_image(image: Any) -> bytes:
        pil_image = image if isinstance(image, Image.Image) else Image.fromarray(image)
        buffer = BytesIO()
        pil_image.save(buffer, format="PNG")
        return buffer.getvalue()

    @staticmethod
    def _extract_markdown(payload: Any) -> Optional[str]:
        if not isinstance(payload, dict):
            return None
        results = payload.get("results")
        if not isinstance(results, dict):
            return None
        for item in results.values():
            if isinstance(item, dict):
                markdown = item.get("md_content")
                if isinstance(markdown, str) and markdown.strip():
                    return markdown.strip()
        return ""

    def ocr_image(self, image: Any) -> Dict[str, Any]:
        """Recognize one page and return the project's OCR result dictionary."""
        started = time.monotonic()
        service_error = self._ensure_service()
        if service_error is not None:
            service_error["elapsed_sec"] = time.monotonic() - started
            self._record_usage(service_error, response_summary=service_error.get("error", ""))
            return service_error

        try:
            image_bytes = self._encode_image(image)
        except Exception as exc:
            result = self._error_result(
                "bad_request",
                f"Invalid image: {type(exc).__name__}: {exc}",
                time.monotonic() - started,
            )
            self._record_usage(result, response_summary=result["error"])
            return result

        effective_backend = self._get_effective_backend()
        backend_fallback_from = ""
        backend_fallback_reason = ""
        while True:
            form = [
                ("lang_list", "ch"),
                ("backend", effective_backend),
                ("effort", self.effort),
                ("parse_method", self.parse_method),
                ("formula_enable", "true"),
                ("table_enable", "true"),
                ("image_analysis", "true"),
                ("return_md", "true"),
                ("return_middle_json", "false"),
                ("return_model_output", "false"),
                ("return_content_list", "false"),
                ("return_images", "false"),
                ("response_format_zip", "false"),
            ]
            try:
                response = requests.post(
                    f"{self.base_url}/file_parse",
                    files={"files": ("page.png", image_bytes, "image/png")},
                    data=form,
                    timeout=self.request_timeout,
                    proxies={"http": None, "https": None},
                )
            except Exception as exc:
                result = self._error_result(
                    "network_error",
                    f"{type(exc).__name__}: {exc}",
                    time.monotonic() - started,
                    effective_backend=effective_backend,
                    backend_fallback_from=backend_fallback_from,
                    backend_fallback_reason=backend_fallback_reason,
                )
                self._record_usage(result, response_summary=result["error"])
                return result

            elapsed = time.monotonic() - started
            response_summary = self._response_summary(response.text)
            if response.status_code == 200:
                break

            response_error = ""
            try:
                error_payload = response.json()
                if isinstance(error_payload, dict):
                    for key in ("error", "detail", "message"):
                        value = error_payload.get(key)
                        if isinstance(value, str) and value.strip():
                            response_error = value.strip()
                            break
            except Exception:
                pass
            if (
                effective_backend == "hybrid-engine"
                and self.backend == "hybrid-engine"
                and self._is_missing_cuda_path(response_error, response_summary)
            ):
                self._switch_to_pipeline()
                backend_fallback_from = "hybrid-engine"
                backend_fallback_reason = "missing_cuda_path"
                effective_backend = "pipeline"
                continue

            error_type = (
                "server_error"
                if response.status_code >= 500
                or response.status_code == 409
                or "task execution failed" in response_summary.lower()
                else "bad_request"
            )
            result = self._error_result(
                error_type,
                response_error or response_summary or f"HTTP {response.status_code}",
                elapsed,
                http_status=response.status_code,
                effective_backend=effective_backend,
                backend_fallback_from=backend_fallback_from,
                backend_fallback_reason=backend_fallback_reason,
            )
            self._record_usage(
                result,
                http_status=response.status_code,
                response_summary=response_summary,
            )
            return result

        backend_meta = {"effective_backend": effective_backend}
        if backend_fallback_from:
            backend_meta["backend_fallback_from"] = backend_fallback_from
            backend_meta["backend_fallback_reason"] = backend_fallback_reason

        try:
            payload = response.json()
        except Exception as exc:
            result = self._error_result(
                "invalid_response",
                f"Invalid MinerU JSON response: {type(exc).__name__}: {exc}",
                elapsed,
                **backend_meta,
            )
            self._record_usage(result, http_status=200, response_summary=response_summary)
            return result

        markdown = self._extract_markdown(payload)
        if markdown is None:
            result = self._error_result(
                "invalid_response",
                "MinerU response does not contain a results object",
                elapsed,
                **backend_meta,
            )
            self._record_usage(result, http_status=200, response_summary=response_summary)
            return result
        if not markdown:
            result = self._error_result(
                "empty_response",
                "MinerU response contains no Markdown",
                elapsed,
                **backend_meta,
            )
            self._record_usage(result, http_status=200, response_summary=response_summary)
            return result

        markdown = _clean_ocr_markdown(markdown)  # 入库前清洗：去元数据/死链/点引线/圈号转脚注
        result = {
            "text": markdown,
            "md_raw": markdown,
            "confidence": 0.95,
            "words": [],
            "engine": "mineru",
            "elapsed_sec": elapsed,
            **backend_meta,
        }
        self._record_usage(result, http_status=200)
        return result
