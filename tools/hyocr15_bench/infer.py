# -*- coding: utf-8 -*-
"""HyOCR-1.5 单页推理冒烟脚本（transformers 原生路径，照官方 README 用法）。
用法: python infer.py <image> [out.md] [max_new_tokens]
"""
import json
import sys
import time

import torch
from transformers import AutoProcessor, HunYuanVLForConditionalGeneration

MODEL_DIR = r"D:\tmp\hyocr15\weights"
image_path = sys.argv[1]
out_path = sys.argv[2] if len(sys.argv) > 2 else None
max_new = int(sys.argv[3]) if len(sys.argv) > 3 else 4096

t0 = time.time()
processor = AutoProcessor.from_pretrained(MODEL_DIR, trust_remote_code=True, use_fast=False)
model = HunYuanVLForConditionalGeneration.from_pretrained(
    MODEL_DIR, torch_dtype=torch.bfloat16, device_map="auto", trust_remote_code=True,
).eval()
load_s = time.time() - t0

# 官方文档解析 prompt + 采样参数（README/vLLM 对齐口径）
prompt = (
    "提取文档图片中正文的所有信息用markdown格式表示，其中页眉、页脚部分忽略，"
    "表格用html格式表达，文档中公式用latex格式表示，按照阅读顺序组织进行解析。"
)
messages = [{
    "role": "user",
    "content": [
        {"type": "image", "image": image_path},
        {"type": "text", "text": prompt},
    ],
}]

t1 = time.time()
inputs = processor.apply_chat_template(
    messages, add_generation_prompt=True, tokenize=True,
    return_dict=True, return_tensors="pt",
).to(model.device)
n_in = int(inputs["input_ids"].shape[1])
prep_s = time.time() - t1

if torch.cuda.is_available():
    torch.cuda.reset_peak_memory_stats()

t2 = time.time()
with torch.inference_mode():
    out = model.generate(
        **inputs,
        max_new_tokens=max_new,
        do_sample=False,
        top_p=1.0,
        top_k=-1,
        repetition_penalty=1.08,
    )
gen_s = time.time() - t2
gen = out[:, n_in:]
text = processor.batch_decode(gen, skip_special_tokens=True)[0]
n_out = int(gen.shape[1])

stats = {
    "load_sec": round(load_s, 2),
    "image_input_tokens": n_in,
    "gen_tokens": n_out,
    "gen_sec": round(gen_s, 2),
    "tok_per_sec": round(n_out / gen_s, 1) if gen_s > 0 else None,
    "vram_peak_alloc_gb": round(torch.cuda.max_memory_allocated() / 2**30, 2) if torch.cuda.is_available() else None,
    "vram_peak_reserved_gb": round(torch.cuda.max_memory_reserved() / 2**30, 2) if torch.cuda.is_available() else None,
}
print("STATS " + json.dumps(stats, ensure_ascii=False))
if out_path:
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(text)
    print("SAVED", out_path)
else:
    print("=== OUTPUT ===")
    print(text)
