"""Persistent PaddleOCR-VL client process for the batch_ocr adapter."""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
from typing import Any


def _extract_result(result: Any) -> dict[str, Any]:
    markdown = getattr(result, "markdown", {}) or {}
    if not isinstance(markdown, dict):
        markdown = {}
    text = markdown.get("markdown_texts") or ""
    if isinstance(text, list):
        text = "\n\n".join(str(item) for item in text)
    text = str(text).strip()
    return {
        "text": text,
        "md_raw": text,
        "confidence": 1.0 if text else 0.0,
        "words": [],
        "engine": "paddleocr-vl",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--server-url", required=True)
    parser.add_argument("--model-name", required=True)
    parser.add_argument("--max-pixels", type=int, required=True)
    parser.add_argument("--min-pixels", type=int, required=True)
    parser.add_argument("--max-new-tokens", type=int, required=True)
    args = parser.parse_args()

    try:
        from paddleocr import PaddleOCRVL

        with contextlib.redirect_stdout(sys.stderr):
            pipeline = PaddleOCRVL(
                pipeline_version="v1.5",
                # PaddleOCR 3.5.2 calls the 1.5 0.9B binding this name; the
                # llama-server alias remains the user-facing model name.
                vl_rec_model_name="PaddleOCR-VL-1.5-0.9B",
                vl_rec_backend="llama-cpp-server",
                vl_rec_server_url=args.server_url,
                vl_rec_max_concurrency=1,
                vl_rec_api_model_name=args.model_name,
                vl_rec_api_key="null",
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_layout_detection=True,
                use_chart_recognition=True,
                use_ocr_for_image_block=True,
                format_block_content=True,
            )
    except Exception as exc:
        print(
            json.dumps(
                {
                    "text": "",
                    "md_raw": "",
                    "confidence": 0,
                    "words": [],
                    "engine": "paddleocr-vl",
                    "error_type": "init_failed",
                    "error": f"PaddleOCR client initialization failed: {type(exc).__name__}: {exc}",
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        return 1

    for line in sys.stdin:
        try:
            request = json.loads(line)
            with contextlib.redirect_stdout(sys.stderr):
                results = pipeline.predict(
                    request["image_path"],
                    min_pixels=args.min_pixels,
                    max_pixels=args.max_pixels,
                    max_new_tokens=args.max_new_tokens,
                    temperature=0,
                )
            result = results[0] if results else None
            response = (
                _extract_result(result)
                if result is not None
                else {
                    "text": "",
                    "md_raw": "",
                    "confidence": 0,
                    "words": [],
                    "engine": "paddleocr-vl",
                    "error_type": "empty_result",
                    "error": "PaddleOCR returned no result",
                }
            )
        except Exception as exc:
            response = {
                "text": "",
                "md_raw": "",
                "confidence": 0,
                "words": [],
                "engine": "paddleocr-vl",
                "error_type": "internal_error",
                "error": f"PaddleOCR request failed: {type(exc).__name__}: {exc}",
            }
        print(json.dumps(response, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
