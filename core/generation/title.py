"""书名归一：把「下载来的脏文件名」收拾成能印上封面与书库的书名。

三层来源，优先级从高到低：
1. **LLM 书名**——结构恢复 ④ 阶段本来就被要求输出 `book_title`（此前被丢弃），
   零额外调用；但必须过合理性校验，坏标题一律不采信。
2. **规则清洗**——去下载站/文件格式/编号/副本序号/ISBN/URL 等噪音。
3. **原始文件名**——清洗后为空时兜底，绝不出空书名。

边界：只影响「书内显示的书名」（EPUB dc:title、封面、md/txt 兜底标题、报告），
**不影响输出文件名**——文件归属、去重与缓存靠源文件名（core/output_identity.py），
改名会让同一本书被当成新书。

典型输入 → 输出：
    ``生理学（第9版）人卫十四五 王庭槐(z-lib.org)`` → ``生理学（第9版）人卫十四五 王庭槐``
    ``【高清扫描版】百年孤独 (1)``                  → ``百年孤独``
    ``9787117312345_内科学_第9版_扫描版``           → ``内科学 第9版``
    ``www.xxx.com_围城_免费下载``                   → ``围城``
"""

from __future__ import annotations

import re
import unicodedata


def split_title_author(title: str) -> tuple[str, str]:
    """拆书名/作者：文件名常是「书名,作者」或「书名（第X版）人卫十四五 作者」。

    作者口径沿用旧行为——只认最后一个逗号后的短片段（≤20 字），
    其余情况整串当书名。原定义在 core/epub_generator.py，2026-12-10 迁到
    书名模块：消费者是本文件与 EPUB 元数据（后者随 EPUB 一起删除）。
    """
    if "," in title:
        head, tail = title.rsplit(",", 1)
        if len(tail.strip()) <= 20 and tail.strip():
            return head.strip(), tail.strip()
    return title, ""

# 下载站/资源站裸词（做单词边界，避免误伤正文词）
_SITE_TOKENS = (
    "z-lib", "zlibrary", "z-library", "1lib", "libgen", "annas-archive",
    "annasarchive", "sobooks", "pdfdrive", "jb51", "csdn", "book118",
    "xiaoshuo", "pan.baidu", "aliyundrive", "lanzou", "weiyun",
)
# 文件格式/介质词：只在这些词独立出现时删
_FORMAT_TOKENS = (
    "pdf", "epub", "mobi", "azw3", "azw", "djvu", "chm", "doc", "docx",
    "txt", "ebook", "kindle", "ocr", "zip", "rar", "7z", "scan",
)
# 中文噪音词：必须被分隔符（空格/下划线/破折号/标点）隔开才算，避免吃正文
_CJK_NOISE = (
    "电子书", "免费下载", "高速下载", "下载", "扫描版", "扫描件", "高清版",
    "清晰版", "文字版", "文字可复制", "可复制", "无水印", "完整版", "全本",
    "压缩包", "已压缩", "解压密码", "影印版", "复制版",
)
# 副本/重复下载标记
_COPY_TAIL = ("副本", "copy", "book")

_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?[A-Za-z0-9\-]+"
    r"\.(?:com|net|org|cn|io|me|cc|info|top|xyz|tw|hk|jp)"
    r"(?:/[^\s]*)?", re.IGNORECASE)
_ISBN_RE = re.compile(r"(?<!\d)(?:97[89]\d{10}|\d{13}|\d{9}[\dXx])(?!\d)")
_LEAD_INDEX_RE = re.compile(r"^\s*[\[\(【]?\d{1,4}[\]\)】]?\s*[.、\-_·:：]\s*")
_TRAIL_COPY_RE = re.compile(
    r"\s*[\(\（\[【](?:\d{1,2}|" + "|".join(_COPY_TAIL) + r")[\)\）\]】]\s*$",
    re.IGNORECASE)
_BRACKET_RE = re.compile(r"[\(\（\[【]([^\(\)（）\[\]【】]{1,24})[\)\）\]】]")
_EDGE_JUNK_RE = re.compile(r"^[\s\-–—__·、,，;；:：|.]+|[\s\-–—__·、,，;；:：|.]+$")


def _latin_alt(tokens: tuple[str, ...]) -> str:
    return r"(?<![A-Za-z0-9])(?:" + "|".join(re.escape(t) for t in tokens) + \
           r")(?![A-Za-z0-9])"


_SITE_RE = re.compile(_latin_alt(_SITE_TOKENS), re.IGNORECASE)
_FORMAT_RE = re.compile(_latin_alt(_FORMAT_TOKENS), re.IGNORECASE)
_CJK_NOISE_RE = re.compile(
    r"(?:^|(?<=[\s\-_·、,，;；:：|]))(?:"
    + "|".join(_CJK_NOISE) + r")(?=$|[\s\-_·、,，;；:：|])")


def _is_noise_fragment(inner: str, at_end: bool) -> bool:
    """括号内容是不是纯噪音（站点/格式/中文噪音/URL/ISBN/尾部副本号）。"""
    s = inner.strip()
    if not s:
        return True
    if re.fullmatch(r"\d{1,2}", s):
        return at_end  # 「书 (1)」是重复下载；「卷（2）」不是
    if _URL_RE.search(s) or _ISBN_RE.search(s):
        return True
    if _SITE_RE.search(s) or _FORMAT_RE.search(s):
        return True
    return any(tok in s for tok in _CJK_NOISE)


def strip_noise(text: str) -> str:
    """去下载站/格式/编号噪音，保留版本卷次等信息（如「（第9版）」）。"""
    s = unicodedata.normalize("NFC", text or "")
    s = s.replace("_", " ").replace("\u3000", " ")
    s = _URL_RE.sub(" ", s)
    s = _ISBN_RE.sub(" ", s)

    def _bracket(m: re.Match) -> str:
        return " " if _is_noise_fragment(m.group(1), m.end() >= len(m.string) - 1) else m.group(0)

    for _ in range(3):  # 删掉外层后可能露出新的噪音括号
        new = _BRACKET_RE.sub(_bracket, s)
        if new == s:
            break
        s = new
    s = _SITE_RE.sub(" ", s)
    s = _FORMAT_RE.sub(" ", s)
    s = _CJK_NOISE_RE.sub(" ", s)
    s = _TRAIL_COPY_RE.sub("", s)
    s = _LEAD_INDEX_RE.sub("", s)
    s = re.sub(r"\s+", " ", s)
    return _EDGE_JUNK_RE.sub("", s).strip()


def clean_book_title(text: str) -> str:
    """文件名式书名 → 干净书名（去噪音 + 去外层书名号 + 收敛空白）。"""
    s = strip_noise(text)
    # 《活着》 / 《活着》 余华 → 活着 / 活着 余华（书名号只用于排版，不进元数据）
    m = re.fullmatch(r"《([^《》]+)》\s*(.*)", s)
    if m:
        s = f"{m.group(1)} {m.group(2)}"
    s = s.replace("《》", "").strip()
    return re.sub(r"\s+", " ", s)


_SANE_BAD_CHARS = re.compile(r"[{}\[\]<>\"“”\n\r\t|]")
_SANE_BAD_WORDS = {"null", "none", "undefined", "unknown", "书名", "无标题",
                   "未知书名", "未命名", "nan", "n/a"}


def is_sane_title(text: str) -> bool:
    """LLM 书名合理性校验：长度、非法字符、占位词、至少要有实义字符。"""
    s = (text or "").strip()
    if not (2 <= len(s) <= 60):
        return False
    if _SANE_BAD_CHARS.search(s):
        return False
    if s.lower() in _SANE_BAD_WORDS:
        return False
    if not re.search(r"[\u4e00-\u9fffA-Za-z]", s):
        return False
    return not re.fullmatch(r"[\d\W_]+", s)


def resolve_book_title(filename: str, llm_title: str | None = None) -> dict:
    """定书内显示书名。返回 {title, author, source, original}。

    source: "llm"（LLM 书名更干净/更准）| "filename"（规则清洗版或原名兜底）。
    作者口径与 EPUB 元数据共用 split_title_author（最后一个逗号后的短片段）。
    """
    original = (filename or "").strip()
    raw_title, raw_author = split_title_author(original)
    clean = clean_book_title(raw_title)
    clean_author = strip_noise(raw_author)
    if not clean:
        clean = raw_title.strip() or original
    info = {"title": clean, "author": clean_author,
            "source": "filename", "original": original}

    llm = clean_book_title(str(llm_title or ""))
    if not is_sane_title(llm):
        return info
    llm_main, llm_author = split_title_author(llm)
    llm_main = llm_main.strip("《》 ").strip()
    if not is_sane_title(llm_main):
        return info
    # 清洗版比 LLM 版更完整（典型：LLM 丢了「第9版」）→ 保留清洗版
    if clean and llm_main != clean and llm_main in clean:
        return info
    info.update(title=llm_main, author=llm_author or clean_author, source="llm")
    return info
