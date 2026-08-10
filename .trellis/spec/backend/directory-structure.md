# Directory Structure

> Module organization and file layout for batch_ocr.

---

## Overview

The project follows a three-layer architecture: Application Service → Job Orchestrator → Provider Adapters + Artifact Store, with a separate Web/Frontend tier.

---

## Directory Layout

```
batch_ocr/
├── app/                    # Application Service Layer
│   ├── __init__.py
│   ├── service.py          # OcrService: command bus (create_job, get_job, cancel_job, get_job_events)
│   ├── orchestrator.py     # Job state machine, stage orchestration
│   └── schemas.py          # Pydantic request/response models
├── domain/                 # Domain Layer (pure Python, no external dependencies)
│   ├── __init__.py
│   ├── ocr.py              # OcrResult, PageBlock, ConfidenceScore (dataclasses)
│   ├── revision.py         # Revision model, version chain, patch diff/apply
│   ├── scanner.py          # Directory scanning, extension/size filtering
│   ├── pdf_utils.py        # PDF text layer analysis, PDF-to-image, page count
│   ├── glossary.py         # Glossary YAML loading, querying, prompt injection
│   └── quality.py          # Quality scoring (length ratio, CJK ratio, line break ratio)
├── adapters/               # External System Adaptérs
│   ├── __init__.py
│   ├── base.py             # OcrAdapter / AiTextAdapter abstract base classes
│   ├── registry.py         # Adapter registry (register, get, list)
│   ├── glm_ocr.py          # GLM-OCR API adapter
│   ├── rapid_ocr.py        # RapidOCR local engine adapter
│   ├── ai_proofread.py     # DeepSeek/Qwen text processing adapter
│   ├── pdf_text.py         # PDF text layer extraction adapter
│   └── rate_limiter.py     # QPM (queries per minute) rate limiter
├── store/                  # Persistence Layer
│   ├── __init__.py
│   ├── database.py         # SQLite (WAL + Lock), CRUD for all tables
│   ├── artifact.py         # Immutable artifact store (SHA-256 hash addressed)
│   ├── migrations.py       # Schema migration functions
│   └── output.py           # Output generators (TXT, MD, searchable PDF)
├── web/                    # Web Server
│   ├── __init__.py
│   ├── server.py           # FastAPI application + static file mount
│   └── routes.py           # API routes (/api/jobs, /api/events/sse)
├── frontend/               # React Frontend
│   ├── src/
│   │   ├── api/adapter.ts  # DemoAdapter + HttpAdapter dual mode
│   │   ├── components/
│   │   │   ├── ui/         # shadcn/ui base components
│   │   │   ├── workbench/  # Workbench-specific components
│   │   │   └── layout/     # Navigation, header, footer
│   │   ├── pages/          # Route pages (Workbench, JobDetail, DocumentEditor, Settings, Usage)
│   │   ├── hooks/          # React Query hooks, custom hooks
│   │   ├── types/          # TypeScript types
│   │   └── app.tsx         # Main application + routing
│   ├── package.json
│   └── vite.config.ts
├── scripts/                # Utility Scripts
│   ├── import_legacy.py    # Legacy database import (dry-run + execute)
│   └── verify.py           # Acceptance verification script
├── tests/                  # Test Suite
│   ├── test_app/           # Application service tests
│   ├── test_domain/        # Domain layer tests
│   ├── test_adapters/      # Adapter tests (with mocks)
│   ├── test_store/         # Database and artifact tests
│   ├── conftest.py         # Shared fixtures (test DB, mock adapters, sample images)
│   └── fixtures/           # Test input files (sample PDFs, images)
├── glossary/               # Glossary YAML files
│   └── default.yaml
├── pyproject.toml          # Project metadata, dependencies, entry points
├── config.yaml             # Runtime parameters only (engine settings, QPM, log level)
├── CONTEXT.md              # Project authority document (function-level line numbers)
├── design.md               # Architecture design document
├── prd.md                  # Product requirements document
└── implement.md            # Implementation plan
```

---

## Module Organization Rules

### Layer Isolation

```
❌ UI 直接读数据库
❌ UI 直接调用 Provider Adapter
❌ Adapter 直接触发 Job 状态转换
❌ Worker 直接操作 UI 状态
❌ 两个模块共享同一个可变数据结构
```

### Dependency Direction

```
Web/Frontend → App Service → Domain + Adapters + Store
                  ↑
             Worker (orchestrates Domains + Adapters)
```

Each layer only depends on the layer directly below it and never skips a layer.

---

## File Naming Conventions

| Scope | Convention | Example |
|-------|-----------|---------|
| Python modules | `snake_case.py` | `ai_proofread.py` |
| Test files | `test_{module}.py` | `test_database.py` |
| Test fixtures | `conftest.py` (shared), `conftest_store.py` (layer-specific) | per `tests/` dir |
| Config files | `kebab-case.yaml` | `config.yaml` |
| Frontend components | PascalCase `.tsx` | `Workbench.tsx` |
| Frontend utilities | `camelCase.ts` | `adapter.ts` |

---

## Adding New Modules

1. Place in the appropriate layer directory (`app/`, `domain/`, `adapters/`, `store/`)
2. Register in `__init__.py` exports if it's a public API
3. Add corresponding test file in `tests/test_{layer}/`
4. Add test fixtures in `tests/fixtures/` if needed
5. Update `CONTEXT.md` with new file path and core function line numbers
