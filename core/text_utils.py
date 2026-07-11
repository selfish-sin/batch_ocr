"""
文本工具
负责：OCR文本后处理（修复间距）+ 智能分段。
"""

import re


def fix_ocr_spacing(text: str) -> str:
    """
    修复OCR识别中常见的字符间多余空格问题。

    例子：
      "O C R" → "OCR"
      "P D F" → "PDF"
      "1 2 3 4 5" → "12345"
      "The quick brown fox" → 不变（正常英文单词）

    原理：找到连续的单个字母/数字被空格隔开的模式（至少3个字符），合并它们。
    类比：就像把被拆散的拼图碎片重新拼回去。
    """
    if not text:
        return text

    def merge_line(line: str) -> str:
        # 匹配：单字符被空格隔开的模式，合并还原。
        # {1,} = 至少2个单字符即合并，"A B" → "AB"；{2,} 太严会漏掉短缩写
        # 负向断言确保不会把正常单词切开："The quick" 不受影响
        pattern = r'(?<![A-Za-z0-9])([A-Za-z0-9])( [A-Za-z0-9]){1,}(?![A-Za-z0-9])'
        return re.sub(pattern, lambda m: m.group(0).replace(' ', ''), line)

    return '\n'.join(merge_line(l) for l in text.split('\n'))


def fix_ocr_punctuation(text: str) -> str:
    """
    修复OCR识别中英文标点误用为中文标点的问题。

    逻辑：如果标点前面或后面是中文字符（CJK），就用中文标点替换英文标点。
    类比：就像把混入中文句子里的英文标点换回正确的中文标点。
    """
    if not text:
        return text

    # CJK字符范围判断
    def is_cjk(ch):
        return bool(re.match(r'[一-鿿]', ch))

    result = list(text)
    length = len(result)

    # 标点映射：英文 → 中文
    punct_map = {
        '.': '。',
        ',': '，',
        ':': '：',
        ';': '；',
        '?': '？',
        '!': '！',
    }

    for i, ch in enumerate(result):
        if ch in punct_map:
            prev_char = result[i - 1] if i > 0 else ''
            next_char = result[i + 1] if i < length - 1 else ''
            # 如果前面或后面是中文字符，替换为中文标点
            if (prev_char and is_cjk(prev_char)) or (next_char and is_cjk(next_char)):
                result[i] = punct_map[ch]

    # 处理英文括号包围中文内容的情况
    # 找到配对的括号，如果内部有中文就替换
    text_out = ''.join(result)
    # 替换 (中文内容) → （中文内容）
    text_out = re.sub(
        r'\(([^)]*[一-鿿][^)]*)\)',
        r'（\1）',
        text_out
    )

    return text_out


def estimate_tokens(text: str) -> int:
    """
    粗略估算token数量。
    类比：token像AI阅读时的“小字块”，太长一次读不完。
    """
    if not text:
        return 0
    chinese_chars = len(re.findall(r"[一-鿿]", text))
    other_chars = len(text) - chinese_chars
    return int(chinese_chars * 1.5 + other_chars * 0.4)


def smart_segment(text: str, max_tokens: int = 4000) -> list:
    """按段落和句子智能分段（DeepSeek大上下文，单段4000 token无压力，减少分段数=减少API调用+提高缓存稳定性）"""
    if estimate_tokens(text) <= max_tokens:
        return [text]

    paragraphs = re.split(r"\n\s*\n", text)
    chunks = []
    current = ""

    for para in paragraphs:
        para = para.strip()
        if not para:
            continue

        if estimate_tokens(current + "\n\n" + para) <= max_tokens:
            current = (current + "\n\n" + para).strip()
            continue

        if current:
            chunks.append(current)
            current = ""

        if estimate_tokens(para) <= max_tokens:
            current = para
            continue

        # 单段太长，按句子拆
        sentences = re.split(r"(?<=[。！？.!?])\s*", para)
        sentence_chunk = ""
        for sent in sentences:
            if not sent:
                continue
            if estimate_tokens(sentence_chunk + sent) <= max_tokens:
                sentence_chunk += sent
            else:
                if sentence_chunk:
                    chunks.append(sentence_chunk)
                sentence_chunk = sent
        if sentence_chunk:
            current = sentence_chunk

    if current:
        chunks.append(current)

    return chunks


def detect_language_mode(text: str) -> str:
    """
    自动判断：中文为校对，外文为翻译。
    返回 proofread 或 translate。
    """
    if not text:
        return "proofread"
    chinese = len(re.findall(r"[一-鿿]", text))
    letters = len(re.findall(r"[A-Za-z]", text))
    if letters > chinese * 1.5:
        return "translate"
    return "proofread"
