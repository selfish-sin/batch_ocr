"""
DeepSeek校对/翻译模块
负责：OCR文本校对、外文翻译、术语表应用、翻译记忆。
"""

import hashlib
import os
import time
import logging
import threading

from core.rate_limiter import RateLimiter
from core.text_utils import smart_segment, detect_language_mode
from core.quality import QualityAssessor

logger = logging.getLogger(__name__)


class DeepSeekProcessor:
    """DeepSeek API处理器

    v4.2.2 资源记账：self.usage_log 是个线程安全的列表，
    每次 _call 完成后 push 一条 {engine, model, stage, elapsed_sec, prompt_tokens,
    completion_tokens, total_tokens, status, error_type, extra}。
    caller（main.py._run_ai）在锁内 take 走、写 db.add_usage_call。
    """

    def __init__(self, api_key=None, base_url="https://api.deepseek.com",
                 model="deepseek-chat", glossary=None, db=None, qpm=60):
        self.api_key = api_key or os.getenv("DEEPSEEK_API_KEY")
        self.base_url = base_url
        self.model = model
        self.glossary = glossary
        self.db = db
        self.limiter = RateLimiter(qpm=qpm)
        self.quality = QualityAssessor()
        self.client = None
        # 资源记账队列：_call 写入，调用方在锁内 take_usage() 取走
        self._usage_log = []
        self._usage_lock = threading.Lock()

        if self.api_key:
            self._init_client()

    @property
    def engine_name(self) -> str:
        """引擎识别名（用于记账区分 deepseek / qwen-mt）。基于 base_url 启发式。"""
        url = (self.base_url or "").lower()
        if "dashscope" in url or "aliyuncs" in url or "qwen" in url:
            return "qwen-mt"
        return "deepseek"

    def take_usage(self):
        """取出并清空 usage_log（调用方持锁调用，避免重复写）。"""
        with self._usage_lock:
            items = self._usage_log
            self._usage_log = []
            return items

    @property
    def available(self) -> bool:
        return bool(self.api_key and self.client)

    def _init_client(self):
        try:
            from openai import OpenAI
            import httpx
            self.client = OpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=httpx.Timeout(60.0, connect=10.0),
                max_retries=0  # 我们自己管重试
            )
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
                "skipped": "missing API_KEY or openai package"
            }

        chunks = smart_segment(text)
        outputs = []
        quality_scores = []
        cache_entries = []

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

            # 收集缓存条目，由调用者在锁内统一写DB
            if self.db:
                cache_entries.append((chunk, result, chunk_hash, quality["score"], mode))

            outputs.append(result)

        final_text = "\n\n".join(outputs)
        final_quality = self.quality.assess(text, final_text, mode)
        if quality_scores:
            final_quality["chunk_scores"] = quality_scores

        return {
            "mode": mode,
            "text": final_text,
            "quality": final_quality,
            "chunks": len(chunks),
            "cache": cache_entries
        }

    def proofread_batch(self, pages: list, mode: str = "proofread") -> dict:
        """批量校对多页文本，带页级缓存。

        先逐页查缓存，只对未缓存的页面调 API，大幅减少重复 API 调用。

        Args:
            pages: [{"num": 1, "text": "..."}, ...]
            mode: "proofread" | "proofread_final"
        Returns:
            {page_num: proofread_text, ...}
        """
        results = {}
        uncached_pages = []
        cache_hits = 0

        # 第一步：逐页查缓存
        for p in pages:
            page_hash = self._hash(p["text"] + mode)
            if self.db:
                cached = self.db.get_translation_memory(page_hash)
                if cached:
                    results[p["num"]] = cached["target_text"]
                    cache_hits += 1
                    continue
            uncached_pages.append(p)

        if cache_hits:
            logger.info(f"批量校对缓存命中: {cache_hits}/{len(pages)} 页")

        cache_entries = []

        # 第二步：只对未缓存的页面调 API
        if uncached_pages:
            page_count = len(uncached_pages)
            all_text = "\n".join(p["text"] for p in uncached_pages)
            glossary_text = self._get_glossary_text(all_text) if self.glossary else "无"

            parts = []
            for p in uncached_pages:
                parts.append(f"===PAGE_{p['num']}===\n{p['text']}")
            joined = "\n\n".join(parts)

            system_prompt = f"""你是一名严谨的学术文献 OCR 校对员。请校对用户提供的 {page_count} 页连续 OCR 识别文本。

任务目标：
修正 OCR 造成的错字、漏空格、误断行、标点错误；不改写作者原意。

必须修正：
1. OCR 字符错误：0/O 混淆、1/l/I 混淆、rn/m 混淆、中文形近字、乱码符号
2. 英文缩写被拆开：O C R → OCR、A I → AI、G L M → GLM
3. 数字和单位异常空格：1 2 3 → 123、3 . 14 → 3.14
4. 中文断行错误：同一句被硬换行切断时合并；自然段之间保留空行
5. 标点错误：中文用全角标点，英文保留半角；引号配对修复

跨页断句修复（重要）：
6. 遇到被页码/页脚隔断的句子或段落，按上下文逻辑连接
7. 如果某一页开头是上一页句子的后半部分，不要让它孤零零呆着：把完整句子放在页码更靠前的那一页内
8. 连接断句时只合并语义连续的部分，不要强行把不相关的内容接在一起

NGram 防重复（重要）：
9. 如果连续 3 个以上相同的词语或短语在 200 字内重复出现，至少改写其中一处
10. 同一表述（如"需要注意的是""也就是说"）在相邻段落中最多出现 2 次，超过则换一种说法

禁止操作：
- 不要总结、不要解释、不要添加原文没有的信息
- 不要把原文改成更华丽的表达
- 不确定的专有名词保留原样，不要猜测
- 表格、编号、标题层级保留原结构

术语统一（如出现，请强制使用下表译法）：
{glossary_text}

格式要求：
- 保持 ===PAGE_N=== 标记不变
- 每页校对结果紧跟对应标记
- 只返回校对后的正文，不加任何解释"""

            user_prompt = f"需要校对的 {page_count} 页连续文本：\n{joined}"
            raw, _usage = self._call(user_prompt, temperature=0.05, stage="proofread_batch",
                                     system_prompt=system_prompt)

            # 解析响应，按 ===PAGE_N=== 分隔（容忍标记前后的空白变化）
            import re
            api_results = {}
            pattern = r'===?\s*PAGE[_\s]*(\d+)\s*===?\s*([\s\S]*?)(?=\s*===?\s*PAGE[_\s]*\d+\s*===?|\Z)'
            for m in re.finditer(pattern, raw):
                pnum = int(m.group(1))
                api_results[pnum] = m.group(2).strip()

            # regex 没匹配到 → 整批用原文兜底
            if not api_results:
                logger.warning(f"批量校对 regex 未匹配到 PAGE 标记，使用原文兜底。raw 前200字: {raw[:200]}")
                for p in uncached_pages:
                    api_results[p["num"]] = p["text"]

            # 补上 AI 没返回的页面（用原文本兜底）
            for p in uncached_pages:
                if p["num"] not in api_results:
                    api_results[p["num"]] = p["text"]

            results.update(api_results)

            # 第三步：收集缓存条目（不直接写DB，由调用者统一在锁内写入）
            if self.db:
                for p in uncached_pages:
                    if p["num"] in api_results:
                        page_hash = self._hash(p["text"] + mode)
                        cache_entries.append((p["text"], api_results[p["num"]], page_hash, None, mode))

        return {"pages": results, "cache": cache_entries if self.db else []}

    def translate_batch(self, pages: list) -> dict:
        """批量翻译多页文本，带页级缓存。

        v4.5 重写：仿 proofread_batch 的缓存逻辑，先逐页查缓存，
        未命中的页面批量调 API。拆分 system/user 消息以利用上下文缓存。

        Args:
            pages: [{"num": 1, "text": "..."}, ...]
        Returns:
            {"pages": {page_num: translated_text, ...}, "cache": [(source, target, hash, score, domain), ...]}
        """
        results = {}
        uncached_pages = []
        cache_hits = 0
        mode = "translate"

        # 第一步：逐页查缓存
        for p in pages:
            page_hash = self._hash(p["text"] + mode)
            if self.db:
                cached = self.db.get_translation_memory(page_hash)
                if cached:
                    results[p["num"]] = cached["target_text"]
                    cache_hits += 1
                    continue
            uncached_pages.append(p)

        if cache_hits:
            logger.info(f"批量翻译缓存命中: {cache_hits}/{len(pages)} 页")

        cache_entries = []

        # 第二步：只对未缓存的页面调 API
        if uncached_pages:
            page_count = len(uncached_pages)
            all_text = "\n".join(p["text"] for p in uncached_pages)
            glossary_text = self._get_glossary_text(all_text) if self.glossary else "无"

            parts = []
            for p in uncached_pages:
                parts.append(f"===PAGE_{p['num']}===\n{p['text']}")
            joined = "\n\n".join(parts)

            system_prompt = f"""你是学术出版级翻译专家。请将用户提供的 {page_count} 页连续外文学术文献逐页翻译为中文。

翻译原则：
1. 忠实原意，不省略、不扩写、不脑补——如果原文有模糊之处，保留模糊，不要自己"理顺"
2. 术语强制统一（见下表）；术语表无覆盖的术语使用通行学术译法，同一术语全文一致
3. 人名保留原文，机构名首次出现加括号中文；书名/论文名加《》；外文术语首次出现可加括号原文
4. 脚注标记如 {{、[1]、¹、² 保留原样不移位
5. 跨页断句：如果一句话被页码隔断，按原文语义将完整译文放在前半页

NGram 防重复（重要）：
6. 同一词语或句式（如"值得注意的是""也就是说""某种程度上"）在相邻段落中最多出现 1 次
7. 连续 3 个以上相同表述在 300 字内重复时，必须用同义表达替换其中至少一处

风格要求：
- 学术著作口吻：准确、严谨、书面化，不过度口语化
- 保留原文编号、列表、标题层级
- 不确定的术语保留原文并在括号中给中文猜测，标注【暂译】

术语表（强制统一）：
{glossary_text}

格式要求：
- 保持 ===PAGE_N=== 标记不变
- 每页翻译结果紧跟对应标记
- 只返回译文，不加任何解释"""

            user_prompt = f"需要翻译的 {page_count} 页连续文本：\n{joined}"
            raw, _usage = self._call(user_prompt, temperature=0.15, stage="translate_batch",
                                     system_prompt=system_prompt)

            # 解析响应，按 ===PAGE_N=== 分隔
            import re
            api_results = {}
            pattern = r'===?\s*PAGE[_\s]*(\d+)\s*===?\s*([\s\S]*?)(?=\s*===?\s*PAGE[_\s]*\d+\s*===?|\Z)'
            for m in re.finditer(pattern, raw):
                pnum = int(m.group(1))
                api_results[pnum] = m.group(2).strip()

            # regex 没匹配到 → 整批用原文兜底
            if not api_results:
                logger.warning(f"批量翻译 regex 未匹配到 PAGE 标记，使用原文兜底。raw 前200字: {raw[:200]}")
                for p in uncached_pages:
                    api_results[p["num"]] = p["text"]

            # 补上 AI 没返回的页面
            for p in uncached_pages:
                if p["num"] not in api_results:
                    api_results[p["num"]] = p["text"]

            results.update(api_results)

            # 第三步：收集缓存条目
            if self.db:
                for p in uncached_pages:
                    if p["num"] in api_results:
                        page_hash = self._hash(p["text"] + mode)
                        cache_entries.append((p["text"], api_results[p["num"]], page_hash, None, mode))

        return {"pages": results, "cache": cache_entries if self.db else []}

    def proofread(self, text: str) -> str:
        glossary_text = self._get_glossary_text(text) if self.glossary else "无"
        system_prompt = f"""你是一名严谨的学术文献 OCR 校对员。请校对用户提供的 OCR 识别文本。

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
8. OCR 乱码片段：如果某段完全无法识别，标注【原文无法可靠识别】，不要脑补内容。

禁止操作：
1. 不要总结、不要解释、不要加入原文没有的信息。
2. 不要把原文改成更华丽的表达，只做校对。
3. 不确定的专有名词尽量保留原样，不要猜。
4. 表格、编号、标题层级尽量保留原结构。
5. 脚注标记（[1]、①②③等）保留原位置。

术语表（如出现，请统一）：
{glossary_text}

输出要求：
只返回校对后的正文，不要加"以下是校对结果"等说明。"""
        user_prompt = f"需要校对的 OCR 文本：\n{text}"
        return self._call(user_prompt, temperature=0.05, stage="proofread",
                          system_prompt=system_prompt)[0]

    def proofread_final(self, text: str) -> str:
        """二次校订：对翻译后的中文文本做格式/标点/段落优化，不改原文内容。"""
        glossary_text = self._get_glossary_text(text) if self.glossary else "无"
        system_prompt = f"""你是一名学术出版中文校对员。用户会提供一段翻译后的中文文本，请做最终的格式和标点优化。

任务目标：
优化格式和标点，让译文更符合中文学术出版规范，但必须忠实于原文内容，不得修改任何实质信息。

可以做：
1. 修正中文全角/半角标点混用问题（中文内容统一用全角标点）。
2. 修正多余空格或缺失空格。
3. 按语义适当调整段落划分，让阅读更流畅。
4. 修正明显的打字错误或输入法造成的错字。
5. 统一术语用词（参考术语表，术语表有的必须统一）。
6. 统一书名号使用（《》用于书名/期刊名/文章名）。
7. 调整中英文混排间距（中文与英文/数字之间加半角空格）。

严格禁止：
1. 不要改变翻译的意思，不要增删任何实质内容。
2. 不要润色、不要重写、不要换一种说法。
3. 不要把学术术语替换成通俗说法。
4. 不要总结、不要解释、不要添加说明。
5. 保留原文中的所有编号、列表、标题结构。
6. 保留脚注标记（[1]、①②③等）在原位置。
7. 不确定的地方保留原样，不要猜测修改。
8. 不要删除【原文无法可靠识别】等标注。

术语表：
{glossary_text}

输出要求：
只返回优化后的正文，不要加"以下是校对结果"等说明。"""
        user_prompt = f"需要优化的文本：\n{text}"
        return self._call(user_prompt, temperature=0.05, stage="proofread_final",
                          system_prompt=system_prompt)[0]

    def translate(self, text: str) -> str:
        if self.glossary:
            matched = self.glossary.to_prompt_text_for_text(text)
            glossary_text = matched if matched else self.glossary.to_prompt_text(max_chars=1500)
        else:
            glossary_text = "无"
        system_prompt = f"""你是一名学术文献翻译专家，专门处理社科/哲学/人文领域的 OCR 识别文本。请将用户提供的文本翻译成中文。

【翻译原则——三层体系】
优先级：通顺 > 准确 > 文采

达（最高优先）：
- 翻译结果必须符合中文语法和阅读习惯，读起来像中文原著。
- 强制重组：严禁保留原文长难句结构，必须拆解、重组为流畅中文句群。
- 拒绝翻译腔。中文成语使用需克制，不用生僻的，也不用太低俗的。

信（术语准确）：
- 专业术语必须严格按术语表翻译，术语表有的必须用，没有的用通行译法。
- 人名、机构名、产品名、变量名、文件名、URL、命令行参数、代码保留原文（首次出现可括注中文）。
- 数字、单位、日期、版本号、页码、参考文献编号必须保留准确。
- 书名、文章名、期刊名等斜体内容，中文用书名号《》标注。

雅（风格保持）：
- 保持原文语气（严肃/讽刺/论辩等），不稀释也不夸张。
- 长句可适当按中文习惯断句，但不得改变原意或推理链条。

【OCR 处理】
- 遇到 OCR 乱码或无法识别的片段，保留原样并在后面标注【原文无法可靠识别】，禁止脑补。
- 遇到疑似 OCR 错误（如 0CR→OCR、P D F→PDF、rn/m 混淆），先在心里修正再翻译，但不在译文中标注修正过程。

【跨页断句】
如果文本中出现被页码、页眉页脚打断的句子（半截句在段尾，下半截在下一段开头），按上下文逻辑连接成完整句，不要让半截句孤立存在。

【结构保留】
标题、编号、列表、表格、公式、引用编号、脚注标记（如 [1]、[2]、①②③）保留原位置和原结构，不要删除或移动。

【术语表（必须遵守）】
{glossary_text}

输出要求：
只返回中文译文，不要加"以下是翻译结果"等说明，不添加任何原文中没有的内容。"""
        user_prompt = f"需要翻译的 OCR 文本：\n{text}"
        return self._call(user_prompt, temperature=0.15, stage="translate",
                          system_prompt=system_prompt)[0]

    def polish(self, text: str) -> str:
        glossary_text = self._get_glossary_text(text) if self.glossary else "无"
        system_prompt = f"""你是一名中文文档整理助手。用户会提供来自 OCR 的文本，请在校对基础上做轻度整理，让它更清楚易读。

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
只返回整理后的正文。"""
        user_prompt = f"需要整理的 OCR 文本：\n{text}"
        return self._call(user_prompt, temperature=0.1, stage="polish",
                          system_prompt=system_prompt)[0]

    def _get_glossary_text(self, text: str) -> str:
        """智能提取术语：原文出现的精确匹配优先，否则裁剪到2000字符兜底"""
        if not self.glossary:
            return ""
        matched = self.glossary.to_prompt_text_for_text(text)
        if matched:
            return matched
        return self.glossary.to_prompt_text(max_chars=2000)

    def _call(self, prompt: str, temperature=0.1, max_retries=3, stage=None,
              system_prompt=None):
        """带限速和指数退避的API调用，错误分类友好。

        v4.2.2 返回 (text, usage_meta)。
        v4.5 缓存优化：支持 system_prompt 参数，将固定指令放入 system message，
        让 DeepSeek/智谱的上下文硬盘缓存自动命中前缀，减少重复 token 计费。
        同时读取 prompt_cache_hit_tokens / prompt_cache_miss_tokens 记录缓存效果。

        Args:
            prompt: user 消息内容（页面文本等变化部分）
            system_prompt: system 消息内容（固定指令+术语表），为 None 时退回单 user 消息
        """
        import httpx
        last_error = None
        error_label = "未知错误"
        t_start = time.time()

        # 构建消息列表：有 system_prompt 时拆分，否则退回旧模式
        if system_prompt:
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt},
            ]
        else:
            messages = [{"role": "user", "content": prompt}]

        for attempt in range(max_retries):
            try:
                self.limiter.wait()
                response = self.client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    temperature=temperature,
                    timeout=httpx.Timeout(60.0, connect=10.0)
                )
                text = response.choices[0].message.content.strip()
                # usage 解析（OpenAI 标准字段，DeepSeek/Qwen-MT 都返回）
                usage = getattr(response, "usage", None)
                pt = getattr(usage, "prompt_tokens", None) if usage else None
                ct = getattr(usage, "completion_tokens", None) if usage else None
                tt = getattr(usage, "total_tokens", None) if usage else None
                # 缓存命中信息（DeepSeek 专有字段，智谱可能不返回）
                cache_hit = getattr(usage, "prompt_cache_hit_tokens", None) if usage else None
                cache_miss = getattr(usage, "prompt_cache_miss_tokens", None) if usage else None
                extra = {}
                if attempt > 0:
                    extra["retries"] = attempt + 1
                if cache_hit is not None or cache_miss is not None:
                    extra["cache_hit_tokens"] = cache_hit
                    extra["cache_miss_tokens"] = cache_miss
                usage_meta = {
                    "engine": self.engine_name,
                    "model": self.model,
                    "stage": stage,
                    "elapsed_sec": time.time() - t_start,
                    "prompt_tokens": pt,
                    "completion_tokens": ct,
                    "total_tokens": tt,
                    "status": "ok",
                    "error_type": None,
                    "extra": extra if extra else None,
                }
                if cache_hit is not None and cache_hit > 0:
                    logger.debug(f"  {stage or 'API'} 缓存命中: {cache_hit} tokens (miss: {cache_miss})")
                self._push_usage(usage_meta)
                return text, usage_meta
            except Exception as e:
                last_error = e
                cls_name = type(e).__name__
                err_msg = str(e)
                low = err_msg.lower()

                # 分类错误，方便排查
                if any(k in low for k in ("connection", "connect", "timeout", "timed out",
                                           "resolve", "refused", "network", "proxy")):
                    error_label = "网络连接失败"
                    if "proxy" in low:
                        error_label += " (可能是代理问题)"
                    elif "resolve" in low:
                        error_label += " (DNS解析失败)"
                    elif "timeout" in low or "timed out" in low:
                        error_label += " (超时)"
                    else:
                        error_label += f" ({cls_name})"
                    logger.warning(f"DeepSeek {error_label}: {err_msg[:200]}")
                elif any(k in low for k in ("rate", "429")):
                    error_label = "限流 (429)"
                    logger.warning(f"DeepSeek {error_label}")
                elif any(k in low for k in ("auth", "401", "403", "key", "apikey", "unauthorized")):
                    error_label = "认证失败"
                    logger.error(f"DeepSeek {error_label}: {err_msg[:200]}")
                elif any(k in low for k in ("quota", "balance", "insufficient", "billing")):
                    error_label = "额度/余额不足"
                    logger.error(f"DeepSeek {error_label}: {err_msg[:200]}")
                elif any(k in low for k in ("content", "policy", "safety", "violation")):
                    error_label = "内容安全拦截"
                    logger.warning(f"DeepSeek {error_label}: {err_msg[:200]}")
                elif any(k in low for k in ("500", "502", "503", "server", "error")):
                    error_label = "服务器错误"
                    logger.warning(f"DeepSeek {error_label}: {err_msg[:200]}")
                else:
                    error_label = f"未知错误 ({cls_name})"
                    logger.warning(f"DeepSeek {error_label}: {err_msg[:200]}")

                if attempt < max_retries - 1:
                    wait = 2 ** attempt
                    logger.info(f"DeepSeek 重试 {attempt+2}/{max_retries} (等待{wait}s)...")
                    time.sleep(wait)

        # 全部重试失败 → 记一条 error
        err_type_map = {
            "网络连接失败": "network_error",
            "限流 (429)": "rate_limited",
            "认证失败": "auth_error",
            "额度/余额不足": "quota_error",
            "内容安全拦截": "content_policy",
            "服务器错误": "server_error",
        }
        error_type = "unknown"
        for k, v in err_type_map.items():
            if error_label.startswith(k):
                error_type = v
                break
        usage_meta = {
            "engine": self.engine_name,
            "model": self.model,
            "stage": stage,
            "elapsed_sec": time.time() - t_start,
            "prompt_tokens": None,
            "completion_tokens": None,
            "total_tokens": None,
            "status": "error",
            "error_type": error_type,
            "extra": {"retries": max_retries, "error_label": error_label,
                      "error_msg": str(last_error)[:200]},
        }
        self._push_usage(usage_meta)
        raise RuntimeError(f"DeepSeek API调用失败 [{error_label}]: {last_error}")

    def _push_usage(self, meta):
        """线程安全地追加一条 usage 记录。"""
        with self._usage_lock:
            self._usage_log.append(meta)

    @staticmethod
    def _normalize_for_cache(text: str) -> str:
        """规范化文本以稳定缓存键：去头尾空白、统一换行、折叠多余空白。

        OCR 每次识别的空格/换行可能略有不同，如果直接 MD5 会导致本应命中
        缓存的内容被当作"新文本"重新调 API。规范化后再哈希，大幅提升命中率。
        """
        import re
        text = text.strip()
        text = text.replace('\r\n', '\n').replace('\r', '\n')
        # 折叠多余空格/制表符为单个空格（保留换行）
        text = re.sub(r'[ \t]+', ' ', text)
        # 连续空白行折叠为单个空行
        text = re.sub(r'\n{3,}', '\n\n', text)
        return text

    def _hash(self, text: str) -> str:
        return hashlib.md5(self._normalize_for_cache(text).encode("utf-8")).hexdigest()
