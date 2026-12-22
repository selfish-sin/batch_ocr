"""
MinerU 云 API 客户端（文档级 OCR：整 PDF 上传 → 云端解析 → 按页 markdown）。

官方契约（https://mineru.net/api/v4，Bearer token）：
  1. POST /api/v4/file-urls/batch   JSON {"files":[{"name","data_id"}],"model_version":...}
     → data.batch_id + data.file_urls[]（预签名 PUT 链接，24h 有效）
  2. PUT <file_url> 原始字节（无须 Content-Type），系统自动提交解析任务
  3. GET /api/v4/extract-results/batch/{batch_id} 轮询
     → data.extract_result[]，state ∈ pending/running/done/failed/converting
  4. 下载 full_zip_url 的 ZIP；按页切分用 content_list_v2.json（顶层按页分组）
     或 *_content_list.json（扁平、每块带 0 基 page_idx + text/text_level）

限制：单文件 ≤200MB、≤200 页/文件；免费额度 **5000 份文件/天**（按文件计费，
不是按页——2026-10-08 后台截图与真实调用实测更正，一份 8 页的书提交即扣 1 份）。
另注：`GET /api/v4/quota` 返回的 user_left_quota 是**付费余额**，免费用户为 0，
**不能用它判断 MinerU 能否使用**（曾据此误判）。
本模块只做 HTTP + 解析，不持有用量记账（由 mineru_cloud_adapter 负责）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from io import BytesIO
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core.account_gate import hold_account
from core.generation.providers import build_retry_session, classify_llm_error
from core.text_utils import MD_IMG_REF_RE, strip_cloud_marks
from core.task_errors import classify_task_failure

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://mineru.net"
DEFAULT_CHUNK_PAGES = 190  # API 单文件 ≤200 页，留余量
TASK_TIMEOUT_SEC = 1200    # 单块任务轮询上限（vlm 大块可能较慢）
# 轮询阶段可观测性（2026-11-25 两次「静默 20 分钟」复盘）：
# 上传只要几秒，真正长时间没输出的是「等云端结果」这段——没有心跳时，
# 在排队、在解析、已经死掉，用户和事后排查都分不出来。
POLL_NOTE_SEC = 60.0       # 每 60s 打一行 state 心跳
PENDING_WARN_SEC = 300.0   # 连续 pending 超过 5 分钟 → 告警「疑似不被调度」（坑点 67①）
# 连续 pending 超过这个时长就**放弃**（不是只告警）：正常提交后几秒内就会进 running，
# 迟迟 pending 说明该 Key/账号没被调度。2026-11-25 实测两个批次 pending 12+ 分钟，
# 期间整条流水线被同步阻塞、进程最后直接消失——19 分钟的“等到总超时”是纯亏。
# 可用 config ocr.engines.mineru.pending_abort_seconds 覆盖。
PENDING_ABORT_SEC = 300.0
# 恢复「上次已提交」的任务时单独设轮询上限：这类任务多半早就结束（取一次就有）
# 或早已死掉，用正常 task_timeout(1200s) 会把启动阶段钉住 20 分钟。
RECOVERY_POLL_TIMEOUT_SEC = 300.0
MAX_FILE_BYTES = 200 * 1024 * 1024  # API 单文件 ≤200MB，云端硬拒（file size exceeds limit）
MAX_FILE_PAGES = 200                # API 单文件 ≤200 页
# 免费档每日份数上限（**按文件计费**：一次任务提交 = 1 份，与该文件页数无关）。
# 单点常量：gui.MINERU_DAILY_FILE_CAP / main._mineru_daily_cap 都引用它，
# 口径变更只改这里（2026-10-10：原先只有 gui 有 5000，CLI 是另一份字面量）。
DAILY_FILE_CAP = 5000

# ★Key 级故障（换一把 key 有意义）与服务端级故障（换 key 没用）的分界（2026-11-25）
# auth_error  = 401/403，key 失效或没权限 → 换一把
# quota_error = 该账号/该 key 额度耗尽     → 换一把（不同账号才有意义）
# ★timeout / server_error / rate_limited = 服务端或链路问题 → **绝不换 key**：
#   11-24 夜实测两把 key 同时 pending = 服务端整体停摆，换 key 只会白烧额度。
_KEY_LEVEL_ERRORS = frozenset({"auth_error", "quota_error"})
# 业务错误码：MinerU 用 HTTP 200 包业务错误，只看 HTTP 状态码会把
# 「任务不属于本 key」当成空结果一直等（2026-12-01 fb5099de 实测）。
_CODE_TASK_NOT_FOUND = -60012  # task not found or expire


def _coerce_code(data: Dict | None):
    """取响应里的业务 code；缺字段或不是整数时返回 None（按成功处理）。"""
    raw = (data or {}).get("code")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _code_error_type(code: int) -> str:
    return "task_not_found" if code == _CODE_TASK_NOT_FOUND else "invalid_response"


class MinerUApiError(Exception):
    """MinerU 云 API 错误。error_type 沿用项目约定（network_error/auth_error/...）。"""

    def __init__(self, message: str, error_type: str = "unknown",
                 error_code: str = None):
        super().__init__(message)
        self.error_type = error_type
        self.error_code = error_code


class ChunkPartialError(MinerUApiError):
    """按体积二分重切后**部分**子块失败。

    必带 pages：已成功的子块结果要保住，不能因为另一半里有个超限单页
    就把这一侧全部判死（Python 先求值左侧，左边一抛右边根本不执行——
    那样右半那些完全合规的页一次云端解析都没跑，整本书白退回逐页链）。
    """

    def __init__(self, message: str, error_type: str, pages: Dict[int, str]):
        super().__init__(message, error_type)
        self.pages = dict(pages or {})


class MinerUCancelled(MinerUApiError):
    """用户请求跳过/停止——不是故障，不得触发任何冷却或重试。"""


def _status_error_type(status_code: int) -> str:
    return classify_llm_error(status_code, "", code_prefix="mineru")["error_type"]


def _to_int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _is_block(b: dict) -> bool:
    return bool(b.get("type"))


# 页眉/页脚/页码/侧栏：与 OCR 提示词一致（忽略），MinerU 自己的 full.md 也丢弃它们。
# v1（content_list.json）与 v2（content_list_v2.json）用词不同，两套名字都要认——
# 漏一个 `page_aside_text` 的后果不是「多几个字」：整页只剩这个侧栏标签时（表格页
# MinerU 没解析出来，实测 824 全本 187 页），页面文本就成了 4 个字的「第四部分」，
# 字数太少还绕过质量门当正常页入库，那一页的表格内容**静默丢失**。
_FURNITURE_TYPES = {
    "header", "footer", "page_number", "aside_text",          # v1
    "page_header", "page_footer", "page_aside_text",           # v2
}


# 结构字段：递归取字时必须跳过。原先无脑遍历所有 value，于是
#   · 空表块 {image_source:{path:"images/"}, html:"", table_type:"simple_table"}
#     → 拼出 "images/simple_table" 当正文（实测库里就有这串）；
#   · v1 空表块 {img_path:"", type:"table"} → 拼出 "table"；
#   · 正常表块还会把图片绝对路径拼在 HTML 前面，逼得清洗层再加规则去擦。
# 2026-11-29 追加：行内公式条目 {latex:"…", text_format:"latex", path:"images/x.jpg"}
#   里 text_format/path 不在名单内，于是每个公式后面都粘着 "lateximages/07189c76"
#   （实测 1652 页中招、42 本数学书成品被毁）。latex 本身由 _walk_text 专门处理。
_NON_TEXT_KEYS = frozenset((
    "type", "bbox", "page_idx", "page_no", "index", "label", "score", "angle",
    "img_path", "image_path", "image_source", "page_size",
    "table_type", "table_nest_level", "table_caption", "table_footnote",
    "text_format", "path", "latex", "equation",
))


def _walk_text(node) -> str:
    """从任意 content 嵌套结构里递归提取文本（v2 的 content.paragraph_content[...] 等）。

    只认文字字段：结构字段（页/坐标/图片路径/表类型）一律不取，见 _NON_TEXT_KEYS。
    """
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(_walk_text(x) for x in node)
    if isinstance(node, dict):
        if isinstance(node.get("text"), str):
            return node["text"]
        # v2 行内公式条目：{type:"equation", latex:"…", text_format:"latex"}。
        # latex 才是渲染源（content 可能只是纯文本副本），必须包 $ 定界符，
        # 否则正文里就是一串裸 LaTeX，输出层无从判断公式边界。
        latex = node.get("latex")
        if isinstance(latex, str) and latex.strip():
            body = latex.strip().strip("$").strip()
            return f"${body}$" if body else ""
        if "content" in node:
            return _walk_text(node["content"])
        for key in ("paragraph_content", "list_content", "table_content",
                    "page_header_content", "page_footer_content", "page_number_content",
                    "page_aside_text_content", "image_caption"):
            if key in node:
                return _walk_text(node[key])
        parts = [t for t in (_walk_text(v) for k, v in node.items()
                             if k not in _NON_TEXT_KEYS) if t]
        return "".join(parts)
    return ""


def _table_body(b: dict) -> str:
    """表块正文：v1 在 table_body，v2 嵌在 content.html。都没有 → 空（该页交兜底）。"""
    body = b.get("table_body")
    if isinstance(body, str) and body.strip():
        return body.strip()
    content = b.get("content")
    if isinstance(content, dict):
        html = content.get("html")
        if isinstance(html, str) and html.strip():
            return html.strip()
    elif isinstance(content, str) and content.strip():
        return content.strip()
    return ""


# 图片引用：MinerU 的图片名就是内容哈希（sha256 十六进制），ZIP 内路径为 images/<名>.<ext>。
# 只认这个形态（路径安全字符、无目录成分），既是防目录穿越，也用来把「我们自己要交付的
# 图片」与正文里残留的死链/裸路径区分开（清洗层 R3 同款正则见 text_utils._OWN_IMG_REF_RE）。
_IMG_NAME_RE = re.compile(r"^(?:\.\./)*images/([A-Za-z0-9._-]+\.[A-Za-z0-9]{2,5})$")


def _image_path(b: dict) -> str:
    """块引用的 ZIP 内图片路径（v1 `img_path` / v2 `content.image_source.path`）。

    合法才返回，否则空串——实测「表格没解析出来」时云端给的正是空路径 `images/`，
    照着拼就会得到一个不存在的文件名。
    """
    cand = b.get("img_path")
    if not isinstance(cand, str) or not cand.strip():
        content = b.get("content")
        if isinstance(content, dict):
            src = content.get("image_source")
            cand = src.get("path") if isinstance(src, dict) else (
                src if isinstance(src, str) else "")
        elif isinstance(content, str):
            cand = content
    name = (cand or "").strip().replace("\\", "/").lstrip("/")
    m = _IMG_NAME_RE.match(name)
    return f"images/{m.group(1)}" if m else ""


def _caption_text(b: dict) -> str:
    """图片/表格说明文字（v1 顶层 image_caption，v2 在 content.image_caption）。"""
    cap = b.get("image_caption")
    if cap in (None, "", []):
        content = b.get("content")
        if isinstance(content, dict):
            cap = content.get("image_caption")
    if isinstance(cap, str):
        return cap.strip()
    if isinstance(cap, dict):
        cap = [cap]
    if isinstance(cap, list):
        return " ".join(t for t in (_walk_text(x).strip() for x in cap) if t).strip()
    return ""


def _render_block(b: dict) -> str:
    """把 content_list 块渲染成 markdown 片段（与 MinerU full.md 的生成口径近似）。"""
    btype = b.get("type") or ""
    if btype in _FURNITURE_TYPES:
        return ""
    if btype == "paragraph":
        return _walk_text(b).strip()
    if btype == "table":
        # MinerU 没解析出来的表：v1/v2 都是**空表块**（无 table_body、html 也空），
        # 这里必须落空串——落空串才会被当作「未返回」交逐页兜底重识别；一旦回退成
        # _walk_text，就会拼出 "table"/"images/simple_table" 这种假正文混进成品。
        body = _table_body(b)
        if body:
            return body
        # 表没解析出来但云端给了整页表格图 → 收图（图能看，空页不能看）
        ref = _image_path(b)
        return f"![]({ref})" if ref else ""
    if btype == "equation":
        # _walk_text 已把 latex 包成 $..$，这里剥掉再套 $$，避免出现 $$$..$$$
        eq = _walk_text(b).strip().strip("$").strip()
        return f"$${eq}$$" if eq else ""
    if btype == "code":
        code = _walk_text(b).strip()
        return f"```\n{code}\n```" if code else ""
    if btype == "image":
        # 图片原先只留说明文字、图本身丢掉（成品里只剩一句图注）。
        # 现在落成 markdown 图片引用：图随 assets 一起交付，md/epub 都能看到。
        ref = _image_path(b)
        cap = _caption_text(b)
        return "\n\n".join(x for x in (f"![]({ref})" if ref else "", cap) if x)
    if btype == "list":
        items = b.get("list_items") or []
        if items:
            return "\n".join(f"- {_walk_text(i)}" for i in items if _walk_text(i))
        return _walk_text(b).strip()
    return _walk_text(b).strip()


def _extract_blocks(container) -> List[dict]:
    """把 content_list（v2 按页分组 / v1 扁平）统一成带 page_idx 的扁平块列表。

    真实结构：
      v2 = [[块...], [块...], ...] 每页一个列表，页序即 page_idx（0 基）；
      v1 = [{type, text, page_idx}, ...] 扁平；
      兼容 dict 形 {页码: [块...]} 与页容器 [{page_idx, blocks}]。
    """
    blocks: List[dict] = []
    if isinstance(container, dict):
        for k, v in container.items():
            idx = _to_int(k)
            items = v if isinstance(v, list) else ([v] if v else [])
            for it in items:
                if isinstance(it, dict):
                    it = dict(it)
                    it.setdefault("page_idx", idx)
                    blocks.append(it)
    elif isinstance(container, list):
        if container and isinstance(container[0], list):
            # v2：每页一个块列表
            for page_idx, page_blocks in enumerate(container):
                for it in page_blocks:
                    if isinstance(it, dict):
                        it = dict(it)
                        it.setdefault("page_idx", page_idx)
                        blocks.append(it)
        else:
            # v1 扁平：块自带 page_idx；页容器（带 blocks/content）则捞子块
            for it in container:
                if not isinstance(it, dict):
                    continue
                if _is_block(it):
                    blocks.append(dict(it))
                else:
                    for sub in (it.get("blocks") or it.get("content") or []):
                        if isinstance(sub, dict):
                            sub = dict(sub)
                            sub.setdefault("page_idx", it.get("page_idx"))
                            blocks.append(sub)
    return blocks


def _v2_page_groups(data):
    """v2 的「每页一个块列表」形态 → 返回那个顶层列表；不是这个形态返回 None。"""
    if isinstance(data, list) and data and isinstance(data[0], list):
        return data
    return None


def _parse_zip(zip_bytes: bytes, expected_pages: int | None = None) -> Dict[int, str]:
    """从结果 ZIP 提取 {0 基 page_idx: markdown}。多级防御，未知结构抛错。

    expected_pages：本次上传的页数。**v2 的页号是位置推出来的**（顶层一个列表=一页，
    页序即 page_idx），只要云端少给一页，后面所有页的内容就会整体前移、贴到错误的
    页号上——每页都有内容、质量门也过得去，静默产出一本错位的书。所以传了
    expected_pages 且 v2 页数对不上时，改用 v1（每块自带 page_idx，不靠位置），
    v1 也不可用就抛错交兜底，绝不按错位的位置关系交付。
    """
    with zipfile.ZipFile(BytesIO(zip_bytes)) as zf:
        names = [n.lower() for n in zf.namelist()]
        entries = [n for n in zf.namelist() if n.lower().endswith(".json")]
        v2 = next((n for n in entries if "content_list_v2" in n.lower()), None)
        v1 = next((n for n in entries if "content_list" in n.lower()
                   and "v2" not in n.lower()), None)
        if v2 is None and v1 is None:
            raise MinerUApiError(
                f"结果 ZIP 缺少 content_list 文件（有: {names[:8]}）", "invalid_response")

        def _load(name):
            try:
                return json.loads(zf.read(name))
            except Exception as e:
                raise MinerUApiError(f"content_list JSON 解析失败: {e}", "invalid_response")

        data = _load(v2) if v2 else None
        if expected_pages is not None and v2 is not None and _v2_page_groups(data) is not None:
            groups = _v2_page_groups(data)
            if len(groups) != expected_pages:
                if v1 is None:
                    raise MinerUApiError(
                        f"content_list_v2 页数 {len(groups)} 与上传页数 {expected_pages} "
                        "不符且无 v1 可用，页码无法确定", "invalid_response")
                logger.warning(
                    "content_list_v2 页数 %d 与上传页数 %d 不符，改用 v1（块自带 page_idx）",
                    len(groups), expected_pages)
                data = _load(v1)
        if data is None:
            data = _load(v1)
    total_blocks = 0
    pages: Dict[int, List[dict]] = {}
    for blk in _extract_blocks(data):
        total_blocks += 1
        idx = _to_int(blk.get("page_idx"))
        if idx is None:
            continue
        pages.setdefault(idx, []).append(blk)
    if total_blocks and not pages:
        # 一个块的 page_idx 全都解析不出来：v1 扁平结构缺 page_idx / dict 键非数字。
        # 原先 `or 0` 会把它们全塌到第 0 页 → 第 1 页吞掉整本书、其余页空串，
        # 每一页都有内容、质量门还过得去，静默产出一本错位的书。
        # 宁可整块退回逐页链，也不能交出一本内容错位的书。
        raise MinerUApiError(
            "content_list 的块均缺少可解析的 page_idx，无法确定页归属", "invalid_response")
    return {idx: _blocks_to_md(blks) for idx, blks in sorted(pages.items())}


def _parse_zip_with_images(zip_bytes: bytes, expected_pages: int | None = None
                           ) -> Tuple[Dict[int, str], Dict[int, Dict[str, bytes]]]:
    """同 _parse_zip，另外把各页真正引用到的图片字节取出来。

    → ({页 idx: md}, {页 idx: {ZIP 内路径: 字节}})
    只取 md 里**确实被引用**的图片：解析成功的表云端也会附一张裁剪图，
    正文已有表格 HTML，那张图就是重复内容，不必落盘。
    """
    md_by_idx = _parse_zip(zip_bytes, expected_pages=expected_pages)
    wanted = {ref for md in md_by_idx.values() for ref in MD_IMG_REF_RE.findall(md)}
    if not wanted:
        return md_by_idx, {}
    images: Dict[int, Dict[str, bytes]] = {}
    with zipfile.ZipFile(BytesIO(zip_bytes)) as zf:
        by_name = {n.replace("\\", "/"): n for n in zf.namelist()}
        blobs = {}
        for ref in sorted(wanted):
            name = by_name.get(ref)
            if name is None:
                continue
            try:
                blobs[ref] = zf.read(name)
            except Exception as e:  # 压缩包损坏/加密：缺图不是致命，引用由导出层兜底
                logger.warning("MinerU 图片 %s 读取失败: %s", ref, e)
    if not blobs:
        return md_by_idx, {}
    for idx, md in md_by_idx.items():
        refs = {ref: blobs[ref] for ref in MD_IMG_REF_RE.findall(md) if ref in blobs}
        if refs:
            images[idx] = refs
    return md_by_idx, images


# 图片魔数：落盘前先认一遍。云端若给了坏图（或把非图片当图片引用），坏文件会被
# MD 引用、外部转换器也会失败。坏图直接不落盘：引用因「文件不存在」在导出层
# 被删掉，书照常交付。
_IMG_MAGIC = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"BM")


def _looks_like_image(blob: bytes) -> bool:
    if blob.startswith(_IMG_MAGIC):
        return True
    return blob[:4] == b"RIFF" and blob[8:12] == b"WEBP"


def _store_images(assets_dir: str, images: Dict[int, Dict[str, bytes]]) -> int:
    """把图片按内容哈希名落到 <assets_dir>/images/ 下（同名=同内容，重复写直接跳过）。

    文件名就是内容 sha256（云端给的），所以这里天然幂等、可并发、不会互相覆盖。
    """
    if not images:
        return 0
    out_dir = Path(assets_dir) / "images"
    out_dir.mkdir(parents=True, exist_ok=True)
    written = 0
    skipped = 0
    for refs in images.values():
        for ref, blob in refs.items():
            if not _looks_like_image(blob):
                skipped += 1
                continue
            target = out_dir / Path(ref).name
            if target.is_file() and target.stat().st_size == len(blob):
                continue
            tmp = target.with_suffix(target.suffix + ".part")
            tmp.write_bytes(blob)
            os.replace(tmp, target)
            written += 1
    if skipped:
        logger.warning("MinerU 返回 %d 张图片内容不是图片，已丢弃（引用在导出层删掉）", skipped)
    return written


# MinerU API 免费档偶发把水印横幅（"...... MinerU · API ......"）注入正文
_WATERMARK_RE = re.compile(r"^[.\s·]*MinerU\s*·\s*API[.\s·]*$", re.IGNORECASE)

# MinerU 正文里的自留标记（实测 2026-10-10 中内科学）：图片是**裸路径**（不是
# markdown 的 ![](x) 语法，R3 的死链规则清不掉），表格标记是它在 content_list
# 里的占位串。两者原样透传都会变成正文里的乱码行，必须在入库前清掉。
# 正则与清洗层共用一份（core.text_utils 单点定义）：字符类限定为路径安全字符，
# 实测路径与 `<table>`/中文标点**粘连**，用排除式字符类会连表格标签一起吞掉。


def _strip_mineru_marks(text: str) -> str:
    """清掉 MinerU 自留的图片路径与表格/图占位标记（幂等）。

    自有图片引用（`![](images/<sha256>.<ext>)`）保留——清洗层共用 text_utils 的实现，
    两处口径必须一致，否则入库清一次、出库再清一次，图片引用总有一处会被擦掉。
    """
    return strip_cloud_marks(text)


def _blocks_to_md(blocks: List[dict]) -> str:
    parts = []
    for b in blocks:
        md = _render_block(b)
        if md:
            parts.append(md)
    joined = "\n\n".join(parts).strip()
    lines = [ln for ln in joined.splitlines() if not _WATERMARK_RE.match(ln.strip())]
    # 图片裸路径/表格占位标记在入库前清掉——它们对读者零信息量，
    # 却会在正文里变成一堆乱码行（R3 的 markdown 死链规则清不掉裸路径）。
    return _strip_mineru_marks("\n".join(lines).strip())


def _build_chunk_pdf(pdf_path: str, page_nums: List[int]) -> str:
    """用 fitz 只导出需 OCR 的页为临时 PDF（文本层页不传，省云端额度）。"""
    import fitz
    sel = [p - 1 for p in page_nums]  # 1 基 → fitz 0 基
    doc = fitz.open(pdf_path)
    fd, tmp_path = tempfile.mkstemp(suffix=".pdf", prefix="mineru_chunk_")
    os.close(fd)
    try:
        os.remove(tmp_path)  # 让 fitz 自建（save 到已存在空文件可能被拒）
    except OSError:
        pass
    try:
        doc.select(sel)
        try:
            doc.save(tmp_path, garbage=3, deflate=True, overwrite=True)
        except TypeError:
            doc.save(tmp_path, garbage=3, deflate=True)
    finally:
        doc.close()
    return tmp_path


def _safe_remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _file_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _chunk_ranges(page_nums: List[int], chunk_size: int):
    for i in range(0, len(page_nums), chunk_size):
        yield page_nums[i:i + chunk_size]


class _ProgressFile:
    """上传用的文件包装：requests 每读一块就按时间打一条心跳。

    上传阶段原先只有「完成」一行日志（2026-11-25 13:27 实况：两块传完后
    12 分钟零输出，看不出是在传、在等还是已经死掉，最后只能人工杀进程并重传整本）。
    requests 对文件对象会反复调用 read()，在这里打点最贴近真实进度；
    实现 __len__ 让 requests 照常算出 Content-Length，不改变上传语义。
    """

    def __init__(self, fh, size: int, label: str, every_sec: float = 30.0,
                 tag: str = "MinerU 上传中"):
        self._fh = fh
        self._size = max(1, int(size))
        self._label = label
        self._tag = tag
        self._every = every_sec
        self._sent = 0
        self._t0 = time.time()
        self._last = self._t0

    def read(self, n: int = -1):
        data = self._fh.read(n)
        if data:
            self._sent += len(data)
            now = time.time()
            if now - self._last >= self._every or self._sent >= self._size:
                self._last = now
                elapsed = max(0.01, now - self._t0)
                logger.info("%s %s: %.0f%%（%.1f/%.1fMB，%.0fs，%.1fMB/s）",
                            self._tag, self._label, self._sent * 100.0 / self._size,
                            self._sent / 1048576, self._size / 1048576,
                            elapsed, (self._sent / 1048576) / elapsed)
        return data

    def __len__(self):
        return self._size

    def __iter__(self):
        # 真文件对象本身可迭代；requests 用 hasattr(__iter__) 判定「流式 body」，
        # 少了它会走表单分支、丢失 Content-Length。实际传输仍走 read()。
        return iter(self._fh)

    def seek(self, *args):
        return self._fh.seek(*args)

    def tell(self):
        return self._fh.tell()


# 云端把任务标 failed，但报错本身提示"稍后重试"的措辞 → 瞬时故障，重试即可。
# 实测（2026-08-23/24）云端抖动时返回 "parsing failed, please try again later"，
# 当时代码把 task_failed 一律视为不可重试，整个块被弃、退化成 paddle 逐页慢爬。
_TRANSIENT_FAILURE_MARKERS = (
    "try again later", "try later", "please retry", "temporar",
    "transient", "internal error", "busy",
)


def _is_transient_task_failure(e: MinerUApiError) -> bool:
    msg = str(e).lower()
    return any(m in msg for m in _TRANSIENT_FAILURE_MARKERS)


class ThreadLocalSinkMixin:
    """submission_sink 按线程隔离，避免共享引擎实例跨书注入串 file_id。

    兼容直接赋值与 set_submission_sink；注入与 ocr_document 在同一线程内执行。
    """

    @property
    def _sink_local(self):
        local = self.__dict__.get("_sink_local_obj")
        if local is None:
            # 首次访问可能并发：setdefault 原子返回同一个 threading.local，
            # 避免两线程各建一份、后建者覆盖前者导致已注入的 sink 丢失。
            local = self.__dict__.setdefault("_sink_local_obj", threading.local())
        return local

    @property
    def submission_sink(self):
        return getattr(self._sink_local, "sink", None)

    @submission_sink.setter
    def submission_sink(self, value):
        self._sink_local.sink = value


class MinerUClient(ThreadLocalSinkMixin):
    """MinerU 云 API 客户端。线程安全由外层（engine 单 worker）保证。"""

    def __init__(self, api_key: str = "", base_url: str = DEFAULT_BASE_URL,
                 model_version: str = "vlm", chunk_pages: int = DEFAULT_CHUNK_PAGES,
                 poll_interval: float = 2.0, poll_max_interval: float = 10.0,
                 task_timeout: float = TASK_TIMEOUT_SEC,
                 pending_abort_sec: float = PENDING_ABORT_SEC,
                 request_timeout: Tuple[float, float] = (10, 60),
                 max_concurrent: int = 2, cancel_check=None,
                 api_keys: Optional[List[str]] = None,
                 account: str = "mineru-main",
                 max_inflight: int = 1):
        # ── Key 池（2026-11-25）──
        # 优先级：显式 api_keys > MINERU_API_KEYS（逗号分隔） > MINERU_API_KEY（单把，兼容旧配置）。
        # Key 只进 .env，绝不进 git 跟踪文件。
        pool = [k.strip() for k in (api_keys or []) if k and k.strip()]
        if not pool:
            raw = os.getenv("MINERU_API_KEYS", "") or ""
            pool = [k.strip() for k in raw.split(",") if k.strip()]
        if not pool:
            single = (api_key or os.getenv("MINERU_API_KEY") or "").strip()
            pool = [single] if single else []
        self.api_keys: List[str] = pool
        self._key_index = 0
        # 本次进程内已判定不可用的 key（鉴权失败/额度耗尽）——不再回头用
        self._dead_keys: set = set()
        # 判死/切 key 会在多块并行上传时被多个线程同时触发（max_concurrent>=2），
        # 无锁会互相覆盖 _key_index，还会把别的线程刚换上的好 key 误判死
        self._key_lock = threading.RLock()
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.model_version = model_version or "vlm"
        self.chunk_pages = max(1, int(chunk_pages or DEFAULT_CHUNK_PAGES))
        self.poll_interval = poll_interval
        self.poll_max_interval = poll_max_interval
        self.task_timeout = task_timeout
        # pending 阶段硬放弃阈值：<=0 表示退回旧行为（只告警、等满 task_timeout）。
        # 单独成参数是因为 pending 与 running 的成本完全不同——pending 是纯排队，
        # 不会因为多等而更快；running 才是真的在解析，该给足时间。
        self.pending_abort_sec = (
            float(pending_abort_sec) if pending_abort_sec else 0.0)
        self.request_timeout = request_timeout
        # 块级并行度：>200 页的书切多块时，各块「上传+轮询」并行等待，
        # 不再串行叠加（单块失败语义不变，仍只记 errors 不中断）
        self.max_concurrent = max(1, int(max_concurrent or 1))
        # 账号级「在飞任务」上限（默认 1 = 严格串行）：同一账号任意时刻只有
        # 一个「上传→等结果→下载」在跑。它比 max_concurrent 更硬：后者只约束
        # 单个客户端实例内部的块并行，多本书各持一个实例时形同不存在。
        # 见 core/account_gate.py 顶部的事故说明。
        self.max_inflight = max(1, int(max_inflight or 1))
        # 账号键：同厂商同账号共用一把闸（不同 Key 池也按账号串行，因为额度
        # 与并发限制是账号级而非 Key 级）。
        self.account = str(account or "mineru-main")
        # 本次 parse_pdf 实际向上云端提交了几份文件（每块每重试各算 1 份）。
        # 计费按「文件份数」而非「页」，而 usage 按文档记一条——不单独数出来，
        # 多块的书会在额度显示里被少算（190 页切 2 块 = 2 份，账上只有 1）。
        self._submission_lock = threading.Lock()
        self._submission_local = threading.local()
        self.submissions_this_call = 0
        # 上次 parse_pdf 里「建任务请求发出」的次数（含没拿到 batch_id 的失败）。
        # 计费边界是请求已发出，不是拿到 batch_id——响应丢包/读超时同样会在云端
        # 建出任务并扣额度，上层据此判「已提交」，宁可少换一家也不重复上传。
        self.submit_attempts_this_call = 0
        # 上层账本回调：sink(record, heartbeat=False)。发请求**之前**就会回调一次，
        # 因此进程被杀也能留下「远端可能有任务」的记录（不依赖调用返回）。
        self.submission_sink = None
        # 用户「跳过/停止」探针（默认无）。轮询循环会调用它，让文档级的
        # 长阻塞调用也能被中断——否则只能等整本跑完。
        self._cancel_check = cancel_check
        self._session = build_retry_session()

    @property
    def available(self) -> bool:
        """还有可用的 key 吗（池里至少一把没被判死）。"""
        with self._key_lock:
            return any(i not in self._dead_keys for i in range(len(self.api_keys)))

    @property
    def api_key(self) -> str:
        """当前这把 key（保持旧接口不变，调用方无需改）。"""
        if not self.api_keys:
            return ""
        with self._key_lock:
            return self.api_keys[self._key_index % len(self.api_keys)]

    @property
    def key_fingerprint(self) -> str:
        """当前 key 的指纹（只露前缀，绝不打印完整 key）。"""
        k = self.api_key
        return (k[:8] + "…") if k else "(none)"

    def _rotate_key(self, reason: str) -> bool:
        """切到下一把可用 key。返回是否成功切换。

        ★只在 **key 级故障** 时调用（auth_error / quota_error）——
        服务端整体停摆（pending / timeout）换 key 没用，还白烧额度
        （11-24 夜实测：两把 key 同时 pending = 服务端停摆，不是 key 的问题）。
        池里没有别的可用 key 时返回 False，让上层按原逻辑失败/降级。
        """
        with self._key_lock:
            n = len(self.api_keys)
            if n <= 1:
                return False
            cur = self._key_index % n
            for step in range(1, n):
                idx = (cur + step) % n
                if idx in self._dead_keys:
                    continue
                self._key_index = idx
                logger.warning("MinerU 换 key：%s → %s（原因：%s）",
                               self._fingerprint_of(cur), self._fingerprint_of(idx), reason)
                return True
            return False

    @staticmethod
    def _fingerprint_key(key: str) -> str:
        """任意一把 key 的指纹（只露前缀，绝不打印完整 key）。"""
        return (key[:8] + "…") if key else "(none)"

    def _fingerprint_of(self, idx: int) -> str:
        if not self.api_keys:
            return "(none)"
        return self._fingerprint_key(self.api_keys[idx % len(self.api_keys)])

    def _mark_key_dead(self, reason: str, key: str | None = None) -> bool:
        """把实际失败的 key 判死（本次进程内不再用），并尝试切到下一把。

        key: 该次请求真正用的那把。并发下不能用「当前索引」猜，否则会把
             另一个线程刚换上的好 key 误判死；找不到时退回当前 key。
        返回: 判死后池里是否还有可用 key（False 时调用方应直接失败）。
        """
        with self._key_lock:
            if not self.api_keys:
                return False
            target = key if key in self.api_keys else self.api_key
            idx = self.api_keys.index(target)
            self._dead_keys.add(idx)
            logger.warning("MinerU key 判死：%s（原因：%s）", self._fingerprint_of(idx), reason)
            self._rotate_key(reason)
            return self.available

    # ---------- 主入口 ----------

    @property
    def submission_ids_this_call(self) -> List[str]:
        return getattr(self._submission_local, "ids", [])

    @submission_ids_this_call.setter
    def submission_ids_this_call(self, ids: List[str]) -> None:
        self._submission_local.ids = ids

    @property
    def submission_records_this_call(self) -> List[Dict]:
        """本次 parse_pdf 的逐次提交记录（含没拿到 batch_id 的尝试）。

        与 submission_ids 同源但更细：一条记录带页码，供上层落提交账本
        （重跑时按 ID 取回结果，而不是重传一遍）。
        """
        return getattr(self._submission_local, "records", [])

    @submission_records_this_call.setter
    def submission_records_this_call(self, records: List[Dict]) -> None:
        self._submission_local.records = records

    def _notify_submission(self, record: Dict, heartbeat: bool = False):
        """把提交记录/心跳交给上层，返回 sink 的预留结果（记账失败不影响识别）。

        sink 返回 dict 时是两阶段预留协议：`ok=False` 表示账本不可用，调用方
        不得发请求；`pages` 与整块不一致表示同家未决提交已覆盖部分页。
        旧式回调返回 None，保持原行为。
        """
        sink = self.submission_sink
        if not callable(sink) or not record:
            return None
        try:
            return sink(record, heartbeat)
        except Exception as e:  # noqa: BLE001 — 旁路记账
            logger.warning("提交账本回调失败（不影响识别）: %s", e)
            return None

    def _begin_submission(self, chunk: List[int]):
        """登记一次「建任务请求即将发出」，返回 ``(rec, gate)``。

        必须在发请求**之前**调用：响应丢包时云端任务已经建出来并扣了额度，
        本地却拿不到 batch_id——先落记录，上层才知道该去远端取，而不是再传一次。
        gate 是账本 sink 的返回：阻断（ok=False / pages 与整块不一致）时
        rec 不进 records——该块根本没提交，写一条 unknown 只会永久抑制同家页。
        """
        rec = {
            "engine": "mineru",
            "submission_id": None,
            "pages": list(chunk),
            "submitted_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "error_type": None,
        }
        gate = self._notify_submission(rec)
        blocked = (isinstance(gate, dict)
                   and (not gate.get("ok", True)
                        or len(gate.get("pages") or ()) != len(chunk)))
        if blocked:
            return rec, gate
        with self._submission_lock:
            self.submit_attempts_this_call += 1
            records = self.submission_records_this_call
            records.append(rec)
            # 多块并行时各线程的 thread-local 指向同一个 list（与 ids 同款）
            self.submission_records_this_call = records
        return rec, None

    def _abandon_submission(self, rec: Dict) -> None:
        """整块放弃：把本次刚预留的页收口为 lost（块不会上传）。"""
        payload = dict(rec)
        payload["abandon"] = True
        self._notify_submission(payload)

    def parse_pdf(self, pdf_path: str, page_nums: List[int],
                  assets_dir: str | None = None) -> Tuple[Dict[int, str], Dict[int, str]]:
        """整 PDF 文档级 OCR。

        page_nums: 需要 OCR 的 1 基页码列表（文本层页不要传，省额度）。
        返回 (pages: {原页码: md}, errors: {原页码: 错误信息})。
        单块失败记录进 errors 不中断，调用方对失败页逐页兜底。

        errors 的值一律是 `"<error_type>: <消息>"`，且 error_type 取自
        MinerUApiError.error_type（不靠从消息里猜）——适配器据此判断
        quota_error / auth_error 等永久性错误。message 本身可能含冒号
        （如 "上传失败 HTTP 429: rate limited"），故必须靠前缀而非 split。
        """
        if not self.available:
            raise MinerUApiError("MinerU API key 未配置", "missing_api_key")
        self.submission_ids_this_call = []
        # 与 submission_ids 同点复位：必须早于任何可能抛错的分支，
        # 否则上一次调用的尝试数会漏进这一次（适配器读它判「已提交」）
        self.submit_attempts_this_call = 0
        self.submission_records_this_call = []
        if not page_nums:
            return {}, {}
        with self._submission_lock:
            self.submissions_this_call = 0
        pages: Dict[int, str] = {}
        errors: Dict[int, str] = {}
        chunks = list(_chunk_ranges(sorted(page_nums), self.chunk_pages))

        def _merge(chunk: List[int], got, exc: Exception | None) -> None:
            """主线程合并单块结果：块失败只记 errors，不影响其他块。"""
            if exc is None:
                pages.update(got)
                return
            # 二分重切的部分成功：先保住已成功的页，只给真正失败的页记 error
            partial = dict(getattr(exc, "pages", None) or {})
            if partial:
                pages.update(partial)
            if isinstance(exc, MinerUApiError):
                logger.warning("MinerU 块失败 %s: %s", chunk, exc)
                etype = exc.error_type or "unknown"
                for pn in chunk:
                    if pn not in partial:
                        errors[pn] = f"{etype}: {exc}"
            else:
                logger.error("MinerU 块异常 %s: %s", chunk, exc,
                             exc_info=(type(exc), exc, exc.__traceback__))
                for pn in chunk:
                    if pn not in partial:
                        errors[pn] = f"internal_error: {exc}"

        if len(chunks) <= 1:
            for chunk in chunks:
                try:
                    _merge(chunk, self._extract_chunk(pdf_path, chunk, assets_dir), None)
                except Exception as e:
                    _merge(chunk, None, e)
            return pages, errors

        # 块并行度同时受账号在飞上限约束：容量 1 时这里就是 1（多块串行），
        # 线程池只是承载「一块等结果时不占用调用线程」的壳，不再制造并发。
        workers = min(self.max_concurrent, self.max_inflight, len(chunks))
        if workers <= 1:
            logger.info("MinerU 多块串行: %d 块（同一账号同时 %d 个任务在飞）",
                        len(chunks), self.max_inflight)
        else:
            logger.info("MinerU 多块并行: %d 块 × 并发 %d", len(chunks), workers)

        submission_ids = self.submission_ids_this_call
        submission_records = self.submission_records_this_call

        def _run(chunk: List[int]):
            self.submission_ids_this_call = submission_ids
            self.submission_records_this_call = submission_records
            try:
                return chunk, self._extract_chunk(pdf_path, chunk, assets_dir), None
            except Exception as e:
                return chunk, None, e

        # requests.Session 发送线程安全；_build_chunk_pdf 各自独立临时文件；
        # 结果统一由主线程合并，worker 之间无共享写。
        # 用 as_completed 而非 pool.map：map 按**输入顺序**产出，快块的结果
        # 要等最慢那块结束才并进来——多块并行省时间的效果会被慢块吃掉，
        # 表现上就是"整本卡住没有任何动静"。
        with ThreadPoolExecutor(max_workers=workers,
                                thread_name_prefix="mineru-chunk") as pool:
            for fut in as_completed([pool.submit(_run, c) for c in chunks]):
                chunk, got, exc = fut.result()
                _merge(chunk, got, exc)
        return pages, errors

    # ---------- 单块流程 ----------

    # 上传超时随体积放大。实测（2026-10-10 方剂学 160 页 / 354MB）二分出的两半
    # 各约 180MB，都在 ~5.4 分钟后报 ('Connection aborted.',
    # TimeoutError('The write operation timed out'))，整块被判死 → 160 页全退回
    # 本地逐页慢爬。固定写超时对慢链路上的大文件必然白传，故按「≥128KB/s」估、
    # 留 1.5 倍余量：下限 120s，上限 1800s。同时把实测速度打进日志（下次一眼定性）。
    _UPLOAD_MIN_TIMEOUT = 120.0
    _UPLOAD_MAX_TIMEOUT = 1800.0
    _UPLOAD_ASSUMED_BPS = 128 * 1024
    # 超过这个体积的块「上传失败」时直接二分重切，不原地再等一轮超时：
    # 体积是瓶颈时切半最有效，原地重试只是把同一段等待重走一遍。
    _SPLIT_ON_UPLOAD_FAIL_BYTES = 80 * 1024 * 1024

    def _upload_timeout(self, size: int) -> Tuple[float, float]:
        need = size / self._UPLOAD_ASSUMED_BPS * 1.5
        return (30.0, min(self._UPLOAD_MAX_TIMEOUT,
                          max(self._UPLOAD_MIN_TIMEOUT, need)))

    def _split_extract(self, pdf_path: str, chunk: List[int], why: str,
                       assets_dir: str | None = None) -> Dict[int, str]:
        """按页二分重切后分别解析：两侧各自 try，一边失败不连坐另一边。

        体积超限（200MB 硬上限）与「大块上传失败」都走这里。内层若已拿到部分
        成功页要一并保住——嵌套二分时不然会一级级丢：外层只看到异常，
        看不到内层的 pages。全部子块失败则原样上抛（由 parse_pdf 记 errors）。
        """
        mid = len(chunk) // 2
        logger.warning("MinerU 块 %d-%d %s，按页二分重切", chunk[0], chunk[-1], why)
        merged: Dict[int, str] = {}
        first_exc: Exception | None = None
        for half in (chunk[:mid], chunk[mid:]):
            try:
                merged.update(self._extract_chunk(pdf_path, half, assets_dir))
            except Exception as exc:  # noqa: BLE001 — 汇总后统一上抛
                merged.update(dict(getattr(exc, "pages", None) or {}))
                logger.error("MinerU 重切子块 %d-%d 失败: %s",
                             half[0], half[-1], exc)
                first_exc = first_exc or exc
        if first_exc is None:
            return merged
        if merged:
            raise ChunkPartialError(
                f"{first_exc}（另一半已成功，页码见 pages）",
                getattr(first_exc, "error_type", "unknown"), merged)
        raise first_exc

    def _extract_chunk(self, pdf_path: str, chunk: List[int],
                       assets_dir: str | None = None) -> Dict[int, str]:
        tmp_path = _build_chunk_pdf(pdf_path, chunk)
        try:
            # ── 单文件 200MB 上限：上传前本地拦一道 ──
            # 云端对超限文件是硬拒（task_failed: file size exceeds limit (200MB)），
            # 白跑一次上传往返不说，整本会被判死。实测 253MB/112 页的高清扫描书
            # 就是这么整本 0 成功的。所以导出后先量体积，超了就按页数二分重切。
            size = _file_size(tmp_path)
            if size > MAX_FILE_BYTES:
                if len(chunk) == 1:
                    # 单页就超限，二分也没用：明确报出来，交逐页本地链兜底
                    raise MinerUApiError(
                        f"单页 {chunk[0]} 导出后 {size / 1048576:.0f}MB 超过 MinerU "
                        "单文件 200MB 上限，该页无法走云端解析", "bad_request")
                return self._split_extract(
                    pdf_path, chunk,
                    f"导出 {size / 1048576:.0f}MB 超过单文件 200MB 上限", assets_dir)

            name = f"{Path(pdf_path).stem}_{chunk[0]}-{chunk[-1]}.pdf"
            data_id = hashlib.sha1(name.encode("utf-8")).hexdigest()[:16]
            last_err = None
            label = f"块 {chunk[0]}-{chunk[-1]}（{len(chunk)} 页）"
            # 账本预留按「块」而不是按「内层重试」：同一个 attempt key 贯穿
            # 三次重试，失败续报不会把自己的预写行当成别的提交挡住。
            rec, gate = self._begin_submission(chunk)
            # 账本门禁：写不进去／同家未决页覆盖本块 → 一个字节都不上传。
            # 整块跳过（不把块切成子集）：块页序是恢复映射的依据。
            if gate is not None and not gate.get("ok", True):
                raise MinerUApiError(
                    "提交账本不可用，未向云端提交", "ledger_error")
            if gate is not None and len(gate.get("pages") or ()) != len(chunk):
                if gate.get("pages"):
                    self._abandon_submission(rec)
                raise MinerUApiError(
                    "submission_pending: 同家未决提交已覆盖该块，"
                    "跳过重复提交", "submission_pending")
            for attempt in range(3):
                retry_delay = 0.0
                # ★账号闸门：提交 → 轮询 → 下载 全程占位。
                # 「在飞」的定义就是这三步，只包提交（或只包上传）都会退化回
                # 「上一个还没返回就传下一个」——正是 2026-11-26 那批全灭的形态。
                # 退避 sleep 放在闸门外：等 2/4/6 秒不该把别的书一起堵住。
                with hold_account("mineru", self.account, self.max_inflight,
                                  label=label):
                    try:
                        return self._submit_and_fetch(
                            rec, chunk, name, data_id, tmp_path, assets_dir)
                    except MinerUApiError as e:
                        last_err = e
                        # 账本要能区分「有任务 ID 的失败」（可回取/已是终态）与
                        # 「请求已发出但没拿到 ID」（远端可能有任务，本地无从回取）
                        rec["error_type"] = e.error_type
                        self._notify_submission(rec)
                        if e.error_type in ("auth_error", "missing_api_key",
                                            "bad_request", "invalid_response",
                                            "task_not_found", "cancelled",
                                            "ledger_error", "submission_pending"):
                            raise  # 永久性错误/用户中断，重试无意义
                        if e.error_type == "task_failed" and not _is_transient_task_failure(e):
                            raise  # 云端确定性失败（如文件损坏），重试无意义
                        if e.error_type == "timeout":
                            # 已经把 task_timeout(默认 1200s)整段等完了，再重试
                            # 就是把单块最坏耗时×3 ≈ 60 分钟，且期间零进度输出。
                            # 云端要么在处理要么卡死，赌一把的代价远大于收益。
                            raise
                        if (e.error_type == "network_error" and len(chunk) > 1
                                and size > self._SPLIT_ON_UPLOAD_FAIL_BYTES):
                            # 大块上传被掐断/写超时：原地再等一轮同体积超时没意义。
                            # 切半把单次传输时长砍半（2026-10-10 方剂学实测：两半各
                            # ~180MB 各等 ~5.4 分钟后整块判死，160 页全退逐页慢爬）
                            # 本块预留作废：两半会各自重新预留覆盖同样的页。
                            self._abandon_submission(rec)
                            return self._split_extract(
                                pdf_path, chunk, "上传失败（链路中断/写超时）")
                        # 瞬时故障（云端抖动/"try again later"/429/5xx…）：
                        # 带退避重试（2s/4s/6s），别一次就把整块丢给逐页兜底
                        retry_delay = 2 * (attempt + 1)
                if retry_delay:
                    time.sleep(retry_delay)
            raise last_err
        finally:
            _safe_remove(tmp_path)

    def _submit_and_fetch(self, rec: Dict, chunk: List[int], name: str,
                          data_id: str, tmp_path: str,
                          assets_dir: str | None) -> Dict[int, str]:
        """一次完整的「建任务 → 上传 → 轮询 → 下载 → 解析」往返。

        必须在账号闸门内调用：这个函数的生命周期就是「一个云端任务在飞」。
        任何一步失败都抛 MinerUApiError，重试/重切/中止由调用方决定。
        """
        batch_id, upload_url, submit_key = self._request_upload_urls(name, data_id)
        rec["submission_id"] = batch_id
        # 提交即占用 1 份额度（含重试），记账要用这个数
        with self._submission_lock:
            self.submissions_this_call += 1
            self.submission_ids_this_call.append(batch_id)
        self._notify_submission(rec)
        self._upload_file(upload_url, tmp_path)
        # 轮询必须钉在提交用的 key 上：池里可能是不同账号，换 key 后查不到这个
        # batch（实测 code=-60012），结果永远等不到。
        result = self._poll_batch(batch_id, rec, owner_key=submit_key)
        zip_bytes = self._download_zip(result["full_zip_url"])
        md_by_idx, images_by_idx = _parse_zip_with_images(
            zip_bytes, expected_pages=len(chunk))
        # 图片落盘到共享资产库 output/assets/images/（文件名=内容哈希，
        # 所有书共用一份、天然去重）：页面 md 里留 `![](images/<sha>.jpg)`
        # 引用，导出层（md 同级 images/、epub OEBPS/Images/）从这里取文件。
        # 已存在同名文件（内容哈希名）直接跳过，重跑/续跑不会重复写。
        if assets_dir:
            n = _store_images(assets_dir, images_by_idx)
            if n:
                logger.info("MinerU 图片落盘 %d 张 → %s", n, assets_dir)
        # 契约：0 基页 idx = 块内顺序。越界说明返回的页基准与
        # 约定不符（1 基 / 块外页），照着映射会**整体错位一页**，
        # 而且每页都有内容、质量门过得去 → 静默产出错书。
        out_of_range = [k for k in md_by_idx if not 0 <= k < len(chunk)]
        if out_of_range:
            raise MinerUApiError(
                f"content_list 页码越界 {sorted(out_of_range)[:5]}"
                f"（块内共 {len(chunk)} 页），疑似 1 基或页基准不符",
                "invalid_response")
        # 0 基页 idx（块内顺序）→ 原页码
        return {pn: (md_by_idx.get(i) or "") for i, pn in enumerate(chunk)}

    def _resolve_batch_key(self, batch_id: str) -> str:
        """找出 batch 的归属 key（重启恢复用）。

        任务属于创建它的账号，池里可能混着不同账号的 key：拿错 key 查只会得到
        `HTTP 200 + code=-60012`。这里逐个只读探一次，探不到不算 key 坏
        （不判死），全部探不到才报 task_not_found。
        """
        url = f"{self.base_url}/api/v4/extract-results/batch/{batch_id}"
        with self._key_lock:
            keys = [self.api_keys[i] for i in range(len(self.api_keys))
                    if i not in self._dead_keys]
        last_err = "key 池为空"
        for key in keys:
            headers = {"Authorization": f"Bearer {key}"}
            try:
                resp = self._session.get(url, headers=headers,
                                         timeout=self.request_timeout,
                                         proxies={"http": None, "https": None})
            except Exception as e:  # noqa: BLE001 — 探测失败换下一把
                last_err = f"{type(e).__name__}: {e}"
                continue
            if resp.status_code >= 300:
                last_err = f"HTTP {resp.status_code}"
                continue
            try:
                data = resp.json()
            except Exception:
                data = {}
            code = _coerce_code(data)
            if code is not None and code != 0:
                last_err = f"code={code}: {data.get('msg') or ''}"
                continue
            if (data.get("data") or {}).get("extract_result"):
                logger.info("MinerU 恢复取回: batch %s 归属 key %s",
                            batch_id, self._fingerprint_key(key))
                return key
            last_err = "响应里没有 extract_result"
        raise MinerUApiError(
            f"没有任何可用 key 能看到 batch {batch_id}"
            f"（可能已过期或不属于本机账号）: {last_err}", "task_not_found")

    def fetch_submission(self, batch_id: str, page_nums: List[int],
                         assets_dir: str | None = None) -> Dict[int, str]:
        """取回**已提交**批次的页面（重启恢复用：不重新上传、不新增计费）。

        page_nums 必须是当初提交时的块内页序：云端 ZIP 里的 0 基页 idx 是块内
        顺序，页序一变整块就会错位一页（每页都有内容、质检还过得去 → 静默错书）。
        """
        chunk = list(page_nums)
        if not chunk:
            return {}
        owner_key = self._resolve_batch_key(batch_id)
        result = self._poll_batch(batch_id, timeout_sec=RECOVERY_POLL_TIMEOUT_SEC,
                                  owner_key=owner_key)
        zip_bytes = self._download_zip(result["full_zip_url"])
        md_by_idx, images_by_idx = _parse_zip_with_images(
            zip_bytes, expected_pages=len(chunk))
        if assets_dir:
            n = _store_images(assets_dir, images_by_idx)
            if n:
                logger.info("MinerU 恢复取图 %d 张 → %s", n, assets_dir)
        out_of_range = [k for k in md_by_idx if not 0 <= k < len(chunk)]
        if out_of_range:
            raise MinerUApiError(
                f"content_list 页码越界 {sorted(out_of_range)[:5]}"
                f"（块内共 {len(chunk)} 页），疑似 1 基或页基准不符",
                "invalid_response")
        return {pn: (md_by_idx.get(i) or "") for i, pn in enumerate(chunk)}

    def _request_upload_urls(self, name: str, data_id: str) -> Tuple[str, str, str]:
        """建任务并返回 `(batch_id, 上传链接, 实际建任务的 key)`。

        第三个返回值不能省：换 key 重试后，调用方必须知道 batch 归哪把 key，
        否则轮询会用别的账号去查（不同账号的池子实测回 `code=-60012`）。
        """
        url = f"{self.base_url}/api/v4/file-urls/batch"
        key = self.api_key
        headers = {"Authorization": f"Bearer {key}",
                   "Content-Type": "application/json"}
        payload = {"files": [{"name": name, "data_id": data_id}],
                   "model_version": self.model_version}
        try:
            resp = self._session.post(url, json=payload, headers=headers,
                                      timeout=self.request_timeout,
                                      proxies={"http": None, "https": None})
        except Exception as e:
            raise MinerUApiError(
                str(e), classify_llm_error(exception=e, has_api_key=self.available,
                                           code_prefix="mineru")["error_type"])
        if resp.status_code >= 300:
            err = classify_llm_error(resp.status_code, resp.text,
                                     has_api_key=self.available, code_prefix="mineru")
            # 鉴权失败 / 额度耗尽 = key 级故障 → 先把这把判死，再换下一把重试。
            # 必须判死：否则池里的坏 key 会被反复轮回来，递归到栈溢出
            # （2026-11-25 复现：2 把 key 持续 401 → 近千次请求后 RecursionError）。
            if (err["error_type"] in _KEY_LEVEL_ERRORS
                    and self._mark_key_dead(err["error_type"], key)):
                return self._request_upload_urls(name, data_id)
            raise MinerUApiError(err["error"], err["error_type"], err["error_code"])
        try:
            data = resp.json()
        except Exception:
            data = {}
        code = _coerce_code(data)
        if code is not None and code != 0:
            raise MinerUApiError(
                f"MinerU 建任务失败 code={code}（key {self._fingerprint_key(key)}）: "
                f"{data.get('msg') or resp.text[:160]}", _code_error_type(code))
        d = data.get("data") or {}
        batch_id = d.get("batch_id")
        urls = d.get("file_urls") or []
        if not batch_id or not urls:
            raise MinerUApiError(f"响应缺少 batch_id/file_urls: {resp.text[:200]}",
                                 "invalid_response")
        return batch_id, urls[0], key

    def _upload_file(self, upload_url: str, path: str):
        """PUT 到预签名链接（链接由 _request_upload_urls 现开，隔离性差）。

        以**文件对象**流式发送：180MB 的块 `f.read()` 进内存在多块并行时会把
        内存峰值顶到几百 MB；requests 对可 seek 的文件对象仍能算出
        Content-Length，云端拿到的是同一份字节流。

        写超时/连接被掐**不在本函数里原地重试**：预签名链接大概率已作废，
        重试交给外层换新链接的循环（实测原地重试只是把同一段超时再等一遍，
        3 次重试烧掉 ~5 分钟后整块照样判死）。这里只负责把「多大、等了多久」
        如实写进错误与日志，下次一眼能定性是链路慢还是云端不收。
        """
        size = _file_size(path)
        timeout = self._upload_timeout(size)
        t0 = time.time()
        try:
            with open(path, "rb") as fh:
                # 包一层进度：上传中途卡住时也能从日志看出传到哪了，
                # 不必等到写超时（大块最长 1800s）才有唯一一行结果。
                body = _ProgressFile(fh, size, Path(path).name)
                resp = self._session.put(upload_url, data=body, timeout=timeout,
                                         proxies={"http": None, "https": None})
        except Exception as e:
            raise MinerUApiError(
                f"上传失败（{size / 1048576:.0f}MB，已等 {time.time() - t0:.0f}s，"
                f"写超时上限 {timeout[1]:.0f}s）: {e}",
                classify_llm_error(exception=e, code_prefix="mineru")["error_type"])
        if resp.status_code >= 300:
            err = classify_llm_error(resp.status_code, resp.text,
                                     has_api_key=self.available, code_prefix="mineru")
            raise MinerUApiError(
                f"上传失败 HTTP {resp.status_code}: {resp.text[:200]}",
                err["error_type"], err["error_code"])
        elapsed = max(0.01, time.time() - t0)
        logger.info("MinerU 上传完成 %s: %.0fMB / %.0fs（%.1fMB/s）",
                    Path(path).name, size / 1048576, elapsed,
                    (size / 1048576) / elapsed)

    def _poll_batch(self, batch_id: str, rec: Dict | None = None,
                    timeout_sec: float | None = None,
                    owner_key: str | None = None) -> Dict:
        """轮询批次结果。

        owner_key: 创建该 batch 的 key。给定时全程只用这一把——批次属于账号，
        换 key 只会查到 `code=-60012`，永远等不到结果（2026-12-01 实测）。
        """
        limit = float(timeout_sec or self.task_timeout)
        url = f"{self.base_url}/api/v4/extract-results/batch/{batch_id}"
        t0 = time.time()
        interval = self.poll_interval
        polls = 0
        last_note = t0
        pending_since = None
        pending_warned = False
        last_state = ""
        while time.time() - t0 < limit:
            # 有归属 key 就固定用它；没有（旧调用路径）才按当前索引取。
            # headers 必须每轮重算：换了 key 仍发旧 key 会一直 401。
            key = owner_key or self.api_key
            headers = {"Authorization": f"Bearer {key}"}
            # 文档级调用是一段无返回的长阻塞（正常几十秒~几十分钟），
            # 逐页循环里的跳过检查在这里够不着——不接进来，用户点「跳过/停止」
            # 后 GUI 会一直看着像卡死，直到这一本跑完才生效。
            if self._cancel_check is not None:
                try:
                    if self._cancel_check():
                        raise MinerUCancelled("用户请求跳过/停止，已中断云端解析",
                                              "cancelled")
                except MinerUCancelled:
                    raise
                except Exception:
                    pass  # 取消探针本身出错不该影响解析
            try:
                resp = self._session.get(url, headers=headers, timeout=self.request_timeout,
                                         proxies={"http": None, "https": None})
            except Exception as e:
                raise MinerUApiError(
                    str(e), classify_llm_error(exception=e, code_prefix="mineru")["error_type"])
            if resp.status_code == 429 or resp.status_code >= 500:
                time.sleep(interval)
                interval = min(interval * 1.5, self.poll_max_interval)
                continue
            if resp.status_code >= 300:
                err = classify_llm_error(resp.status_code, resp.text, code_prefix="mineru")
                # 鉴权失败 = key 级故障。有归属 key 时只判死它（让新任务避开），
                # 绝不换 key 继续查——换过去查到的是别人的账号，白等到超时。
                if err["error_type"] in _KEY_LEVEL_ERRORS:
                    if owner_key:
                        self._mark_key_dead(err["error_type"], key)
                        raise MinerUApiError(
                            f"{err['error']}（batch {batch_id} 归属 key "
                            f"{self._fingerprint_key(key)} 已判死，本进程取不回该批次；"
                            "续跑会先按 batch id 恢复取回）",
                            err["error_type"], err["error_code"])
                    if self._mark_key_dead(err["error_type"], key):
                        continue
                raise MinerUApiError(err["error"], err["error_type"], err["error_code"])
            try:
                data = resp.json()
            except Exception:
                data = {}
            # HTTP 200 也可能是业务错误：任务不属于本 key 时 MinerU 回
            # code=-60012 且 extract_result 为空，以前被当成 state=unknown 干等。
            code = _coerce_code(data)
            if code is not None and code != 0:
                hint = f"，key {self._fingerprint_key(key)}" if owner_key else ""
                raise MinerUApiError(
                    f"MinerU 轮询返回错误 code={code}{hint}（batch {batch_id}）: "
                    f"{data.get('msg') or ''}", _code_error_type(code))
            results = (data.get("data") or {}).get("extract_result") or []
            r = results[0] if results else {}
            state = (r.get("state") or "").lower()

            # 状态心跳 + 「疑似不被调度」告警（2026-11-25 两批静默 20 分钟复盘）。
            # 这两条都是纯观测：不改超时、不换 key、不影响重试语义。
            polls += 1
            if state:
                last_state = state
            now = time.time()
            if state == "pending":
                if pending_since is None:
                    pending_since = now
            else:
                pending_since = None
                pending_warned = False
            if now - last_note >= POLL_NOTE_SEC:
                last_note = now
                logger.info("MinerU 解析中 %s: state=%s 已等 %.1f 分钟（第 %d 次轮询）",
                            batch_id, state or "unknown", (now - t0) / 60.0, polls)
                # 同频心跳到提交账本：证明「本地还在盯这个任务」，
                # 别的进程/线程据此不抢租约、不重复轮询（进程被杀后租约自然过期）
                self._notify_submission(rec, heartbeat=True)
            if (pending_since is not None and not pending_warned
                    and now - pending_since >= PENDING_WARN_SEC):
                pending_warned = True
                logger.warning(
                    "MinerU 连续 pending %.0f 分钟未进入 running（batch %s）："
                    "疑似该 Key/账号不被调度（坑点 67① —— 认证通过但任务不排，"
                    "不是 auth/quota 故障，池轮换不会触发）",
                    (now - pending_since) / 60.0, batch_id)
            # pending 硬放弃：排队不会因为多等而变快，继续等只是把整条流水线
            # 钉在同步阻塞上（2026-11-25 两批 pending 12+ 分钟后进程消失）。
            if (self.pending_abort_sec > 0 and pending_since is not None
                    and now - pending_since >= self.pending_abort_sec):
                raise MinerUApiError(
                    f"连续 pending {int(now - pending_since)}s 未进入 running"
                    f"（上限 {int(self.pending_abort_sec)}s，batch {batch_id}）："
                    "该 Key/账号未被调度，放弃本次云端解析交本地/其他云端引擎",
                    "timeout")

            if state == "done":
                full_url = r.get("full_zip_url")
                if not full_url:
                    raise MinerUApiError("任务完成但缺少 full_zip_url", "invalid_response")
                return {"full_zip_url": full_url}
            if state == "failed":
                _raw = r.get("err_msg") or "unknown"
                # 轮询期额度耗尽/鉴权失效不能塌缩成 task_failed：上层据此
                # 不冷却、不换 Key，会一直拿同一个坏账号打下一本。
                raise MinerUApiError(f"MinerU 任务失败: {_raw}",
                                     classify_task_failure(_raw))
            time.sleep(interval)
            interval = min(interval * 1.5, self.poll_max_interval)
        raise MinerUApiError(
            f"MinerU 任务轮询超时（{int(limit)}s，batch {batch_id}，"
            f"最后 state={last_state or 'unknown'}）", "timeout")

    def _download_zip(self, url: str) -> bytes:
        last_err = None
        for attempt in range(3):
            try:
                resp = self._session.get(url, timeout=(10, 300),
                                         proxies={"http": None, "https": None})
                if resp.status_code < 300 and resp.content:
                    return resp.content
                last_err = MinerUApiError(
                    f"下载失败 HTTP {resp.status_code}", _status_error_type(resp.status_code))
            except Exception as e:
                last_err = MinerUApiError(
                    str(e), classify_llm_error(exception=e, code_prefix="mineru")["error_type"])
            time.sleep(2 * (attempt + 1))
        raise last_err
