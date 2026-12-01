# DeepSeek-OCR 截断探针（2026-12-01）

## 问题

`config.yaml` 的 deepseek 段没有 `max_tokens`，代码默认 4096
（`core/extra_engines.py:146`）。日志里大量 `输出被 max_tokens=4096 截断`，
需要确认是「页太长放不下」还是别的。

## 官方上限（实测，非猜测）

请求 `POST https://api.siliconflow.cn/v1/chat/completions`，模型
`deepseek-ai/DeepSeek-OCR`，用 256×128 小图逐档试：

| max_tokens | 结果 |
|---|---|
| 4096 | 200 OK |
| 6144 | 200 OK |
| 7680 | 200 OK |
| 8192 | 400 `{"code":20015,"message":"max_tokens (8192) have exceeded max_seq_len (8192) limit."}` |
| 16384 | 400 同上 |

结论：`max_seq_len = 8192`，输出上限不能取满（图片输入也要占 token）。
`/v1/models` 不返回 context_length；第三方聚合页（aiping.cn / modelcompare）
也标 8K。

## 真实页面探针

PDF：`C:\Users\21886\Downloads\新康德主义价值哲学对犯罪论的影响.pdf`
渲染 200 DPI、长边压到 2200，prompt `<image>\nFree OCR.`，temperature 0。

| 页 | prompt_tokens | completion_tokens | finish_reason | 输出 |
|---|---|---|---|---|
| 10 | 909 | 426 | stop | 739 字正常正文 |
| 30 | 909 | 4096 | length | 16,384 字，开头到结尾全是 `}}}` |

第 30 页样本头尾：

```
HEAD: '}}}{}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}...'
TAIL: '...}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}}'
```

## 结论

1. 4096 对正常页有约 10 倍余量（426 tokens），**不是容量瓶颈**。
2. `finish_reason=length` 的真实原因是模型在部分页退化成复读，
   4096 token 是「复读被截断」的位置，不是「正文写不下」。
3. 调大 `max_tokens` 只会让 `}}}` 更长、单页更慢；正确做法是识别退化、
   该页走兜底、同书连续多页后退化则整本降级。
4. 现有错误文案「输出被 max_tokens=4096 截断」会误导排查方向，需要改。

## 复现片段

```python
body = {
    "model": "deepseek-ai/DeepSeek-OCR",
    "messages": [{"role": "user", "content": [
        {"type": "text", "text": "<image>\nFree OCR."},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
    ]}],
    "stream": False, "max_tokens": 4096, "temperature": 0,
}
# 第 30 页返回 finish_reason=length, completion_tokens=4096, content 全为 '}}}'
```

## 对实现的影响

- 退化检测放在 `core/openai_compat_ocr.py`，先判退化再判截断。
- 测试夹具用第 30 页前 4000 字，不联网。
- 不修改 `max_tokens` 默认值。
