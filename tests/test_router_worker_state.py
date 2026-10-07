"""Repeated drains, book contexts, worker clones and half-open concurrency."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from core.ocr_router import OCREngineRouter
from main import _thread_local_ocr_router


class Rapid:
    available = True

    def __init__(self, **kwargs):
        pass

    def ocr_image(self, image):
        return {"text": "Recovered complete page", "confidence": 0.8}


def clone(base):
    with patch("main.RapidOCREngine", Rapid):
        return _thread_local_ocr_router(base)


def test_multiple_flushes_keep_shared_rapid_records_and_context():
    base = OCREngineRouter(rapid_engine=Rapid(), primary_engine_id="rapid")
    worker = clone(base)
    for fid in (11, 12, 13):
        worker.set_usage_context(fid)
        worker.ocr_image(None)
        usage = base.take_usage()
        assert len(usage) == 1
        assert usage[0]["file_id"] == fid
        assert usage[0]["engine"] == "rapid"
        assert worker.take_usage() == []


def test_context_bound_when_local_record_is_created():
    base = OCREngineRouter(rapid_engine=Rapid(), primary_engine_id="rapid")
    worker = clone(base)
    worker.set_usage_context(101)
    worker.ocr_image(None)
    worker.set_usage_context(102)
    worker.ocr_image(None)
    assert [item["file_id"] for item in base.take_usage()] == [101, 102]


class Metered:
    available = True

    def __init__(self):
        self.lock = threading.Lock()
        self.usage = []

    def ocr_image(self, image):
        with self.lock:
            self.usage.append({"engine": "cloud", "_thread_id": threading.get_ident(),
                               "total_tokens": 123, "status": "ok"})
        return {"text": "Complete cloud document page", "confidence": 0.95}

    def take_usage(self):
        with self.lock:
            items, self.usage = self.usage, []
            return items


def test_cloud_usage_is_bound_before_thread_moves_to_next_book():
    base = OCREngineRouter(rapid_engine=Rapid(), primary_engine=Metered(), primary_engine_id="cloud")
    worker = clone(base)
    worker.set_usage_context(201)
    worker.ocr_image(None)
    worker.set_usage_context(202)
    worker.ocr_image(None)
    records = base.take_usage()
    assert sorted(item["file_id"] for item in records) == [201, 202]
    assert [item["total_tokens"] for item in records] == [123, 123]
    assert worker.take_usage() == []


def test_concurrent_workers_and_drains_do_not_lose_or_duplicate_records():
    base = OCREngineRouter(rapid_engine=Rapid(), primary_engine_id="rapid")
    ready, resume = threading.Barrier(4), threading.Barrier(4)

    def produce(worker_id):
        worker = _thread_local_ocr_router(base)
        for batch in range(5):
            worker.set_usage_context(worker_id * 10 + batch)
            worker.ocr_image(None)
            ready.wait(timeout=5)
            resume.wait(timeout=5)

    with patch("main.RapidOCREngine", Rapid), ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(produce, i) for i in range(3)]
        records = []
        for batch in range(5):
            ready.wait(timeout=5)
            drained = base.take_usage()
            assert len(drained) == 3
            records.extend(drained)
            assert base.take_usage() == []
            resume.wait(timeout=5)
        for future in futures:
            future.result(timeout=5)
    assert len(records) == len({item["file_id"] for item in records}) == 15


class Probe:
    available = True

    def __init__(self, error_type=None):
        self.entered, self.release = threading.Event(), threading.Event()
        self.calls = 0
        self.error_type = error_type

    def ocr_image(self, image):
        self.calls += 1
        self.entered.set()
        assert self.release.wait(timeout=5)
        if self.error_type:
            return {"text": "", "error": "failed probe", "error_type": self.error_type}
        return {"text": "Recovered primary engine page", "confidence": 0.95}


@pytest.mark.parametrize("error_type", [None, "network_error", "sensitive_content", "empty_response"])
def test_shared_half_open_allows_one_probe_and_releases_it(error_type):
    primary = Probe(error_type)
    base = OCREngineRouter(rapid_engine=Rapid(), primary_engine=primary, primary_engine_id="cloud")
    first, second = clone(base), clone(base)
    base._cb_open_until = time.monotonic() - 1
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(first.ocr_image, None)
        assert primary.entered.wait(timeout=5)
        try:
            assert not base.primary_ok
            result = second.ocr_image(None)
            assert result["engine"] == "rapid"
            assert primary.calls == 1
        finally:
            primary.release.set()
        future.result(timeout=5)
    assert not base._cb_half_open
    if error_type == "network_error":
        assert base._cb_open_until > time.monotonic()
    else:
        assert base.primary_ok


def test_failure_in_clone_opens_shared_primary_breaker():
    primary = Probe("network_error")
    primary.release.set()
    base = OCREngineRouter(rapid_engine=Rapid(), primary_engine=primary, primary_engine_id="cloud",
                           cb_failure_threshold=1)
    worker = clone(base)
    worker.ocr_image(None)
    assert not base.primary_ok
    assert base._cb_open_count == 1
    base.ocr_image(None)
    assert primary.calls == 1
