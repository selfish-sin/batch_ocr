"""页完整性校验（只读）。

背景：出书只按库里「有记录的行」渲染，pages 表缺行不会报错，成品会静默少页；
失败页被打回后由救援链/续跑重新识别，若写回没落到原 page_num，该页仍是
error，成品里就会留下「⚠️ 识别失败」块。本模块统一回答三件事：

1. 漏页——页记录是否覆盖 1..total_pages；
2. 归位——页号是否连续递增、无重复、无越界，本次成功页是否真的写回了；
3. 去标记——状态已 done 的页是否还挂着失败标记（打回后未彻底归位）。

只做检测，不写库。去标记由调用方（main）对 stale_marks 逐页清空。
"""

import re
from collections import Counter

# error_msg 的失败标记前缀。带 fallback= 的行是「降级说明」（该页其实成功了，
# 例如 pdf_text_fallback），不算失败标记，保留作审计。
_FAILURE_MARK_RE = re.compile(
    r"^(?:ocr_failed|pdf_render_failed|recognize failed|empty_ocr_text|"
    r"timeout|quota_error|auth_error|missing_api_key|sensitive_content|"
    r"low_quality|network_error|server_error|rate_limited|endpoint_error|"
    r"document_level_only)\b"
)

# 空白页引擎：done + 空正文是正常结果，不算「假成功」
_BLANK_ENGINES = frozenset({"blank_skip", "blank_inferred"})


def is_failure_mark(msg) -> bool:
    """error_msg 是否仍是失败标记（不含 fallback= 的降级说明）。"""
    if not msg:
        return False
    text = str(msg).strip()
    if "fallback=" in text:
        return False
    return bool(_FAILURE_MARK_RE.match(text))


def compress_page_nums(nums, limit=12) -> str:
    """把页号列表压成 ``1-3, 7, 12-15`` 形式，避免日志刷一长串。"""
    items = sorted({int(n) for n in nums})
    if not items:
        return ""
    runs = []
    start = prev = items[0]
    for n in items[1:]:
        if n == prev + 1:
            prev = n
            continue
        runs.append((start, prev))
        start = prev = n
    runs.append((start, prev))
    parts = [f"{a}" if a == b else f"{a}-{b}" for a, b in runs]
    text = ", ".join(parts)
    if len(runs) > limit:
        text = ", ".join(parts[:limit]) + f" …共 {len(items)} 页"
    return text


def check_page_integrity(total_pages, pages, expected_done=None) -> dict:
    """校验一本书记录的完整性。

    total_pages: PDF 实际页数（0 表示未知，此时跳过漏页判定）。
    pages: db 页面记录（按 page_num 升序，即 get_all_pages 的返回）。
    expected_done: 本次识别成功、理应已写回 done 的页号集合（续跑时只含本次处理页）。

    返回结构化结果；``ok`` 为 False 时 issues 里是可直接进日志的中文说明。
    """
    total = int(total_pages or 0)
    rows = [p for p in pages if isinstance(p, dict)]
    nums = [int(p.get("page_num") or 0) for p in rows]
    counts = Counter(nums)

    duplicates = sorted(n for n, c in counts.items() if c > 1)
    missing = sorted(set(range(1, total + 1)) - set(nums)) if total else []
    out_of_range = sorted(n for n in nums if n < 1 or (total and n > total))
    out_of_order = any(b <= a for a, b in zip(nums, nums[1:]))

    pending, error, empty_done, stale_marks, done_nums = [], [], [], [], set()
    for p, pn in zip(rows, nums):
        status = p.get("ocr_status")
        if status == "pending":
            pending.append(pn)
            continue
        if status != "done":
            error.append(pn)
            continue
        done_nums.add(pn)
        text = (p.get("ocr_md_text") or "").strip() or (p.get("ocr_text") or "").strip()
        engine = p.get("ocr_engine") or ""
        if not text and engine not in _BLANK_ENGINES:
            empty_done.append(pn)
        if is_failure_mark(p.get("error_msg")):
            stale_marks.append(pn)

    not_written_back = sorted(set(expected_done or ()) - done_nums)

    issues = []
    if missing:
        issues.append(f"缺 {len(missing)} 页记录（{compress_page_nums(missing)}）")
    if out_of_range:
        issues.append(f"页号越界 {len(out_of_range)} 页（{compress_page_nums(out_of_range)}）")
    if duplicates:
        issues.append(f"页号重复 {len(duplicates)} 页（{compress_page_nums(duplicates)}）")
    if out_of_order:
        issues.append("页序错乱（记录未按 page_num 递增）")
    if pending:
        issues.append(f"未识别 pending {len(pending)} 页（{compress_page_nums(pending)}）")
    if error:
        issues.append(f"识别失败 error {len(error)} 页（{compress_page_nums(error)}）")
    if empty_done:
        issues.append(f"{len(empty_done)} 页已标 done 但内容为空"
                      f"（{compress_page_nums(empty_done)}）")
    if stale_marks:
        issues.append(f"{len(stale_marks)} 页已成功但仍带失败标记"
                      f"（{compress_page_nums(stale_marks)}）")
    if not_written_back:
        issues.append(f"{len(not_written_back)} 页本次识别成功但未写回"
                      f"（{compress_page_nums(not_written_back)}）")

    return {
        "ok": not issues,
        "total_pages": total,
        "rows": len(rows),
        "done": len(done_nums),
        "pending": sorted(pending),
        "error": sorted(error),
        "missing": missing,
        "out_of_range": out_of_range,
        "duplicates": duplicates,
        "out_of_order": out_of_order,
        "empty_done": sorted(empty_done),
        "stale_marks": sorted(stale_marks),
        "not_written_back": not_written_back,
        "issues": issues,
    }
