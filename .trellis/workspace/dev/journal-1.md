# Journal - dev (Part 1)

> AI development session journal
> Started: 2026-07-12

---



## Session 1: 引入 TeleOCR-Parse 文档级云引擎

**Date**: 2026-12-13
**Task**: 引入 TeleOCR-Parse 文档级云引擎
**Branch**: `master`

### Summary

手动可选引擎，doc_async Pull/1 QPS/页号0基/≤10MB二分/Key只读env；三批提交 cb62fb3+60f14ca+d6c68ca，全量1358 passed；真实Key端到端待用户放TELEOCR_API_KEY后补验

### Main Changes

- Detailed change bullets were not supplied; see the summary above.

### Git Commits

| Hash | Message |
|------|---------|
| `cb62fb3` | (see git log) |

### Testing

- Validation was not recorded for this session.

### Status

[OK] **Completed**

### Next Steps

- None - task complete


## Session 2: TeleOCR 双账号 Key 池

**Date**: 2026-12-13
**Task**: TeleOCR 双账号 Key 池
**Branch**: `master`

### Summary

单Key改双账号池：TELEOCR_API_KEYS逗号分隔额度叠加约10000页，owner_key绑定Pull轮询，auth/quota按实际Key判死切换、全池耗尽才冷却，次日复活；保持1QPS串行；三处Key映射池优先。两把Key只写.env(gitignore)。全量1375 passed，本次diff无sk-明文。提交869111f+e83c37e

### Main Changes

- Detailed change bullets were not supplied; see the summary above.

### Git Commits

| Hash | Message |
|------|---------|
| `869111f` | (see git log) |

### Testing

- Validation was not recorded for this session.

### Status

[OK] **Completed**

### Next Steps

- None - task complete


## Session 3: 云端补漏假重试与降级误报收口（SoMark 1131 预算切片）

**Date**: 2026-12-29
**Task**: 云端补漏假重试与降级误报收口（SoMark 1131 预算切片）
**Branch**: `master`

### Summary

修复 SoMark 1131 盲锁午夜（改 /usage 预算预切+复查分流）、前置文档替代下逐页结构性暂缓 3 次空转（直跑 ocr_fallback_only）、兜底引擎降级误报主引擎（notify_degrade=False）、Unisound 失败文案拼 JSON；同步 spec 与坑点 94。全量 verify.ps1 VERIFY OK（1532 passed）。未 push，未动用户 model_cards.json。

### Main Changes

- Detailed change bullets were not supplied; see the summary above.

### Git Commits

| Hash | Message |
|------|---------|
| `78e63ec` | (see git log) |
| `f581c7a` | (see git log) |
| `9981ea0` | (see git log) |
| `a0ec6af` | (see git log) |
| `5b18571` | (see git log) |

### Testing

- Validation was not recorded for this session.

### Status

[OK] **Completed**

### Next Steps

- None - task complete
