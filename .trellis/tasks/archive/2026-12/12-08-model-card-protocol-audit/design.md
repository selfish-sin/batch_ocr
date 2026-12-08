# 设计：卡片接口协议单一事实源

## 1. 问题本质

现在「这张卡怎么调」这件事被拆散在四个地方，四套口径：

| 位置 | 存了什么 |
|---|---|
| `model_cards.json` | `base_url` / `model_id` / `api_key_env` / `extra.mode`（仅判分卡） |
| `core/engine_lanes.ADAPTER_CARDS` | 有没有适配器（运行期） |
| `gui._do_test_connection` | 测试按钮按卡片 id 硬编码分支 |
| 各家 adapter 内部 | 真实端点路径与动词 |

缺的是「接口协议」这一层。它不是 URL、也不是模型名，而是**调用形态**：同步 POST 一张图、OpenAI chat 多模态、还是「提交任务拿 jobId 再轮询」。

## 2. 协议枚举

```python
PROTOCOLS = ("orchestrator", "local", "doc_async", "openai_chat", "layout_parsing", "unknown")
```

| 协议 | 含义 | 现有卡 |
|---|---|---|
| `orchestrator` | 编排层，无自有端点，按书分派给池内引擎 | auto-ocr |
| `local` | 本地进程，无网络鉴权 | xiaomi-ocr / rapid-ocr |
| `doc_async` | 提交任务 → 轮询 → 下载结果 | mineru-ocr / paddleocr-vl-1.6 / somark-ocr / custom_1796122902（云知声） |
| `openai_chat` | OpenAI 兼容 `/chat/completions` 多模态 | xf-ocr / modelbest(逐页) |
| `layout_parsing` | 同步 `POST {base}/layout_parsing` 传 data URI | 历史遗留，目前无卡使用 |
| `unknown` | 判不出来 | 用户新建未声明协议的卡 |

判定顺序（`card_api_protocol(card)`，放 `core/engine_lanes.py`）：

1. `extra.api_protocol` 在 `PROTOCOLS` 内 → 直接用（用户显式声明最高优先级，但 `unknown` 除外）。
2. 卡片 id 在内置映射表 `_BUILTIN_PROTOCOLS` → 返回。
3. URL 形态推断：
   - `is_unisound_endpoint(base_url)` → `doc_async`
   - 主机 `paddleocr.aistudio-app.com` 或 `somark.cn` → `doc_async`
   - 路径以 `/chat/completions` 结尾 → `openai_chat`
4. 其余 → `unknown`。

**关键约束**：不再兜底 `layout_parsing`。旧行为正是「判不出就当 MinerU 同步接口」，才把两张异步卡打成 405/404。`unknown` 在测试按钮里直接给出可执行提示。

`extra.api_protocol` 会被写进内置卡（`model_cards.json` 补齐），让数据自解释；推断逻辑保留只为兼容用户自建卡。

## 3. 连接测试分派

`_do_test_connection` 结构改为：

```python
proto = card_api_protocol(card)
if proto == "local":        本地提示，不发请求
elif proto == "orchestrator": 列出池内各卡 + 各自协议 + 是否就绪，不发请求
elif proto == "doc_async":
    if card_id == "mineru-ocr":      _test_mineru_card(...)        # 已有
    elif card_id == "paddleocr-vl-1.6": _test_paddle_card(...)     # 新增
    elif card_id == "somark-ocr":    _test_somark_card(...)        # 新增
    else:                            _test_unisound_async_card(...) # 已有
elif proto == "openai_chat": _test_openai_vision_card(...)         # 已有
elif proto == "layout_parsing": _test_visual_card(...)             # 已有，显式声明才走
else: 提示「无法判定协议，请在卡片里指定 extra.api_protocol」
```

### 3.1 PaddleOCR-VL 探针（免费）

`GET {base}/jobs/<fake-uuid>`：

| 返回 | 判定 |
|---|---|
| 404 + `code=11001` | ✅ 鉴权通过、服务可达（jobId 不存在是预期） |
| 401 | ❌ Key 无效/过期 |
| 403 | ❌ 无权限 |
| 其他 | ⚠ 附状态码与响应体 |

优于「提交一个 1 页 PDF 再立刻放弃」：后者会真实占用额度和排队位。

### 3.2 SoMark 探针（免费 + 带额度）

`POST {api_root}/usage`，**表单** `api_key=…`（该接口不读 Bearer，实测 JSON body 报 `body.api_key: Field required`）：

| 返回 | 判定 |
|---|---|
| 200 + `code=0` | ✅ 可用，展示 `remaining_paid_pages` / `remaining_free_pages_today` |
| 200 + `code=1107` | ❌ Key 无效 |
| 422 | ⚠ 请求格式变了，提示「适配器可能需同步升级」 |

### 3.3 auto-ocr

读 `config.yaml` 的 `auto_dispatch.lane_order`，逐卡输出 `名字 · 协议 · 是否在 ADAPTER_CARDS · key_env 是否存在`，不发任何网络请求。

## 4. 判分协议自洽

判分有两个协议：`jev`（`minicpm_ocr_jev` 扩展字段）与 `generic`（提示词要求返回 `{"prob_yes":…}`）。协议属于模型能力，不属于卡片偏好。

```python
JEV_NATIVE_MODELS = frozenset({"minicpm-ocr-jev"})

def resolve_judge_mode(model: str, declared: str | None) -> tuple[str, str]:
    """返回 (生效模式, 原因)。declared 显式 generic 永远尊重。"""
    model_key = str(model or "").strip().lower()
    if declared == "generic":
        return "generic", "explicit"
    if declared == "jev" and model_key not in JEV_NATIVE_MODELS:
        return "generic", "auto_downgrade"   # 调用方据此打 WARN
    if declared == "jev":
        return "jev", "explicit"
    # 缺失
    return ("jev", "native_default") if model_key in JEV_NATIVE_MODELS else ("generic", "auto")
```

接入点：

- `judge_settings()` 用返回值填 `mode`，并附带 `mode_source`（供 GUI/日志显示，不改既有键）。
- `build_judge_client()` 在 `mode_source == "auto_downgrade"` 时 `logger.warning` 一次。
- `gui._set_card_model()`：卡片 `type == "judge"` 时写 `extra.mode`（用同一函数），并重绘；卡片行追加 `协议=generic` 小字。

为什么不在调用失败后再重试 generic：会双倍计费、掩盖配置错误，且 `invalid_response` 也可能来自真正的服务异常。

## 5. 数据修复（model_cards.json）

| 卡 | 字段 | 改前 | 改后 |
|---|---|---|---|
| jev-judge | `extra.mode` | `jev` | `generic` |
| jev-judge | `extra.api_protocol` | 无 | 不适用（judge 不走 OCR 协议） |
| page-review | `model_id` | `step-5` | `mimo-v2.6-flash` |
| page-review | `base_url` | `https://api.stepfun.com/v1` | `https://tokenrhythm.studio/v1/chat/completions` |
| page-review | `api_key_env` | `STRUCT_LLM_KEY_STEP` | `TOKENRHYTHM_API_KEY` |
| 结构层 ModelVerse | `base_url` | `…/v1/chat/completions` | **不改**（见 §6：404 是探测器拼错地址，已改用 `models_url`） |
| 视觉卡 8 张 | `extra.api_protocol` | 无 | 按 §2 表补齐 |

`api_key` 一律保持空串（红线：提交前 `git diff model_cards.json` 不得出现 `sk-…`）。

## 6. 配置自检

在 `scripts/health_report.py` 增加一组 `卡片协议自洽`（只读、零网络）：

| 检查 | FAIL 条件 |
|---|---|
| 协议可判定 | `card_api_protocol` 返回 `unknown` |
| 有适配器 | `card_has_adapter(id, card)` 为 False 且卡在池里 |
| Key 可解析 | `api_key_env` 非空但 `.env` 无该键（或值为空） |
| 判分协议自洽 | `resolve_judge_mode` 返回 `auto_downgrade` |
| 引用未失效 | 判分/复核卡的 `(base_url, model)` 不在任何启用结构层里，且不是内置卡 → WARN（step-5 孤儿就是这条） |

网络探测仍只在 `--probe` 下做；新增的 paddle/somark 免费探针挂在这里，不挂 GUI 启动路径。

## 7. 兼容与回滚

- `card_api_protocol` 对旧卡完全靠推断，行为与今天一致（除 `unknown` 不再落到 `layout_parsing`，这正是修复点）。
- `resolve_judge_mode` 对 `MiniCPM-OCR-Jev` 保持 jev，对其它模型从「静默失败」变为「自动 generic」，属修复而非破坏。
- 回滚：单 commit 回退 `gui.py` / `core/engine_lanes.py` / `core/ocr_judge.py` / `model_cards.json`；无 DB schema 变更，无迁移。

## 8. 影响面

- `core/engine_lanes.py`：新增常量与函数（不改既有 `card_has_adapter`）。
- `gui.py`：`_do_test_connection` 分派、两个新探针、`_set_card_model` 同步 mode、卡片行显示协议。
- `core/ocr_judge.py`：新增 `resolve_judge_mode`，`judge_settings`/`build_judge_client` 接入。
- `scripts/health_report.py`：新增检查组。
- `model_cards.json`：数据修复。
- 不改 `main.py` 识别链路、不改 `config.yaml`。
