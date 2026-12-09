# -*- coding: utf-8 -*-
"""batch_ocr 批次只读监控（monitor_check.py）

每运行一次 = 巡检一轮：读日志增量 + 数据库（只读 URI）+ 进程状态，
把结果追加到 output/logs/monitor_report.md 并打印到 stdout。

只读红线：本脚本不修改项目任何文件、不写数据库、不碰进程、不向 MinerU 云端
提交任何任务。唯一写入：monitor_report.md（监控记录本身）和
monitor_state.json（日志轮询游标，丢了只是重新建基线）。

用法（由监控 Agent 每 ~20 分钟执行一次）：
    python D:\\projects\\batch_ocr\\scripts\\monitor_check.py
退出码恒为 0（监控本身失败不该惊动调用方，失败原因会写进报告）。
"""
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_PATH = os.path.join(BASE, "output", "logs", "batch_ocr.log")
DB_PATH = os.path.join(BASE, "output", "batch_ocr.db")
REPORT_PATH = os.path.join(BASE, "output", "logs", "monitor_report.md")
STATE_PATH = os.path.join(BASE, "output", "logs", "monitor_state.json")
QUOTA_CAP = 5000  # config engines.mineru.daily_file_cap（单点常量在 core/mineru_api.py）

LOG_TS = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")

# 问题签名（出现在日志增量里即计数/记录样例）
SIG_PROBLEMS = [
    ("timeout", "任务轮询超时"),
    ("degrade", "云端解析降级"),
    ("error", "[ERROR]"),
    ("recognize_err", "文本识别异常"),
    ("zero_page", "页数为 0"),
    ("missing", "no such file"),
]
# 正常签名（只计数，用于节奏感）
# 正常签名：只数日志里真实出现的成功行，不硬编码引擎清单
# （引擎集合由 core.ocr_chains 管理，日志签名随引擎日志文案变化时单独同步）。
SIG_OK = [
    ("mineru_ok", "MinerU 文档级 OCR: 成功"),
]


def load_state():
    try:
        with io.open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    try:
        with io.open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
    except Exception:
        pass


def read_log_delta(state):
    """返回 (增量文本, 最新时间戳 datetime|None, 新增行数)。首轮只建游标不扫描。"""
    try:
        size = os.path.getsize(LOG_PATH)
    except OSError:
        return "", None, 0
    offset = int(state.get("log_offset", 0) or 0)
    if size < offset:            # 日志被截断/重建
        offset = 0
    if not state.get("baseline_done"):
        state["log_offset"] = size
        state["baseline_done"] = True
        return "", None, 0
    if size == offset:
        return "", None, 0
    with io.open(LOG_PATH, "rb") as f:
        f.seek(offset)
        raw = f.read()
    state["log_offset"] = size
    text = raw.decode("utf-8", errors="replace")
    last_ts = None
    try:
        with io.open(LOG_PATH, "rb") as f:
            f.seek(max(0, size - 65536))
            tail = f.read().decode("utf-8", errors="replace")
        for line in reversed(tail.splitlines()):
            m = LOG_TS.match(line)
            if m:
                last_ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                break
    except Exception:
        pass
    return text, last_ts, text.count("\n")


def scan_signatures(delta):
    counts = {k: 0 for k, _ in SIG_PROBLEMS}
    counts.update({k: 0 for k, _ in SIG_OK})
    samples = []
    for line in delta.splitlines():
        for k, pat in SIG_PROBLEMS:
            if pat in line:
                counts[k] += 1
                if len(samples) < 8:
                    samples.append(line.strip()[:160])
        for k, pat in SIG_OK:
            if pat in line:
                counts[k] += 1
    return counts, samples


def db_snapshot():
    out = {"counts": {}, "processing": [], "quota_today": 0,
           "timeout_errors_today": 0, "ok": False}
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % DB_PATH.replace("\\", "/"),
                               uri=True)
        out["counts"] = dict(conn.execute(
            "SELECT status, COUNT(*) FROM files GROUP BY status").fetchall())
        out["processing"] = [
            {"name": r[0], "pages": r[1], "total": r[2], "updated_at": r[3]}
            for r in conn.execute(
                "SELECT filename, processed_pages, total_pages, updated_at "
                "FROM files WHERE status='processing' ORDER BY id")
        ]
        rows = conn.execute(
            "SELECT extra, error_type FROM usage_calls "
            "WHERE engine='mineru' AND date(created_at)=date('now','localtime')"
        ).fetchall()
        total = 0
        terr = 0
        for extra, etype in rows:
            try:
                total += int((json.loads(extra or "{}")).get("chunks") or 0)
            except Exception:
                total += 1
            if etype == "timeout":
                terr += 1
        out["quota_today"] = total
        out["timeout_errors_today"] = terr
        out["ok"] = True
        conn.close()
    except Exception as e:
        out["db_error"] = "%s: %s" % (type(e).__name__, e)
    return out


def main_py_pids():
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
             "Where-Object { $_.CommandLine -match 'main\\.py' } | "
             "Select-Object -ExpandProperty ProcessId"],
            capture_output=True, text=True, timeout=30).stdout
        return [int(x) for x in out.split() if x.strip().isdigit()]
    except Exception:
        return None  # 探测失败 ≠ 进程不存在


def age_minutes(iso_text):
    try:
        dt = datetime.fromisoformat(iso_text)
        return (datetime.now() - dt).total_seconds() / 60.0
    except Exception:
        return None


def main():
    now = datetime.now()
    state = load_state()
    problems = []
    notes = []

    delta, last_ts, new_lines = read_log_delta(state)
    sig, samples = scan_signatures(delta)
    db = db_snapshot()
    pids = main_py_pids()

    counts = db["counts"]
    done = counts.get("done", 0)
    err = counts.get("error", 0)
    pending = counts.get("pending", 0)
    processing = counts.get("processing", 0)
    todo = pending + processing

    last_counts = state.get("last_counts") or {}
    delta_done = done - int(last_counts.get("done", done))
    state["last_counts"] = {"done": done}

    # ── 判定 ──
    log_age = ((now - last_ts).total_seconds() / 60.0) if last_ts else None

    if not db.get("ok"):
        problems.append("数据库读取失败：%s" % db.get("db_error"))
    if log_age is not None and log_age > 75 and todo > 0:
        problems.append("批次疑似挂起：日志 %.0f 分钟无更新且还有 %d 本书未完结"
                        % (log_age, todo))
    if pids is not None and not pids and todo > 0:
        state["proc_missing"] = int(state.get("proc_missing", 0)) + 1
        if state["proc_missing"] >= 3:
            problems.append("main.py 进程已连续 %d 轮不存在，但库里还有 %d 本书未完结"
                            % (state["proc_missing"], todo))
        else:
            notes.append("main.py 未运行（第 %d 轮；跑批 Agent 可能正在重启/准备）"
                         % state["proc_missing"])
    else:
        state["proc_missing"] = 0
    if sig["timeout"] >= 3:
        problems.append("本轮 MinerU 超时 %d 次：云端疑似仍故障（熔断应已自动介入，"
                        "冷却到期会再探测；只记录，无需处理）" % sig["timeout"])
    if db.get("quota_today", 0) > QUOTA_CAP * 0.8:
        problems.append("今日 MinerU 额度已用 %d/%d，接近上限"
                        % (db["quota_today"], QUOTA_CAP))
    fresh_errs = sig["error"] + sig["recognize_err"] + sig["zero_page"] + sig["missing"]
    if fresh_errs:
        problems.append("本轮新增 %d 条错误行（详见下方样例）" % fresh_errs)

    # ── 组装报告 ──
    cur = []
    for b in db["processing"]:
        age = age_minutes(b["updated_at"])
        cur.append("《%s》 %s/%s 页%s" % (
            b["name"], b["pages"], b["total"],
            "（更新于 %.0f 分钟前）" % age if age is not None else ""))
    if pids is None:
        proc_txt = "进程探测失败（PowerShell 超时，不代表进程不在）"
    elif pids:
        proc_txt = "main.py 运行中 (PID %s)" % ",".join(map(str, pids))
    else:
        proc_txt = "main.py 未运行"

    verdict = "✅ 正常"
    if problems:
        verdict = "；".join("⚠【问题】%s" % p for p in problems)
    elif notes:
        verdict = "✅ 正常（%s）" % "；".join(notes)

    section = []
    section.append("\n## %s 第%d轮" % (now.strftime("%Y-%m-%d %H:%M"),
                                     int(state.get("round", 0)) + 1))
    section.append("- 进度: done=%d error=%d pending=%d processing=%d（done 较上轮 %+d）"
                   % (done, err, pending, processing, delta_done))
    section.append("- 当前书: %s" % ("；".join(cur) if cur else "无"))
    section.append("- 本轮日志: +%d 行 | MinerU 成功 %d 本 | 超时 %d | 降级 %d"
                   % (new_lines, sig["mineru_ok"], sig["timeout"], sig["degrade"]))
    section.append("- 额度(今日): %d/%d 份 | 今日超时 %d 次"
                   % (db.get("quota_today", 0), QUOTA_CAP,
                      db.get("timeout_errors_today", 0)))
    section.append("- 进程: %s | 日志最新 %s"
                   % (proc_txt, ("%.0f 分钟前" % log_age) if log_age is not None else "未知"))
    section.append("- 判定: %s" % verdict)
    if samples:
        section.append("- 错误样例:")
        section.extend("  - `%s`" % s for s in samples)
    text = "\n".join(section) + "\n"

    try:
        with io.open(REPORT_PATH, "a", encoding="utf-8") as f:
            f.write(text)
    except Exception:
        pass

    state["round"] = int(state.get("round", 0)) + 1
    state["last_check"] = now.isoformat(timespec="seconds")
    save_state(state)

    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
