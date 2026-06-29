"""
DeepSeek校对/翻译模块
负责：OCR文本校对、外文翻译、术语表应用、翻译记忆。
"""

import hashlib
import os
import time
import logging

from core.rate_limiter import RateLimiter
from core.text_utils import smart_segment, detect_language_mode
from core.quality import QualityAssessor

logger = logging.getLogger(__name__)


class DeepSeekProcessor:
    """DeepSeek API处理器"""

    def __init__(self, api_key=None, base_url="https://api.deepseek.com",
                 model="deepseek-chat", glossary=None, db=None, qpm=30):
        self.api_key = api_key or os.getenv("DEEPSEEK_API_KEY")
        self.base_url = base_url
        self.model = model
        self.glossary = glossary
        self.db = db
        self.limiter = RateLimiter(qpm=qpm)
        self.quality = QualityAssessor()
        self.client = None

        if self.api_key:
            self._init_client()

    @property
    def available(self) -> bool:
        return bool(self.api_key and self.client)

    def _init_client(self):
        try:
            from openai import OpenAI
            self.client = OpenAI(api_key=self.api_key, base_url=self.base_url)
        except ImportError:
            logger.warning("未安装 openai 包，DeepSeek功能不可用。请运行: pip install openai")
            self.client = None

    def process_text(self, text: str, mode: str = "auto") -> dict:
        """处理一段文本，mode=auto/proofread/translate/proofread_final"""
        if mode == "auto":
            mode = detect_language_mode(text)

        if not self.available:
            return {
                "mode": mode,
                "text": text,
                "quality": self.quality.assess(text, text, "proofread"),
                "skipped": "missing DEEPSEEK_API_KEY or openai package"
            }

        chunks = smart_segment(text)
        outputs = []
        quality_scores = []

        for chunk in chunks:
            chunk_hash = self._hash(chunk + mode)
            if self.db:
                cached = self.db.get_translation_memory(chunk_hash)
                if cached:
                    outputs.append(cached["target_text"])
                    continue

            if mode == "translate":
                result = self.translate(chunk)
            elif mode == "polish":
                result = self.polish(chunk)
            elif mode == "proofread_final":
                result = self.proofread_final(chunk)
            else:
                result = self.proofread(chunk)

            if self.glossary:
                result = self.glossary.apply(result)

            quality = self.quality.assess(chunk, result, mode)
            quality_scores.append(quality["score"])

            if self.db:
                self.db.add_translation_memory(
                    chunk,
                    result,
                    chunk_hash,
                    quality_score=quality["score"],
                    domain=mode
                )

            outputs.append(result)

        final_text = "\n\n".join(outputs)
        final_quality = self.quality.assess(text, final_text, mode)
        if quality_scores:
            final_quality["chunk_scores"] = quality_scores

        return {
            "mode": mode,
            "text": final_text,
            "quality": final_quality,
            "chunks": len(chunks)
        }

    def proofread(self, text: str) -> str:
        glossary_text = self.glossary.to_prompt_text() if self.glossary else "无"
        prompt = f"""你是一名严谨的 OCR 文本校对员。请校对下面的 OCR 识别文本。

任务目标：
把 OCR 造成的错字、漏空格、误断行、标点错误修正为可阅读的原文；不要改写作者意思。

必须修正：
1. OCR 字符错误：例如 0/O、1/l/I、rn/m、中文形近字、乱码符号。
2. 英文缩写被拆开：例如 O C R -> OCR，P D F -> PDF，A I -> AI，G L M -> GLM。
3. 数字和单位之间的异常空格：例如 1 2 3 4 5 -> 12345，3 . 14 -> 3.14。
4. 中文断行错误：同一句被硬换行切断时合并；自然段之间保留空行。
5. 跨页断句修复：遇到被页码或页脚隔断的句子/段落，按上下文逻辑连接在一起，不要让半截句留在中间。
6. 标点错误：中文内容使用中文标点，英文内容保留英文标点。
7. 明显重复识别的文字可以删除一次。

禁止操作：
1. 不要总结、不要解释、不要加入原文没有的信息。
2. 不要把原文改成更华丽的表达，只做校对。
3. 不确定的专有名词尽量保留原样，不要猜。
4. 表格、编号、标题层级尽量保留原结构。

术语表（如出现，请统一）：
{glossary_text}

输出要求：
只返回校对后的正文，不要加"以下是校对结果"等说明。

需要校对的 OCR 文本：
{text}"""
        return self._call(prompt, temperature=0.05)

    def proofread_final(self, text: str) -> str:
        """二次校订：对翻译后的中文文本做格式/标点/段落优化，不改原文内容。"""
        glossary_text = self.glossary.to_prompt_text() if self.glossary else "无"
        prompt = f"""你是一名中文文本校对员。下面是一段翻译后的中文文本，请做最终的格式和标点优化。

任务目标：
优化格式和标点，让译文更符合中文阅读习惯，但必须忠实于原文内容，不得修改任何实质信息。

可以做：
1. 修正中文全角/半角标点混用问题（中文内容统一用全角标点）。
2. 修正多余空格或缺失空格。
3. 按语义适当调整段落划分，让阅读更流畅。
4. 修正明显的打字错误或输入法造成的错字。
5. 统一术语用词（参考术语表）。

严格禁止：
1. 不要改变翻译的意思，不要增删任何实质内容。
2. 不要润色、不要重写、不要换一种说法。
3. 不要把学术术语替换成通俗说法。
4. 不要总结、不要解释、不要添加说明。
5. 保留原文中的所有编号、列表、标题结构。
6. 不确定的地方保留原样，不要猜测修改。

术语表：
{glossary_text}

输出要求：
只返回优化后的正文，不要加"以下是校对结果"等说明。

需要优化的文本：
{text}"""
        return self._call(prompt, temperature=0.05)

    def translate(self, text: str) -> str:
        glossary_text = self.glossary.to_prompt_text() if self.glossary else "无"
        prompt = f"""你是一名专业文档翻译员。下面文本来自 OCR，可能包含识别错误。请先在心里判断并修正明显 OCR 错误，再翻译成中文。

翻译目标：
输出准确、自然、适合阅读的中文译文，同时尽量保留原文结构。

翻译规则：
1. 忠实原意，不省略信息，不自行扩写。
2. 专业术语优先按术语表翻译；术语表没有的，使用通行译法。
3. 标题、编号、列表、表格、代码、公式、引用编号尽量保留。
4. 人名、机构名、产品名、变量名、文件名、URL、命令行参数通常保留原文。
5. 数字、单位、日期、版本号、页码、参考文献编号必须保留准确。
6. 如果遇到疑似 OCR 错误，例如 0CR、P D F、rn/m 混淆，请按上下文修正后翻译。
7. 如果某个短语无法确定含义，保留原文并在括号中给出中文猜测；不要编造。

风格要求：
1. 学术/技术文档：准确、清晰、不过度口语化。
2. 普通说明文：自然、易懂。
3. 不要输出解释过程。

术语表（如出现，请统一）：
{glossary_text}

输出要求：
只返回中文译文，不要加"以下是翻译结果"等说明。

需要翻译的 OCR 文本：
{text}"""
        return self._call(prompt, temperature=0.15)

    def polish(self, text: str) -> str:
        glossary_text = self.glossary.to_prompt_text() if self.glossary else "无"
        prompt = f"""你是一名中文文档整理助手。下面文本来自 OCR，请在校对基础上做轻度整理，让它更清楚易读。

处理目标：
修正 OCR 错误，并适度整理段落、列表和标点，但不能改变原文含义。

可以做：
1. 修正 OCR 错字、异常空格、误断行。
2. 把混乱的长段落按语义拆成更易读的段落。
3. 把明显的步骤改成编号列表。
4. 统一术语、标点、标题格式。

不能做：
1. 不要总结，不要删减重要内容。
2. 不要加入原文没有的观点、例子或结论。
3. 不要把专业内容改得过于口语化。

术语表：
{glossary_text}

输出要求：
只返回整理后的正文。

需要整理的 OCR 文本：
{text}"""
        return self._call(prompt, temperature=0.1)

    def _call(self, prompt: str, temperature=0.1, max_retries=3) -> str:
        """带限速和指数退避的API调用"""
        last_error = None
        for attempt in range(max_retries):
            try:
                self.limiter.wait()
                response = self.client.chat.completions.create(
                    model=self.model,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=temperature
                )
                return response.choices[0].message.content.strip()
            except Exception as e:
                last_error = e
                if attempt < max_retries - 1:
                    time.sleep(2 ** attempt)
        raise RuntimeError(f"DeepSeek API调用失败: {last_error}")

    def _hash(self, text: str) -> str:
        return hashlib.md5(text.encode("utf-8")).hexdigest()
