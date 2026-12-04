"""页级复核的纯函数回归：抽页、解析、阈值、报告。"""

from __future__ import annotations

from core import page_review as pr


def test_settings_default_on():
    s = pr.review_settings({})
    assert s["enabled"] is True
    assert s["pages"] == 10
    assert s["api_key_env"] == "TOKENRHYTHM_API_KEY"


def test_settings_clamp_and_override():
    s = pr.review_settings({"ocr": {"page_review": {
        "enabled": "false", "pages": 999, "threshold": 2, "dpi": 10}}})
    assert s["enabled"] is False
    assert s["pages"] == 30
    assert s["threshold"] == 1.0
    assert s["dpi"] == 100


def test_pick_pages_filters_and_spreads():
    pages = [{"page_num": i, "ocr_text": "正" * 300 if i % 2 == 0 else "短"}
             for i in range(1, 101)]
    picked = pr.pick_review_pages(pages, 10)
    nums = [p["page_num"] for p in picked]
    assert len(nums) == 10
    assert nums == sorted(nums)
    assert all(n % 2 == 0 for n in nums)
    # 等距：首尾都要覆盖到后段，而不是只取前 10 页
    assert nums[-1] > 80


def test_pick_pages_returns_all_when_fewer():
    pages = [{"page_num": 3, "ocr_text": "正" * 300}]
    assert [p["page_num"] for p in pr.pick_review_pages(pages, 10)] == [3]


def test_pick_pages_ignores_bad_rows():
    pages = [{"page_num": None, "ocr_text": "正" * 300},
             {"ocr_text": "正" * 300},
             {"page_num": 2, "ocr_text": None}]
    assert pr.pick_review_pages(pages, 10) == []


def test_parse_verdict_with_fence():
    content = ('```json\n{"verdict":"bad","errors":'
               '[{"ocr":"不太人满意","correct":"不太令人满意","reason":"漏字"}]}\n```')
    out = pr.parse_verdict(content)
    assert out["verdict"] == "bad"
    assert out["errors"][0]["correct"] == "不太令人满意"


def test_parse_verdict_tolerates_prose_around_json():
    out = pr.parse_verdict('结果如下：{"verdict":"ok","errors":[]} 以上。')
    assert out == {"verdict": "ok", "errors": []}


def test_parse_verdict_invalid_returns_none():
    assert pr.parse_verdict("没有 JSON") is None
    assert pr.parse_verdict("[1,2,3]") is None


def test_parse_verdict_infers_verdict():
    assert pr.parse_verdict('{"errors":[]}')["verdict"] == "ok"
    assert pr.parse_verdict('{"errors":[{"ocr":"a"}]}')["verdict"] == "bad"


def test_threshold_requires_min_samples():
    assert pr.threshold_exceeded(3, 10, 0.3) is True
    assert pr.threshold_exceeded(2, 10, 0.3) is False
    assert pr.threshold_exceeded(1, 1, 0.0) is False


def test_page_review_text_summary():
    from gui import page_review_text

    assert page_review_text({}) == ""
    text = page_review_text({"page_review": {
        "books": 2, "sampled": 20, "flagged": 3, "errors": 5,
        "failed": 1, "cost": 0.0238}})
    assert "抽 20 页" in text
    assert "疑似 3 页" in text
    assert "¥0.024" in text


def test_write_report_contains_pages_and_errors(tmp_path):
    result = {"model": "mimo-v2.6-flash", "sampled": 2, "failed": 0,
              "flagged": 1, "error_count": 1, "cost": 0.002,
              "threshold_exceeded": False,
              "records": [
                  {"page": 5, "verdict": "bad", "truncated": False,
                   "errors": [{"ocr": "不太人满意", "correct": "不太令人满意",
                               "reason": "漏字"}]},
                  {"page": 9, "verdict": "ok", "errors": []}]}
    path = pr.write_report(tmp_path / "review" / "book.md", "book.pdf",
                           result, "2026-12-03 12:00:00")
    text = path.read_text(encoding="utf-8")
    assert "完结复核" in text
    assert "第 5 页" in text and "不太令人满意" in text
    assert "第 9 页" in text
    assert "¥0.0020" in text


def test_chat_endpoint_normalized():
    """卡片只写到 /v1 时必须补 /chat/completions（2026-12-04 全页 404）。"""
    assert pr.chat_completions_url("https://api.modelbest.cn/v1") == (
        "https://api.modelbest.cn/v1/chat/completions")
    assert pr.chat_completions_url(
        "https://tokenrhythm.studio/v1/chat/completions") == (
        "https://tokenrhythm.studio/v1/chat/completions")
    client = pr.PageReviewClient("k", base_url="https://api.modelbest.cn/v1")
    assert client.base_url.endswith("/v1/chat/completions")
