# 修正云知声 OCR 模型归一与限额错误分类 - Design

## 架构

单点收敛在 `core/unisound_async_adapter.py`，GUI 与引擎构建都复用同一函数，避免"卡片写一套、API 发一套"。

数据流：`model_cards.json -> extra_engines.build -> UnisoundAsyncEngine(model) -> normalize_model() -> client.create_task()`；GUI 探针复用 `normalize_model()` 显示实际 model。错误流：`HTTP/base_resp -> _raise_for()/_classify() -> UnisoundApiError.error_type -> _mark_failure() -> available/冷却`。

### 模型归一（核心变更）

`normalize_model(model: str) -> str` 新规则：

| 输入 | 输出 | 说明 |
|---|---|---|
| `U2-OCR` / `u2-ocr` / `u2_ocr` / `u2` | `u2-ocr` | 官方异步解析 model id；`u2` 实测无权限，归入官方 id |
| `u2-flash` / `u2-med` / 其他 | 原样（只去首尾空白，不改写） | 兼容用户显式指定的模型 |
| 空 / `None` | `u2-ocr`（DEFAULT_MODEL） | 不再默认 `u2-flash` |

不删除 `u2-flash` 支持，只取消"所有别名强制改写为 u2-flash"。

### 错误分类

`_CODE_TO_TYPE` 增 `100110 -> "quota_error"`（5 小时使用上限，带重置时间，属限时配额而非鉴权失败）。`_classify` 已按 `code` 优先于 HTTP status，命中后不会再因 HTTP 403 落入 `auth_error`。`_mark_failure("quota_error")` 现有 1800s 冷却保持不变——5 小时窗口内最多每 30 分钟试一次，不会永久判死，也不必新增错误类型（避免 router 白名单/schema 连锁改动）。

## 契约

- `normalize_model(model: str) -> str`：归一后的字符串即实际发给 API 的 `model` 字段。
- `DEFAULT_MODEL = "u2-ocr"`。
- `_CODE_TO_TYPE` 是 `base_resp.status_code -> error_type` 的单一映射；新增 100110。
- 卡片 `model_id=U2-OCR` + `base_url=.../v1` → 实际请求 `POST https://maas-api.unisound.com/v1/files/parser/tasks`，body `{"model":"u2-ocr","file_id":...}`；`normalize_base_url`/`endpoint_urls` 不变。

## 数据模型

无数据库 schema / 表结构变更。无 `model_cards.json` 结构变更（卡片继续写权益名 `U2-OCR`，由代码归一）。

## 回滚形态

按逻辑单元分两次提交：① 代码 + 测试（可 `git revert` 单独回退）；② 文档口径同步。回退后行为恢复为 `u2-flash` + `100110` 误判。用户未提交的 `config.yaml`（`lane_order` 移除云知声）与 `.env` Key 全程不动。

## 协作模式

单 Agent 顺序执行，无切片、无并行子任务。

## 已核实事实（决策依据）

- `GET /v1/models` 仍只列 `u2-flash`/`u2-med`/`u2-radimed`，但该端点不是建任务权限的唯一判据：`model=u2-ocr` 建任务返回 `100002 data not found`（file_id 无效），`model=u2` 返回 `100105 no model permission`。
- 第一块真实任务（两次独立提交）`status=Success`，JSON 与 MD 均只有 78/100 页，`12–33` 整段缺失 → 本地 `pages_from_json()` 无责。
- `model=u2-flash` 建任务返回 `403 / 100110 已达到 5 小时的使用上限，23:38 重置`。
