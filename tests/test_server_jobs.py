"""FastAPI job 注册表、租约 generation、幂等键与错误契约回归。

全部使用 TestClient + 临时 registry，不打网络、不跑真实 OCR。
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import server


@pytest.fixture
def api_env(monkeypatch, tmp_path):
    root = tmp_path / "api_jobs"
    monkeypatch.setattr(server, "OUTPUT_ROOT", root)
    monkeypatch.setattr(server, "_LEASE_HEARTBEAT_SEC", 0.01)
    monkeypatch.setattr(server, "_load_config", lambda: {})
    monkeypatch.setattr(server, "_load_model_cards", lambda: {})
    monkeypatch.setattr(server, "_create_ocr_router", lambda *a, **k: (object(), {}))
    monkeypatch.setattr(server, "scan_directory", lambda p: [p])

    def _workflow(db, ocr, files, output_dir, **kwargs):
        md = Path(output_dir) / "book.md"
        md.write_text("# 正文", encoding="utf-8")
        return [{"output": {"md": str(md)}}]

    monkeypatch.setattr(server, "run_workflow", _workflow)
    return root


def _wait(client, job_id, want="completed", timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = client.get(f"/api/jobs/{job_id}").json()
        if data["status"] == want or data["status"] in ("failed", "interrupted"):
            return data
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} 没有进入 {want}: {data}")


def _make_job(client, path, headers=None, body=None):
    payload = body or {"input_path": str(path)}
    return client.post("/api/jobs", json=payload, headers=headers or {})


def test_completed_job_survives_restart_and_active_job_becomes_interrupted(api_env, tmp_path):
    src = tmp_path / "book.pdf"
    src.write_bytes(b"%PDF-1.4")
    with TestClient(server.create_app()) as c1:
        resp = _make_job(c1, src)
        assert resp.status_code == 201
        job_id = resp.json()["job_id"]
        assert _wait(c1, job_id)["status"] == "completed"
        # 模拟重启前仍在跑的旧世代任务
        old_id = "ocr-old-1"
        c1.app.state.registry.api_create_job(
            old_id, status="pending", input_path=str(src), engine=None,
            options={}, output_dir=str(api_env / old_id),
            generation=c1.app.state.generation)
        c1.app.state.registry.api_update_job(old_id, "running",
                                             generation=c1.app.state.generation)
    with TestClient(server.create_app()) as c2:
        done = c2.get(f"/api/jobs/{job_id}").json()
        assert done["status"] == "completed"
        assert done["result_files"], "产物路径重启后仍可查"
        stale = c2.get(f"/api/jobs/{old_id}").json()
        assert stale["status"] == "interrupted"
        assert stale["error_type"] == "job_interrupted"
        # 不自动重跑：重启后没有任何新 executor 任务在跑
        assert c2.get(f"/api/jobs/{old_id}/result").json()["error_type"] == "job_interrupted"


def test_second_app_cannot_take_lease_or_touch_active_jobs(api_env, tmp_path):
    src = tmp_path / "book.pdf"
    src.write_bytes(b"%PDF-1.4")
    with TestClient(server.create_app()) as c1:
        job_id = _make_job(c1, src).json()["job_id"]
        other = server.create_app()
        with pytest.raises(RuntimeError, match="租约"):
            with TestClient(other):
                pass
        # 抢租约失败不能改动 active job
        assert c1.get(f"/api/jobs/{job_id}").json()["status"] in (
            "pending", "running", "completed")
        assert c1.get("/api/health").json()["status"] == "ok"


def test_stale_generation_late_write_cannot_override_interrupted(api_env, tmp_path):
    src = tmp_path / "book.pdf"
    src.write_bytes(b"%PDF-1.4")
    with TestClient(server.create_app()) as c1:
        state = c1.app.state
        old_gen = state.generation
        job_id = "ocr-stale"
        state.registry.api_create_job(
            job_id, status="pending", input_path=str(src), engine=None,
            options={}, output_dir=str(api_env / job_id), generation=old_gen)
        state.registry.api_update_job(job_id, "running", generation=old_gen)
        # 新 owner 接管：generation 递增，旧任务收口
        state.registry.api_release_lease(server.LEASE_RESOURCE,
                                         state.owner_id, old_gen)
        lease = state.registry.api_acquire_lease(server.LEASE_RESOURCE,
                                                 "new-owner", 60)
        assert lease["generation"] == old_gen + 1
        assert state.registry.api_interrupt_stale_jobs(lease["generation"]) == 1
        assert not state.registry.api_update_job(
            job_id, "completed", generation=old_gen, result_files=["x"])
        assert c1.get(f"/api/jobs/{job_id}").json()["status"] == "interrupted"


def test_heartbeat_continues_while_executor_drains(api_env, tmp_path, monkeypatch):
    src = tmp_path / "book.pdf"
    src.write_bytes(b"%PDF-1.4")
    renewals = []

    def _slow_workflow(db, ocr, files, output_dir, **kwargs):
        time.sleep(0.18)
        md = Path(output_dir) / "slow.md"
        md.write_text("# slow", encoding="utf-8")
        return [{"output": {"md": str(md)}}]

    monkeypatch.setattr(server, "run_workflow", _slow_workflow)
    with TestClient(server.create_app()) as c1:
        original = c1.app.state.registry.api_renew_lease

        def _counted(*args, **kwargs):
            renewals.append(1)
            return original(*args, **kwargs)

        monkeypatch.setattr(c1.app.state.registry, "api_renew_lease", _counted)
        job_id = _make_job(c1, src).json()["job_id"]
    # shutdown 必须等 worker 收尾而不是把 job 留在 running
    with TestClient(server.create_app()) as c2:
        assert c2.get(f"/api/jobs/{job_id}").json()["status"] == "completed"
    assert len(renewals) >= 2, "drain 期间心跳不能停，否则长任务会丢租约"


def test_idempotency_key_reuses_job_and_detects_conflict(api_env, tmp_path):
    src = tmp_path / "book.pdf"
    src.write_bytes(b"%PDF-1.4")
    with TestClient(server.create_app()) as c1:
        first = _make_job(c1, src, headers={"Idempotency-Key": "idem-1"})
        second = _make_job(c1, src, headers={"Idempotency-Key": "idem-1"})
        assert first.status_code == second.status_code == 201, (
            first.text, second.text)
        assert first.json()["job_id"] == second.json()["job_id"]
        conflict = _make_job(c1, src, headers={"Idempotency-Key": "idem-1"},
                             body={"input_path": str(src), "force": True})
        assert conflict.status_code == 409
        assert conflict.json() == {
            "detail": "相同 Idempotency-Key 对应不同请求",
            "error_type": "idempotency_conflict",
        }
        # 不带 key 保持旧调用语义：每次都是新 job
        assert _make_job(c1, src).json()["job_id"] != first.json()["job_id"]


def test_idempotency_db_create_is_atomic_across_connections(api_env):
    from core.database import Database
    api_env.mkdir(parents=True, exist_ok=True)
    db2 = Database(str(api_env / server.REGISTRY_DB))
    try:
        registry = Database(str(api_env / server.REGISTRY_DB))
        try:
            gate = threading.Barrier(2)

            def _create(db, jid):
                gate.wait(timeout=5)
                return db.api_create_job(
                    jid, status="pending", input_path="x", engine=None,
                    options={}, output_dir="y", generation=1,
                    idempotency_key="same-key", fingerprint="fp")[0]

            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(lambda p: _create(*p),
                                         [(registry, "j1"), (db2, "j2")]))
            assert sorted(outcomes) == ["created", "existing"]
        finally:
            registry.close()
    finally:
        db2.close()


def test_executor_submit_failure_marks_job_failed(api_env, tmp_path, monkeypatch):
    class _BrokenExecutor:
        def submit(self, *a, **k):
            raise RuntimeError("pool closed")

        def shutdown(self, wait=True):
            pass

    monkeypatch.setattr(server, "ThreadPoolExecutor", lambda *a, **k: _BrokenExecutor())
    src = tmp_path / "book.pdf"
    src.write_bytes(b"%PDF-1.4")
    with TestClient(server.create_app()) as c1:
        resp = _make_job(c1, src)
        assert resp.status_code == 503
        assert resp.json()["error_type"] == "executor_unavailable"
        job_id = [j["job_id"] for j in (
            c1.app.state.registry._exec("SELECT * FROM api_jobs").fetchall()
        ) if j["job_id"]][0]
        failed = c1.get(f"/api/jobs/{job_id}").json()
        assert failed["status"] == "failed"
        assert failed["error_type"] == "executor_unavailable"


def test_http_error_contract(api_env, tmp_path, monkeypatch):
    src = tmp_path / "book.pdf"
    src.write_bytes(b"%PDF-1.4")
    gate = threading.Event()
    real_workflow = server.run_workflow

    def _gated_workflow(*args, **kwargs):
        gate.wait(timeout=5)
        return real_workflow(*args, **kwargs)

    monkeypatch.setattr(server, "run_workflow", _gated_workflow)
    with TestClient(server.create_app()) as c1:
        missing = _make_job(c1, tmp_path / "no-such.pdf")
        assert missing.status_code == 400
        assert missing.json()["error_type"] == "input_not_found"
        # 错误响应不回显本地绝对路径（2026-12-23 安全加固）
        assert missing.json()["detail"] == "输入路径不存在"

        unknown = c1.get("/api/jobs/nope")
        assert unknown.status_code == 404
        assert unknown.json() == {"detail": "任务不存在", "error_type": "job_not_found"}

        bad_index = c1.get("/api/jobs/nope/result", params={"index": -1})
        assert bad_index.status_code == 422
        assert bad_index.json()["error_type"] == "validation_error"
        assert isinstance(bad_index.json()["detail"], list)

        job_id = _make_job(c1, src).json()["job_id"]
        pending = c1.get(f"/api/jobs/{job_id}/result")
        assert pending.status_code == 409, pending.json()
        assert pending.json()["error_type"] == "job_not_completed"
        gate.set()
        _wait(c1, job_id)

        # 完成时产物齐全；越界和文件丢失都是 404，但 error_type 区分开
        data = c1.get(f"/api/jobs/{job_id}").json()
        assert data["stats"] == {"total": 1, "success": 1, "failed": 0}
        assert c1.get(f"/api/jobs/{job_id}/result").status_code == 200
        assert c1.get(f"/api/jobs/{job_id}/result",
                      params={"index": 99}).json()["error_type"] == "result_file_missing"
        for md in map(Path, data["result_files"]):
            md.unlink()
        assert c1.get(f"/api/jobs/{job_id}/result").json()["error_type"] == "result_file_missing"


def test_worker_exception_maps_to_stable_error_type(api_env, tmp_path, monkeypatch):
    src = tmp_path / "book.pdf"
    src.write_bytes(b"%PDF-1.4")

    def _boom(*a, **k):
        raise FileNotFoundError("OCR 输入文件被删了")

    monkeypatch.setattr(server, "run_workflow", _boom)
    with TestClient(server.create_app()) as c1:
        job_id = _make_job(c1, src).json()["job_id"]
        data = _wait(c1, job_id, want="failed")
        assert data["status"] == "failed"
        assert data["error_type"] == "input_not_found"
        assert "OCR 输入文件被删了" in data["error"]


def test_expired_lease_interrupts_running_job(api_env, tmp_path, monkeypatch):
    """租约过期且无后继实例：worker 自己把 job 收口为 interrupted，不停在 running。"""
    src = tmp_path / "book.pdf"
    src.write_bytes(b"%PDF-1.4")
    with TestClient(server.create_app()) as c1:
        state = c1.app.state

        def _slow(db, ocr, files, output_dir, **kwargs):
            # 模拟执行中途租约过期（心跳已停止续租）
            cur = state.registry._exec(
                "UPDATE api_service_leases SET expires_at=? WHERE resource=?",
                (time.time() - 5, server.LEASE_RESOURCE))
            cur.close()
            md = Path(output_dir) / "book.md"
            md.write_text("# x", encoding="utf-8")
            return [{"output": {"md": str(md)}}]

        monkeypatch.setattr(server, "run_workflow", _slow)
        monkeypatch.setattr(state.registry, "api_renew_lease", lambda *a, **k: False)
        job_id = _make_job(c1, src).json()["job_id"]
        data = _wait(c1, job_id, want="interrupted")
        assert data["status"] == "interrupted"
        assert data["error_type"] == "job_interrupted"


def test_heartbeat_survives_renew_exception(api_env, tmp_path, monkeypatch):
    """续租抛一次异常不能杀死心跳线程，否则长任务会静默丢租约。"""
    src = tmp_path / "book.pdf"
    src.write_bytes(b"%PDF-1.4")
    calls = []
    with TestClient(server.create_app()) as c1:
        original = c1.app.state.registry.api_renew_lease

        def _flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("database is locked")
            return original(*args, **kwargs)

        monkeypatch.setattr(c1.app.state.registry, "api_renew_lease", _flaky)
        job_id = _make_job(c1, src).json()["job_id"]
        assert _wait(c1, job_id)["status"] == "completed"
        time.sleep(0.06)  # 给心跳几个周期
    assert len(calls) >= 2, "续租异常后心跳必须继续运行"


def test_api_host_and_input_boundaries(api_env, tmp_path):
    """DNS rebinding / 越界路径 / 越界参数均被零破坏边界拦下。"""
    with TestClient(server.create_app()) as c:
        bad_host = c.get("/api/health", headers={"host": "evil.example:8003"})
        assert bad_host.status_code == 403
        assert bad_host.json()["error_type"] == "forbidden_host"
        # IPv6 回环的 Host 字面量带方括号（含/不含端口），不能被误杀
        assert c.get("/api/health", headers={"host": "[::1]:8003"}).status_code == 200
        assert c.get("/api/health", headers={"host": "[::1]"}).status_code == 200

        outside = _make_job(c, Path("C:/Windows/System32/drivers/etc/hosts"))
        assert outside.status_code == 403
        assert outside.json()["error_type"] == "input_path_forbidden"

        src = tmp_path / "book.pdf"
        src.write_bytes(b"%PDF-1.4")
        for payload in ({"input_path": str(src), "workers": 100000},
                        {"input_path": str(src), "max_retries": -1}):
            bad = _make_job(c, src, body=payload)
            assert bad.status_code == 422
            assert bad.json()["error_type"] == "validation_error"


def test_result_path_outside_output_root_is_rejected(api_env, tmp_path):
    """注册表里被改写的越界 result_files 不得读出任意本机文本。"""
    secret = tmp_path / "secret.txt"
    secret.write_text("SENSITIVE", encoding="utf-8")
    with TestClient(server.create_app()) as c:
        job_id = "ocr-path-escape"
        c.app.state.registry.api_create_job(
            job_id, status="pending", input_path=str(tmp_path / "book.pdf"),
            engine=None, options={}, output_dir=str(api_env / job_id),
            generation=c.app.state.generation)
        assert c.app.state.registry.api_update_job(
            job_id, "completed", generation=c.app.state.generation,
            expected_statuses=("pending",), result_files=[str(secret)])
        resp = c.get(f"/api/jobs/{job_id}/result")
        assert resp.status_code == 403
        assert resp.json()["error_type"] == "result_path_forbidden"

        # OUTPUT_ROOT 内指向外部的符号链接同样拒绝
        link = api_env / job_id / "escape.md"
        try:
            link.symlink_to(secret)
        except OSError:
            pytest.skip("当前环境不允许创建符号链接")
        c.app.state.registry.api_update_job(
            job_id, "completed", generation=c.app.state.generation,
            expected_statuses=("completed",), result_files=[str(link)])
        assert c.get(f"/api/jobs/{job_id}/result").status_code == 403


def test_watchdog_interrupts_stalled_job(api_env):
    """同 generation 内超过阈值的悬挂任务由看门狗收口为 interrupted。"""
    with TestClient(server.create_app()) as c:
        reg = c.app.state.registry
        gen = c.app.state.generation
        reg.api_create_job("ocr-stalled", status="pending", input_path="x",
                           engine=None, options={}, output_dir=str(api_env / "ocr-stalled"),
                           generation=gen)
        reg.api_update_job("ocr-stalled", "running", generation=gen,
                           expected_statuses=("pending",))
        old = (datetime.now() - timedelta(seconds=server._JOB_WATCHDOG_SEC + 60))
        reg.conn.execute("UPDATE api_jobs SET created_at=? WHERE job_id=?",
                         (old.isoformat(timespec="seconds"), "ocr-stalled"))
        assert reg.api_stalled_jobs(gen, (datetime.now() - timedelta(
            seconds=server._JOB_WATCHDOG_SEC)).isoformat(timespec="seconds")) == ["ocr-stalled"]
        c.app.state._watchdog()
        job = c.get("/api/jobs/ocr-stalled").json()
        assert job["status"] == "interrupted"
        assert job["error_type"] == "job_interrupted"


def test_watchdog_skips_in_process_active_jobs(api_env, tmp_path):
    """本进程仍在排队/运行的长任务不得被看门狗误杀为 interrupted。"""
    src = tmp_path / "book.pdf"
    src.write_bytes(b"%PDF-1.4")
    with TestClient(server.create_app()) as c:
        # 正常任务跑完后从活跃集合移除
        resp = _make_job(c, src)
        assert resp.status_code == 201
        active_id = resp.json()["job_id"]
        assert _wait(c, active_id)["status"] == "completed"
        deadline = time.time() + 2.0
        while time.time() < deadline:
            with c.app.state.jobs_lock:
                if active_id not in c.app.state.active_jobs:
                    break
            time.sleep(0.01)
        with c.app.state.jobs_lock:
            assert active_id not in c.app.state.active_jobs

        reg = c.app.state.registry
        gen = c.app.state.generation
        for jid in ("ocr-active", "ocr-quiet"):
            reg.api_create_job(
                jid, status="pending", input_path="x", engine=None, options={},
                output_dir=str(api_env / jid), generation=gen)
            reg.api_update_job(jid, "running", generation=gen,
                               expected_statuses=("pending",))
        # 先登记活跃再回填旧时间戳，避免后台心跳看门狗提前把 ocr-active 收口
        with c.app.state.jobs_lock:
            c.app.state.active_jobs.add("ocr-active")
        old = (datetime.now() - timedelta(seconds=server._JOB_WATCHDOG_SEC + 60))
        for jid in ("ocr-active", "ocr-quiet"):
            reg.conn.execute("UPDATE api_jobs SET created_at=? WHERE job_id=?",
                             (old.isoformat(timespec="seconds"), jid))
        c.app.state._watchdog()
        assert c.get("/api/jobs/ocr-active").json()["status"] == "running"
        assert c.get("/api/jobs/ocr-quiet").json()["status"] == "interrupted"
