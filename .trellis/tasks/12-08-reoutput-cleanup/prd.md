# C4 重出与存量清理

## Goal

清理 DB 存量污染、重出缺陷子集、全量复扫对比（修 F9/F10 并落地 C1-C3）。父任务：`../12-08-doc-generation-quality-hardening/`。

## Dependencies

**必须等 C1/C2/C3 全部完成并 commit 后开始。** 否则重出会用旧缺陷重新污染成品。

## Requirements

1. 备份 DB（sqlite backup API）到 `output/_custom/archive_quality_<stamp>/`。
2. 清 DB：78 页 MinerU 幻觉文本 + 110 页 JSON 元数据页，置空 `ocr_text`/`ocr_md_text`；其余页字节不变；前后对比证据。
3. `scripts/reoutput_books.py --dry-run` 出计划（书单 + 预估 LLM 调用量），**用户确认后**再 `--apply`。
4. 重出子集（用户 2026-12-08 定：修全部缺陷子集）：结构缺陷书（坏缓存 ~45 本）+ 清洗缺陷书（8 本）+ 目标书《胡塞尔著作集 第4卷》；其余书不重出。
5. 重出成品 epubcheck 全部 0 错 0 警。
6. 全量复扫 `research/audit_epub.py`，产出改前/改后对比表（空壳章、污染、残渣、creator、平铺目录）。
7. 目标书重点验收：章数合理、creator=胡塞尔、contributor=李幼蒸、无 JSON/`\u` 乱码、目录有层次。

## Acceptance Criteria

- [ ] DB 78 + 110 页清空且其余页不变；备份可恢复。
- [ ] 重出子集 epubcheck 0 错 0 警。
- [ ] 目标书：无空壳章、无 JSON/乱码、creator/contributor 正确、目录层次可用。
- [ ] 全量复扫：空壳章 ≤5 本（且可解释）、JSON 残渣 0、GroundTruth 污染 0、creator 覆盖显著提升。
- [ ] 全量 pytest 通过；commit。
