# Backend Development Guidelines

> Best practices for backend development in this project.

---

## Overview

This directory contains guidelines for batch_ocr backend development. These files have been filled based on the project's `design.md` and legacy system analysis.

---

## Guidelines Index

| Guide | Description | Status |
|-------|-------------|--------|
| [Directory Structure](./directory-structure.md) | Module organization and file layout | Filled |
| [Database Guidelines](./database-guidelines.md) | SQLite WAL + Lock, schema, migrations | Filled |
| [Error Handling](./error-handling.md) | Error types, fallback chain, propagation | Filled |
| [Quality Guidelines](./quality-guidelines.md) | Code standards, forbidden patterns | Filled |
| [Logging Guidelines](./logging-guidelines.md) | Structured logging, log levels, secrets | Filled |
| [Runtime Regression Contracts](./runtime-regression-contracts.md) | Current CLI/Tkinter PDF fallback, output ownership, completion checks, shared worker state and cold startup | Verified 2026-12-01 |
| [OCR Engine Onboarding Spec](./ocr-engine-onboarding.md) | 新增/重构 OCR 引擎的准入条件、九大强制基础规范（`BaseCloudDocumentEngine`/闸门/排队止损/账本/Session/切块/冷却/质量门）、10 处注册清单与验收矩阵 | Added 2026-12-25 |
| [Cleanup & Deletion Policy](./cleanup-policy.md) | 「什么可以删」的三级分类与四道闸门；配套只读扫描器 `scripts/cleanup_scan.py` | Filled 2026-10-11 |

---

## Pre-Development Checklist

Before writing any code in the backend:

1. Read `CONTEXT.md` (project authority document, function-level line numbers)
2. Read relevant `.trellis/spec/` (coding guidelines and known pitfalls)
3. Use codegraph to search for existing symbols, call chains, impact analysis
4. Confirm no duplicate implementation exists
5. Read `design.md` for architecture context
6. Check `implement.md` for current phase tasks
7. For current CLI/Tkinter recognition, maintenance and output changes, read `runtime-regression-contracts.md`
8. Before deleting any file/directory, read `cleanup-policy.md` (run `scripts/cleanup_scan.py` first)

---

## Quality Check (post-implementation)

- [ ] Spec compliance verified
- [ ] All public functions have type annotations
- [ ] No secrets hardcoded (API keys via env vars only)
- [ ] ErrorInfo model used for all error propagation
- [ ] Database writes go through `_exec()` with Lock
- [ ] Artifact content stored immutably (SHA-256 hash addressed)
- [ ] Cross-layer boundaries respected (no UI→DB, no Adapter→Job state)
- [ ] Tests pass: `pytest tests/`
