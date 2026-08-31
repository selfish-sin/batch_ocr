# -*- coding: utf-8 -*-
"""用项目的 GLMOCREngine 识别同一页书页，输出与 HyOCR 对齐的对比文本。
用法: venv/Scripts/python.exe glm_compare.py <image> <out.md>
"""
import json
import sys
import time

sys.path.insert(0, r"D:\projects\batch_ocr")


def env_key(path, name):
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


from PIL import Image

from core.glm_ocr_adapter import GLMOCREngine

img = Image.open(sys.argv[1])
if img.mode != "RGB":
    img = img.convert("RGB")

eng = GLMOCREngine(api_key=env_key(r"D:\projects\batch_ocr\.env", "GLM_API_KEY"))
t0 = time.time()
res = eng.ocr_image(img)
dt = time.time() - t0

text = res.get("text", "")
summary = {
    "elapsed_sec": round(dt, 1),
    "text_len": len(text),
    "engine": res.get("engine"),
    "error": res.get("error"),
}
print("GLM_STATS " + json.dumps(summary, ensure_ascii=False))
with open(sys.argv[2], "w", encoding="utf-8") as f:
    f.write(text)
print("SAVED", sys.argv[2])
