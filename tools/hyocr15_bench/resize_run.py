import sys, time, json, subprocess
from PIL import Image
Image.MAX_IMAGE_PIXELS = None

src = Image.open(r"D:\tmp\hyocr15\real_page.png").convert("RGB")
for side in (2048, 1536):
    w, h = src.size
    scale = side / max(w, h)
    img = src.resize((round(w*scale), round(h*scale)), Image.LANCZOS)
    p = rf"D:\tmp\hyocr15\real_page_{side}.png"
    img.save(p)
    t0 = time.time()
    r = subprocess.run(
        [r"D:\tmp\hyocr15\.venv\Scripts\python.exe", r"D:\tmp\hyocr15\infer.py", p,
         rf"D:\tmp\hyocr15\hyocr_real_{side}.md", "4096"],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    dt = time.time() - t0
    stats = [l for l in r.stdout.splitlines() if l.startswith("STATS")]
    print(f"=== side={side} size={img.size} wall={dt:.0f}s rc={r.returncode}")
    print(stats[0] if stats else r.stdout[-500:] + r.stderr[-800:])
