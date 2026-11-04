# Quality Guidelines

> **范围声明（2026-11-04）**：本文件的 Required Patterns、Coverage Targets、
> Code Review Checklist 描述的是 2026-07 的**规划架构**（`domain/` / `store/` /
> `app/` 分层、`ErrorInfo`、不可变 artifacts、Web 层、异步 Service），**从未实施**。
> 现行架构是根目录 `main.py` / `gui.py` + `core/` 平铺模块 + SQLite WAL +
> `[STATUS]`/`[EVENT]` 协议，以 `CONTEXT.md` 与 `runtime-regression-contracts.md`
> 为准。AI 助手请勿据此推断当前结构或要求新代码满足上述分层。
> Forbidden Patterns 中「配置必须有代码读取点」「不静默吞错」「密钥不入仓」
> 「SQL 参数绑定」「写操作走 `_exec`」等原则**仍然适用**。
>
> Code quality standards for batch_ocr backend development.

---

## Overview

These guidelines enforce the architectural principles from `design.md` section 1.2. Every backend commit must pass all checks below.

---

## Forbidden Patterns

| Pattern | Why | Correct Alternative |
|---------|-----|-------------------|
| Mutable OCR text in DB columns | Overwrites original data without trace | Immutable artifact (hash-addressed) + revision chain |
| Silent error fallback | User uninformed of processing issues | Explicit fallback event per `ErrorInfo` model |
| Module doing 2+ unrelated things | Hard to test, reason about, modify | One module = one responsibility (per directory-structure.md) |
| Secrets in project files | `model_cards.json` with API keys | Environment variables or `.env`; never in committed files |
| Configuration without code reader | Config value set but never read | Config key only exists if code reads it; verified by test |
| `except: pass` | Swallows errors silently | At minimum log the error; use `ErrorInfo` for propagation |
| SQL string concatenation | SQL injection | Bound parameters via `_exec(sql, (param,))` |
| Direct `self._conn.execute()` outside `_exec()` | Bypasses Lock → race condition | Always use `_store.database._exec()` for writes |
| Cross-layer dependency (UI→DB, Adapter→Job) | Breaks isolation, coupling | Via Application Service layer only |

---

## Required Patterns

| Pattern | Where | Example |
|---------|-------|---------|
| Type annotations on all public functions | Every Python module | `def create_job(self, input_path: str, params: JobParams) -> Job:` |
| Dataclass for domain models | `domain/` | `@dataclass class OcrResult:` |
| ABC for adapters | `adapters/base.py` | `class OcrAdapter(ABC):` |
| `_exec()` for all DB writes | `store/database.py` | `self._exec("INSERT INTO ...", params)` |
| `ErrorInfo` for all error propagation | All layers | `raise OcrError(ErrorInfo(...))` |
| Async API for public Service methods | `app/service.py` | `async def create_job(...)` |
| Thread safety annotations | Any concurrent code | Comment: `# thread-safe: uses Lock` |
| Immutable artifacts | `store/artifact.py` | `hash = sha256(content).hexdigest()` |

---

## Testing Requirements

### Coverage Targets (Phase 1-4)

| Layer | Minimum Coverage | Priority |
|-------|-----------------|----------|
| Domain (`domain/`) | 85% | P0 |
| Store (`store/`) | 80% | P0 |
| App (`app/`) | 75% | P1 |
| Adapters (`adapters/`) | 70% (with mocks) | P1 |
| Web (`web/`) | 60% (integration) | P2 |

### Test Categories

```python
# Unit test: pure logic, no external dependencies
def test_estimate_tokens_empty_text():
    assert estimate_tokens("") == 0

# Integration test: with test database
def test_create_job_persists_to_db(test_db):
    service = OcrService(test_db)
    job = service.create_job("/input", JobParams())
    assert test_db._exec("SELECT id FROM jobs WHERE id=?", (job.id,)).fetchone()

# Adapter test: with mock HTTP
async def test_glm_ocr_cooldown(mock_glm_429):
    adapter = GLMOCREngine(mock_glm_429)
    result = await adapter.ocr_image(sample_image)
    assert result.error_type == "cooldown"
```

### What MUST Be Tested

- All error types (especially boundary cases: empty, None, timeout)
- State machine transitions (legal + illegal)
- Fallback chain logic
- Database migration forward path
- Concurrent access (with Lock)
- Artifact store round-trip (store → retrieve → hash match)

---

## Code Review Checklist

- [ ] Type annotations present on all public functions
- [ ] No secrets hardcoded
- [ ] All DB writes go through `_exec()`
- [ ] All errors use `ErrorInfo` model or are logged
- [ ] No cross-layer dependency violations
- [ ] Immutable artifacts not mutated
- [ ] Fallback chain produces event for each fallback
- [ ] Tests cover error cases + normal cases
- [ ] `CONTEXT.md` updated with new file/function line references
- [ ] `spec/` files updated if new pattern/constraint discovered
