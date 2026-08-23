"""Batch OCR FastAPI 薄壳服务 — 将 CLI 工具暴露为异步任务 API。

启动：cd D:\projects\batch_ocr && python server.py
端口：8003（与 codexx plugin JSON 一致）

端点：
  GET  /api/health          → 健康检查
  POST /api/jobs            → 提交 OCR 任务
  GET  /api/jobs/{job_id}   → 查询任务状态
  GET  /api/jobs/{job_id}/result → 获取 Markdown 产物
"""

from __future__ import annotations

import os
import sys
import uuid
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# 确保 batch_ocr 根目录在 sys.path
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from fastapi import FastAPI, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from core.env_loader import load_env
load_env()

from core.database import Database
from core.scanner import scan_directory
from main import _load_config, _load_model_cards, _create_ocr_router, run_workflow

app = FastAPI(title="Batch OCR Service", version="0.1.0")

# ------------------------------------------------------------------
# 任务存储（内存，重启丢失；生产可换 SQLite）
# ------------------------------------------------------------------

_jobs: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ocr-job")

OUTPUT_ROOT = ROOT / "output" / "api_jobs"


class JobCreate(BaseModel):
    """提交 OCR 任务请求体。"""
    input_path: str  # 文件或目录路径
    engine: str | None = None  # OCR 引擎 ID（None=默认）
    force: bool = False
    force_ocr: bool = False
    workers: int = 1
    max_retries: int = 2


class JobResponse(BaseModel):
    job_id: str
    status: str
    message: str = ""


# ------------------------------------------------------------------
# 端点
# ------------------------------------------------------------------


@app.get("/api/health")
def health():
    return {"status": "ok", "service": "batch-ocr", "time": datetime.now(timezone.utc).isoformat()}


@app.post("/api/jobs", response_model=JobResponse, status_code=201)
def create_job(body: JobCreate):
    input_path = Path(body.input_path).resolve()
    if not input_path.exists():
        raise HTTPException(status_code=400, detail=f"输入路径不存在：{body.input_path}")

    job_id = f"ocr-{uuid.uuid4().hex[:12]}"
    job_dir = OUTPUT_ROOT / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    job: dict[str, Any] = {
        "job_id": job_id,
        "status": "pending",
        "input_path": str(input_path),
        "engine": body.engine,
        "output_dir": str(job_dir),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "result_files": [],
        "error": None,
        "stats": {},
    }
    with _lock:
        _jobs[job_id] = job

    _executor.submit(_run_job, job_id, body)
    return JobResponse(job_id=job_id, status="pending", message="任务已提交")


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    with _lock:
        job = _jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {
        "job_id": job["job_id"],
        "status": job["status"],
        "error": job["error"],
        "stats": job["stats"],
        "result_files": job["result_files"],
        "created_at": job["created_at"],
    }


@app.get("/api/jobs/{job_id}/result")
def get_result(job_id: str, index: int = 0):
    with _lock:
        job = _jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")
    if job["status"] != "completed":
        raise HTTPException(status_code=409, detail=f"任务尚未完成（当前：{job['status']}）")
    files = job["result_files"]
    if not files or index >= len(files):
        raise HTTPException(status_code=404, detail="无产物文件")
    path = Path(files[index])
    if not path.is_file():
        raise HTTPException(status_code=404, detail="产物文件已丢失")
    return PlainTextResponse(path.read_text(encoding="utf-8"), media_type="text/markdown")


# ------------------------------------------------------------------
# 后台执行
# ------------------------------------------------------------------


def _run_job(job_id: str, body: JobCreate) -> None:
    with _lock:
        _jobs[job_id]["status"] = "running"
    try:
        cfg = _load_config()
        cards = _load_model_cards()
        ocr_cfg = cfg.get("ocr", {}) or {}
        ocr_eng_cfg = ocr_cfg.get("engines", {}) or {}
        ocr, _ = _create_ocr_router(
            ocr_eng_cfg, cards, requested_card_id=body.engine,
            circuit_breaker_cfg=ocr_cfg.get("circuit_breaker", {}) or {},
            document_fallback_wait_seconds=ocr_cfg.get("document_fallback_wait_seconds", 120.0),
        )

        input_path = Path(body.input_path)
        if input_path.is_dir():
            files = scan_directory(str(input_path))
        else:
            files = [str(input_path)]

        if not files:
            raise ValueError("未找到可处理的文件")

        output_dir = _jobs[job_id]["output_dir"]
        db = Database(str(Path(output_dir) / "batch_ocr.db"))

        results = run_workflow(
            db, ocr, files, output_dir=output_dir,
            stages=["recognize", "output"],
            force=body.force, workers=body.workers,
            max_retries=body.max_retries, force_ocr=body.force_ocr,
        )
        db.close()

        # 收集产物
        md_files = []
        for r in results:
            md_path = r.get("output", {}).get("md")
            if md_path and Path(md_path).is_file():
                md_files.append(str(Path(md_path).resolve()))

        with _lock:
            _jobs[job_id]["status"] = "completed"
            _jobs[job_id]["result_files"] = md_files
            _jobs[job_id]["stats"] = {
                "total": len(files),
                "success": len(md_files),
                "failed": len(files) - len(md_files),
            }
    except Exception as exc:
        with _lock:
            _jobs[job_id]["status"] = "failed"
            _jobs[job_id]["error"] = str(exc)


# ------------------------------------------------------------------
# 入口
# ------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn
    print("Batch OCR service starting at http://127.0.0.1:8003")
    uvicorn.run(app, host="127.0.0.1", port=8003)
