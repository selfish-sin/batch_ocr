"""Contract tests for BaseCloudDocumentEngine and all 5 cloud document adapters."""

from __future__ import annotations

import threading
import time

import pytest

from core.account_gate import reset_gates
from core.cloud_doc_base import BaseCloudDocumentEngine, PendingAbortTracker
from core.mineru_cloud_adapter import MinerUCloudEngine
from core.paddleocr_vl_cloud import PaddleVLEngine
from core.somark_cloud import SoMarkEngine
from core.teleocr_cloud import TeleOCRParseEngine
from core.unisound_async_adapter import UnisoundAsyncEngine


def _all_engines():
    return [
        MinerUCloudEngine(api_key="k", max_inflight=1),
        UnisoundAsyncEngine(api_key="k", max_inflight=1),
        PaddleVLEngine(token="t", max_inflight=1),
        SoMarkEngine(api_key="k", max_inflight=1),
        TeleOCRParseEngine(api_key="k", max_inflight=1),
    ]


def test_all_five_cloud_engines_inherit_base_and_expose_contracts():
    engines = _all_engines()
    for eng in engines:
        assert isinstance(eng, BaseCloudDocumentEngine), eng.engine_id
        assert eng.document_level is True
        assert eng.per_page_supported is False
        assert eng.requires_single_worker is True
        assert eng.max_inflight == 1
        assert callable(eng.close)
        assert callable(eng._hold_account)
        assert hasattr(eng, "limiter")
        assert eng.ocr_image(None)["error_type"] == "internal_error"
        assert eng.available is True
        eng.close()


def test_pending_abort_tracker_warn_abort_and_reset():
    tracker = PendingAbortTracker(abort_sec=300.0, warn_sec=120.0)
    assert tracker.update(False, now=0.0) == (False, False, 0.0)
    assert tracker.update(True, now=10.0) == (False, False, 0.0)
    assert tracker.update(True, now=129.0) == (False, False, 119.0)
    assert tracker.update(True, now=130.0) == (True, False, 120.0)
    # Only warns once per pending streak
    assert tracker.update(True, now=150.0) == (False, False, 140.0)
    assert tracker.update(True, now=310.0) == (False, True, 300.0)
    # Entering running resets streak cleanly
    assert tracker.update(False, now=311.0) == (False, False, 0.0)
    assert tracker.update(True, now=312.0) == (False, False, 0.0)


def test_pending_abort_disabled_when_zero():
    tracker = PendingAbortTracker(abort_sec=0.0, warn_sec=0.0)
    assert tracker.update(True, now=0.0) == (False, False, 0.0)
    assert tracker.update(True, now=10_000.0) == (False, False, 10_000.0)


def test_account_gate_serializes_same_vendor_across_instances():
    reset_gates()
    e1 = PaddleVLEngine(token="t", max_inflight=1, account="shared-acc")
    e2 = PaddleVLEngine(token="t", max_inflight=1, account="shared-acc")
    events: list[str] = []
    entered = threading.Event()
    release = threading.Event()

    def first():
        with e1._hold_account("c1"):
            events.append("e1-in")
            entered.set()
            release.wait(timeout=5)
            events.append("e1-out")

    def second():
        entered.wait(timeout=5)
        with e2._hold_account("c2"):
            events.append("e2-in")
            events.append("e2-out")

    t1 = threading.Thread(target=first)
    t2 = threading.Thread(target=second)
    t1.start()
    t2.start()
    entered.wait(timeout=5)
    time.sleep(0.05)
    release.set()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert events == ["e1-in", "e1-out", "e2-in", "e2-out"]
    e1.close()
    e2.close()
    reset_gates()


def test_chunk_fits_upload_respects_raw_and_base64_sizes(tmp_path):
    eng = TeleOCRParseEngine(api_key="k")
    eng.max_upload_bytes = 12
    f = tmp_path / "tiny.pdf"
    f.write_bytes(b"1234567890")  # raw=10 <= 12, base64=16 > 12
    assert eng._chunk_fits_upload(str(f), base64_encoded=False) is True
    assert eng._chunk_fits_upload(str(f), base64_encoded=True) is False
    # Non-existent or tuple mock paths safely return True without crashing
    assert eng._chunk_fits_upload(("tmp", True)) is True
    assert eng._chunk_fits_upload(str(tmp_path / "missing.pdf")) is True
    eng.close()


def test_unisound_quota_cooldown_stays_1800s_not_midnight():
    eng = UnisoundAsyncEngine(api_key="k")
    assert eng.quota_cooldown_sec == 1800.0
    before = time.time()
    eng._mark_failure("quota_error")
    delta = eng._cooldown_until - before
    assert 1790.0 <= delta <= 1810.0
    eng.close()


def test_all_clients_use_trust_env_false_session():
    for eng in _all_engines():
        sess = getattr(eng.client, "_session", None) or getattr(eng.client, "session", None)
        assert sess is not None, eng.engine_id
        assert getattr(sess, "trust_env", True) is False, eng.engine_id
        eng.close()
