"""
数据库管理模块 - SQLite状态管理
负责：建表、文件状态跟踪、页面状态跟踪、断点续跑

线程安全设计：isolation_level=None 自动提交 + threading.Lock 串行化写入，
配合 WAL 模式 + busy_timeout，多线程并发安全。
"""

import sqlite3
import os
import json
import logging
import threading
import time
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

# 可选字段的「没传」哨兵：api_update_job 要能区分「不改」和「显式清空」
_API_UNSET = object()


class Database:
    """SQLite数据库管理器（线程安全）"""

    def __init__(self, db_path="batch_ocr.db"):
        self.db_path = db_path
        # isolation_level=None → 自动提交，无事务冲突
        # cached_statements=0：连接跨线程共享时 CPython 的语句缓存会让不同线程
        # 复用同一条预备语句，偶发读不到刚提交的行/InterfaceError（实测）。
        self.conn = sqlite3.connect(db_path, check_same_thread=False,
                                     isolation_level=None, cached_statements=0)
        self.conn.row_factory = sqlite3.Row
        # RLock：允许 _query_one/_query_all/_exec_write 在持锁期间调用 _exec，
        # 既保证 execute + fetch + close 全程原子无跨线程游标竞态，又保持 _exec
        # 作为单点执行钩子兼容既有调用与测试桩。
        self._lock = threading.RLock()
        # PRAGMA 的游标必须关掉：留着会把连接钉在建库时的 WAL 快照上，
        # 之后本连接读不到任何后来提交的租约/job（脏读般的假「不存在」）。
        self._exec_write("PRAGMA journal_mode=WAL")
        self._exec_write("PRAGMA busy_timeout=5000")
        self._create_tables()
        # 迁移在 __init__ 跑一次：先补列，再按补齐后的列建索引
        # （索引写在 executescript 里会因老库缺列当场炸，迁移都没机会跑）
        self._migrate_tables()
        self._create_optional_indexes()

    def _exec(self, sql, params=None):
        """线程安全的 SQL 执行入口（Lock + execute，autocommit 自动提交）。"""
        with self._lock:
            if params is not None:
                return self.conn.execute(sql, params)
            else:
                return self.conn.execute(sql)

    def _query_one(self, sql, params=None):
        """线程安全单行查询：execute + fetchone + close 全程在同一锁内完成。"""
        with self._lock:
            cur = self._exec(sql, params)
            try:
                return cur.fetchone()
            finally:
                cur.close()

    def _query_all(self, sql, params=None):
        """线程安全多行查询：execute + fetchall + close 全程在同一锁内完成。"""
        with self._lock:
            cur = self._exec(sql, params)
            try:
                return cur.fetchall()
            finally:
                cur.close()

    def _exec_write(self, sql, params=None) -> int:
        """线程安全写操作：execute + 取 rowcount + close 全程在同一锁内完成。"""
        with self._lock:
            cur = self._exec(sql, params)
            try:
                rc = getattr(cur, "rowcount", 0)
                return rc if isinstance(rc, int) and rc > 0 else 0
            finally:
                cur.close()

    def _create_tables(self):
        """建表（如果不存在）"""
        # executescript 需在锁内，避免与其它写并发
        with self._lock:
            self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT UNIQUE NOT NULL,
                filename TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                total_pages INTEGER DEFAULT 0,
                processed_pages INTEGER DEFAULT 0,
                error_msg TEXT,
                stage_status TEXT DEFAULT '{}',
                batch_id TEXT,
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

            -- 每次 API 调用一行（各 OCR 引擎各一行；engine 取值为适配器 id）
            CREATE TABLE IF NOT EXISTS usage_calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                file_id INTEGER,
                page_num INTEGER,               -- 单页调用填页号；批量调用填 NULL，看 extra.batch_pages
                engine TEXT NOT NULL,           -- glm / rapid
                model TEXT,
                stage TEXT,                     -- recognize
                prompt_tokens INTEGER,          -- RapidOCR / MinerU 不返 token，填 NULL
                completion_tokens INTEGER,
                total_tokens INTEGER,
                elapsed_sec REAL NOT NULL,
                status TEXT,                    -- ok / error
                error_type TEXT,
                extra TEXT,                     -- JSON: batch_pages / fallback_from / no_token_info...
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_usage_calls_engine ON usage_calls(engine);

            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id INTEGER REFERENCES files(id),
                level TEXT,
                message TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            -- ── 云端提交账本 ──
            -- 一次「向云端提交解析任务」一行：提交是计费与幂等边界，
            -- 本地没拿到结果 ≠ 云端没建任务（响应丢包/轮询超时/进程被杀都会如此）。
            -- 记录在**发请求之前**写入（不依赖调用返回），重跑时先按 submission_id
            -- 去取结果，取不到才重新上传，避免双倍计费。
            CREATE TABLE IF NOT EXISTS ocr_submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                submission_id TEXT,             -- batch_id / job_id；响应丢包时为空
                file_id INTEGER REFERENCES files(id),
                engine TEXT NOT NULL,           -- mineru 等云端文档级/逐页引擎名
                page_start INTEGER,
                page_end INTEGER,
                pages_json TEXT,                -- 本次提交覆盖的页码（块内顺序）
                submitted_at TEXT NOT NULL,
                status TEXT DEFAULT 'submitted',-- submitted/unknown/resolved/cancelled/lost
                last_polled_at TEXT,
                poll_attempts INTEGER DEFAULT 0,
                billing_units INTEGER DEFAULT 0,-- 计费单位：文档级按份(1)
                idempotency_key TEXT UNIQUE,    -- 同一提交重复上报只更新不新增
                owner TEXT,                     -- 租约持有者（host:pid）
                lease_until REAL,               -- 租约到期（epoch 秒），防重复轮询
                meta_json TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_ocr_submissions_file_status
                ON ocr_submissions(file_id, status);

            -- Jev 块级质量抽查（不接识别热路径的判据，只作复核提示）
            CREATE TABLE IF NOT EXISTS ocr_judge_scores (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id INTEGER REFERENCES files(id),
                page_num INTEGER NOT NULL,
                block_text TEXT,
                prob_yes REAL,
                verdict TEXT,
                category TEXT,
                model TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_judge_scores_file
                ON ocr_judge_scores(file_id);

            -- ── API job 中央注册表 ──
            -- 与每本书的 batch_ocr.db 分开：HTTP 服务重启后仍要能查到 job 状态，
            -- 且多个 app 实例要靠同一份 SQLite 抢租约（generation fencing）。
            CREATE TABLE IF NOT EXISTS api_jobs (
                job_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                input_path TEXT NOT NULL,
                engine TEXT,
                options_json TEXT,
                output_dir TEXT,
                created_at TEXT NOT NULL,
                started_at TEXT,
                updated_at TEXT NOT NULL,
                finished_at TEXT,
                error TEXT,
                error_type TEXT,
                result_files TEXT,
                stats TEXT,
                lease_generation INTEGER NOT NULL DEFAULT 0,
                idempotency_key TEXT,
                fingerprint TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_api_jobs_status ON api_jobs(status);

            CREATE TABLE IF NOT EXISTS api_idempotency (
                idempotency_key TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                job_id TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS api_service_leases (
                resource TEXT PRIMARY KEY,
                owner_id TEXT,
                generation INTEGER NOT NULL DEFAULT 0,
                expires_at REAL,
                updated_at TEXT
            );
        """)
        # 迁移在 __init__ 里统一跑（_create_tables 内不重复调用）：
        # 必须在锁外——_migrate_tables 内部走 _exec 会再取同一把锁

    def _migrate_tables(self):
        """给旧数据库补新增字段"""
        migrations = {
            "files": {
                "stage_status": "TEXT DEFAULT '{}'",
                # 多批次并行：一条文件记录归属哪个批次（--batch-id）。
                # 老库补列后历史行是 NULL，list_batches 归到空批次。
                "batch_id": "TEXT",
                # 按书选模型：用户为该文件选择的 OCR 卡片 id；NULL = 跟随批次默认。
                "ocr_card": "TEXT",
            },
            "pages": {
                "ocr_words_json": "TEXT",
                "ocr_md_text": "TEXT",
                "proofread_text": "TEXT",
                "translated_text": "TEXT",
                "quality_score": "REAL",
                # 页级重试路径直接 UPDATE 这一列，缺列会让老输出目录下的库
                # 在重试时直接抛 OperationalError（10-10 排查）
                "retry_count": "INTEGER DEFAULT 0",
            },
            "usage_calls": {
                "run_id": "TEXT",
                "file_id": "INTEGER",
                "page_num": "INTEGER",
                "extra": "TEXT",
            },
            "usage_runs": {
                "status": "TEXT",
                "started_at": "TEXT",
                "finished_at": "TEXT",
                "elapsed_sec": "REAL",
                "cli_args": "TEXT",
                "stages": "TEXT",
            },
            # 中央 job 表的列演进：老库缺列时补，CREATE TABLE IF NOT EXISTS 不动旧数据
            "api_jobs": {
                "started_at": "TEXT",
                "finished_at": "TEXT",
                "error_type": "TEXT",
                "result_files": "TEXT",
                "stats": "TEXT",
                "lease_generation": "INTEGER NOT NULL DEFAULT 0",
                "idempotency_key": "TEXT",
                "fingerprint": "TEXT",
                "options_json": "TEXT",
                "output_dir": "TEXT",
                "engine": "TEXT",
            },
            "api_service_leases": {
                "generation": "INTEGER NOT NULL DEFAULT 0",
                "expires_at": "REAL",
                "owner_id": "TEXT",
            },
        }

        for table, columns in migrations.items():
            existing = {
                row[1] for row in self._query_all(f"PRAGMA table_info({table})")
            }
            if not existing:
                continue  # 表不存在（老库缺表）→ 不 ALTER，等 CREATE TABLE 建全
            for column, col_type in columns.items():
                if column not in existing:
                    self._exec_write(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")

    def _create_optional_indexes(self):
        """按「列确实存在」补建索引。

        老输出目录下的库可能缺列（如 usage_calls.run_id），而 executescript 里
        的 CREATE INDEX 会当场抛 "no such column" → 整个 Database 打不开，
        连迁移都没机会跑（2026-10-10 实测）。故索引一律在迁移**之后**按需建。
        """
        wanted = {
            "usage_calls": [("idx_usage_calls_run", "run_id")],
            "files": [("idx_files_batch", "batch_id")],
        }
        for table, specs in wanted.items():
            existing = {
                row[1] for row in self._query_all(f"PRAGMA table_info({table})")
            }
            for index_name, column in specs:
                if column not in existing:
                    continue
                self._exec_write(
                    f"CREATE INDEX IF NOT EXISTS {index_name} ON {table}({column})"
                )

    # ===== 环节状态管理 =====

    def mark_stage(self, file_id, stage, status="done"):
        """
        标记某个环节已完成/跳过/失败。
        stage ∈ {recognize, output}
        status ∈ {done, skipped, error}

        读-改-写必须在**同一把锁**内完成：先 get_stage（锁已释放）再 UPDATE 的
        旧写法，两个线程同时标 recognize 与 output 时会各读到同一份旧 JSON，
        后写者覆盖先写者，某个环节状态永久丢失（is_stage_done 误判 → 重跑时
        重复处理或跳过）。
        """
        with self._lock:
            row = self.conn.execute(
                "SELECT stage_status FROM files WHERE id=?", (file_id,)).fetchone()
            current = {}
            if row and row[0]:
                try:
                    parsed = json.loads(row[0])
                    if isinstance(parsed, dict):
                        current = parsed
                except (json.JSONDecodeError, TypeError):
                    current = {}
            current[stage] = status
            self.conn.execute(
                "UPDATE files SET stage_status=?, updated_at=? WHERE id=?",
                (json.dumps(current, ensure_ascii=False),
                 datetime.now().isoformat(), file_id)
            )
        return current

    def get_stage(self, file_id):
        """获取文件所有环节状态，返回 dict"""
        row = self._query_one(
            "SELECT stage_status FROM files WHERE id=?", (file_id,)
        )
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
        rows = self._query_all(
            "SELECT * FROM files WHERE status='done' ORDER BY id"
        )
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
        """添加文件记录（如果已存在则跳过）。

        INSERT 受 WAL 写锁竞争影响会抛 SQLITE_BUSY/OperationalError——不能吞掉：
        吞掉后下方 SELECT 落空返回 None，调用方 fr["id"] 崩成
        'NoneType' object is not subscriptable（2026-08-20/08-24 实测整批崩溃）。
        此处 INSERT 重试 + SELECT 结果校验：仍取不回记录则上抛带诊断的
        RuntimeError，让 run_workflow._safe_do 把单本失败隔离成 error，
        而不是 main.py:464 直接崩掉整批。
        """
        filename = os.path.basename(path)
        last_exc = None
        for attempt in range(1, 4):
            try:
                self._exec_write(
                    "INSERT OR IGNORE INTO files (path, filename, total_pages) VALUES (?, ?, ?)",
                    (path, filename, total_pages)
                )
            except sqlite3.OperationalError as e:
                last_exc = e
                if attempt == 3:
                    raise
                time.sleep(0.2 * attempt)
                continue
            row = self.get_file_by_path(path)
            if row is not None:
                fid = row.get("id")
                # 2026-12-04：实测有整本书的页被写成 file_id=NULL，根因链上
                # add_file 曾交出过 id 不可用的行。这里把「取回即算成功」收紧成
                # 「取回且 id 是正整数才算成功」；坏行重试取回，仍坏就带诊断上抛，
                # 由 _safe_do 隔离成单本 error，绝不让空 id 流进 pages。
                if isinstance(fid, int) and not isinstance(fid, bool) and fid > 0:
                    return row
                logger.error("add_file 取回的行 id 无效（重试中）: path=%r row=%r",
                             path, row)
            last_exc = None
            time.sleep(0.2 * attempt)
        raise RuntimeError(
            f"add_file 插入后取不回有效记录: path={path!r} db={self.db_path!r}"
            + (f" 最后异常: {last_exc}" if last_exc else "")
        )

    def get_file_by_path(self, path):
        """根据路径获取文件记录"""
        row = self._query_one(
            "SELECT * FROM files WHERE path = ?", (path,)
        )
        return dict(row) if row else None

    def get_pending_files(self):
        """获取所有待处理文件"""
        rows = self._query_all(
            "SELECT * FROM files WHERE status IN ('pending', 'processing') ORDER BY id"
        )
        return [dict(r) for r in rows]

    def list_done_files(self):
        """列出所有已完成的文件（用于"从缓存重输出"功能）。

        返回字段：id / path / filename / total_pages / processed_pages /
                  updated_at / stage_status
        按 updated_at 倒序，最近处理的在前。
        """
        rows = self._query_all(
            "SELECT * FROM files WHERE status='done' ORDER BY updated_at DESC, id DESC"
        )
        return [dict(r) for r in rows]

    def get_file_by_id(self, file_id):
        """按 id 获取文件记录（重输出功能用）"""
        row = self._query_one("SELECT * FROM files WHERE id=?", (file_id,))
        return dict(row) if row else None

    def find_done_same_name(self, filename, exclude_path=None):
        """按文件名找「已完成」记录（跨目录重复检查用）。

        2026-11-25：同一本书换了目录（重组/复制批次）会按新路径重新建档，
        库里已有的 done 记录认不出来，于是整本重 OCR、再花一份额度。
        只做提示，不参与跳过决策（是否跳过是用户的事）。
        """
        sql = ("SELECT id, path, filename, total_pages, updated_at FROM files "
               "WHERE filename=? AND status='done'")
        params = [filename]
        if exclude_path:
            sql += " AND path<>?"
            params.append(exclude_path)
        sql += " ORDER BY updated_at DESC"
        rows = self._query_all(sql, tuple(params))
        return [dict(r) for r in rows]


    # ===== 批次维度（多批次并行） =====

    def set_file_batch(self, file_id, batch_id):
        """给一条文件记录打批次标识（--batch-id）。"""
        self._exec_write(
            "UPDATE files SET batch_id=?, updated_at=? WHERE id=?",
            (batch_id, datetime.now().isoformat(), int(file_id))
        )

    # ===== 按书选模型 =====

    def set_file_engine(self, file_id, card_id):
        """记录该文件选择的 OCR 卡片；空值写 NULL（回退批次默认）。"""
        value = (card_id or "").strip() or None
        self._exec_write(
            "UPDATE files SET ocr_card=?, updated_at=? WHERE id=?",
            (value, datetime.now().isoformat(), int(file_id))
        )

    def get_file_engine(self, file_id) -> str | None:
        """读取该文件选择的 OCR 卡片；未选择/老记录返回 None。"""
        row = self._query_one(
            "SELECT ocr_card FROM files WHERE id=?", (int(file_id),)
        )
        if not row:
            return None
        value = (row[0] or "").strip()
        return value or None

    def list_batches(self):
        """按批次聚合进度（未打标识的历史行归到空批次 ''）。

        以 processed_pages / total_pages 作为进度口径，与 GUI 任务清单一致；
        计数为 0 的批次（只有历史 NULL 行）也会出现，方便用户辨认旧数据。
        """
        rows = self._query_all(
            "SELECT COALESCE(batch_id,'') AS batch_id, "
            " COUNT(*) AS files, "
            " SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS done_files, "
            " SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS error_files, "
            " SUM(CASE WHEN status IN ('pending','processing') THEN 1 ELSE 0 END) AS pending_files, "
            " COALESCE(SUM(total_pages),0) AS total_pages, "
            " COALESCE(SUM(processed_pages),0) AS processed_pages, "
            " MAX(updated_at) AS updated_at "
            "FROM files GROUP BY COALESCE(batch_id,'') "
            "ORDER BY updated_at DESC"
        )
        return [dict(r) for r in rows]

    def get_batch_summary(self, batch_id):
        """单个批次的进度摘要；不存在时返回零值结构而不是 None。"""
        row = self._query_one(
            "SELECT COALESCE(batch_id,'') AS batch_id, "
            " COUNT(*) AS files, "
            " SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS done_files, "
            " SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS error_files, "
            " SUM(CASE WHEN status IN ('pending','processing') THEN 1 ELSE 0 END) AS pending_files, "
            " COALESCE(SUM(total_pages),0) AS total_pages, "
            " COALESCE(SUM(processed_pages),0) AS processed_pages, "
            " MAX(updated_at) AS updated_at "
            "FROM files WHERE COALESCE(batch_id,'')=?",
            (batch_id or "",)
        )
        summary = dict(row) if row else {}
        summary["batch_id"] = batch_id or ""
        for key in ("files", "done_files", "error_files", "pending_files",
                    "total_pages", "processed_pages"):
            summary[key] = int(summary.get(key) or 0)
        return summary

    def update_file_status(self, file_id, status, error_msg=None):
        """更新文件状态"""
        self._exec_write(
            "UPDATE files SET status=?, error_msg=?, updated_at=? WHERE id=?",
            (status, error_msg, datetime.now().isoformat(), file_id)
        )

    def update_file_pages(self, file_id, total_pages):
        """更新文件总页数"""
        self._exec_write(
            "UPDATE files SET total_pages=? WHERE id=?",
            (total_pages, file_id)
        )

    def increment_processed(self, file_id):
        """处理页数+1"""
        self._exec_write(
            "UPDATE files SET processed_pages = processed_pages + 1, updated_at=? WHERE id=?",
            (datetime.now().isoformat(), file_id)
        )

    def reset_processed(self, file_id):
        """重置已处理页数（新流程开始前归零）"""
        self._exec_write(
            "UPDATE files SET processed_pages = 0, updated_at=? WHERE id=?",
            (datetime.now().isoformat(), file_id)
        )

    def set_processed_pages(self, file_id, count):
        """断点续跑时把已处理页数设为已完成页数，避免进度被清零。"""
        self._exec_write(
            "UPDATE files SET processed_pages=?, updated_at=? WHERE id=?",
            (int(count or 0), datetime.now().isoformat(), file_id)
        )

    def reconcile_stale_processing(self, max_age_sec=3600):
        """把「崩在半路」的文件与运行记录收口（启动时调一次）。

        文件状态机只把 status 推向 done/error，**没有任何一处把 processing 推回去**：
        进程被强杀/崩溃后，那本书永远停在 processing——GUI 任务清单只认
        done/error，它就永远显示「剩余」；缓存/重输出面板只认 done，它又看不见。
        用户只能重新导入路径重跑。库里实测有 10 本卡住（含本次 253MB 那本）。

        usage_runs 同理：finish_run 只在 run_workflow 正常返回后调用，
        被 kill 就永远 running（实测 25 条）。

        陈旧 pending 同样不收敛（2026-11-10 库里实测 13 本：8 本来自被杀批次、
        2 本导入后从未跑、部分挂着 182/112 这类虚高计数）：任务清单只认
        done/error，pending 永远显示「剩余」且点不了重试。标 error(interrupted)
        让它可见、可重试——重跑时 get_done_pages 续跑已完成页，不重复花额度。

        processed_pages 收口成「实际 done 页数」：识别收尾的
        _sync_processed_pages 只覆盖新跑的书，历史书（坑点 33 的 97 本重复 +1）
        永远挂着脏计数，GUI 缓存面板直接显示这个数。

        只动超过 max_age_sec 的陈旧记录，避免误伤正在跑的批次
        （正在排队的新导入行 updated_at 是新鲜的；老行被翻成 error 后
        重新导入也会照常 processing → done，不影响重跑）。
        返回 (复位 processing 数, 标记中断的 run 数, 收口 pending 数, 校正计数数)。

        ★时间比较必须走 SQLite 的 datetime()：两列的写入格式不一致
        （files.updated_at / usage_runs.started_at 用 isoformat 的 "T" 分隔，
        别的路径写的是空格分隔的 "%Y-%m-%d %H:%M:%S"），字符串直接比会因
        " "(0x20) < "T"(0x54) 把**当天的**记录全判成陈旧——正在跑的批次
        会被立刻标成 interrupted。
        """
        cutoff = (datetime.now() - timedelta(seconds=max_age_sec)).isoformat()
        now = datetime.now().isoformat()
        files_fixed = self._exec_write(
            "UPDATE files SET status='pending', updated_at=? "
            "WHERE status='processing' AND datetime(updated_at) < datetime(?)",
            (now, cutoff)
        )
        runs_fixed = self._exec_write(
            "UPDATE usage_runs SET status='interrupted', finished_at=? "
            "WHERE finished_at IS NULL AND datetime(started_at) < datetime(?)",
            (now, cutoff)
        )
        pending_fixed = self._exec_write(
            "UPDATE files SET status='error', updated_at=?, "
            "error_msg='interrupted: 批次中断，识别未完成（重跑会从已完成页续跑）' "
            "WHERE status='pending' AND datetime(updated_at) < datetime(?)",
            (now, cutoff)
        )
        # 计数收口对全库做（不按 updated_at 过滤）：批次启动时刻没有任何
        # 本书在跑，done 页数就是此刻的真值；正在排队的书计数会在识别
        # 过程中正常递增，不受影响。
        counters_fixed = self._exec_write(
            "UPDATE files SET processed_pages=("
            " SELECT COUNT(*) FROM pages"
            "  WHERE pages.file_id = files.id AND pages.ocr_status = 'done')"
            " WHERE processed_pages <> ("
            " SELECT COUNT(*) FROM pages"
            "  WHERE pages.file_id = files.id AND pages.ocr_status = 'done')"
        )
        if files_fixed or runs_fixed or pending_fixed or counters_fixed:
            logger.warning(
                "收口陈旧状态：%d 个卡在 processing 的文件已复位为 pending，"
                "%d 条未收尾的运行标记为 interrupted，"
                "%d 本陈旧 pending 标记为中断（可重试），"
                "%d 本 processed_pages 按实际 done 页数校正",
                files_fixed, runs_fixed, pending_fixed, counters_fixed)
        return files_fixed, runs_fixed, pending_fixed, counters_fixed

    # ===== 页面操作 =====

    def add_page(self, file_id, page_num):
        """添加页面记录。

        2026-12-04 硬门禁：旧实现静默吞掉 sqlite3.Error，且允许 None 落进
        pages.file_id（库里已积累 2353 条孤儿页，导致整本 397 页被 0 页门禁
        误判为「引擎没产出」、白跑一轮再手工重跑）。归属不明时宁可当场抛错，
        也不能写一条永远查不到的页记录。
        """
        if (not isinstance(file_id, int) or isinstance(file_id, bool)
                or file_id <= 0):
            raise ValueError(
                f"add_page 拒绝无效 file_id={file_id!r}（page_num={page_num!r}）")
        try:
            self._exec_write(
                "INSERT OR IGNORE INTO pages (file_id, page_num) VALUES (?, ?)",
                (file_id, page_num)
            )
        except sqlite3.Error as e:
            logger.error("add_page 写库失败 file_id=%s page_num=%s: %s",
                         file_id, page_num, e)
            raise

    def orphan_page_count(self):
        """pages 表里 file_id 为空的孤儿页数量（只读，0 页门禁诊断用）。"""
        row = self._query_one("SELECT COUNT(*) FROM pages WHERE file_id IS NULL")
        return int(row[0]) if row else 0

    def get_pending_pages(self, file_id):
        """获取某文件的待处理页面"""
        rows = self._query_all(
            "SELECT * FROM pages WHERE file_id=? AND ocr_status IN ('pending', 'error') ORDER BY page_num",
            (file_id,)
        )
        return [dict(r) for r in rows]

    # 字段未传入时保留旧值，避免多路写入互相抹掉（竞态/脏链）
    _UNSET = object()

    def update_page_ocr(self, file_id, page_num, status,
                        text=_UNSET, md_text=_UNSET, confidence=_UNSET,
                        engine=_UNSET, error_msg=_UNSET, words=_UNSET):
        """更新页面OCR结果（字段级更新，未传字段不碰）。

        规则：
        - 只写调用方显式传入的字段，error 不会清空已有 text/md
        - 若写了 text 却没写 md_text：同步清空 md，防止旧 Markdown 压过新正文
        - words=[] 会写成空列表 JSON，而不是保留旧坐标
        """
        unset = self._UNSET
        sets = ["ocr_status=?"]
        params = [status]

        # 正文与 md 必须同次一致，避免 output 优先读到陈旧 ocr_md_text
        if text is not unset:
            sets.append("ocr_text=?")
            params.append(text)
            if md_text is unset:
                # 新 text 到来但未带 md → 清掉旧 md，杜绝「旧标题方案」抵抗新结果
                sets.append("ocr_md_text=?")
                params.append(None)
        if md_text is not unset:
            sets.append("ocr_md_text=?")
            params.append(md_text)
        if words is not unset:
            words_json = json.dumps(words, ensure_ascii=False) if words is not None else None
            sets.append("ocr_words_json=?")
            params.append(words_json)
        if confidence is not unset:
            sets.append("confidence=?")
            params.append(confidence)
        if engine is not unset:
            sets.append("ocr_engine=?")
            params.append(engine)
        if error_msg is not unset:
            sets.append("error_msg=?")
            params.append(error_msg)

        params.extend([file_id, page_num])
        sql = f"UPDATE pages SET {', '.join(sets)} WHERE file_id=? AND page_num=?"
        self._exec_write(sql, tuple(params))

    def increment_page_retry(self, file_id, page_num):
        """页面重试次数+1"""
        self._exec_write(
            "UPDATE pages SET retry_count = retry_count + 1 WHERE file_id=? AND page_num=?",
            (file_id, page_num)
        )

    def get_page(self, file_id, page_num):
        """获取单页信息"""
        row = self._query_one(
            "SELECT * FROM pages WHERE file_id=? AND page_num=?",
            (file_id, page_num)
        )
        return dict(row) if row else None

    def update_page_ai(self, file_id, page_num, proofread_text=None,
                       translated_text=None, quality_score=None):
        """更新页面AI校对/翻译结果（保留以兼容旧数据，不再写入）"""
        pass

    def get_done_pages(self, file_id):
        """获取某文件所有已完成OCR的页面"""
        rows = self._query_all(
            "SELECT * FROM pages WHERE file_id=? AND ocr_status='done' ORDER BY page_num",
            (file_id,)
        )
        return [dict(r) for r in rows]

    # ===== v4.2.2 资源记账 =====

    def get_all_pages(self, file_id):
        """Return all pages, including failed pages, in page order."""
        rows = self._query_all(
            "SELECT * FROM pages WHERE file_id=? ORDER BY page_num",
            (file_id,)
        )
        return [dict(r) for r in rows]

    def start_run(self, run_id, cli_args=None, stages=None, file_count=0):
        """记录一次运行开始。cli_args / stages 接 list/dict/str，内部转 JSON。"""
        def _to_json(v):
            if v is None: return None
            if isinstance(v, str): return v
            try: return json.dumps(v, ensure_ascii=False)
            except Exception: return repr(v)
        self._exec_write(
            "INSERT INTO usage_runs (run_id, started_at, cli_args, stages, file_count, status) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, datetime.now().isoformat(),
             _to_json(cli_args), _to_json(stages),
             int(file_count or 0), "running")
        )

    def update_run_pages(self, run_id, total_pages):
        """运行过程中累加总页数（每个文件识别后调用）。"""
        self._exec_write(
            "UPDATE usage_runs SET total_pages = total_pages + ? WHERE run_id=?",
            (int(total_pages or 0), run_id)
        )

    def finish_run(self, run_id, status="ok"):
        """标记运行结束，写 finished_at + elapsed_sec。"""
        with self._lock:
            row = self._query_one(
                "SELECT started_at FROM usage_runs WHERE run_id=?", (run_id,)
            )
            if not row:
                return
            try:
                started = datetime.fromisoformat(row["started_at"])
                elapsed = (datetime.now() - started).total_seconds()
            except Exception:
                elapsed = 0.0
            self._exec_write(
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
        self._exec_write(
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
        rows = self._query_all(
            "SELECT * FROM usage_runs ORDER BY started_at DESC, run_id DESC LIMIT ?",
            (int(limit),)
        )
        return [dict(r) for r in rows]

    def get_run_calls(self, run_id):
        """取某次运行的全部调用明细。"""
        rows = self._query_all(
            "SELECT * FROM usage_calls WHERE run_id=? ORDER BY id ASC",
            (run_id,)
        )
        return [dict(r) for r in rows]

    def get_run_summary(self, run_id):
        """某次运行的按引擎聚合统计。
        返回: {run_row, by_engine: [{engine, calls, total_elapsed, prompt, completion, total}, ...]}
        """
        with self._lock:
            run = self._query_one(
                "SELECT * FROM usage_runs WHERE run_id=?", (run_id,)
            )
            if not run:
                return None
            rows = self._query_all(
                "SELECT engine, COUNT(*) AS calls, "
                " COALESCE(SUM(elapsed_sec), 0) AS total_elapsed, "
                " SUM(prompt_tokens) AS prompt, "
                " SUM(completion_tokens) AS completion, "
                " SUM(total_tokens) AS total "
                "FROM usage_calls WHERE run_id=? GROUP BY engine ORDER BY calls DESC",
                (run_id,)
            )
        by_engine = []
        for r in rows:
            d = dict(r)
            for k in ("prompt", "completion", "total"):
                d[k] = d[k] if d[k] is not None else None
            by_engine.append(d)
        return {"run": dict(run), "by_engine": by_engine}

    def get_mineru_daily_pages(self, day=None):
        """某自然日（默认今天，本地时区）MinerU 消耗的总页数。

        MinerU 一条 usage = 一个文档块，页数藏在 extra.batch_pages（page_num
        为 NULL），免费额度按账号 1000 页/天计——不聚合并查不出「今天还剩
        多少」。不区分 ok/error：失败任务同样可能已消耗上传页数，按已用上限
        示警更安全。坏/缺 batch_pages 的行按 0 计：json_valid 先挡住畸形
        extra（新版 SQLite 的 json_extract 遇坏 JSON 会抛错而非返回 NULL），
        合法 JSON 缺键时 json_extract 返回 NULL，SUM 自动跳过。

        占位符恒绑定 1 个参数（day=None 时绑 NULL 让 COALESCE 落到本地今天）：
        _exec 的 params=None 分支是「不绑参数」，SQL 带 ? 时 0 绑定会抛
        ProgrammingError——08-27 实测三处无参调用全部因此失败（坑点 25）。
        """
        row = self._query_one(
            "SELECT COALESCE(SUM("
            "  CASE WHEN json_valid(extra)"
            "       THEN CAST(json_extract(extra,'$.batch_pages') AS INTEGER)"
            "       ELSE 0 END), 0) AS pages "
            "FROM usage_calls "
            "WHERE engine='mineru' "
            "AND date(created_at,'localtime')=COALESCE(?, date('now','localtime'))",
            (day,),
        )
        return int(row["pages"] or 0) if row else 0

    def get_mineru_daily_files(self, day=None):
        """某自然日（默认今天，本地时区）MinerU 消耗的**文件数**。

        2026-10-08 实测更正：MinerU 后台的口径是「今日解析文件数 / 5000」，
        **按文件计费而非按页**——一次任务提交 = 1 份文件，与该文件多少页无关
        （实测 8 页书提交即扣 1 份）。原 `get_mineru_daily_pages` 聚合的
        `extra.batch_pages` 是「这份文件有多少页」，不是计费单位，据此展示
        额度会与后台严重不符，故新增本方法作为展示口径的真源。

        一条 usage = 一次文档级调用，但**实际提交的份数 = `extra.chunks`**
        （190 页切 2 块、或触发重试，都会提交多份文件）。计费单位是份，
        所以按 SUM(chunks) 才是真口径；老行没有该字段，回落按 1 份计
        （保守，宁多算不少算）。坏 extra 行 json_valid=0，同样回落 1。
        """
        row = self._query_one(
            "SELECT COALESCE(SUM("
            " CASE WHEN json_valid(extra) AND json_extract(extra,'$.chunks') IS NOT NULL"
            "      THEN CAST(json_extract(extra,'$.chunks') AS INTEGER) ELSE 1 END"
            "), 0) AS files "
            "FROM usage_calls "
            "WHERE engine='mineru' "
            "AND date(created_at,'localtime')=COALESCE(?, date('now','localtime'))",
            (day,),
        )
        return int(row["files"] or 0) if row else 0

    def get_cloud_daily_usage(self, day=None):
        """某自然日（默认今天，本地时区）各云引擎的用量，供额度行展示。

        单位各不相同，别混着加：
        - `mineru`：**份**（SUM(extra.chunks)，老行/坏 json 回落 1，同
          `get_mineru_daily_files` 的口径）；
        - `xf-ocr`：**页/次**（一次调用 = 一页，COUNT(*)）。

        返回 {engine: {"calls": n, "chunks": n, "pages": n}}；没有记录的引擎
        不出现，调用方用 .get(engine, {}) 兜底。
        """
        rows = self._query_all(
            "SELECT engine, COUNT(*) AS calls, "
            " COALESCE(SUM(CASE WHEN json_valid(extra)"
            "   AND json_extract(extra,'$.chunks') IS NOT NULL"
            "   THEN CAST(json_extract(extra,'$.chunks') AS INTEGER) ELSE 1 END), 0) AS chunks, "
            " COALESCE(SUM(CASE WHEN json_valid(extra)"
            "   AND json_extract(extra,'$.batch_pages') IS NOT NULL"
            "   THEN CAST(json_extract(extra,'$.batch_pages') AS INTEGER) ELSE 0 END), 0) AS pages "
            "FROM usage_calls "
            "WHERE date(created_at,'localtime')=COALESCE(?, date('now','localtime')) "
            "GROUP BY engine",
            (day,),
        )
        out = {}
        for row in rows:
            out[row["engine"]] = {
                "calls": int(row["calls"] or 0),
                "chunks": int(row["chunks"] or 0),
                "pages": int(row["pages"] or 0),
            }
        return out

    # ===== 云端提交账本 =====
    #
    # 「本地没拿到结果」≠「云端没建任务」：响应丢包、轮询超时、进程被强杀都会
    # 留下「远端其实已在跑并已扣额度、本地一无所知」的窗口。重跑时直接重传
    # 就是双倍计费，故提交本身先落一条记录，重跑先按 submission_id 取结果。

    def record_submission(self, record: dict) -> bool:
        """写入/更新一条云端提交记录（按 idempotency_key 幂等）。

        同一次提交会上报多次（发请求前、拿到任务 ID 后），故用 UPSERT：
        - submission_id 只补不清（先空后有）；
        - 已收口的状态（resolved/lost/cancelled）不被回退；
        - billing_units 取历史最大值（重试只会多扣，不会少扣）。
        record 必填 idempotency_key；缺了直接忽略（宁可少记也不写脏行）。
        返回是否写入成功（失败只记日志，绝不连坐识别）。
        """
        key = str(record.get("idempotency_key") or "").strip()
        if not key:
            return False
        pages = [int(p) for p in (record.get("pages") or [])]
        now = datetime.now().isoformat(timespec="seconds")
        status = str(record.get("status") or "submitted")
        try:
            self._exec_write(
                "INSERT INTO ocr_submissions"
                " (submission_id, file_id, engine, page_start, page_end, pages_json,"
                "  submitted_at, status, last_polled_at, billing_units,"
                "  idempotency_key, owner, lease_until, meta_json, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(idempotency_key) DO UPDATE SET"
                "  submission_id=COALESCE(excluded.submission_id, ocr_submissions.submission_id),"
                "  status=CASE WHEN ocr_submissions.status IN ('resolved','lost','cancelled')"
                "              THEN ocr_submissions.status ELSE excluded.status END,"
                "  billing_units=MAX(ocr_submissions.billing_units, excluded.billing_units),"
                "  last_polled_at=COALESCE(excluded.last_polled_at, ocr_submissions.last_polled_at),"
                "  lease_until=COALESCE(excluded.lease_until, ocr_submissions.lease_until),"
                "  updated_at=excluded.updated_at",
                (record.get("submission_id") or None,
                 record.get("file_id"),
                 str(record.get("engine") or "unknown"),
                 pages[0] if pages else None,
                 pages[-1] if pages else None,
                 json.dumps(pages),
                 str(record.get("submitted_at") or now),
                 status,
                 now,
                 int(record.get("billing_units") or 0),
                 key,
                 record.get("owner"),
                 record.get("lease_until"),
                 json.dumps(record.get("meta") or {}, ensure_ascii=False),
                 now),
            )
            return True
        except Exception as e:
            logger.warning("提交账本写入失败（不影响识别）: %s", e)
            return False

    def _pending_submission_pages(self, file_id, engine, pages,
                                  exclude_key: str = None) -> set:
        """同 file+engine 未决提交（unknown/submitted）覆盖了哪些页。

        ``exclude_key`` 排除指定 attempt：同一个 key 的重试不算"别人在跑"，
        否则一次瞬时失败后的原地重试会被自己的预写行挡住。

        调用方必须持 `self._lock`：预留路径要保证「读未决页 + 写预留」在同一
        连接锁区间内完成，否则两个线程各自读到干净状态，双双发出重叠上传。
        """
        wanted = {int(p) for p in (pages or [])}
        if not wanted:
            return set()
        sql = ("SELECT pages_json FROM ocr_submissions"
               " WHERE file_id=? AND engine=? AND status IN ('unknown','submitted')")
        params: list = [file_id, str(engine or "")]
        if exclude_key:
            sql += " AND COALESCE(idempotency_key, '') <> ?"
            params.append(str(exclude_key))
        cur = self.conn.execute(sql, tuple(params))
        try:
            rows = cur.fetchall()
        finally:
            cur.close()
        blocked = set()
        for row in rows:
            try:
                blocked.update(int(p) for p in json.loads(row[0] or "[]"))
            except (json.JSONDecodeError, TypeError, ValueError):
                continue  # 坏行不阻断：宁可少抑制，也不要因一行脏数据整本停摆
        return wanted & blocked

    def get_unreserved_submission_pages(self, file_id, engine, pages,
                                        exclude_key: str = None) -> list:
        """本次请求的页里，还有哪些没被同家未决提交占用的（升序）。

        只抑制**同一 provider** 的重叠页：别家 unknown 不挡这家（免费云端允许
        首家结果未知时换下一家接手尚缺页）。``exclude_key`` 用于同一 attempt
        的重复上报（原地重试），避免被自己的预写行挡住。
        读失败会抛异常，由调用方按 `ledger_error` 处理——静默返回 [] 会让整本
        书被当成「已经提交过」。
        """
        wanted = sorted({int(p) for p in (pages or [])})
        if not wanted:
            return []
        with self._lock:
            blocked = self._pending_submission_pages(file_id, engine, wanted,
                                                     exclude_key)
        return [p for p in wanted if p not in blocked]

    def reserve_submission_attempt(self, record: dict) -> list:
        """发 POST 前原子预留本块的页，并落一条 unknown 记录（提交账本预写）。

        语义（与设计一致、比「只截可用页」更保守）：
        - 同一个 idempotency_key 重复预留（原地重试）→ 复用原行，页取并集；
        - 只有本次请求的**全部**页都没有被同家其它未决提交占用，才写入预留行；
        - 任何一页重叠 → 返回 []，不写行（调用方应先用
          `get_unreserved_submission_pages` 过滤后再预留）；
        - 冲突判定与写入在同一个 `BEGIN IMMEDIATE` 事务里完成，跨进程只有一个赢家。

        返回实际预留到的页列表；失败（锁超时/写库异常）向上抛，由 sink 归类为
        `ledger_error` 并阻止本次远端提交。
        """
        key = str(record.get("idempotency_key") or "").strip()
        if not key:
            return []
        pages = sorted({int(p) for p in (record.get("pages") or [])})
        if not pages:
            return []
        file_id = record.get("file_id")
        engine = str(record.get("engine") or "unknown")
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.execute(
                    "SELECT pages_json FROM ocr_submissions WHERE idempotency_key=?",
                    (key,))
                own = cur.fetchone()
                cur.close()
                if own is not None:
                    # 同一 attempt 续报（原地重试）：保留既有页并集，刷新 owner
                    try:
                        merged = sorted(set(json.loads(own[0] or "[]")) | set(pages))
                    except (json.JSONDecodeError, TypeError, ValueError):
                        merged = list(pages)
                    self.conn.execute(
                        "UPDATE ocr_submissions SET page_start=?, page_end=?,"
                        " pages_json=?, owner=?, lease_until=NULL, updated_at=?"
                        " WHERE idempotency_key=?",
                        (merged[0], merged[-1], json.dumps(merged),
                         record.get("owner"), now, key))
                    self.conn.execute("COMMIT")
                    return merged
                if self._pending_submission_pages(file_id, engine, pages,
                                                  exclude_key=key):
                    self.conn.execute("ROLLBACK")
                    return []
                self.conn.execute(
                    "INSERT INTO ocr_submissions"
                    " (submission_id, file_id, engine, page_start, page_end,"
                    "  pages_json, submitted_at, status, last_polled_at,"
                    "  billing_units, idempotency_key, owner, lease_until,"
                    "  meta_json, updated_at)"
                    " VALUES (NULL, ?, ?, ?, ?, ?, ?, 'unknown', ?, 0, ?, ?, NULL,"
                    "         ?, ?)",
                    (file_id, engine, pages[0], pages[-1], json.dumps(pages),
                     str(record.get("submitted_at") or now), now, key,
                     record.get("owner"),
                     json.dumps(record.get("meta") or {}, ensure_ascii=False),
                     now),
                )
                self.conn.execute("COMMIT")
            except BaseException:
                # 事务里抛异常必须显式回滚：本连接是 autocommit 模式，残留事务会
                # 让后续每一条写入都报 "cannot start a transaction within a transaction"
                try:
                    self.conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        return pages

    def heartbeat_submission(self, key: str, owner: str = None,
                             lease_sec: float = 900.0) -> bool:
        """长任务心跳：只刷新 last_polled_at / 租约，不改状态、不加轮询次数。

        云端轮询期间每 60s 一次即可——证明「本地还在盯这个任务」，
        让别的进程/线程不要抢租约重复轮询。
        """
        if not key:
            return False
        now = time.time()
        try:
            self._exec_write(
                "UPDATE ocr_submissions SET last_polled_at=?, lease_until=?,"
                " owner=COALESCE(?, owner), updated_at=?"
                " WHERE idempotency_key=? AND status IN ('submitted','unknown')",
                (datetime.now().isoformat(timespec="seconds"),
                 now + float(lease_sec), owner,
                 datetime.now().isoformat(timespec="seconds"), key))
            return True
        except Exception as e:
            logger.warning("提交账本心跳失败（不影响识别）: %s", e)
            return False

    def get_recoverable_submissions(self, file_id: int) -> list:
        """取本书「已提交、有远端 ID、但结果没取回」的记录。

        只认 `status='submitted'` 且有 submission_id 的行：
        - 无 ID 的 unknown 是「可能已接单」的抑制标记，没有 ID 就无从回取，
          不能拿来轮询（更不能当失败收口）；
        - 轮询次数耗尽的行会被降级成 unknown，同样不再自动轮询。
        租约未过期的行也不算（别的进程正在盯，避免重复拉取）。
        返回 dict 列表，pages 已从 pages_json 解成 int 列表。
        """
        try:
            rows = self._query_all(
                "SELECT * FROM ocr_submissions"
                " WHERE file_id=? AND status='submitted'"
                "   AND COALESCE(submission_id, '') <> ''"
                "   AND COALESCE(lease_until, 0) < ?"
                " ORDER BY id",
                (file_id, time.time()),
            )
        except Exception as e:
            logger.warning("读取提交账本失败: %s", e)
            return []
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["pages"] = [int(p) for p in json.loads(item.get("pages_json") or "[]")]
            except (json.JSONDecodeError, TypeError, ValueError):
                item["pages"] = []
            out.append(item)
        return out

    def claim_submission(self, row_id: int, owner: str,
                         lease_sec: float = 900.0) -> bool:
        """抢占一条提交记录（租约未过期则失败）。多进程/多 lane 不重复轮询。"""
        now = time.time()
        try:
            changed = self._exec_write(
                "UPDATE ocr_submissions SET owner=?, lease_until=?, updated_at=?"
                " WHERE id=? AND COALESCE(lease_until, 0) < ?",
                (str(owner), now + float(lease_sec),
                 datetime.now().isoformat(timespec="seconds"), int(row_id), now))
            return changed > 0
        except Exception as e:
            logger.warning("提交账本抢占失败: %s", e)
            return False

    def finish_submission(self, row_id: int, status: str,
                          poll_attempts_inc: int = 0) -> bool:
        """收口一条提交记录（resolved/lost/cancelled/unknown）并释放租约。"""
        try:
            self._exec_write(
                "UPDATE ocr_submissions SET status=?, last_polled_at=?,"
                " poll_attempts=poll_attempts+?, lease_until=NULL, owner=NULL, updated_at=?"
                " WHERE id=?",
                (str(status), datetime.now().isoformat(timespec="seconds"),
                 int(poll_attempts_inc), datetime.now().isoformat(timespec="seconds"),
                 int(row_id)))
            return True
        except Exception as e:
            logger.warning("提交账本收口失败: %s", e)
            return False

    def finish_submission_by_key(self, key: str, status: str) -> bool:
        """按 idempotency_key 收口（调用返回后按结果回写用）。

        已收口的行（resolved/lost/cancelled）不再被后续上报改写：一次提交可能
        分几块上报，后一块的 unknown 不该把前一行的终态冲掉。
        """
        if not key:
            return False
        try:
            self._exec_write(
                "UPDATE ocr_submissions SET status=?, poll_attempts=poll_attempts+1,"
                " last_polled_at=?, lease_until=NULL, owner=NULL, updated_at=?"
                " WHERE idempotency_key=?"
                "   AND status NOT IN ('resolved','lost','cancelled')",
                (str(status), datetime.now().isoformat(timespec="seconds"),
                 datetime.now().isoformat(timespec="seconds"), key))
            return True
        except Exception as e:
            logger.warning("提交账本按 key 收口失败: %s", e)
            return False

    def resolve_done_file_submissions(self, file_id: int) -> int:
        """当整本书已全部页完成时，收口残留的 submitted 记录为 resolved。

        部分云端块因含 1~2 页空白页未能命中全页返回，而剩余页随后被本地/空白跳过
        补齐；全书既已 done，这些旧 submitted 行不再需要远端恢复。
        """
        now = datetime.now().isoformat(timespec="seconds")
        try:
            return self._exec_write(
                "UPDATE ocr_submissions SET status='resolved', lease_until=NULL,"
                " owner=NULL, updated_at=?"
                " WHERE file_id=? AND status='submitted'",
                (now, int(file_id)))
        except Exception as e:
            logger.warning("按完成文件收口提交账本失败 file_id=%s: %s", file_id, e)
            return 0

    def list_submissions(self, file_id: int = None, status: str = None,
                         limit: int = 200) -> list:
        """查提交账本（诊断/测试用）：按提交时间倒序。"""
        sql = "SELECT * FROM ocr_submissions WHERE 1=1"
        params = []
        if file_id is not None:
            sql += " AND file_id=?"
            params.append(file_id)
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        try:
            return [dict(r) for r in self._query_all(sql, tuple(params))]
        except Exception as e:
            logger.warning("查询提交账本失败: %s", e)
            return []

    # ===== Jev 块级质量抽查 =====

    def add_judge_score(self, file_id, page_num, block_text, prob_yes,
                        verdict="", category="text", model=""):
        """记录一次 Jev 块级判分（旁路，不影响识别）。"""
        self._exec_write(
            "INSERT INTO ocr_judge_scores "
            "(file_id, page_num, block_text, prob_yes, verdict, category, model) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (file_id, page_num, str(block_text or "")[:6000], float(prob_yes),
             str(verdict or ""), str(category or "text"), str(model or "")))

    def judge_summary(self, file_id=None) -> dict:
        """Jev 抽查汇总：{scored, low, mean_prob}；low = prob_yes < 阈值由调用方定，
        这里以 0.5 为统一口径（与默认 threshold 一致）。"""
        where = " WHERE file_id=?" if file_id is not None else ""
        params = (int(file_id),) if file_id is not None else ()
        row = self._query_one(
            "SELECT COUNT(*) AS n, "
            "SUM(CASE WHEN prob_yes < 0.5 THEN 1 ELSE 0 END) AS low, "
            "AVG(prob_yes) AS avg_p FROM ocr_judge_scores" + where, params
        )
        if not row:
            return {"scored": 0, "low": 0, "mean_prob": None}
        return {"scored": int(row[0] or 0), "low": int(row[1] or 0),
                "mean_prob": float(row[2]) if row[2] is not None else None}

    # ===== 日志 =====

    def add_log(self, file_id, level, message):
        """添加处理日志"""
        self._exec_write(
            "INSERT INTO logs (file_id, level, message) VALUES (?, ?, ?)",
            (file_id, level, message)
        )

    # ===== 统计 =====

    def get_stats(self):
        """获取处理统计"""
        with self._lock:
            stats = {}
            stats["total_files"] = self._query_one(
                "SELECT COUNT(*) FROM files"
            )[0]
            stats["done_files"] = self._query_one(
                "SELECT COUNT(*) FROM files WHERE status='done'"
            )[0]
            stats["error_files"] = self._query_one(
                "SELECT COUNT(*) FROM files WHERE status='error'"
            )[0]
            stats["total_pages"] = self._query_one(
                "SELECT COALESCE(SUM(total_pages), 0) FROM files"
            )[0]
            stats["done_pages"] = self._query_one(
                "SELECT COUNT(*) FROM pages WHERE ocr_status='done'"
            )[0]
            return stats

    # ===== API job 中央注册表 =====
    # HTTP 层的 job 元数据与每本书自己的 batch_ocr.db 分开存放。所有读写走
    # Database 的连接锁；跨进程抢租约/建 job 额外用 BEGIN IMMEDIATE 拿写锁，
    # 保证「检查幂等键 + 插入」是单一原子操作。

    @staticmethod
    def _api_job_dict(row) -> dict:
        if row is None:
            return None
        item = dict(row)
        for field, fallback in (("result_files", []), ("stats", {}),
                                ("options_json", {})):
            try:
                item[field] = json.loads(item.get(field) or
                                         ("[]" if field == "result_files" else "{}"))
            except (json.JSONDecodeError, TypeError):
                item[field] = fallback
        return item

    def api_get_job(self, job_id: str) -> dict | None:
        row = self._query_one("SELECT * FROM api_jobs WHERE job_id=?", (str(job_id),))
        return self._api_job_dict(row)

    def api_create_job(self, job_id: str, *, status: str, input_path: str,
                       engine: str | None, options: dict, output_dir: str,
                       generation: int, idempotency_key: str | None = None,
                       fingerprint: str | None = None):
        """创建 pending job；可选幂等键 → ('created'|'existing'|'conflict', job)。

        只有唯一键 INSERT 的胜者才会返回 'created'，调用方据此决定是否提交
        executor（并发重放只执行一次 OCR）。同 key 不同 fingerprint → conflict，
        不改变任何已有记录。不带 key 时保持旧语义（每次 POST 都新建 job）。
        """
        key = str(idempotency_key or "").strip() or None
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                if key:
                    cur = self.conn.execute(
                        "SELECT job_id, fingerprint FROM api_idempotency"
                        " WHERE idempotency_key=?", (key,))
                    row = cur.fetchone()
                    cur.close()
                    if row is not None:
                        if str(row["fingerprint"] or "") != str(fingerprint or ""):
                            self.conn.execute("COMMIT")
                            return "conflict", None
                        self.conn.execute("COMMIT")
                        cur2 = self.conn.execute(
                            "SELECT * FROM api_jobs WHERE job_id=?",
                            (row["job_id"],))
                        existing = cur2.fetchone()
                        cur2.close()
                        return "existing", self._api_job_dict(existing)
                    self.conn.execute(
                        "INSERT INTO api_idempotency"
                        " (idempotency_key, fingerprint, job_id, created_at)"
                        " VALUES (?, ?, ?, ?)", (key, str(fingerprint or ""),
                                                job_id, now))
                self.conn.execute(
                    "INSERT INTO api_jobs"
                    " (job_id, status, input_path, engine, options_json, output_dir,"
                    "  created_at, updated_at, lease_generation, idempotency_key,"
                    "  fingerprint, result_files, stats)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', '{}')",
                    (job_id, str(status), str(input_path), engine,
                     json.dumps(options or {}, ensure_ascii=False, sort_keys=True),
                     output_dir, now, now, int(generation), key,
                     str(fingerprint or "")))
                self.conn.execute("COMMIT")
            except BaseException:
                try:
                    self.conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        return "created", self.api_get_job(job_id)

    def api_update_job(self, job_id: str, status: str, *, generation=None,
                       expected_statuses=None, error=_API_UNSET,
                       error_type=_API_UNSET, result_files=None, stats=None,
                       started_at=None, finished_at=None) -> bool:
        """条件更新 job 状态/结果；返回是否真的改到行。

        generation 与 expected_statuses 是 fencing 条件：旧 worker 的迟到心跳/
        completed/failed 在租约换代后必须影响零行，不能覆盖 interrupted。
        """
        sets = ["status=?", "updated_at=?"]
        params: list = [str(status), datetime.now().isoformat(timespec="seconds")]
        if error is not _API_UNSET:
            sets.append("error=?")
            params.append(error)
        if error_type is not _API_UNSET:
            sets.append("error_type=?")
            params.append(error_type)
        if result_files is not None:
            sets.append("result_files=?")
            params.append(json.dumps(result_files, ensure_ascii=False))
        if stats is not None:
            sets.append("stats=?")
            params.append(json.dumps(stats, ensure_ascii=False))
        if started_at is not None:
            sets.append("started_at=?")
            params.append(started_at)
        if finished_at is not None:
            sets.append("finished_at=?")
            params.append(finished_at)
        sql = "UPDATE api_jobs SET " + ", ".join(sets) + " WHERE job_id=?"
        params.append(str(job_id))
        if generation is not None:
            sql += " AND lease_generation=?"
            params.append(int(generation))
        if expected_statuses:
            sql += " AND status IN (" + ",".join("?" for _ in expected_statuses) + ")"
            params.extend(str(s) for s in expected_statuses)
        with self._lock:
            cur = self.conn.execute(sql, tuple(params))
            changed = getattr(cur, "rowcount", 0) > 0
            cur.close()
            return changed

    def api_interrupt_stale_jobs(self, generation: int) -> int:
        """新 generation 接管后，把旧世代遗留的 pending/running 收口为 interrupted。

        不自动重跑 OCR：产物与 job 记录都保留，只是状态不再假装「还在跑」。
        """
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            cur = self.conn.execute(
                "UPDATE api_jobs SET status='interrupted', error_type='job_interrupted',"
                " lease_generation=?, error=?, finished_at=?, updated_at=?"
                " WHERE COALESCE(lease_generation, 0) < ?"
                "   AND status IN ('pending', 'running')",
                (int(generation), "服务重启，未自动重跑 OCR", now, now,
                 int(generation)))
            changed = max(0, getattr(cur, "rowcount", 0))
            cur.close()
            return changed

    def api_stalled_jobs(self, generation: int, cutoff_iso: str) -> list[str]:
        """本世代内创建时间早于 cutoff、仍停在 pending/running 的 job_id。

        供服务看门狗收口「running 转换或终态更新失败」造成的悬挂任务。
        """
        with self._lock:
            cur = self.conn.execute(
                "SELECT job_id FROM api_jobs"
                " WHERE COALESCE(lease_generation, 0)=?"
                "   AND status IN ('pending', 'running') AND created_at < ?",
                (int(generation), str(cutoff_iso)))
            rows = [r[0] for r in cur.fetchall()]
            cur.close()
            return rows

    def api_acquire_lease(self, resource: str, owner_id: str,
                          ttl_sec: float) -> dict | None:
        """原子抢租约；已有活租约时返回 None，成功则 generation 递增。"""
        now = time.time()
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.execute(
                    "SELECT owner_id, generation, expires_at FROM api_service_leases"
                    " WHERE resource=?", (resource,))
                row = cur.fetchone()
                cur.close()
                if row is not None and row["owner_id"] \
                        and float(row["expires_at"] or 0) > now \
                        and row["owner_id"] != owner_id:
                    self.conn.execute("ROLLBACK")
                    return None
                generation = int(row["generation"] or 0) + 1 if row else 1
                expires = now + float(ttl_sec)
                if row is None:
                    self.conn.execute(
                        "INSERT INTO api_service_leases"
                        " (resource, owner_id, generation, expires_at, updated_at)"
                        " VALUES (?, ?, ?, ?, ?)",
                        (resource, owner_id, generation, expires, now_iso))
                else:
                    self.conn.execute(
                        "UPDATE api_service_leases SET owner_id=?, generation=?,"
                        " expires_at=?, updated_at=? WHERE resource=?",
                        (owner_id, generation, expires, now_iso, resource))
                self.conn.execute("COMMIT")
            except BaseException:
                try:
                    self.conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        return {"resource": resource, "owner_id": owner_id,
                "generation": generation, "expires_at": expires}

    def api_renew_lease(self, resource: str, owner_id: str, generation: int,
                        ttl_sec: float) -> bool:
        """续租要求 owner/generation 都匹配，且租约还没过期。"""
        now = time.time()
        with self._lock:
            cur = self.conn.execute(
                "UPDATE api_service_leases SET expires_at=?, updated_at=?"
                " WHERE resource=? AND owner_id=? AND generation=? AND expires_at > ?",
                (now + float(ttl_sec),
                 datetime.now().isoformat(timespec="seconds"),
                 resource, str(owner_id), int(generation), now))
            changed = getattr(cur, "rowcount", 0) > 0
            cur.close()
            return changed

    def api_release_lease(self, resource: str, owner_id: str,
                          generation: int) -> bool:
        with self._lock:
            cur = self.conn.execute(
                "UPDATE api_service_leases SET owner_id=NULL, expires_at=NULL,"
                " updated_at=? WHERE resource=? AND owner_id=? AND generation=?",
                (datetime.now().isoformat(timespec="seconds"), resource,
                 str(owner_id), int(generation)))
            changed = getattr(cur, "rowcount", 0) > 0
            cur.close()
            return changed

    def api_lease_status(self, resource: str) -> dict | None:
        row = self._query_one("SELECT * FROM api_service_leases WHERE resource=?",
                              (resource,))
        return dict(row) if row else None

    def close(self):
        """关闭连接"""
        with self._lock:
            self.conn.close()
