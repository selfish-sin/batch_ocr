"""Xiaomi-OCR-0 端到端冒烟：走 main._create_ocr_router 真实装配路径跑一页。

用途：新增/更换本地引擎后，确认「卡片 → engine_map → router → 适配器 → llama-server」
整条链路通，且 vendor/ 下的二进制与权重能被默认路径找到。

用法：python scripts/smoke_xiaomi_engine.py [样张路径]
"""

import json
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import yaml  # noqa: E402

import main  # noqa: E402
from core.env_loader import load_env  # noqa: E402


def main_smoke() -> int:
    load_env()
    cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
    cards = json.loads((PROJECT_ROOT / "model_cards.json").read_text(encoding="utf-8"))
    ocr_cfg = cfg.get("ocr", {}) or {}

    router, _meta = main._create_ocr_router(
        ocr_cfg.get("engines", {}) or {},
        cards,
        # 故意固定卡：这是 Xiaomi 引擎冒烟脚本，不跟随链配置变化。
        requested_card_id="xiaomi-ocr",
        circuit_breaker_cfg=ocr_cfg.get("circuit_breaker", {}) or {},
        document_fallback_wait_seconds=ocr_cfg.get("document_fallback_wait_seconds", 120.0),
        quality_gate_enabled=True,
    )

    print("primary_engine_id =", router.primary_engine_id)
    print("fallbacks         =", [eid for eid, _ in router._fallbacks])

    sample = (
        Path(sys.argv[1]) if len(sys.argv) > 1
        else PROJECT_ROOT / "vendor" / "bench" / "real_page.png"
    )
    print("sample            =", sample)
    if not sample.is_file():
        print("!! 样张不存在，跳过识别")
        return 2

    eng = router.primary
    print("engine paths      =", eng.server_exe.name, "/", eng.model_path.name)
    print("server_exe exists =", eng.server_exe.is_file())
    print("model_path exists =", eng.model_path.is_file())

    t0 = time.time()
    res = eng.ocr_image(str(sample))
    elapsed = time.time() - t0

    text = res.get("text") or ""
    print("---")
    print("elapsed_sec = %.2f" % elapsed)
    print("engine      =", res.get("engine"))
    print("error_type  =", res.get("error_type"))
    print("out_chars   =", len(text))
    print("usage       =", (eng.take_usage() or [{}])[0].get("completion_tokens"))
    print("head        =", text[:120].replace("\n", " / "))

    ok = bool(text.strip()) and not res.get("error_type")
    print("---")
    print("SMOKE", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main_smoke())
