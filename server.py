"""Batch OCR FastAPI 薄壳服务 — 将 CLI 工具暴露为异步任务 API。

启动：cd D:\\projects\\batch_ocr && python server.py
端口：8003（与 codexx plugin JSON 一致）

端点：
  GET  /api/health                     → 健康检查（租约丢失返回 503）
  POST /api/jobs                       → 提交 OCR 任务（可选 Idempotency-Key）
  GET  /api/jobs/{job_id}              → 查询任务状态（SQLite 快照）
  GET  /api/jobs/{job_id}/result       → 获取 Markdown 产物

job 元数据存在 ``output/api_jobs/api_jobs.db``，每本书的业务数据在
``output/api_jobs/{job_id}/batch_ocr.db``。服务重启不重跑 OCR：旧世代的
pending/running 收口为 interrupted，产物和记录保留。多个 app 实例共享同一
registry 文件，靠租约 generation 保证只有一个实例持有/恢复任务。
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
import time
import uuid
from contextlib import asynccontextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# 确保 batch_ocr 根目录在 sys.path
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from core.env_loader import load_env
load_env()

from core.database import Database
from core.scanner import scan_directory
from main import _load_config, _load_model_cards, _create_ocr_router, run_workflow

OUTPUT_ROOT = ROOT / "output" / "api_jobs"
REGISTRY_DB = "api_jobs.db"
LEASE_RESOURCE = "batch-ocr-api"
LEASE_TTL_SEC = 120.0
_LEASE_HEARTBEAT_SEC = 30.0
_MAX_WORKERS = 2
# 同 generation 内的悬挂任务看门狗阈值（大书云端解析可能超过 1 小时，取 2 小时）
_JOB_WATCHDOG_SEC = 7200.0
# 本机服务 Host 白名单；testserver 仅 Starlette TestClient 使用，DNS rebinding
# 无法伪装该 Host（除非本地 hosts 文件被篡改）。
_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testserver"})

logger = logging.getLogger("batch_ocr.api")

_JOB_STATUSES = ("pending", "running", "completed", "failed", "interrupted")


def _allowed_input_roots() -> tuple[Path, ...]:
    """允许 API 处理的输入根目录（纵深防御，配合 Host 校验）。

    默认项目根 + 系统临时目录（兼容测试与临时输入）；需要处理其它目录时
    用环境变量 ``BATCH_OCR_API_INPUT_ROOTS``（分号分隔）显式授权。
    """
    roots = [ROOT.resolve(), Path(tempfile.gettempdir()).resolve()]
    extra = os.environ.get("BATCH_OCR_API_INPUT_ROOTS", "")
    for raw in extra.split(";"):
        if raw.strip():
            roots.append(Path(raw.strip()).resolve())
    return tuple(roots)


def _path_under_roots(path: Path, roots: tuple[Path, ...]) -> bool:
    return any(path.is_relative_to(root) for root in roots)


def _safe_update_job(registry, job_id: str, status: str, **kwargs) -> bool:
    """终态更新兜底：DB 瞬时异常记日志，不让 job 静默悬挂。"""
    try:
        return bool(registry.api_update_job(job_id, status, **kwargs))
    except Exception as exc:  # noqa: BLE001 — 收口不能杀掉工作/心跳线程
        logger.error("收口 job %s 为 %s 失败: %s", job_id, status, exc,
                     exc_info=True)
        return False


def _mark_job_active(state, job_id: str) -> None:
    """登记本进程在管（排队/运行中）的 job，看门狗据此跳过未悬挂任务。"""
    with state.jobs_lock:
        state.active_jobs.add(job_id)


def _mark_job_done(state, job_id: str) -> None:
    with state.jobs_lock:
        state.active_jobs.discard(job_id)


class JobCreate(BaseModel):
    """提交 OCR 任务请求体。"""
    input_path: str = Field(..., max_length=4096)  # 文件或目录路径
    engine: str | None = Field(default=None, max_length=64)  # OCR 引擎 ID
    force: bool = False
    force_ocr: bool = False
    workers: int = Field(default=1, ge=1, le=16)
    max_retries: int = Field(default=2, ge=0, le=10)


class JobResponse(BaseModel):
    job_id: str
    status: str
    message: str = ""
    error_type: str | None = None


class ApiError(HTTPException):
    """带稳定 error_type 的 HTTP 错误；detail/status_code 保持旧口径。"""

    def __init__(self, status_code: int, detail: Any, error_type: str,
                 headers: dict | None = None):
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.error_type = error_type


def _error_type_of(exc: BaseException) -> str:
    """worker 异常 → 稳定的 error_type（项目引擎 dict 自带类型优先）。"""
    known = str(getattr(exc, "error_type", "") or "").split(":", 1)[0].strip()
    if known:
        return known
    if isinstance(exc, FileNotFoundError):
        return "input_not_found"
    if isinstance(exc, PermissionError):
        return "permission_denied"
    if isinstance(exc, TimeoutError):
        return "timeout"
    return "internal_error"


def _status_error_type(status: int) -> str:
    return {
        400: "input_not_found",
        404: "job_not_found",
        409: "job_not_completed",
        422: "validation_error",
        500: "internal_error",
        503: "registry_unavailable",
    }.get(status, "internal_error")


class _LeaseLost(Exception):
    """租约丢失：停止新的 OCR 工作，job 由本世代 fencing 收口为 interrupted。"""


class _LeasePause:
    """传给 run_workflow 的书边界探针：租约一丢就不再开始下一本。"""

    def __init__(self, state):
        self.state = state

    def wait_if_paused(self, file=None, stop_probe=None):
        if not _lease_ok(self.state):
            raise _LeaseLost("服务租约已丢失，停止新的 OCR 提交")


def _registry(state) -> Database:
    return state.registry


def _lease_ok(state) -> bool:
    """本实例当下是否仍持有有效租约（owner/generation/未过期三者都对）。"""
    row = state.registry.api_lease_status(LEASE_RESOURCE) or {}
    return (row.get("owner_id") == state.owner_id
            and int(row.get("generation") or 0) == int(state.generation)
            and float(row.get("expires_at") or 0) > time.time())


def create_app() -> FastAPI:
    """app 工厂：每个实例独享 registry 连接、executor、owner 与心跳线程。"""
    app = FastAPI(title="Batch OCR Service", version="0.1.0")

    @app.middleware("http")
    async def _guard_host(request: Request, call_next):
        # 阻断 DNS rebinding：恶意网页把域名指向 127.0.0.1 时 Host 是攻击者域名
        # IPv6 字面量带方括号（[::1]:8003 或 [::1]），先剥离方括号再去端口
        raw_host = (request.headers.get("host") or "").lower().strip()
        if raw_host.startswith("["):
            host = raw_host.split("]", 1)[0].lstrip("[")
        else:
            host = raw_host.rsplit(":", 1)[0]
        if host not in _ALLOWED_HOSTS:
            return JSONResponse(status_code=403,
                                content={"detail": "仅允许本机 Host 访问",
                                         "error_type": "forbidden_host"})
        return await call_next(request)

    @asynccontextmanager
    async def lifespan(instance: FastAPI):
        OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
        registry = Database(str(OUTPUT_ROOT / REGISTRY_DB))
        executor = ThreadPoolExecutor(max_workers=_MAX_WORKERS,
                                      thread_name_prefix="ocr-job")
        owner_id = uuid.uuid4().hex
        lease = registry.api_acquire_lease(LEASE_RESOURCE, owner_id, LEASE_TTL_SEC)
        if lease is None:
            # 第二个实例不得碰任何 active job，直接启动失败
            executor.shutdown(wait=False)
            registry.close()
            raise RuntimeError("API 服务租约已被另一实例持有")
        state = instance.state
        state.registry = registry
        state.executor = executor
        state.owner_id = owner_id
        state.generation = int(lease["generation"])
        state.accepting = True
        state.jobs_lock = threading.Lock()
        state.active_jobs = set()
        # 只有拿到新 generation 之后才收口旧任务，避免误伤本实例新建的 job
        state.registry.api_interrupt_stale_jobs(state.generation)

        stop_heartbeat = threading.Event()
        _hb_ticks = 0

        def _watchdog():
            cutoff = (datetime.now()
                      - timedelta(seconds=_JOB_WATCHDOG_SEC)).isoformat(timespec="seconds")
            with state.jobs_lock:
                active = set(state.active_jobs)
            for jid in registry.api_stalled_jobs(state.generation, cutoff):
                # 本进程仍在排队/运行的长任务不算悬挂，不能被看门狗误杀
                if jid in active:
                    continue
                logger.warning("看门狗收口悬挂任务 %s", jid)
                _safe_update_job(
                    registry, jid, "interrupted", generation=state.generation,
                    expected_statuses=("pending", "running"),
                    error="任务超时未收口", error_type="job_interrupted",
                    finished_at=datetime.now(timezone.utc).isoformat())

        def _heartbeat():
            nonlocal _hb_ticks
            while not stop_heartbeat.wait(_LEASE_HEARTBEAT_SEC):
                try:
                    renewed = registry.api_renew_lease(
                        LEASE_RESOURCE, owner_id, state.generation, LEASE_TTL_SEC)
                except Exception as exc:  # noqa: BLE001 — 单次续租失败不该杀死心跳
                    # 线程若静默退出，租约到期后本实例还在接任务（只靠 _lease_ok
                    # 兜底），日志里也看不到原因。下个周期重试即可。
                    logger.warning("服务租约续租异常（下个周期重试）: %s", exc)
                    continue
                if not renewed:
                    state.accepting = False
                    logger.warning("服务租约已丢失（owner/generation 不再匹配）")
                    break
                _hb_ticks += 1
                if _hb_ticks % 4 == 0:
                    try:
                        _watchdog()
                    except Exception as exc:  # noqa: BLE001 — 看门狗异常不杀心跳
                        logger.warning("任务看门狗异常: %s", exc, exc_info=True)

        state._watchdog = _watchdog
        hb = threading.Thread(target=_heartbeat, name="api-lease-heartbeat", daemon=True)
        hb.start()
        try:
            yield
        finally:
            # 顺序：停止接新任务 → drain executor（心跳继续）→ 停心跳 → 释放租约 → 关库
            state.accepting = False
            executor.shutdown(wait=True)
            stop_heartbeat.set()
            hb.join(timeout=2.0)
            registry.api_release_lease(LEASE_RESOURCE, owner_id, state.generation)
            registry.close()

    app.router.lifespan_context = lifespan

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_request: Request, exc: StarletteHTTPException):
        etype = getattr(exc, "error_type", None) or _status_error_type(exc.status_code)
        return JSONResponse(status_code=exc.status_code,
                            content={"detail": exc.detail, "error_type": etype},
                            headers=getattr(exc, "headers", None))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_request: Request, exc: RequestValidationError):
        # 保留 FastAPI 原始 detail（列表），只补 error_type
        return JSONResponse(status_code=422,
                            content={"detail": json.loads(json.dumps(
                                exc.errors(), default=str)),
                                     "error_type": "validation_error"})

    @app.exception_handler(Exception)
    async def _internal_error(_request: Request, exc: Exception):
        # 完整异常只进日志，HTTP 不回显内部路径/第三方错误文本
        logger.exception("API 内部异常")
        return JSONResponse(status_code=500,
                            content={"detail": "服务内部错误",
                                     "error_type": "internal_error"})

    @app.get("/api/health")
    def health(request: Request):
        if not _lease_ok(request.app.state):
            raise ApiError(503, "服务租约已丢失", "service_lease_lost")
        return {"status": "ok", "service": "batch-ocr",
                "time": datetime.now(timezone.utc).isoformat()}

    @app.post("/api/jobs", response_model=JobResponse, status_code=201)
    def create_job(body: JobCreate, request: Request,
                   idempotency_key: str | None = Header(default=None,
                                                        alias="Idempotency-Key")):
        state = request.app.state
        if not state.accepting or not _lease_ok(state):
            raise ApiError(503, "服务租约已丢失，停止接收新任务", "service_lease_lost")
        input_path = Path(body.input_path).resolve()
        if not _path_under_roots(input_path, _allowed_input_roots()):
            raise ApiError(403, "输入路径不在允许的根目录内", "input_path_forbidden")
        if not input_path.exists():
            raise ApiError(400, "输入路径不存在", "input_not_found")
        # 把已校验的绝对路径交给 worker，避免校验→执行之间路径被替换（TOCTOU）
        body.input_path = str(input_path)

        fingerprint = json.dumps(body.model_dump(), sort_keys=True, ensure_ascii=False)
        job_id = f"ocr-{uuid.uuid4().hex[:12]}"
        job_dir = OUTPUT_ROOT / job_id
        outcome, job = _registry(state).api_create_job(
            job_id, status="pending", input_path=str(input_path), engine=body.engine,
            options=body.model_dump(), output_dir=str(job_dir),
            generation=state.generation, idempotency_key=idempotency_key,
            fingerprint=fingerprint,
        )
        if outcome == "conflict":
            raise ApiError(409, "相同 Idempotency-Key 对应不同请求", "idempotency_conflict")
        if outcome == "existing":
            return JobResponse(job_id=job["job_id"], status=job["status"],
                               message="幂等重放：复用已有任务",
                               error_type=job.get("error_type"))
        try:
            job_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            _registry(state).api_update_job(
                job_id, "failed", generation=state.generation,
                error=str(exc), error_type="registry_unavailable")
            logger.warning("无法创建任务输出目录: %s", exc)
            raise ApiError(503, "无法创建任务输出目录",
                           "registry_unavailable") from exc
        _mark_job_active(state, job_id)
        try:
            future = state.executor.submit(_run_job, job_id, body, state)
            future.add_done_callback(
                lambda f, jid=job_id: _log_future_error(jid, f))
        except RuntimeError as exc:
            _mark_job_done(state, job_id)
            logger.warning("任务执行器不可用: %s", exc)
            _registry(state).api_update_job(
                job_id, "failed", generation=state.generation,
                error="任务执行器不可用", error_type="executor_unavailable")
            raise ApiError(503, "任务执行器不可用",
                           "executor_unavailable") from exc
        except BaseException:
            # 其它提交异常同样要摘掉活跃标记，否则该 job 会被看门狗永久跳过
            _mark_job_done(state, job_id)
            raise
        return JobResponse(job_id=job_id, status="pending", message="任务已提交")

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str, request: Request):
        job = _registry(request.app.state).api_get_job(job_id)
        if not job:
            raise ApiError(404, "任务不存在", "job_not_found")
        return {
            "job_id": job["job_id"],
            "status": job["status"],
            "error": job.get("error"),
            "error_type": (job.get("error_type")
                           or ("job_interrupted" if job["status"] == "interrupted"
                               else None)),
            "stats": job.get("stats") or {},
            "result_files": job.get("result_files") or [],
            "created_at": job.get("created_at"),
        }

    @app.get("/api/jobs/{job_id}/result")
    def get_result(job_id: str, request: Request, index: int = Query(0, ge=0)):
        job = _registry(request.app.state).api_get_job(job_id)
        if not job:
            raise ApiError(404, "任务不存在", "job_not_found")
        if job["status"] != "completed":
            etype = ("job_interrupted" if job["status"] == "interrupted"
                     else "job_not_completed")
            raise ApiError(409, f"任务尚未完成（当前：{job['status']}）", etype)
        files = job.get("result_files") or []
        if not files:
            raise ApiError(404, "无产物文件", "result_not_found")
        if index >= len(files):
            raise ApiError(404, "无产物文件", "result_file_missing")
        raw_path = Path(files[index])
        if raw_path.is_symlink():
            raise ApiError(403, "产物路径不在允许目录内", "result_path_forbidden")
        path = raw_path.resolve()
        if not path.is_file():
            raise ApiError(404, "产物文件已丢失", "result_file_missing")
        if not path.is_relative_to(OUTPUT_ROOT.resolve()):
            raise ApiError(403, "产物路径不在允许目录内", "result_path_forbidden")
        return PlainTextResponse(path.read_text(encoding="utf-8"),
                                 media_type="text/markdown")

    return app


# uvicorn 入口仍用模块级 app；测试请用 create_app() 拿独立实例（独立租约/executor）
app = create_app()


# ------------------------------------------------------------------
# 后台执行
# ------------------------------------------------------------------


def _log_future_error(job_id: str, future) -> None:
    try:
        exc = future.exception()
    except Exception:  # noqa: BLE001 — 回调绝不能抛穿
        return
    if exc is not None:
        logger.error("job %s 工作线程未捕获异常: %s", job_id, exc, exc_info=exc)


def _run_job(job_id: str, body: JobCreate, state) -> None:
    registry = state.registry
    generation = int(state.generation)
    now = datetime.now(timezone.utc).isoformat()
    db = None
    try:
        # running 转换纳入 try：DB 瞬时写失败也要走终态收口，不能让 job 悬挂
        if not _safe_update_job(registry, job_id, "running", generation=generation,
                                expected_statuses=("pending",), started_at=now):
            return  # 租约换代/任务已被收口：旧 worker 无权改写
        if not _lease_ok(state):
            raise _LeaseLost("服务租约已丢失")
        cfg = _load_config()
        cards = _load_model_cards()
        ocr_cfg = cfg.get("ocr", {}) or {}
        ocr_eng_cfg = ocr_cfg.get("engines", {}) or {}
        ocr, _ = _create_ocr_router(
            ocr_eng_cfg, cards, requested_card_id=body.engine,
            circuit_breaker_cfg=ocr_cfg.get("circuit_breaker", {}) or {},
            document_fallback_wait_seconds=ocr_cfg.get(
                "document_fallback_wait_seconds", 120.0),
        )

        if not _lease_ok(state):
            raise _LeaseLost("服务租约已丢失")
        input_path = Path(body.input_path).resolve()
        if not _path_under_roots(input_path, _allowed_input_roots()):
            raise ValueError("输入路径不在允许的根目录内")
        files = (scan_directory(str(input_path)) if input_path.is_dir()
                 else [str(input_path)])
        if not files:
            raise ValueError("未找到可处理的文件")

        job = registry.api_get_job(job_id) or {}
        output_dir = job.get("output_dir") or str(OUTPUT_ROOT / job_id)
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        db = Database(str(Path(output_dir) / "batch_ocr.db"))
        results = run_workflow(
            db, ocr, files, output_dir=output_dir,
            stages=["recognize", "output"],
            force=body.force, workers=body.workers,
            max_retries=body.max_retries, force_ocr=body.force_ocr,
            pause=_LeasePause(state),
        )
        if not _lease_ok(state):
            raise _LeaseLost("服务租约已丢失")

        # completed 只表示 workflow 跑完；单本成功/失败由 stats 表达，不伪造整体 failed
        md_files = []
        for result in results:
            md_path = (result or {}).get("output", {}).get("md")
            if md_path and Path(md_path).is_file():
                md_files.append(str(Path(md_path).resolve()))
        _safe_update_job(
            registry, job_id, "completed", generation=generation,
            expected_statuses=("running",),
            result_files=md_files,
            stats={"total": len(files), "success": len(md_files),
                   "failed": len(files) - len(md_files)},
            finished_at=datetime.now(timezone.utc).isoformat())
    except _LeaseLost:
        # 租约丢失：本世代仍是当前世代（仅过期/心跳失败）时自己收口，避免 job
        # 永远停在 running；已被后继世代接管则 fencing 影响零行，由它 sweep 收口。
        _safe_update_job(
            registry, job_id, "interrupted", generation=generation,
            expected_statuses=("pending", "running"),
            error="服务租约已丢失，任务中断", error_type="job_interrupted",
            finished_at=datetime.now(timezone.utc).isoformat())
        return
    except Exception as exc:
        _safe_update_job(
            registry, job_id, "failed", generation=generation,
            expected_statuses=("running",),
            error=str(exc), error_type=_error_type_of(exc),
            finished_at=datetime.now(timezone.utc).isoformat())
    finally:
        _mark_job_done(state, job_id)
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001 — 收尾不能覆盖主结果
                pass


if __name__ == "__main__":
    import uvicorn
    print("Batch OCR service starting at http://127.0.0.1:8003")
    uvicorn.run(app, host="127.0.0.1", port=8003)
