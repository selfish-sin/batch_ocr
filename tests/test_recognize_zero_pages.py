"""识别 0 页必须在 recognize 阶段失败，不能把问题甩给 output。"""

import main


class FakeDB:
    def __init__(self, done_pages=None):
        self.done_pages = list(done_pages or [])
        self.status_calls = []
        self.logs = []

    def find_done_same_name(self, name, exclude_path=None):
        return []

    def get_done_pages(self, fid):
        return list(self.done_pages)

    def update_file_status(self, fid, status, error_msg=None):
        self.status_calls.append((fid, status, error_msg))

    def add_log(self, fid, level, message):
        self.logs.append((fid, level, message))


class FakePool:
    def __init__(self):
        self.submitted = 0

    def submit(self, *args, **kwargs):
        self.submitted += 1
        return None


def _fake_recognize(db, ocr, fp, output_dir, **kwargs):
    return 7, [], {"pages": 0, "errors": [], "engine": "broken"}


def test_zero_done_pages_marks_error_and_skips_output(tmp_path, monkeypatch):
    source = tmp_path / "zero.txt"
    source.write_text("x", encoding="utf-8")
    db = FakeDB()
    monkeypatch.setattr(main, "run_recognize", _fake_recognize)

    def _boom(*args, **kwargs):
        raise AssertionError("0 页识别不应进入 run_output")

    monkeypatch.setattr(main, "run_output", _boom)
    results = main.run_workflow(
        db, object(), [str(source)], str(tmp_path / "out"),
        preview=False, show_progress=False)

    assert results[0]["error"].startswith("识别阶段 0 页产出")
    assert db.status_calls[-1][1] == "error"
    assert "0 页" in db.status_calls[-1][2]
    assert db.logs[-1][1] == "ERROR"


def test_zero_done_pages_skips_async_output_pool(tmp_path, monkeypatch):
    source = tmp_path / "zero.txt"
    source.write_text("x", encoding="utf-8")
    db = FakeDB()
    pool = FakePool()
    monkeypatch.setattr(main, "run_recognize", _fake_recognize)

    main.run_workflow(
        db, object(), [str(source)], str(tmp_path / "out"),
        output_pool=pool, preview=False, show_progress=False)

    assert pool.submitted == 0
    assert db.status_calls[-1][1] == "error"


def test_done_pages_allow_output(tmp_path, monkeypatch):
    source = tmp_path / "ok.txt"
    source.write_text("x", encoding="utf-8")
    db = FakeDB(done_pages=[{"page_num": 1}])
    monkeypatch.setattr(main, "run_recognize", _fake_recognize)
    called = []
    monkeypatch.setattr(
        main, "run_output", lambda *a, **k: (called.append(True), (7, {"status": "ok"}))[1])

    results = main.run_workflow(
        db, object(), [str(source)], str(tmp_path / "out"),
        preview=False, show_progress=False)

    assert called == [True]
    assert "error" not in results[0]
