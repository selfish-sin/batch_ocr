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

The OCR pipeline follows a priority-based fallback chain:

```
PDF Text Layer (priority 0, no API key)
  ├── available → extract directly, skip OCR
  └── not available (scan) →
        │
        GLM-OCR (priority 1, requires API key)
        ├── success → return OcrResult
        ├── missing_api_key → event → RapidOCR
        ├── cooldown → event → RapidOCR
        ├── sensitive_content → event + page flag → RapidOCR
        ├── network_error → retry 3x → still fail → event → RapidOCR
        ├── timeout → retry 3x → still fail → event → RapidOCR
        └── server_error → retry 3x → still fail → event → RapidOCR
              │
              RapidOCR (priority 2, no API key)
              ├── success → return OcrResult
              └── any error → event → page marked as error
```

**Rule**: Every page MUST produce at least one artifact (even RapidOCR empty result has an artifact with empty text).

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

## Scenario: MinerU Backend Capability Fallback

### 1. Scope / Trigger

- Trigger: MinerU `/health` is healthy, but the selected backend fails because a backend-specific runtime dependency is absent.
- A healthy service proves process availability only; it does not prove every backend can execute.

### 2. Signatures

- Request: `POST /file_parse` multipart form field `backend=hybrid-engine|pipeline`.
- Adapter: `MinerUOCREngine.ocr_image(image) -> Dict[str, Any]`.
- Runtime state: one adapter instance owns a lock-protected effective backend reused by later pages.

### 3. Contracts

- Requested backend remains the model-card `model_id`.
- Only `hybrid-engine` plus an explicit missing `CUDA_PATH` response may switch to `pipeline`.
- The switch happens inside MinerU before the router-level RapidOCR fallback.
- Successful results keep `engine=mineru` and include `effective_backend`.
- Usage records set `model` to the effective backend and include `requested_backend`, `effective_backend`, and optional `backend_fallback_*` fields.

### 4. Validation & Error Matrix

- `409` + `Can not find $env:CUDA_PATH` -> retry once with `pipeline`, then reuse pipeline.
- Other `409` or `5xx` -> `server_error`; do not switch backend.
- Network/timeout -> `network_error`; do not switch backend.
- Pipeline retry fails -> preserve its structured error; router may then use RapidOCR.
- Pipeline retry succeeds -> return MinerU result; router must not invoke RapidOCR.

### 5. Good/Base/Bad Cases

- Good: first page tries hybrid then pipeline; later pages use pipeline directly.
- Base: hybrid succeeds; no backend fallback metadata is added.
- Bad: generic task failure silently changes backend, or every page repeats the known failing hybrid request.

### 6. Tests Required

- Mock response sequence `hybrid 409 missing CUDA_PATH -> pipeline 200 -> pipeline 200`.
- Assert request backends are exactly `hybrid-engine, pipeline, pipeline`.
- Assert final results remain `engine=mineru` and usage `model=pipeline`.
- Assert a non-CUDA 409 sends one request and remains `server_error`.
- Run a local service integration when available; it must recognize two consecutive images with the second request reusing pipeline.

### 7. Wrong vs Correct

#### Wrong

```python
if response.status_code != 200:
    return server_error()  # Router drops directly to RapidOCR on every page.
```

#### Correct

```python
if backend == "hybrid-engine" and missing_cuda_path(response):
    switch_effective_backend_once("pipeline")
    return retry_mineru_with("pipeline")
```

---

## Common Mistakes

| Mistake | Description | Correct |
|---------|-------------|---------|
| Bare exceptions | `except:` without specific type | Use `except OcrError as e` |
| Silent fallback | Switch engine without event | Always emit fallback event |
| Retry forever | No retry limit for transient errors | Max 3 retries per engine per page |
| Error in event payload | API key in error message | Strip secrets before storing |
| Overwrite original | AI correction replaces raw text | Correction is a suggestion; raw is immutable |

## Scenario: PaddleOCR-VL Local Fallback

### 1. Scope / Trigger

- Trigger: the selected OCR engine returns an empty/error result and the local PaddleOCR-VL card is enabled.
- The integration is cross-process: `batch_ocr` must not import PaddleOCR, PaddlePaddle, or llama bindings into its own virtual environment.

### 2. Signatures

- Adapter: `PaddleOCRVLEngine.ocr_image(image) -> Dict[str, Any]`.
- Router: `OCREngineRouter(..., fallback_engines=[("paddleocr-vl", engine)])`.
- Client protocol: one JSON request line with `image_path`, followed by one JSON response line.

### 3. Contracts

- The model card supplies `model_path`, `mmproj_path`, `server_executable`, and `client_python`.
- `llama-server` starts with `--mmproj`, `--parallel 1`, bounded `--ctx-size`, and a stable `--alias`.
- The PaddleOCR client runs in its independent Python environment and owns layout detection plus Markdown assembly.
- Success returns `engine="paddleocr-vl"`, `text`, `md_raw`, `confidence`, and `words`.
- Fallback order is selected primary -> PaddleOCR-VL -> RapidOCR; RapidOCR is the final local fallback.

### 4. Validation & Error Matrix

- Either GGUF file missing -> `missing_dependency`; router may continue to RapidOCR.
- llama-server unreachable or exits -> `service_unavailable`; router may continue to RapidOCR.
- server/client startup exceeds timeout -> `timeout`; router may continue to RapidOCR.
- malformed worker response -> `invalid_response`; router may continue to RapidOCR.
- PaddleOCR result empty -> `empty_result` or structured worker error; router may continue to RapidOCR.
- Any successful PaddleOCR result -> do not call RapidOCR.

### 5. Good/Base/Bad Cases

- Good: both GGUF files are present, client and server start independently, one page returns Markdown, and the next page reuses both processes.
- Base: primary fails, PaddleOCR-VL succeeds, and the result carries `fallback_from` without a RapidOCR call.
- Bad: importing PaddleOCR into the main `venv`, starting the server without `-mmproj`, or allowing page workers above one.

### 6. Tests Required

- Router unit test: assert PaddleOCR-VL is called before RapidOCR and RapidOCR is not called after PaddleOCR success.
- Router unit test: assert `requires_single_worker` is propagated.
- Adapter smoke test: assert both model paths, `--parallel 1`, bounded context, server startup, and a non-empty recognition result.
- Configuration test: assert the client Python path is independent from the project Python path.

### 7. Wrong vs Correct

#### Wrong

```python
from paddleocr import PaddleOCRVL
pipeline = PaddleOCRVL(...)
```

#### Correct

```python
PaddleOCRVLEngine(card).ocr_image(image)
# The adapter launches D:\\path\\python.exe and exchanges JSON lines.
```
