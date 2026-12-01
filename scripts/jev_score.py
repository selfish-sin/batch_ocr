"""MiniCPM-OCR-Jev 块级判分试验工具（不接热路径）。

示例：
  python scripts/jev_score.py --pdf book.pdf --page 10 \
      --bbox 72,80,540,300 --text-file block.txt --category text
  python scripts/jev_score.py --json items.json
  python scripts/jev_score.py --selftest

★只接受 bbox 裁剪块。整页图 + 整页文本在实测中会把 `}}}` 选成更优，
客户端会直接拒绝尺寸/文本长度超块级上限的请求。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import fitz
from PIL import Image, ImageDraw, ImageFont

from core.env_loader import load_env
from core.ocr_judge import (
    DEFAULT_MAX_ITEMS,
    JevError,
    JevInputError,
    build_judge_client,
    judge_settings,
)


def crop_block(pdf_path: str, page_num: int, bbox, dpi: int = 200) -> bytes:
    doc = fitz.open(pdf_path)
    try:
        if page_num < 1 or page_num > doc.page_count:
            raise JevInputError(f"页码 {page_num} 超出 1..{doc.page_count}")
        page = doc[page_num - 1]
        clip = fitz.Rect(*bbox) if bbox else page.rect
        pix = page.get_pixmap(clip=clip, dpi=dpi, alpha=False)
        return pix.tobytes("png")
    finally:
        doc.close()


def _parse_bbox(value):
    if value is None or value == "":
        return None
    if isinstance(value, (list, tuple)):
        parts = value
    else:
        parts = str(value).replace("，", ",").split(",")
    try:
        nums = [float(x) for x in parts]
    except (TypeError, ValueError) as exc:
        raise JevInputError("bbox 必须是 x0,y0,x1,y1") from exc
    if len(nums) != 4 or nums[2] <= nums[0] or nums[3] <= nums[1]:
        raise JevInputError("bbox 必须是 x0,y0,x1,y1 且 x1>x0, y1>y0")
    return nums


def _read_text(args) -> str:
    if args.text is not None:
        return args.text
    if args.text_file:
        return Path(args.text_file).read_text(encoding="utf-8")
    raise JevInputError("必须提供 --text 或 --text-file")


def _run_item(client, item: dict, default_category: str = "text") -> dict:
    category = item.get("category") or default_category
    text = item.get("text")
    if text is None and item.get("text_file"):
        text = Path(item["text_file"]).read_text(encoding="utf-8")
    if not text:
        raise JevInputError("每个 item 必须带 text 或 text_file")
    image = crop_block(item["pdf"], int(item["page"]),
                       _parse_bbox(item.get("bbox")), int(item.get("dpi", 200)))
    return client.score(image, text, category=category)


def _selftest(client) -> dict:
    text = "价值哲学对犯罪论的影响"
    image = Image.new("RGB", (1000, 300), "white")
    draw = ImageDraw.Draw(image)
    font = None
    for path in ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf"):
        try:
            font = ImageFont.truetype(path, 36)
            break
        except OSError:
            continue
    draw.text((30, 100), text, fill="black", font=font)
    import io
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    block = buf.getvalue()

    correct = client.score(block, text, category="text")
    wrong = client.score(block, "完全不相关的一段错误文字" * 4, category="text")
    rejected = None
    try:
        full = Image.new("RGB", (2200, 3000), "white")
        fb = io.BytesIO()
        full.save(fb, format="PNG")
        client.score(fb.getvalue(), "}}}{}}" * 1000, category="text")
    except JevInputError as exc:
        rejected = str(exc)
    return {"correct": correct, "wrong": wrong, "full_page_rejected": rejected}


def main(argv=None) -> int:
    load_env()
    parser = argparse.ArgumentParser(description="MiniCPM-OCR-Jev 块级判分")
    parser.add_argument("--pdf", help="PDF 路径")
    parser.add_argument("--page", type=int, help="页码（1 基）")
    parser.add_argument("--bbox", help="裁剪框 x0,y0,x1,y1（PDF points）")
    parser.add_argument("--text", help="该块 OCR 文本")
    parser.add_argument("--text-file", help="从文件读取该块文本")
    parser.add_argument("--category", default=None,
                        choices=["text", "formula", "table"])
    parser.add_argument("--json", dest="json_file",
                        help=f"批量 items JSON（≤{DEFAULT_MAX_ITEMS}）")
    parser.add_argument("--dpi", type=int, default=200)
    parser.add_argument("--selftest", action="store_true",
                        help="合成块图验证正确/错误/整页拒绝")
    parser.add_argument("--api-key-env", default=None,
                        help="覆盖 model_cards.json 决策卡里的 Key 环境变量名")
    args = parser.parse_args(argv)

    cards_file = ROOT / "model_cards.json"
    cards = None
    if cards_file.exists():
        try:
            cards = json.loads(cards_file.read_text(encoding="utf-8"))
        except ValueError:
            cards = None
    settings = judge_settings(cards)
    category = args.category or settings.get("category") or "text"
    client = build_judge_client(cards, api_key_env=args.api_key_env)
    try:
        if not client.available:
            raise JevError("missing_api_key",
                           f"缺少 {client.api_key_env}，无法调用 Jev")
        if args.selftest:
            out = _selftest(client)
        elif args.json_file:
            payload = json.loads(Path(args.json_file).read_text(encoding="utf-8"))
            items = payload.get("items") if isinstance(payload, dict) else payload
            if not isinstance(items, list):
                raise JevInputError("--json 必须是 items 数组")
            if len(items) > DEFAULT_MAX_ITEMS:
                raise JevInputError(f"批量最多 {DEFAULT_MAX_ITEMS} 项")
            out = {"items": [_run_item(client, item, category) for item in items]}
        else:
            if not args.pdf or not args.page:
                raise JevInputError("单块模式需要 --pdf 和 --page")
            image = crop_block(args.pdf, args.page, _parse_bbox(args.bbox),
                               dpi=args.dpi)
            out = client.score(image, _read_text(args), category=category)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except JevInputError as exc:
        print(f"[输入错误] {exc}", file=sys.stderr)
        return 2
    except JevError as exc:
        print(f"[Jev 错误] {exc.error_type}: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
