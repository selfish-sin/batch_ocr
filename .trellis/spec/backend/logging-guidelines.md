# Logging Guidelines

> How logging is done in batch_ocr.

---

## Overview

Logging serves two purposes in this project:
1. **Debugging/operations** — Python `logging` module for developer debugging
2. **User-visible audit trail** — `job_events` table (append-only) for job-level observability

These guidelines cover (1). For (2), see `database-guidelines.md` `job_events` table design.

---

## Log Levels

| Level | When to Use | Examples |
|-------|-------------|---------|
| `DEBUG` | Detailed diagnostic info during development | API request/response bodies, retry attempts, cache state |
| `INFO` | Normal operational events | Job created, stage started, page OCR completed, output saved |
| `WARNING` | Something unexpected but non-fatal | Fallback triggered, rate limit approaching, deprecated config used |
| `ERROR` | Non-recoverable error within a unit | Adapter call failed all retries, DB write failed, validation error |

### Level Usage Rules

```python
# ❌ DEBUG for user-facing events (use job_events instead)
logger.debug(f"Page {pn} OCR completed")  # Wrong: should be a job_event

# ✅ INFO for major lifecycle events
logger.info(f"Job {job_id}: stage={stage} status={status}")

# ✅ ERROR for unexpected failures
logger.error(f"DB write failed for job {job_id}: {e}")

# ❌ WARNING for normal fallback (use events; log at DEBUG)
logger.warning(f"GLM not available, fallback to RapidOCR")  # Wrong: use job_event + DEBUG log
```

---

## Logger Setup

```python
# In each module at module level
import logging
logger = logging.getLogger(__name__)

# No module-level logging config — configured once at app entry point
# (main.py or cli.py)
```

### App Entry Point Configuration

```python
# config.yaml controls log level
log_level = config.get("log_level", "INFO")
logging.basicConfig(
    level=getattr(logging, log_level),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.FileHandler("output/logs/batch_ocr.log"),
        logging.StreamHandler() if not args.quiet else logging.NullHandler()
    ]
)
```

---

## What to Log

| Event | Level | What to Include | What NOT to Include |
|-------|-------|-----------------|---------------------|
| Job created | INFO | job_id, input_path summary | Full file list |
| Stage started | INFO | job_id, stage, page count | — |
| Page OCR completed | DEBUG | job_id, file_id, page_num, engine, confidence | Raw OCR text |
| Fallback triggered | DEBUG | job_id, page, from_engine, to_engine, reason | Full error payload |
| Adapter API call | DEBUG | adapter_id, elapsed_ms, status | API key, request body |
| Adapter error | WARN | adapter_id, error_type, retry_count | Full response body |
| Job completed | INFO | job_id, total_pages, done_pages, errors, elapsed_sec | — |
| Config loaded | INFO | config file path, key names (not values) | API keys, secrets |

---

## What NOT to Log

**NEVER log**:
- API keys, tokens, passwords
- Secret keys (JWT, HMAC, encryption)
- Personal identifiable information (PII)
- Full HTTP request/response bodies at PRODUCTION level (DEBUG only)
- Database connection strings with credentials

**Safety Check**:
```python
# ❌ Dangerous: API key in log
logger.debug(f"GLM request: Authorization=Bearer {api_key}")

# ✅ Safe: masked
logger.debug(f"GLM request to {base_url}, key_len={len(api_key)}")
```

---

## Structured Logging

Use key=value pairs consistently:

```python
# Good: structured
logger.info("Job created: id=%s input=%s pages=%d", job_id, short_path, page_count)

# Bad: unstructured
logger.info(f"Created job {job_id} with {page_count} pages")
```

Preferred format for structured fields:
```
timestamp [LEVEL] module: message key1=val1 key2=val2
```

Example:
```
2026-07-16 10:30:00 [INFO] service: Job created id=abc-123 input=/pdfs/report.pdf pages=45
2026-07-16 10:30:05 [WARN] glm_ocr: Cooldown active adapter=glm-ocr retry_after=30s
2026-07-16 10:31:00 [INFO] orchestrator: Stage completed job_id=abc-123 stage=ocr status=succeeded
```

## Scenario: GUI Runtime OCR Model Selection

### 1. Scope / Trigger

- Trigger: a GUI control selects configuration consumed by the CLI subprocess.
- The live selection must cross the process boundary explicitly; persisting a default slot is a separate operation.

### 2. Signatures

- GUI: `BatchOCRGUI._build_process_cmd(main_py, stages, formats) -> list[str]`
- CLI: `main.py --ocr-card <visual-card-id>`
- Resolver: `_resolve_ocr_card(cards, requested_card_id=None) -> tuple[dict, str]`

### 3. Contracts

- GUI always passes `--ocr-card` using the current `slot_vars["ocr"]` value.
- Explicit `--ocr-card` overrides `model_cards.json:slots.ocr` for that run.
- A pure CLI run without `--ocr-card` reads `slots.ocr` for backward compatibility.
- Console and file logs include `source`, `card_id`, `card_name`, `model_id`, `primary`, and `rapid_fallback`; they never include `api_key`.

### 4. Validation & Error Matrix

- Empty GUI selection -> block subprocess startup with a model configuration error.
- Unknown explicit card ID -> argparse error (exit code 2) before any OCR engine is initialized.
- Unknown persisted slot ID -> the same configuration error; do not substitute GLM or RapidOCR.
- Valid card with unavailable primary engine -> report the selected card and actual primary/fallback state explicitly.

### 5. Good/Base/Bad Cases

- Good: GUI selects `mineru` and starts immediately; command contains `--ocr-card mineru` even if disk still says `glm-ocr`.
- Base: CLI omits `--ocr-card`; `slots.ocr` determines the card and logs `source=model_cards.json:slots.ocr`.
- Bad: card ID is missing from `visual_cards`; startup fails instead of silently changing the model.

### 6. Tests Required

- GUI command test: assert an unsaved live selection appears after `--ocr-card`.
- Resolver test: assert explicit selection overrides the persisted slot.
- Validation test: assert an unknown ID raises before `RapidOCREngine` construction.
- Logging test: assert all six audit fields are present and an API key sentinel is absent.

### 7. Wrong vs Correct

#### Wrong

```python
# The subprocess can only see the last saved slot, not the current GUI selection.
cmd = [sys.executable, "main.py", "--input", input_path]
```

#### Correct

```python
cmd = [
    sys.executable, "main.py", "--input", input_path,
    "--ocr-card", self.slot_vars["ocr"].get(),
]
```

---

## Common Mistakes

| Mistake | Example | Correct |
|---------|---------|---------|
| Logging secrets | `logger.debug(f"API Key: {key}")` | Never log secrets; log `key_len` or presence only |
| Over-logging in hot path | Per-page OCR in INFO | Use DEBUG for per-page; use job_events for audit |
| Using job_events for debug | Storing debug info in events table | Events = user-visible; logs = dev-visible |
| No structured context | `logger.info(f"completed")` | Include job_id, stage, relevant identifiers |
| `print()` for debugging | `print(f"OCR result: {text[:100]}")` | Use `logger.debug()` with appropriate logger |
