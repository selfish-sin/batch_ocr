# Error Handling

> Error types, fallback chains, and propagation in batch_ocr.

---

## Overview

Errors in batch_ocr are modeled as an `ErrorInfo` dataclass (see `design.md` section 10). Every error carries an `error_type`, a human-readable `message`, `retryable` flag, and `fallback_possible` metadata. All errors are recorded as `job_events` for observability.

---

## Error Type Taxonomy

| Error Type | Meaning | Retryable | Fallback | Source |
|------------|---------|-----------|----------|--------|
| `missing_api_key` | API Key not configured | No | Yes (next engine) | adapter init |
| `cooldown` | 429 rate limit cooling | Yes (30s) | Yes (next engine) | GLM OCR adapter |
| `network_error` | Connection/timeout failure | Yes (3x) | Yes (next engine) | adapter API call |
| `timeout` | Request exceeded timeout | Yes | Yes (next engine) | adapter API call |
| `server_error` | 5xx server error | Yes (3x) | Yes (next engine) | adapter API call |
| `sensitive_content` | Content moderation block | No | Yes (local engine) | GLM OCR adapter |
| `empty_result` | OCR returned no text | Yes | Yes (next engine) | adapter post-process |
| `validation_error` | Invalid input parameters | No | No | app/service |
| `state_error` | Illegal state transition | No | No | app/orchestrator |
| `internal_error` | Unexpected exception | No | No | any layer |

### ErrorInfo Model

```python
@dataclass
class ErrorInfo:
    error_type: str                    # from taxonomy above
    message: str                       # human-readable description
    retryable: bool                    # can be retried?
    retry_after: Optional[float]       # suggested wait (seconds)
    fallback_possible: bool            # has fallback engine?
    fallback_engine: Optional[str]     # fallback engine name

    def to_event_payload(self) -> dict:
        return {
            "error_type": self.error_type,
            "message": self.message,
            "retryable": self.retryable,
            "fallback_possible": self.fallback_possible,
            "fallback_engine": self.fallback_engine,
        }
```

---

## Fallback Chain

The OCR pipeline follows a priority-based fallback chain. Per-page engine order is configured by `ocr.engines.fallback_order` (default `glm-ocr → paddleocr → rapid-ocr`, card ids; the primary card is skipped; document-level engines never enter the chain):

```
PDF Text Layer (priority 0, no API key)
  ├── available → extract directly, skip OCR
  └── not available (scan) →
        │
        Primary engine (card-selected: GLM / VLM / PaddleOCR / RapidOCR / MinerU document-level)
        ├── success → return OcrResult
        ├── failure/empty →
        │     fallback chain in configured order (default VLM → GLM → PaddleOCR → RapidOCR)
        │     ├── success → return OcrResult (carries fallback_from / fallback_error_type)
        │     └── all fail → page marked error → blank 0.98 复判 / text-layer fallback
        └── circuit breaker: after `failure_threshold` consecutive failures (default 5) →
             skip primary for `cooldown_seconds` (default 30s), then half-open probe once:
             success resets, failure re-opens immediately
```

**Rule**: Every page MUST produce at least one artifact (even RapidOCR empty result has an artifact with empty text).

**Document-level fallback** (`ocr.engines.mineru.fallback`, default `true`): when a `document_fallback` (MinerU cloud) is configured, a primary-engine page failure (e.g. GLM 断页漏页) makes the router return the `document_fallback_needed` marker instead of trying paddle/rapid. `run_recognize` then (1) rescues the failed pages in one batch via `ocr_document` — and the pre-loop hook routes the whole book to MinerU first when the primary is unhealthy (`available=False` or breaker open) — then (2) remaining pages are finally rescued page-by-page through `ocr_fallback_only` (paddle→rapid). Non-breaker failures keep their retry budget; breaker-open markers are not retried.

---

## Error Propagation

### Within a Layer

```python
# Adapter raises typed exceptions
class OcrError(Exception):
    def __init__(self, error_info: ErrorInfo):
        self.error_info = error_info
        super().__init__(error_info.message)

# Orchestrator catches and records events
try:
    result = await adapter.ocr_image(image)
except OcrError as e:
    event = JobEvent(
        type="page_ocr_error",
        payload=e.error_info.to_event_payload()
    )
    db.add_event(event)
```

### Cross-Layer Boundaries

| Boundary | Error Format | Action |
|----------|-------------|--------|
| Adapter → Orchestrator | `ErrorInfo` + typed exception | Catch → record event → fallback/retry |
| Orchestrator → Service | Status update in `job_stages` + `job_events` | Service queries current state |
| Service → Web API | JSON error response with `error_type` | HTTP status code + body |
| Web API → Frontend | `UIState<'error'>` with `ErrorInfo` | Show error UI + retry button |

### API Error Responses

```json
{
  "error": {
    "type": "validation_error",
    "message": "input_path does not exist",
    "retryable": false,
    "details": {}
  }
}
```

---

## Error Recording in Events

Every page-level error generates a `job_event`:

| Event Type | When | Payload Includes |
|------------|------|-----------------|
| `page_ocr_error` | OCR engine failed for a page | file_id, page_num, error_type, fallback_engine |
| `page_ocr_fallback` | Engine fallback triggered | from_engine, to_engine, reason |
| `stage_error` | Entire stage failed | stage, error_msg, attempts |
| `job_cancelled` | User cancelled job | user_initiated (true/false) |

## Scenario: MinerU Cloud Document-Level Fallback

### 1. Scope / Trigger

- Trigger: `ocr.engines.mineru.fallback: true` and the primary engine is unhealthy — `available=False` (e.g. GLM 429 cooldown) or the circuit breaker is open.
- MinerU Cloud (`MinerUCloudEngine`) is document-level: the whole PDF is uploaded/parsed and pages are written back as Markdown; it never joins the per-page fallback chain (primary or document-level fallback only).

### 2. Signatures

- Adapter: `MinerUCloudEngine.ocr_document(filepath, page_nums) -> Dict`; `document_level=True`.
- Router: `OCREngineRouter(..., document_fallback=mineru_engine)`; `primary_ok` = primary available AND breaker closed.
- Marker: breaker open + document_fallback configured → `ocr_image` returns `error_type="document_fallback_needed"` (local fallbacks skipped).

### 3. Contracts

- With the breaker open, the per-page loop skips local fallbacks; `_ocr_worker` treats `document_fallback_needed` as fail-fast (no retry).
- `run_recognize` pre-loop hook: primary unhealthy → whole book goes through `_document_ocr_pages` first (zero wasted page attempts).
- `run_recognize` post-loop rescue: remaining `error_pages` are re-submitted to `ocr_document` in one batch.
- Empty Markdown pages are left to per-page engines (blank 0.98 final verdict); written pages are recorded as `engine="mineru"`.

### 4. Validation & Error Matrix

- MinerU errors (`auth_error` / `task_failed` / rate-limit / network) → page falls to per-page engines; breaker open + no doc fallback → page marked error (visible failure, no silent slow crawl).
- No `MINERU_API_KEY` → engine not constructed; primary falls to paddle; no error.

### 5. Good/Base/Bad Cases

- Good: GLM 429 cooldown → whole book via MinerU, missing pages to paddle, all pages done.
- Base: primary healthy → MinerU document fallback never engaged.
- Bad: GLM and MinerU both down → pages marked error instead of silently retrying.

---

## Common Mistakes

| Mistake | Description | Correct |
|---------|-------------|---------|
| Bare exceptions | `except:` without specific type | Use `except OcrError as e` |
| Silent fallback | Switch engine without event | Always emit fallback event |
| Retry forever | No retry limit for transient errors | Max 3 retries per engine per page |
| Error in event payload | API key in error message | Strip secrets before storing |
| Overwrite original | AI correction replaces raw text | Correction is a suggestion; raw is immutable |
