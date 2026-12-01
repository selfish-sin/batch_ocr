"""DeepSeek-OCR 复读退化判据与错误语义（全离线）。"""

from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from core.openai_compat_ocr import OpenAICompatOCREngine, is_degenerate_output

FIXTURE = Path(__file__).parent / "fixtures" / "degenerate_deepseek_page30.txt"


def _resp(content, finish="length"):
    resp = Mock(status_code=200, text="")
    resp.json.return_value = {
        "choices": [{"finish_reason": finish,
                     "message": {"content": content}}],
        "usage": {"prompt_tokens": 909, "completion_tokens": 4096,
                  "total_tokens": 5005},
    }
    return resp


def _img():
    return Image.new("RGB", (32, 32), "white")


def test_degenerate_fixture_detected():
    """夹具来自 2026-12-01 第 30 页探针的真实 `}}}` 复读前缀。"""
    assert is_degenerate_output(FIXTURE.read_text(encoding="utf-8")) is True


def test_normal_page_not_detected():
    text = "".join(
        f"第{i}节讨论价值哲学与新古典犯罪论的不同侧面，并给出第{i}组可检验的结论。"
        for i in range(12)
    )
    assert len(text) > 200
    assert is_degenerate_output(text) is False


def test_markdown_table_not_detected():
    table = "\n".join(
        ["| 章节 | 主题 | 页码 |", "| --- | --- | --- |"]
        + [f"| 第{i}章 | 不同的主题与论述要点{i} | {100 + i} |" for i in range(20)]
    )
    assert len(table) > 200
    assert is_degenerate_output(table) is False


def test_short_text_not_detected():
    assert is_degenerate_output("}}}" * 30) is False


def test_engine_reports_degenerate_not_truncated():
    engine = OpenAICompatOCREngine(engine_id="ds", api_key="k",
                                   base_url="http://x", model="m", rpm=6000)
    with patch("requests.post", return_value=_resp(FIXTURE.read_text(encoding="utf-8"))):
        result = engine.ocr_image(_img())
    assert result["error_type"] == "degenerate_output"
    assert "模型复读" in result["error"]
    assert "输出被 max_tokens" not in result["error"]
    assert engine.take_usage()[0]["error_type"] == "degenerate_output"


def test_engine_reports_truncated_without_degeneration():
    engine = OpenAICompatOCREngine(engine_id="ds", api_key="k",
                                   base_url="http://x", model="m", rpm=6000)
    text = "".join(f"第{i}页正文讨论了不同的问题，并提出与前文不同的论证{i}。" for i in range(20))
    with patch("requests.post", return_value=_resp(text)):
        result = engine.ocr_image(_img())
    assert result["error_type"] == "output_truncated"
    assert "max_tokens=4096" in result["error"]
