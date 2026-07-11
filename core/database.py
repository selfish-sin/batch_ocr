"""
数据库管理模块 - SQLite状态管理
负责：建表、文件状态跟踪、页面状态跟踪、断点续跑

线程安全设计：isolation_level=None 自动提交 + threading.Lock 串行化写入，
配合 WAL 模式 + busy_timeout，多线程并发安全。
"""

import sqlite3
import os
import json
import threading
from datetime import datetime


class Database:
    """SQLite数据库管理器（线程安全）"""

    def __init__(self, db_path="batch_ocr.db"):
        self.db_path = db_path
        # isolation_level=None → 自动提交，无事务冲突
        self.conn = sqlite3.connect(db_path, check_same_thread=False,
                                     isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._exec("PRAGMA journal_mode=WAL")
        self._exec("PRAGMA busy_timeout=5000")
        self._create_tables()
        self._migrate_tables()

    def _exec(self, sql, params=None):
        """线程安全的写操作（Lock + execute，autocommit 自动提交）"""
        with self._lock:
            if params is not None:
                return self.conn.execute(sql, params)
            else:
                return self.conn.execute(sql)

    def _create_tables(self):
        """建表（如果不存在）"""
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT UNIQUE NOT NULL,
                filename TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                total_pages INTEGER DEFAULT 0,
                processed_pages INTEGER DEFAULT 0,
                output_text_path TEXT,
                output_pdf_path TEXT,
                output_docx_path TEXT,
                output_report_path TEXT,
                error_msg TEXT,
                stage_status TEXT DEFAULT '{}',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS pages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id INTEGER REFERENCES files(id),
                page_num INTEGER NOT NULL,
                ocr_status TEXT DEFAULT 'pending',
                ocr_engine TEXT,
                ocr_text TEXT,
                ocr_md_text TEXT,
                ocr_words_json TEXT,
                confidence REAL,
                proofread_text TEXT,
                translated_text TEXT,
                quality_score REAL,
                error_msg TEXT,
                retry_count INTEGER DEFAULT 0,
                UNIQUE(file_id, page_num)
            );

            CREATE TABLE IF NOT EXISTS translation_memory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_text TEXT NOT NULL,
                target_text TEXT NOT NULL,
                source_hash TEXT UNIQUE,
                quality_score REAL,
                domain TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS glm_usage (
                date TEXT PRIMARY KEY,
                count INTEGER DEFAULT 0
            );

            -- ── v4.2.2 资源记账 ──
            -- 每次运行（一次 GUI "开始处理" / 一次 CLI main.py）一条
            CREATE TABLE IF NOT EXISTS usage_runs (
                run_id TEXT PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                elapsed_sec REAL,
                cli_args TEXT,                  -- JSON
                stages TEXT,                    -- 实际跑的环节 JSON
                file_count INTEGER DEFAULT 0,
                total_pages INTEGER DEFAULT 0,
                status TEXT                     -- ok / partial / error
            );

            -- 每次 API 调用一行（GLM-OCR / DeepSeek / Qwen-MT / RapidOCR 各一行）
            CREATE TABLE IF NOT EXISTS usage_calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                file_id INTEGER,
                page_num INTEGER,               -- 单页调用填页号；批量调用填 NULL，看 extra.batch_pages
                engine TEXT NOT NULL,           -- glm / deepseek / qwen-mt / rapid
                model TEXT,
                stage TEXT,                     -- recognize / translate / proofread / proofread_final
                prompt_tokens INTEGER,          -- GLM-OCR / RapidOCR 不返 token，填 NULL
                completion_tokens INTEGER,
                total_tokens INTEGER,
                elapsed_sec REAL NOT NULL,
                status TEXT,                    -- ok / error
                error_type TEXT,
                extra TEXT,                     -- JSON: batch_pages / fallback_from / no_token_info...
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_usage_calls_run ON usage_calls(run_id);
            CREATE INDEX IF NOT EXISTS idx_usage_calls_engine ON usage_calls(engine);

            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id INTEGER REFERENCES files(id),
                level TEXT,
                message TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        self._migrate_tables()
        if hasattr(self.conn, 'commit'):
            self.conn.commit()

    def _migrate_tables(self):
        """给旧数据库补新增字段"""
        migrations = {
            "files": {
                "output_text_path": "TEXT",
                "output_pdf_path": "TEXT",
                "output_docx_path": "TEXT",
                "output_report_path": "TEXT",
                "stage_status": "TEXT DEFAULT '{}'",
            },
            "pages": {
                "ocr_words_json": "TEXT",
                "ocr_md_text": "TEXT",
                "proofread_text": "TEXT",
                "translated_text": "TEXT",
                "quality_score": "REAL",
            }
        }

        for table, columns in migrations.items():
            existing = {
                row[1] for row in self._exec(f"PRAGMA table_info({table})").fetchall()
            }
            for column, col_type in columns.items():
                if column not in existing:
                    self._exec(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")

    # ===== 环节状态管理 =====

    def mark_stage(self, file_id, stage, status="done"):
        """
        标记某个环节已完成/跳过/失败。
        stage ∈ {recognize, translate, proofread, output}
        status ∈ {done, skipped, error}
        """
        current = self.get_stage(file_id)
        current[stage] = status
        self._exec(
            "UPDATE files SET stage_status=?, updated_at=? WHERE id=?",
            (json.dumps(current, ensure_ascii=False), datetime.now().isoformat(), file_id)
        )
        self.conn.commit()

    def get_stage(self, file_id):
        """获取文件所有环节状态，返回 dict"""
        row = self._exec(
            "SELECT stage_status FROM files WHERE id=?", (file_id,)
        ).fetchone()
        if row and row[0]:
            try:
                return json.loads(row[0])
            except (json.JSONDecodeError, TypeError):
                pass
        return {}

    def is_stage_done(self, file_id, stage):
        """检查某个环节是否已完成"""
        return self.get_stage(file_id).get(stage) == "done"

    def get_files_for_stage(self, stage):
        """
        获取需要进行某个环节的文件。
        条件：文件状态为 done（文本识别已完成），且 stage_status 中该环节未完成。
        """
        rows = self._exec(
            "SELECT * FROM files WHERE status='done' ORDER BY id"
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            stages = {}
            try:
                stages = json.loads(d.get("stage_status") or "{}")
            except (json.JSONDecodeError, TypeError):
                pass
            if stages.get(stage) not in ("done", "skipped"):
                result.append(d)
        return result

    # ===== 文件操作 =====

    def add_file(self, path, total_pages=0):
        """添加文件记录（如果已存在则跳过）"""
        filename = os.path.basename(path)
        try:
            self._exec(
                "INSERT OR IGNORE INTO files (path, filename, total_pages) VALUES (?, ?, ?)",
                (path, filename, total_pages)
            )
        except sqlite3.Error:
            pass
        return self.get_file_by_path(path)

    def get_file_by_path(self, path):
        """根据路径获取文件记录"""
        row = self._exec(
            "SELECT * FROM files WHERE path = ?", (path,)
        ).fetchone()
        return dict(row) if row else None

    def get_pending_files(self):
        """获取所有待处理文件"""
        rows = self._exec(
            "SELECT * FROM files WHERE status IN ('pending', 'processing') ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]

    def list_done_files(self):
        """列出所有已完成的文件（用于"从缓存重输出"功能）。

        返回字段：id / path / filename / total_pages / processed_pages /
                  output_*_path / updated_at / stage_status
        按 updated_at 倒序，最近处理的在前。
        """
        rows = self._exec(
            "SELECT * FROM files WHERE status='done' ORDER BY updated_at DESC, id DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_file_by_id(self, file_id):
        """按 id 获取文件记录（重输出功能用）"""
        row = self._exec("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        return dict(row) if row else None


    def update_file_status(self, file_id, status, error_msg=None):
        """更新文件状态"""
        self._exec(
            "UPDATE files SET status=?, error_msg=?, updated_at=? WHERE id=?",
            (status, error_msg, datetime.now().isoformat(), file_id)
        )
        self.conn.commit()

    def update_file_pages(self, file_id, total_pages):
        """更新文件总页数"""
        self._exec(
            "UPDATE files SET total_pages=? WHERE id=?",
            (total_pages, file_id)
        )
        self.conn.commit()

    def update_file_outputs(self, file_id, text_path=None, pdf_path=None,
                            docx_path=None, report_path=None):
        """更新文件输出路径"""
        self._exec("""
            UPDATE files
            SET output_text_path=COALESCE(?, output_text_path),
                output_pdf_path=COALESCE(?, output_pdf_path),
                output_docx_path=COALESCE(?, output_docx_path),
                output_report_path=COALESCE(?, output_report_path),
                updated_at=?
            WHERE id=?
        """, (text_path, pdf_path, docx_path, report_path,
              datetime.now().isoformat(), file_id))
        self.conn.commit()

    def increment_processed(self, file_id):
        """处理页数+1"""
        self._exec(
            "UPDATE files SET processed_pages = processed_pages + 1, updated_at=? WHERE id=?",
            (datetime.now().isoformat(), file_id)
        )
        self.conn.commit()

    def reset_processed(self, file_id):
        """重置已处理页数（新流程开始前归零）"""
        self._exec(
            "UPDATE files SET processed_pages = 0, updated_at=? WHERE id=?",
            (datetime.now().isoformat(), file_id)
        )

    # ===== 页面操作 =====

    def add_page(self, file_id, page_num):
        """添加页面记录"""
        try:
            self._exec(
                "INSERT OR IGNORE INTO pages (file_id, page_num) VALUES (?, ?)",
                (file_id, page_num)
            )
        except sqlite3.Error:
            pass

    def get_pending_pages(self, file_id):
        """获取某文件的待处理页面"""
        rows = self._exec(
            "SELECT * FROM pages WHERE file_id=? AND ocr_status='pending' ORDER BY page_num",
            (file_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def update_page_ocr(self, file_id, page_num, status, text=None, md_text=None,
                        confidence=None, engine=None, error_msg=None, words=None):
        """更新页面OCR结果"""
        words_json = json.dumps(words, ensure_ascii=False) if words is not None else None
        self._exec("""
            UPDATE pages SET ocr_status=?, ocr_text=?, ocr_md_text=COALESCE(?, ocr_md_text),
                            ocr_words_json=?, confidence=?,
                            ocr_engine=?, error_msg=?
            WHERE file_id=? AND page_num=?
        """, (status, text, md_text, words_json, confidence, engine, error_msg, file_id, page_num))
        self.conn.commit()

    def increment_page_retry(self, file_id, page_num):
        """页面重试次数+1"""
        self._exec(
            "UPDATE pages SET retry_count = retry_count + 1 WHERE file_id=? AND page_num=?",
            (file_id, page_num)
        )
        self.conn.commit()

    def get_page(self, file_id, page_num):
        """获取单页信息"""
        row = self._exec(
            "SELECT * FROM pages WHERE file_id=? AND page_num=?",
            (file_id, page_num)
        ).fetchone()
        return dict(row) if row else None

    def update_page_ai(self, file_id, page_num, proofread_text=None,
                       translated_text=None, quality_score=None):
        """更新页面AI校对/翻译结果"""
        self._exec("""
            UPDATE pages
            SET proofread_text=COALESCE(?, proofread_text),
                translated_text=COALESCE(?, translated_text),
                quality_score=COALESCE(?, quality_score)
            WHERE file_id=? AND page_num=?
        """, (proofread_text, translated_text, quality_score, file_id, page_num))
        self.conn.commit()

    def get_done_pages(self, file_id):
        """获取某文件所有已完成OCR的页面"""
        rows = self._exec(
            "SELECT * FROM pages WHERE file_id=? AND ocr_status='done' ORDER BY page_num",
            (file_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def add_translation_memory(self, source_text, target_text, source_hash,
                               quality_score=None, domain=None):
        """添加翻译记忆"""
        self._exec("""
            INSERT OR REPLACE INTO translation_memory
            (source_text, target_text, source_hash, quality_score, domain)
            VALUES (?, ?, ?, ?, ?)
        """, (source_text, target_text, source_hash, quality_score, domain))
        self.conn.commit()

    def get_translation_memory(self, source_hash):
        """按hash读取翻译记忆"""
        row = self._exec(
            "SELECT * FROM translation_memory WHERE source_hash=?",
            (source_hash,)
        ).fetchone()
        return dict(row) if row else None

    # ===== v4.2.2 资源记账 =====

    def start_run(self, run_id, cli_args=None, stages=None, file_count=0):
        """记录一次运行开始。cli_args / stages 接 list/dict/str，内部转 JSON。"""
        def _to_json(v):
            if v is None: return None
            if isinstance(v, str): return v
            try: return json.dumps(v, ensure_ascii=False)
            except Exception: return repr(v)
        self._exec(
            "INSERT INTO usage_runs (run_id, started_at, cli_args, stages, file_count, status) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, datetime.now().isoformat(),
             _to_json(cli_args), _to_json(stages),
             int(file_count or 0), "running")
        )

    def update_run_pages(self, run_id, total_pages):
        """运行过程中累加总页数（每个文件识别后调用）。"""
        self._exec(
            "UPDATE usage_runs SET total_pages = total_pages + ? WHERE run_id=?",
            (int(total_pages or 0), run_id)
        )

    def finish_run(self, run_id, status="ok"):
        """标记运行结束，写 finished_at + elapsed_sec。"""
        row = self._exec(
            "SELECT started_at FROM usage_runs WHERE run_id=?", (run_id,)
        ).fetchone()
        if not row:
            return
        try:
            started = datetime.fromisoformat(row["started_at"])
            elapsed = (datetime.now() - started).total_seconds()
        except Exception:
            elapsed = 0.0
        self._exec(
            "UPDATE usage_runs SET finished_at=?, elapsed_sec=?, status=? WHERE run_id=?",
            (datetime.now().isoformat(), float(elapsed), status, run_id)
        )

    def add_usage_call(self, run_id, engine, elapsed_sec, *,
                       file_id=None, page_num=None, model=None, stage=None,
                       prompt_tokens=None, completion_tokens=None, total_tokens=None,
                       status="ok", error_type=None, extra=None):
        """写一条 API 调用账目。GLM/Rapid 的 token 列传 None。"""
        extra_json = None
        if extra is not None:
            extra_json = json.dumps(extra, ensure_ascii=False) if not isinstance(extra, str) else extra
        self._exec(
            "INSERT INTO usage_calls "
            "(run_id, file_id, page_num, engine, model, stage, "
            " prompt_tokens, completion_tokens, total_tokens, "
            " elapsed_sec, status, error_type, extra) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, file_id, page_num, engine, model, stage,
             prompt_tokens, completion_tokens, total_tokens,
             float(elapsed_sec), status, error_type, extra_json)
        )

    def add_usage_calls_batch(self, calls):
        """批量写 usage_call（同锁内一次性 INSERT，减少锁竞争）。
        calls: [{run_id, engine, elapsed_sec, ...}, ...]，字段同 add_usage_call 关键字。
        """
        if not calls:
            return
        rows = []
        for c in calls:
            extra = c.get("extra")
            if extra is not None and not isinstance(extra, str):
                extra = json.dumps(extra, ensure_ascii=False)
            rows.append((
                c.get("run_id"), c.get("file_id"), c.get("page_num"),
                c.get("engine"), c.get("model"), c.get("stage"),
                c.get("prompt_tokens"), c.get("completion_tokens"), c.get("total_tokens"),
                float(c.get("elapsed_sec") or 0.0),
                c.get("status", "ok"), c.get("error_type"),
                extra,
            ))
        with self._lock:
            self.conn.executemany(
                "INSERT INTO usage_calls "
                "(run_id, file_id, page_num, engine, model, stage, "
                " prompt_tokens, completion_tokens, total_tokens, "
                " elapsed_sec, status, error_type, extra) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows
            )

    def list_runs(self, limit=100):
        """列出最近 N 次运行（不带明细，明细用 get_run_calls 取）。"""
        rows = self._exec(
            "SELECT * FROM usage_runs ORDER BY started_at DESC, run_id DESC LIMIT ?",
            (int(limit),)
        ).fetchall()
        return [dict(r) for r in rows]

    def get_run_calls(self, run_id):
        """取某次运行的全部调用明细。"""
        rows = self._exec(
            "SELECT * FROM usage_calls WHERE run_id=? ORDER BY id ASC",
            (run_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def get_run_summary(self, run_id):
        """某次运行的按引擎聚合统计。
        返回: {run_row, by_engine: [{engine, calls, total_elapsed, prompt, completion, total}, ...]}
        """
        run = self._exec(
            "SELECT * FROM usage_runs WHERE run_id=?", (run_id,)
        ).fetchone()
        if not run:
            return None
        rows = self._exec(
            "SELECT engine, COUNT(*) AS calls, "
            " COALESCE(SUM(elapsed_sec), 0) AS total_elapsed, "
            " SUM(prompt_tokens) AS prompt, "
            " SUM(completion_tokens) AS completion, "
            " SUM(total_tokens) AS total "
            "FROM usage_calls WHERE run_id=? GROUP BY engine ORDER BY calls DESC",
            (run_id,)
        ).fetchall()
        by_engine = []
        for r in rows:
            d = dict(r)
            for k in ("prompt", "completion", "total"):
                d[k] = d[k] if d[k] is not None else None
            by_engine.append(d)
        return {"run": dict(run), "by_engine": by_engine}

    # ===== 日志 =====

    def add_log(self, file_id, level, message):
        """添加处理日志"""
        self._exec(
            "INSERT INTO logs (file_id, level, message) VALUES (?, ?, ?)",
            (file_id, level, message)
        )
        self.conn.commit()

    # ===== 统计 =====

    def get_stats(self):
        """获取处理统计"""
        stats = {}
        stats["total_files"] = self._exec(
            "SELECT COUNT(*) FROM files"
        ).fetchone()[0]
        stats["done_files"] = self._exec(
            "SELECT COUNT(*) FROM files WHERE status='done'"
        ).fetchone()[0]
        stats["error_files"] = self._exec(
            "SELECT COUNT(*) FROM files WHERE status='error'"
        ).fetchone()[0]
        stats["total_pages"] = self._exec(
            "SELECT COALESCE(SUM(total_pages), 0) FROM files"
        ).fetchone()[0]
        stats["done_pages"] = self._exec(
            "SELECT COUNT(*) FROM pages WHERE ocr_status='done'"
        ).fetchone()[0]
        return stats

    def close(self):
        """关闭连接"""
        self.conn.close()
