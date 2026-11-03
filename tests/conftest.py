"""测试会话级隔离。

封面 v2 的 AI 背景会在存在 SENSENOVA_API_KEY 时真实调用生图接口（慢、且烧免费额度），
而本机 .env 里就有这个 Key——单测默认一律关掉，需要验证 AI 路线的用例用
`patch.dict(os.environ, {"BATCH_OCR_COVER_AI": "1"})` 显式打开。
"""

import os

os.environ["BATCH_OCR_COVER_AI"] = "0"
