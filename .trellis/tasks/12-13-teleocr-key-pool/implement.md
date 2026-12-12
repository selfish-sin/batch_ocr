# 实施计划：TeleOCR 双账号 Key 池

## 前置检查（编码前）

- [ ] 读 `prd.md`/`design.md`，模板 `core/mineru_api.py:617-743`、`:1125/:1223`。
- [ ] 工作树干净（上个任务已提交归档）；无未提交用户改动。
- [ ] 两把明文 Key 不写进任何跟踪文件；代码/测试全用假 Key。

## 有序清单

1. `core/teleocr_cloud.py` — `TeleOCRClient` 改 Key 池：
   - `__init__` 加 `api_keys: list[str] | None`，池优先级 显式 > `TELEOCR_API_KEYS` > `api_key_env`；`_key_index`/`_dead_keys`/`_key_lock`(RLock)/`_owner_keys`。
   - `api_key`/`available`/`key_fingerprint`/`_fingerprint_of`/`_rotate_key`/`_mark_key_dead`（照搬 MinerU 语义，key 指纹脱敏）。
   - `_headers(key=None)`；`submit` 取 `key=self.api_key` 贯穿 POST 并记 `_owner_keys[request_id]`；`query`/`wait_async` 用 owner key；`_parse_one` 把 used_key 带出。
2. `core/teleocr_cloud.py` — `TeleOCRParseEngine` 改：
   - `__init__` 接 `api_keys`，传给 client；`available` 同时看 `client.available`。
   - `_mark_failure(etype, key=None, key_switched=False)`：key_switched 时不设 fatal/冷却；全池耗尽才按原逻辑。
   - `recover_document_submission` 用 owner key（无则第一把 + WARN）。
   - `ocr_document` 的 `except TeleOCRError` 分支：调 `client._mark_key_dead(etype, used_key)` → 得 `key_switched` → 传 `_mark_failure`；`auth_error/quota_error` 且 key_switched 时不 break 后续块。
3. `core/extra_engines.py`：读 `TELEOCR_API_KEYS` 逗号拆分 → list，空回退 `TELEOCR_API_KEY`；传 `api_keys=pool`。
4. 三处 Key 映射改为 `("TELEOCR_API_KEYS", "TELEOCR_API_KEY")`：
   - `core/engine_lanes.py:821 _AUTO_CARD_KEY_ENV`
   - `gui.py:7700 _ENV_KEY_FOR_CARD`（并检查改 Key 时写池第一位的分支，照搬 mineru-ocr）
   - `scripts/health_report.py:668 _CARD_KEY_ENVS`
5. `tests/test_teleocr_cloud.py` 增 Key 池用例（约 8-10 个）：
   - 池优先级 explicit > `TELEOCR_API_KEYS` > 单把；逗号拆分去空去重
   - `_rotate_key` 跳过死 Key；`_mark_key_dead` 按实际 Key 判死
   - owner_key：submit A → query 用 A（即便 index 被推进）
   - 全池 quota → 引擎冷却到次日零点；一把 quota 另一把活 → available=True 且不 break 后续块
   - 指纹脱敏（不含完整 Key）；单把兼容
6. 更新受影响既有测试（如 `test_extra_engines.py`/`test_engine_lanes.py`/`test_gui_card_keys.py`/`test_health_report.py`）使覆盖池变量。
7. 由用户确认后把两把 Key 写入 `.env`：`TELEOCR_API_KEYS=<key1>,<key2>`（主会话执行，gitignore，绝不进 git）。
8. 归档阶段（Phase 3.3）同步 `CONTEXT.md`：Key 池口径 + `TELEOCR_API_KEYS` 变量 + 行数 ≤300。

## 验证命令

```bash
cd /d/projects/batch_ocr
python -m pytest tests/test_teleocr_cloud.py -q     # 既有 32 + 新增用例
python -m pytest -q                                  # 基线 1358 passed
git diff | grep -nE 'sk-[A-Za-z0-9_-]{10,}'          # 必须为空
grep -rl 'sk-' --exclude-dir=.git --exclude=.env .   # 跟踪文件扫描，必须为空
```

真实 Key 端到端（两把各跑一小份 PDF，验证额度切换）需用户提供凭据后执行，不冒充自动化验收。

## 风险文件 / 回滚点

- `core/teleocr_cloud.py`：owner_key 绑定错 → 轮询拿不到任务；单测必须锁定 submit A→query A。
- `_mark_failure` 解耦错 → 一把坏就整引擎停摆（切不了第二把）；单测锁定"一把 quota 另一把活仍 available"。
- GUI 改 Key 被池覆盖 → 界面改了不生效；对照 MinerU 的 `_set_env` join 写法。
- Key 红线：任何 `sk-` 出现在跟踪文件即回滚该改动，重新只写 `.env`。

## task.py start 前检查

- [ ] PRD 收敛、design/implement 存在
- [ ] `implement.jsonl`/`check.jsonl` 各含真实条目
- [ ] 用户审阅三件套并同意进入实现
- [ ] 无未解决阻塞问题
