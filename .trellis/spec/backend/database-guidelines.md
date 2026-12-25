# Database Guidelines

> SQLite WAL + Lock patterns for batch_ocr.

---

## Overview

This project uses SQLite with WAL mode (`PRAGMA journal_mode=WAL`) and a `threading.Lock()` to serialize all write operations.

### Core Pattern

```python
# store/database.py
class Database:
    def __init__(self, path: str):
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._lock = threading.Lock()
        self._migrate_tables()

    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)
```

**Rule**: ALL write operations must go through `_exec()` / `_exec_write()`. No direct `self._conn.execute()` outside `_exec()` / locked transaction blocks.

**Rule (2026-12-25)**: ALL read operations on the shared SQLite connection MUST execute + `fetchone()`/`fetchall()` + `cursor.close()` inside `self._lock` (`RLock`) via `_query_one()` / `_query_all()`. Never call `.fetchone()` / `.fetchall()` on a cursor returned by `_exec()` after `self._lock` has been released (prevents cross-thread cursor races and WAL snapshot pinning under multi-lane concurrency; locked by `tests/test_database_concurrency.py`).

**Rule (2026-12-04)**: 页记录归属必须有效。`add_file()` 取回的行 id 必须是正整数，否则重试并上抛带诊断的 `RuntimeError`；`add_page(file_id, page_num)` 必须拒绝 `None`/`0`/非整数 `file_id`，且 `sqlite3.Error` 必须记录并上抛，不得静默吞掉。历史上静默吞错 + 空 id 让 2353 条孤儿页落进 `pages`（`file_id IS NULL`），整本 397 页在 0 页门禁被误判「引擎没产出」，白跑一轮。判 0 页前可用 `orphan_page_count()` 做只读诊断。

---

## Schema Design

### Core Tables (from design.md section 6)

| Table | Purpose | Key Columns |
|-------|---------|-------------|
| `jobs` | Job-level state machine | id, status, progress (0-100), total_pages, done_pages |
| `job_stages` | Per-stage state | job_id, stage (inspect/ocr/proofread/output), status, attempts |
| `files` | Input file records | job_id, path, filename, total_pages |
| `pages` | Page records + artifact hash refs | file_id, page_num, raw_artifact_hash, corrected_artifact_hash |
| `artifacts` | Immutable artifact store | hash (SHA-256 PK), kind, media_type, provenance JSON, content BLOB |
| `revisions` | Revision version chain | id, job_id, parent_revision_id, type (raw/working/published) |
| `job_events` | Append-only event stream | seq (auto-increment PK), job_id, type, payload JSON |
| `provider_calls` | API call accounting | provider, model, elapsed_ms, tokens, status, error_type |
| `project_settings` | DB-backed config | key (PK), value |

### Naming Conventions

- Tables: `snake_case`, plural (`job_events`, not `jobEvent`)
- Columns: `snake_case`, descriptive (`raw_artifact_hash`, not `raw_hash`)
- Primary keys: `id` for auto-increment, descriptive for natural keys (`hash`)
- Foreign keys: `{table}_id` (`job_id`, `file_id`)
- Indexes: `idx_{table}_{column}`

---

## Migrations

### Migration Functions

All migrations go in `store/migrations.py` as numbered functions:

```python
MIGRATIONS = [
    ("001_initial_schema", _migrate_001_initial),
    ("002_add_revisions", _migrate_002_revisions),
]

def _migrate_001_initial(db: Database):
    db._exec("""
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, ...
        )
    """)
```

**Rules**:
- Migrations are forward-only (no downgrade)
- Each migration is idempotent (`IF NOT EXISTS`)
- Schema version tracked in `project_settings` table (`key='schema_version'`)
- `_migrate_tables()` reads current version and applies all pending migrations in order

### Forbidden

```sql
❌ DROP TABLE ... RESTART IDENTITY  -- breaks forward compatibility
❌ ALTER TABLE ... RENAME COLUMN     -- use ADD + migrate data instead
❌ Direct SQL in business logic      -- use _exec() with bound params only
```

---

## Query Patterns

### Batch Writes

```python
# Batch insert provider_calls
def add_usage_calls_batch(self, calls: List[UsageCall]):
    sql = """INSERT INTO provider_calls
             (job_id, stage, provider, model, elapsed_ms, status, error_type, extra, created_at)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"""
    params = [
        (c.job_id, c.stage, c.provider, c.model, c.elapsed_ms, c.status, c.error_type, c.extra, c.created_at)
        for c in calls
    ]
    with self._lock:
        self._conn.executemany(sql, params)
```

### Pagination

```python
# Use keyset pagination for event streams
def get_job_events(self, job_id: str, after_seq: int = 0, limit: int = 50):
    return self._exec("""
        SELECT * FROM job_events
        WHERE job_id = ? AND seq > ?
        ORDER BY seq ASC LIMIT ?
    """, (job_id, after_seq, limit)).fetchall()
```

### Avoid

```python
❌ self._conn.execute("SELECT * FROM pages")  # no Lock
❌ cursor.execute(f"WHERE file_id = {fid}")    # SQL injection
❌ .fetchall() without LIMIT on large tables   # memory explosion
```

---

## Common Mistakes

| Mistake | Pattern | Correct |
|---------|---------|---------|
| Not using `_exec()` | `self._conn.execute(...)` | Always use `_exec()` |
| SQL injection | f-string in SQL | Bound parameters via `_exec(sql, (param,))` |
| `fetchall()` on events | Memory OOM | Use `LIMIT` + keyset pagination |
| Mutating artifacts | `UPDATE artifacts SET content=?` | Artifacts are immutable; insert new hash |
| JSON in columns without validation | `stage_status TEXT DEFAULT '{}'` | Use typed tables (`job_stages`) instead |
