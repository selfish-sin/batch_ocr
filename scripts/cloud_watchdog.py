"""batch_ocr 批次看门狗：云端卡住时止损，云端恢复时提速。

背景与证据见 docs/mineru_incident_2026-11-24.md（2026-11-24 夜「全线 pending」事故）。

三条规则（本脚本的全部行为都只服务它们）：
  1. 失败即停手：批次卡在云端解析超过 --stuck-min 分钟就切本地链，不再往云端塞新任务。
     服务端没有取消端点（DELETE 返回 405/404），超时任务会一直占着槽位，越失败越堵。
  2. 按需探测：平时零云端请求，只读本地日志与状态库；只有判定卡住时才探 1 次。
  3. 探针预算：两次探针间隔不小于 --probe-gap 秒，每天不超过 --probe-max-day 次。

用法：
  python scripts/cloud_watchdog.py                 # 常驻看护
  python scripts/cloud_watchdog.py --once          # 跑一轮检查就退出（排障用）
  python scripts/cloud_watchdog.py --status        # 打印当前模式/预算/卡住时长，不动作

开关模式用 --set-mode mineru|local 手工指定（会重启批次；已识别页不重复花额度）。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = ROOT / "output" / "logs"
BATCH_LOG = LOG_DIR / "batch_ocr.log"
STATE_FILE = LOG_DIR / "cloud_watchdog_state.json"
BUDGET_FILE = LOG_DIR / "probe_budget.json"
WD_LOG = LOG_DIR / "cloud_watchdog.log"

DEFAULT_PROBE_GAP = 30 * 60
DEFAULT_PROBE_MAX_DAY = 6
DEFAULT_STUCK_MIN = 12

TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
START_MARK = "MinerU 云端解析开始"
# 整本完成类标记（出现即说明这本书的云端解析有结论）
DONE_MARKS = ("MinerU 文档级 OCR", "云端解析降级", "块失败", "MinerU 图片落盘")
# ★块级标记（单块回来）**不能**用来判定整本不卡：
# 一本 3 块的书只要有 1 块回来就会打印「图片落盘」，用它重置计时 = 永远判不出卡住。
# 2026-11-25 10:05 实测：390 页书切 3 块，2 块回来后第 3 块卡住 19 分钟，
# 看门狗一直报「卡住: 无」（11-25 上午同一现象的成因）。
# 判整本是否卡住，只认「MinerU 文档级 OCR / 云端解析降级 / 块失败」这三个**整本级**标记。
BOOK_DONE_MARKS = ("MinerU 文档级 OCR", "云端解析降级", "块失败")


def log(message: str) -> None:
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S ")
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(WD_LOG, "a", encoding="utf-8") as fh:
            fh.write(stamp + message + "\n")
    except OSError:
        pass
    print(stamp + message, flush=True)


def load_json(path: Path, default: dict) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return dict(default)


def save_json(path: Path, payload: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=1)
    except OSError:
        pass


def reload_state(state: dict) -> dict:
    """以状态文件为准刷新内存状态。

    外部 `--set-mode` 是**另一个进程**执行的，它只改文件；常驻看门狗内存里的
    mode 会停留在旧值。2026-11-25 实测：文件=mineru、内存=local → 批次一掉就被
    按 local 拉起，云端批次被降级成本地链（坑点 63 的反向复发）。
    """
    return load_json(STATE_FILE, state)


def pick_mode(state: dict) -> str:
    """当前应生效的模式：状态文件优先，其次内存默认值。

    这是「文件与内存不同步」的唯一权威判据——动手重启批次前必须走它，
    不能直接读内存里的 mode。
    """
    fresh = reload_state(state)
    return str(fresh.get("mode") or state.get("mode") or "mineru")


# 结构层救回（--stages output）也写同一个 batch_ocr.log；它的行没有时间戳或属另一批，
# 混进尾部会让「最后一条云端解析开始」落在救回任务的窗口里 → 看门狗误判卡住并切本地。
# 2026-11-25 实测：救回跑着时看门狗报「卡住 13 分钟」，而主批次正在正常出书。
RESCUE_MARKERS = ("_rescue", "rescue_v4_", "===== v3 ")


def _is_rescue_line(line: str) -> bool:
    return any(m in line for m in RESCUE_MARKERS)


def cloud_stuck_minutes(lines: list[str], now: datetime.datetime | None = None,
                        stuck_min: int = DEFAULT_STUCK_MIN) -> float | None:
    """返回「云端解析卡住多少分钟」；没有卡住返回 None。

    判据只认批次自己的日志：最后一条「MinerU 云端解析开始」之后，
    若没有出现完成类标记（文档级 OCR / 降级 / 块失败 / 图片落盘），就是卡住。
    不用 DB 的 processing 行 —— 那是跨批次遗留的陈旧状态，会误报。
    ★忽略救回/维护任务的日志行（它们与本批批次无关，见 RESCUE_MARKERS）。
    """
    now = now or datetime.datetime.now()
    rows = [ln for ln in lines if not _is_rescue_line(ln)]
    start_idx = None
    for i in range(len(rows) - 1, -1, -1):
        if START_MARK in rows[i]:
            start_idx = i
            break
    if start_idx is None:
        return None
    for line in rows[start_idx + 1:]:
        if any(mark in line for mark in BOOK_DONE_MARKS):
            return None
    stamp = TS_RE.match(lines[start_idx])
    if not stamp:
        return None
    try:
        started = datetime.datetime.strptime(stamp.group(1), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    minutes = (now - started).total_seconds() / 60.0
    return minutes if minutes > stuck_min else None


def probe_allowed(state: dict, budget: dict, now: float, min_gap: int, max_day: int) -> bool:
    """探针预算闸门：间隔够 + 今日次数没超。

    state 里有 last_probe（上次探针的 epoch 秒）；budget 里有 day / count。
    """
    if int(budget.get("count", 0)) >= int(max_day):
        return False
    last = float(state.get("last_probe", 0) or 0)
    return (now - last) >= int(min_gap)


def record_probe(state: dict, budget: dict, up: bool, err: str, now: float,
                 today: str) -> None:
    """把一次探针结果写进状态与预算账（budget.day 跨日自动清零）。"""
    if budget.get("day") != today:
        budget["day"] = today
        budget["count"] = 0
        budget["history"] = []
    budget["count"] = int(budget.get("count", 0)) + 1
    budget.setdefault("history", []).append(
        {"ts": datetime.datetime.now().isoformat(timespec="seconds"), "up": bool(up), "err": err[:120]}
    )
    state["last_probe"] = float(now)


def read_batch_log_tail(max_lines: int = 4000) -> list[str]:
    try:
        with open(BATCH_LOG, encoding="utf-8", errors="ignore") as fh:
            return fh.read().splitlines()[-max_lines:]
    except OSError:
        return []


def main_pids() -> list[int]:
    """列出当前跑着 main.py 的进程（Windows）。"""
    if os.name != "nt":
        return []
    script = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and "
              "$_.CommandLine -match 'main\\.py' } | Select-Object -ExpandProperty ProcessId")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                             capture_output=True, text=True, timeout=90).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    pids = [int(x) for x in out.split() if x.strip().isdigit()]
    return [p for p in pids if not is_rescue_pid(p)]


def rescue_pids() -> list[int]:
    """当前跑着的救回/维护型 main.py（--stages output）。看门狗不得杀它们。"""
    if os.name != "nt":
        return []
    script = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and "
              "$_.CommandLine -match 'main\\.py' -and $_.CommandLine -match 'stages' } | "
              "Select-Object -ExpandProperty ProcessId")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                             capture_output=True, text=True, timeout=90).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(x) for x in out.split() if x.strip().isdigit()]


def is_rescue_pid(pid: int) -> bool:
    """该 PID 的 main.py 是否带 --stages（救回/重输出任务，非批次主进程）。"""
    if os.name != "nt":
        return False
    script = (f"Get-CimInstance Win32_Process | Where-Object {{ $_.ProcessId -eq {pid} -and "
              f"$_.CommandLine -match 'stages' }} | Select-Object -ExpandProperty ProcessId")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                             capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return pid in [int(x) for x in out.split() if x.strip().isdigit()]


def kill_pids(pids: list[int]) -> None:
    for pid in pids:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, text=True)


def relaunch(mode: str, input_dir: str) -> int | None:
    """按模式重启批次（独立进程，会话中断也不会带走它）。"""
    kill_pids(main_pids())
    for _ in range(40):
        if not main_pids():
            break
        import time
        time.sleep(2)
    args = [sys.executable, "main.py", "--input", input_dir, "--output", "output",
            "--formats", "md,epub,txt", "--workers", "1"]
    if mode == "local":
        args += ["--ocr-card", "xiaomi-ocr"]
    out = open(LOG_DIR / ("batch_run_" + mode + ".out"), "ab", buffering=0)
    err = open(LOG_DIR / ("batch_run_" + mode + ".err"), "ab", buffering=0)
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    proc = subprocess.Popen(args, cwd=str(ROOT), stdout=out, stderr=err,
                            creationflags=flags, close_fds=True)
    log("切换 -> " + mode + "，新 PID " + str(proc.pid))
    return proc.pid


def probe_cloud() -> tuple[bool, str]:
    """探一次云端：返回 (可用?, 错误摘要)。只提交 1 个 1 页文件。"""
    try:
        sys.path.insert(0, str(ROOT))
        from core.mineru_api import MinerUClient
        import fitz
    except Exception as exc:
        return False, "probe import failed: " + repr(exc)[:120]
    pdf = Path(tempfile.gettempdir()) / "mineru_watchdog_probe.pdf"
    if not pdf.exists():
        try:
            doc = fitz.open()
            doc.new_page().insert_text((72, 72), "probe")
            doc.save(str(pdf))
            doc.close()
        except Exception as exc:
            return False, "probe pdf failed: " + repr(exc)[:120]
    try:
        # ★Key 池轮换探针（2026-11-25）：客户端内部会在 auth_error/quota_error 时
        # 自动换下一把 key 重试，所以「固定一把 key 探」的老缺口（那把额度用尽
        # → 误报云端 DOWN，实际换个 key 就好）一并补上了。
        client = MinerUClient(task_timeout=90)
        pages, errors = client.parse_pdf(str(pdf), [1])
        return bool(pages), str(errors)[:120]
    except Exception as exc:
        return False, repr(exc)[:120]


def resolve_input(explicit: str | None, state: dict) -> str | None:
    """输入目录优先级：命令行 > 状态文件 > 库里最近一次 run 的 cli_args.input。"""
    if explicit:
        return explicit
    saved = state.get("input")
    if saved:
        return str(saved)
    try:
        import sqlite3
        con = sqlite3.connect("file:" + str(ROOT / "output" / "batch_ocr.db") + "?mode=ro", uri=True)
        row = con.execute("select cli_args from usage_runs order by rowid desc limit 1").fetchone()
        con.close()
        if row and row[0]:
            return json.loads(row[0]).get("input")
    except Exception:
        pass
    return None


def load_env() -> None:
    """把 .env 读进 os.environ（已存在的键不覆盖），Key 不回显。"""
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def main() -> int:
    ap = argparse.ArgumentParser(description="batch_ocr 批次看门狗")
    ap.add_argument("--input", help="待处理目录（默认取状态文件/库里最近一次 run）")
    ap.add_argument("--once", action="store_true", help="跑一轮就退出")
    ap.add_argument("--status", action="store_true", help="只打印状态，不动作")
    ap.add_argument("--set-mode", choices=["mineru", "local"], help="手工切模式（会重启批次）")
    ap.add_argument("--stuck-min", type=int, default=DEFAULT_STUCK_MIN, help="卡住多少分钟算异常")
    ap.add_argument("--probe-gap", type=int, default=DEFAULT_PROBE_GAP, help="两次探针最小间隔（秒）")
    ap.add_argument("--probe-max-day", type=int, default=DEFAULT_PROBE_MAX_DAY, help="每天最多探几次")
    args = ap.parse_args()

    load_env()
    state = load_json(STATE_FILE, {"mode": "mineru", "last_probe": 0})
    budget = load_json(BUDGET_FILE, {"day": "", "count": 0, "history": []})
    input_dir = resolve_input(args.input, state)
    today = datetime.date.today().isoformat()
    if budget.get("day") != today:
        budget = {"day": today, "count": 0, "history": []}
    stuck = cloud_stuck_minutes(read_batch_log_tail(), stuck_min=args.stuck_min)

    print("模式: " + str(state.get("mode", "mineru"))
          + " | 探针今日 " + str(budget.get("count", 0)) + "/" + str(args.probe_max_day)
          + " | 卡住: " + (str(round(stuck)) + " 分钟" if stuck else "无")
          + " | main.py: " + ("运行中" if main_pids() else "未运行")
          + " | 输入: " + str(input_dir))
    if args.status:
        return 0
    if args.set_mode:
        if not input_dir:
            log("缺少输入目录，无法重启批次")
            return 2
        relaunch(args.set_mode, input_dir)
        state["mode"] = args.set_mode
        state["input"] = input_dir
        save_json(STATE_FILE, state)
        return 0

    import time
    while True:
        # ★整个决策周期（卡住判定 → 探针 → 切链 → 拉起批次）必须**每轮都跑**。
        # 11-25 实测：项目版曾把这段逻辑放在循环之外只跑一次，之后 while 里只剩
        # 「批次掉了就拉起」——「失败即停手」「云端恢复自动切回」这两条纪律等于没生效。
        # ★每轮重读状态/预算文件：外部 --set-mode 是另一个进程执行的、只改文件，
        #   常驻看门狗内存里的 mode 会停在旧值（文件=mineru、内存=local → 批次一掉
        #   就被按 local 拉起，云端批次被降级成本地链，坑点 63 的反向复发）。
        state = reload_state(state)
        budget = load_json(BUDGET_FILE, budget)
        today = datetime.date.today().isoformat()
        if budget.get("day") != today:
            budget = {"day": today, "count": 0, "history": []}
        now = datetime.datetime.now().timestamp()
        stuck = cloud_stuck_minutes(read_batch_log_tail(), stuck_min=args.stuck_min)
        mode = pick_mode(state)

        if not main_pids():
            if not input_dir:
                log("main.py 未运行且无法确定输入目录，跳过")
                return 2
            log("main.py 未运行，按当前模式拉起: " + mode)
            relaunch(mode, input_dir)
            state["input"] = input_dir
            save_json(STATE_FILE, state)
        else:
            rescue = rescue_pids()
            if rescue:
                log("检测到救回/维护型 main.py（PID " + ",".join(str(p) for p in rescue)
                    + "），本轮冻结模式切换：只提示，不动批次")
            if mode == "mineru" and stuck and not rescue:
                if not probe_allowed(state, budget, now, args.probe_gap, args.probe_max_day):
                    log("卡了 " + str(round(stuck)) + " 分钟，按预算暂不探（今日已探 "
                        + str(budget.get("count", 0)) + "/" + str(args.probe_max_day) + "）")
                else:
                    up, err = probe_cloud()
                    record_probe(state, budget, up, err, now, today)
                    save_json(STATE_FILE, state)
                    save_json(BUDGET_FILE, budget)
                    if up:
                        log("卡了 " + str(round(stuck)) + " 分钟，探针 UP → 云端只是慢，继续等")
                    else:
                        log("卡了 " + str(round(stuck)) + " 分钟，探针 DOWN（" + err + "）→ 切本地链")
                        if input_dir:
                            relaunch("local", input_dir)
                        state["mode"] = "local"
                        state["input"] = input_dir
                        save_json(STATE_FILE, state)
            elif mode == "local" and not rescue:
                if probe_allowed(state, budget, now, 3600, args.probe_max_day):
                    up, err = probe_cloud()
                    record_probe(state, budget, up, err, now, today)
                    save_json(STATE_FILE, state)
                    save_json(BUDGET_FILE, budget)
                    if up:
                        log("本地模式探针 UP → 切回云端 MinerU")
                        if input_dir:
                            relaunch("mineru", input_dir)
                        state["mode"] = "mineru"
                        state["input"] = input_dir
                        save_json(STATE_FILE, state)
                    else:
                        log("本地模式探针 DOWN → 继续本地，60 分钟后再看")
        save_json(BUDGET_FILE, budget)
        if args.once:
            return 0
        time.sleep(60)


if __name__ == "__main__":
    raise SystemExit(main())