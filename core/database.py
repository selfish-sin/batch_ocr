"""
数据库管理模块 - SQLite状态管理
负责：建表、文件状态跟踪、页面状态跟踪、断点续跑
"""

import sqlite3
import os
import json
from datetime import datetime


class Database:
    """SQLite数据库管理器"""

    def __init__(self, db_path="batch_ocr.db"):
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row  # 返回字典格式
        self._create_tables()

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

            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id INTEGER REFERENCES files(id),
                level TEXT,
                message TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        self._migrate_tables()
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
                "proofread_text": "TEXT",
                "translated_text": "TEXT",
                "quality_score": "REAL",
            }
        }

        for table, columns in migrations.items():
            existing = {
                row[1] for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for column, col_type in columns.items():
                if column not in existing:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")

    # ===== 环节状态管理 =====

    def mark_stage(self, file_id, stage, status="done"):
        """
        标记某个环节已完成/跳过/失败。
        stage ∈ {recognize, translate, proofread, output}
        status ∈ {done, skipped, error}
        """
        current = self.get_stage(file_id)
        current[stage] = status
        self.conn.execute(
            "UPDATE files SET stage_status=?, updated_at=? WHERE id=?",
            (json.dumps(current, ensure_ascii=False), datetime.now().isoformat(), file_id)
        )
        self.conn.commit()

    def get_stage(self, file_id):
        """获取文件所有环节状态，返回 dict"""
        row = self.conn.execute(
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
        rows = self.conn.execute(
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
            self.conn.execute(
                "INSERT OR IGNORE INTO files (path, filename, total_pages) VALUES (?, ?, ?)",
                (path, filename, total_pages)
            )
            self.conn.commit()
        except sqlite3.Error:
            pass
        return self.get_file_by_path(path)

    def get_file_by_path(self, path):
        """根据路径获取文件记录"""
        row = self.conn.execute(
            "SELECT * FROM files WHERE path = ?", (path,)
        ).fetchone()
        return dict(row) if row else None

    def get_pending_files(self):
        """获取所有待处理文件"""
        rows = self.conn.execute(
            "SELECT * FROM files WHERE status IN ('pending', 'processing') ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]

    def update_file_status(self, file_id, status, error_msg=None):
        """更新文件状态"""
        self.conn.execute(
            "UPDATE files SET status=?, error_msg=?, updated_at=? WHERE id=?",
            (status, error_msg, datetime.now().isoformat(), file_id)
        )
        self.conn.commit()

    def update_file_pages(self, file_id, total_pages):
        """更新文件总页数"""
        self.conn.execute(
            "UPDATE files SET total_pages=? WHERE id=?",
            (total_pages, file_id)
        )
        self.conn.commit()

    def update_file_outputs(self, file_id, text_path=None, pdf_path=None,
                            docx_path=None, report_path=None):
        """更新文件输出路径"""
        self.conn.execute("""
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
        self.conn.execute(
            "UPDATE files SET processed_pages = processed_pages + 1, updated_at=? WHERE id=?",
            (datetime.now().isoformat(), file_id)
        )
        self.conn.commit()

    # ===== 页面操作 =====

    def add_page(self, file_id, page_num):
        """添加页面记录"""
        try:
            self.conn.execute(
                "INSERT OR IGNORE INTO pages (file_id, page_num) VALUES (?, ?)",
                (file_id, page_num)
            )
            self.conn.commit()
        except sqlite3.Error:
            pass

    def get_pending_pages(self, file_id):
        """获取某文件的待处理页面"""
        rows = self.conn.execute(
            "SELECT * FROM pages WHERE file_id=? AND ocr_status='pending' ORDER BY page_num",
            (file_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def update_page_ocr(self, file_id, page_num, status, text=None,
                        confidence=None, engine=None, error_msg=None, words=None):
        """更新页面OCR结果"""
        words_json = json.dumps(words, ensure_ascii=False) if words is not None else None
        self.conn.execute("""
            UPDATE pages SET ocr_status=?, ocr_text=?, ocr_words_json=?, confidence=?,
                            ocr_engine=?, error_msg=?
            WHERE file_id=? AND page_num=?
        """, (status, text, words_json, confidence, engine, error_msg, file_id, page_num))
        self.conn.commit()

    def increment_page_retry(self, file_id, page_num):
        """页面重试次数+1"""
        self.conn.execute(
            "UPDATE pages SET retry_count = retry_count + 1 WHERE file_id=? AND page_num=?",
            (file_id, page_num)
        )
        self.conn.commit()

    def get_page(self, file_id, page_num):
        """获取单页信息"""
        row = self.conn.execute(
            "SELECT * FROM pages WHERE file_id=? AND page_num=?",
            (file_id, page_num)
        ).fetchone()
        return dict(row) if row else None

    def update_page_ai(self, file_id, page_num, proofread_text=None,
                       translated_text=None, quality_score=None):
        """更新页面AI校对/翻译结果"""
        self.conn.execute("""
            UPDATE pages
            SET proofread_text=COALESCE(?, proofread_text),
                translated_text=COALESCE(?, translated_text),
                quality_score=COALESCE(?, quality_score)
            WHERE file_id=? AND page_num=?
        """, (proofread_text, translated_text, quality_score, file_id, page_num))
        self.conn.commit()

    def get_done_pages(self, file_id):
        """获取某文件所有已完成OCR的页面"""
        rows = self.conn.execute(
            "SELECT * FROM pages WHERE file_id=? AND ocr_status='done' ORDER BY page_num",
            (file_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def add_translation_memory(self, source_text, target_text, source_hash,
                               quality_score=None, domain=None):
        """添加翻译记忆"""
        self.conn.execute("""
            INSERT OR REPLACE INTO translation_memory
            (source_text, target_text, source_hash, quality_score, domain)
            VALUES (?, ?, ?, ?, ?)
        """, (source_text, target_text, source_hash, quality_score, domain))
        self.conn.commit()

    def get_translation_memory(self, source_hash):
        """按hash读取翻译记忆"""
        row = self.conn.execute(
            "SELECT * FROM translation_memory WHERE source_hash=?",
            (source_hash,)
        ).fetchone()
        return dict(row) if row else None

    # ===== 日志 =====

    def add_log(self, file_id, level, message):
        """添加处理日志"""
        self.conn.execute(
            "INSERT INTO logs (file_id, level, message) VALUES (?, ?, ?)",
            (file_id, level, message)
        )
        self.conn.commit()

    # ===== 统计 =====

    def get_stats(self):
        """获取处理统计"""
        stats = {}
        stats["total_files"] = self.conn.execute(
            "SELECT COUNT(*) FROM files"
        ).fetchone()[0]
        stats["done_files"] = self.conn.execute(
            "SELECT COUNT(*) FROM files WHERE status='done'"
        ).fetchone()[0]
        stats["error_files"] = self.conn.execute(
            "SELECT COUNT(*) FROM files WHERE status='error'"
        ).fetchone()[0]
        stats["total_pages"] = self.conn.execute(
            "SELECT COALESCE(SUM(total_pages), 0) FROM files"
        ).fetchone()[0]
        stats["done_pages"] = self.conn.execute(
            "SELECT COUNT(*) FROM pages WHERE ocr_status='done'"
        ).fetchone()[0]
        return stats

    def close(self):
        """关闭连接"""
        self.conn.close()
