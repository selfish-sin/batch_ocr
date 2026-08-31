# -*- coding: utf-8 -*-
"""HyOCR-1.5 GGUF/llama-server 基准：OpenAI 兼容端点，同一页同一 prompt。
用法: python bench_llamacpp.py <image> <out.md> [port]
"""
import base64
import json
import sys
import time
import urllib.request

image_path = sys.argv[1]
out_path = sys.argv[2]
port = sys.argv[3] if len(sys.argv) > 3 else "8123"

with open(image_path, "rb") as f:
    b64 = base64.b64encode(f.read()).decode()

prompt = (
    "提取文档图片中正文的所有信息用markdown格式表示，其中页眉、页脚部分忽略，"
    "表格用html格式表达，文档中公式用latex格式表示，按照阅读顺序组织进行解析。"
)
body = {
    "model": "hunyuanocr",
    "messages": [{
        "role": "user",
        "content": [
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            {"type": "text", "text": prompt},
        ],
    }],
    "temperature": 0,
    "top_p": 1.0,
    "top_k": -1,
    "repeat_penalty": 1.08,
    "max_tokens": 4096,
}

def call():
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=600) as r:
        resp = json.load(r)
    return time.time() - t0, resp

dt1, _ = call()          # 冷（含视觉编码首次）
dt2, resp2 = call()      # 热
text = resp2["choices"][0]["message"]["content"]
usage = resp2.get("usage", {})

stats = {"cold_sec": round(dt1, 1), "warm_sec": round(dt2, 1),
         "completion_tokens": usage.get("completion_tokens"),
         "prompt_tokens": usage.get("prompt_tokens"),
         "warm_tok_s": round(usage.get("completion_tokens", 0) / dt2, 1) if dt2 else None}
print("STATS " + json.dumps(stats, ensure_ascii=False))
with open(out_path, "w", encoding="utf-8") as f:
    f.write(text)
print("SAVED", out_path)
