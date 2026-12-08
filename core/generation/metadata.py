"""从版权页 / 前部页抽取书籍元数据（作者 / 出版社 / 年份 / ISBN）。

原则：只从 OCR 文本抽取，抽不到就留空，**绝不猜**——误填一个错作者比不填
更糟（EPUB 元数据与阅读器书库都会被污染，用户不容易发现）。所以：

- 只扫前 5 页（版权页 / 扉页位置），正文里引用的「XX出版社」不参与；
- 作者必须有明确标签（作者/著者/编著/主编）或「XXX 著」整行形态；
- 出版社必须出现在含出版 / 发行 / 印刷 / 版次 / ISBN 等版权上下文的行里，
  或整行就是「XX出版社」；
- 年份必须有「年」且落在 1900~2035，行长 ≤40（正文长句里的年份跳过）。

接入点：``pipeline`` 在结构恢复之后（blocks 已有文本，零额外调用）。
"""

from __future__ import annotations

import re

# 版权页通常在前 5 页；再往后就是正文，误抽概率陡增。
PAGES_FOR_METADATA = 5

# 版权上下文特征：不要求每条都有，但出版社/年份优先在这些行里找。
_COPYRIGHT_HINTS = (
    "出版", "发行", "印刷", "版次", "ISBN", "版权所有", "责任编辑",
    "开本", "印张", "字数", "定价", "书号",
)
# 出版社名前必须有边界（行首/空白/冒号/逗号/括号），否则正文长句里的
# 「在人民卫生出版社」会把前面十几个字一起吞进来（实跑抓到过）。
_PUBLISHER = re.compile(r"(?:^|[\s：:，,、|（(])([\u4e00-\u9fff]{2,10}出版社)")
_PUBLISHER_STANDALONE = re.compile(r"^([\u4e00-\u9fff]{2,10}出版社)$")
# 版权页常见字间距（「主 编：张伯礼」），标签里允许空白；副主编不是第一作者。
_AUTHOR_LABEL = re.compile(
    r"(?:作\s*者|著\s*者|编\s*著\s*者?|(?<!副)主\s*编)\s*[:：]\s*([^\n，,。；;、|]{2,20})")
_AUTHOR_LABEL_SECONDARY = re.compile(
    r"(?:副\s*主\s*编|译\s*者)\s*[:：]\s*([^\n，,。；;、|]{2,20})")
_AUTHOR_SUFFIX = re.compile(r"^([\u4e00-\u9fff·]{2,12})\s*(?:著|编著|主编)\s*$")
# 单独「XXX 编」只在没有「著」可认时兜底（多为编著者，优先级低于作者）。
_EDITOR_SUFFIX = re.compile(r"^([\u4e00-\u9fff·]{2,12})\s*编\s*$")
# CIP 标准著录行：「现象学和科学基础/（德）胡塞尔（Husserl，E.）著；李幼蒸译」
# 旧规则只认「作者：」「整行 XXX 著」，这类行整条漏掉，或把「李幼蒸 编」当作者。
_CIP_AUTHOR_WITH_ALIAS = re.compile(
    r"([\u4e00-\u9fff·]{2,12})\s*[（(][^）)]{0,40}[）)]\s*著")
_CIP_AUTHOR = re.compile(r"([\u4e00-\u9fff·]{2,12})\s*著")
_CIP_TRANSLATOR = re.compile(r"([\u4e00-\u9fff·]{2,12})\s*译(?!文|本|者|注|丛|稿)")
_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*年")
_ISBN = re.compile(r"ISBN[\s:：-]*([0-9][0-9\-\s]{9,20})")
# 明显不是人名的标签命中（「作者简介」这类标题）。
_BAD_AUTHOR = ("简介", "出版", "发行", "编写组", "名单", "的话")


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip(" :：-—")


def extract_metadata(text: str) -> dict:
    """从前部页文本抽元数据；任何字段抽不到就是空串。

    返回 ``{author, publisher, year, isbn, source_lines}``。``source_lines``
    是参与判断的版权上下文行数，仅供排查「为什么没抽到」，不参与展示。
    """
    meta = {"author": "", "publisher": "", "year": "", "isbn": "",
            "contributor": "", "source_lines": 0}
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return meta

    copyright_lines = [line for line in lines if any(h in line for h in _COPYRIGHT_HINTS)]
    meta["source_lines"] = len(copyright_lines)

    # 作者：带标签的最可信（主编 > 副主编/译者）；其次整行「张三 著」。
    for pattern in (_AUTHOR_LABEL, _AUTHOR_LABEL_SECONDARY):
        for line in lines:
            if len(line) > 40:
                continue
            match = pattern.search(line)
            if not match:
                continue
            value = _clean(match.group(1))
            if 2 <= len(value) <= 20 and not any(bad in value for bad in _BAD_AUTHOR):
                meta["author"] = value
                break
        if meta["author"]:
            break
    # CIP 标准著录行优先于「XXX 编」：「书名/（德）胡塞尔（Husserl，E.）著；李幼蒸译」
    # 旧顺序先命中「李幼蒸 编」会把编者当作者（2026-12-08 实测）。
    if not meta["author"]:
        for pattern in (_CIP_AUTHOR_WITH_ALIAS, _CIP_AUTHOR):
            for line in lines:
                if len(line) > 80:
                    continue
                match = pattern.search(line)
                if not match:
                    continue
                value = _clean(match.group(1))
                if (2 <= len(value) <= 12
                        and not any(bad in value for bad in _BAD_AUTHOR)):
                    meta["author"] = value
                    break
            if meta["author"]:
                break
    if not meta["author"]:
        for line in lines:
            if len(line) > 40:
                continue
            match = _AUTHOR_SUFFIX.match(line)
            if not match:
                continue
            value = _clean(match.group(1))
            if 2 <= len(value) <= 20 and not any(bad in value for bad in _BAD_AUTHOR):
                meta["author"] = value
                break
    # 只有「XXX 编」时兜底（编著者）
    if not meta["author"]:
        for line in lines:
            if len(line) > 40:
                continue
            match = _EDITOR_SUFFIX.match(line)
            if not match:
                continue
            value = _clean(match.group(1))
            if 2 <= len(value) <= 20 and not any(bad in value for bad in _BAD_AUTHOR):
                meta["author"] = value
                break
    # 译者单独记 contributor（不冒充作者）
    for line in lines:
        if len(line) > 80:
            continue
        match = _CIP_TRANSLATOR.search(line)
        if not match:
            continue
        value = _clean(match.group(1))
        if (2 <= len(value) <= 12 and value != meta["author"]
                and not any(bad in value for bad in _BAD_AUTHOR)):
            meta["contributor"] = value
            break

    # 出版社：先看版权行（跳过正文长句）；再看「整行只有 XX出版社」的独立行。
    for line in copyright_lines:
        if len(line) > 40:
            continue
        match = _PUBLISHER.search(line)
        if match:
            meta["publisher"] = match.group(1)
            break
    if not meta["publisher"]:
        for line in lines:
            match = _PUBLISHER_STANDALONE.match(line)
            if match:
                meta["publisher"] = match.group(1)
                break

    # 年份：避开正文长句（>40 字基本不是版权页）。
    for line in lines:
        if len(line) > 40:
            continue
        match = _YEAR.search(line)
        if not match:
            continue
        year = int(match.group(1))
        if 1900 <= year <= 2035:
            meta["year"] = str(year)
            break

    for line in lines:
        match = _ISBN.search(line)
        if match:
            meta["isbn"] = _clean(match.group(1)).replace(" ", "")
            break

    return meta
