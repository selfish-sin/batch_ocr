"""Persistent classic PaddleOCR worker (no VL / no llama-server).

Runs in the isolated D:\\path\\python.exe environment which already has
paddleocr + paddlex. Speaks JSON lines over stdin/stdout.

Request:  {"image_path": "C:/.../page.png"}
Response: {"text","md_raw","confidence","words","engine", ...}
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from typing import Any


# Avoid oneDNN / hoster connectivity stalls on Windows CPU builds.
os.environ.setdefault("FLAGS_use_mkldnn", "0")
os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")


ENGINE_ID = "paddleocr"


def _poly_to_bbox(poly: Any) -> list[float]:
    """Convert det/rec polygon or box array to [x1,y1,x2,y2]."""
    try:
        import numpy as np

        arr = np.asarray(poly, dtype=float).reshape(-1, 2)
        xs = arr[:, 0]
        ys = arr[:, 1]
        return [float(xs.min()), float(ys.min()), float(xs.max()), float(ys.max())]
    except Exception:
        flat = []
        try:
            for p in poly:
                if hasattr(p, "__iter__"):
                    flat.extend(list(p)[:2])
                else:
                    flat.append(float(p))
        except Exception:
            return [0.0, 0.0, 0.0, 0.0]
        xs = flat[0::2] or [0.0]
        ys = flat[1::2] or [0.0]
        return [float(min(xs)), float(min(ys)), float(max(xs)), float(max(ys))]


def _result_to_payload(result: Any) -> dict[str, Any]:
    texts = list(result.get("rec_texts") or []) if hasattr(result, "get") else []
    scores = list(result.get("rec_scores") or []) if hasattr(result, "get") else []
    if hasattr(result, "get"):
        boxes = result.get("rec_boxes")
        if boxes is None:
            boxes = result.get("dt_polys")
        if boxes is None:
            boxes = result.get("rec_polys")
    else:
        boxes = None

    words: list[dict[str, Any]] = []
    confs: list[float] = []
    n = len(texts)
    for i in range(n):
        text = str(texts[i] or "").strip()
        if not text:
            continue
        conf = 0.0
        if i < len(scores):
            try:
                conf = float(scores[i])
            except (TypeError, ValueError):
                conf = 0.0
        bbox = [0.0, 0.0, 0.0, 0.0]
        if boxes is not None:
            try:
                bbox = _poly_to_bbox(boxes[i])
            except Exception:
                bbox = [0.0, 0.0, 0.0, 0.0]
        words.append({"text": text, "bbox": bbox, "confidence": conf})
        confs.append(conf)

    plain = "\n".join(w["text"] for w in words)
    # Markdown 由主进程 text_utils 再拼一次更稳；这里先给可读纯文本兜底
    md_raw = plain
    avg = (sum(confs) / len(confs)) if confs else 0.0
    return {
        "text": plain,
        "md_raw": md_raw,
        "confidence": round(float(avg), 4),
        "words": words,
        "engine": ENGINE_ID,
    }


def _error(error_type: str, error: str) -> dict[str, Any]:
    return {
        "text": "",
        "md_raw": "",
        "confidence": 0,
        "words": [],
        "engine": ENGINE_ID,
        "error_type": error_type,
        "error": error,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Classic PaddleOCR worker")
    parser.add_argument("--lang", default="ch")
    parser.add_argument("--det-model", default="PP-OCRv5_mobile_det")
    parser.add_argument("--rec-model", default="PP-OCRv5_mobile_rec")
    args = parser.parse_args()

    try:
        from paddleocr import PaddleOCR

        with contextlib.redirect_stdout(sys.stderr):
            pipeline = PaddleOCR(
                lang=args.lang,
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_textline_orientation=False,
                enable_mkldnn=False,
                text_detection_model_name=args.det_model,
                text_recognition_model_name=args.rec_model,
            )
    except Exception as exc:
        print(
            json.dumps(
                _error(
                    "init_failed",
                    f"PaddleOCR init failed: {type(exc).__name__}: {exc}",
                ),
                ensure_ascii=False,
            ),
            flush=True,
        )
        return 1

    # Ready signal so parent knows init finished (not a page result).
    print(json.dumps({"ready": True, "engine": ENGINE_ID}, ensure_ascii=False), flush=True)

    for line in sys.stdin:
        line = (line or "").strip()
        if not line:
            continue
        try:
            request = json.loads(line)
            image_path = request.get("image_path")
            if not image_path:
                response = _error("bad_request", "missing image_path")
            else:
                with contextlib.redirect_stdout(sys.stderr):
                    results = list(pipeline.predict(str(image_path)))
                result = results[0] if results else None
                response = (
                    _result_to_payload(result)
                    if result is not None
                    else _error("empty_result", "PaddleOCR returned no result")
                )
        except Exception as exc:
            response = _error(
                "internal_error",
                f"PaddleOCR request failed: {type(exc).__name__}: {exc}",
            )
        print(json.dumps(response, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
