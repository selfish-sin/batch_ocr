# Design：HunyuanOCR-1.5 本地引擎

## 架构

llama.cpp `llama-server`（OpenAI 兼容 HTTP，实验已验证 b10712 cu12.4 + Q8_0）作为**常驻子进程**，
适配器走 HTTP 而非进程内 transformers（快 10 倍、无 torch 依赖、显存 ~2.1GB）。

```
OCREngineRouter.fallback_engines: glm → hunyuan → paddleocr → rapid
                                     │
                       HunyuanOCREngine (core/hunyuan_ocr_adapter.py)
                                     │ HTTP /v1/chat/completions (base64 PNG)
                       llama-server 子进程（首用自动拉起，atexit 回收）
```

## 引擎契约对齐（core/ocr_router.py 现有约定）

- `ocr_image(image) -> {text, md_raw, confidence:0.95, words:[], engine:"hunyuan"}`
  失败：`text:""` + `error` + `error_type ∈ {engine_unavailable, timeout, engine_error, empty_response}`
- `available` property：健康检查 GET /health（1.5s 超时），结果缓存 30s；
  **不**在 available 里拉起服务（避免装配/GUI 线程被 12s 启动阻塞）——拉起惰性发生在 ocr_image
- `requires_single_worker = True`（单实例串行）
- `document_level` 不设（页级引擎，可进 fallback 链）
- `engine_id = "hunyuan"`（router._infer_engine_id 的 fallback 读这个属性，无需改路由）
- `take_usage()`：与 GLM 同构，但 token 三列用 llama-server 返回的真实 usage 值
- `close()` + atexit：只杀自己拉起的进程（外部已运行的服务不动）

## 关键决策

1. **采样参数**：temperature=0（贪心，top_p/top_k 无效应）、repeat_penalty=1.08（官方口径）
2. **图像**：PNG base64 保真；llama-server 服务端自动控制视觉 token（实测全尺寸 120 DPI 页 4152 token，
   无 transformers 的 6413 token 显存溢出问题），**不做客户端预缩放**
3. **DPI 建议**：`get_recommended_dpi` 加 hunyuan → 120（与 GLM 同理由：像素∝成本，实测满分质量）
4. **圈码归一化**：适配器内 `_normalize_circled`——匹配 `$...$` 数学 span，内含 ①-⑳ 字符或
   `\textcircled{n}` / `\text{n}` 时整体替换为圈码字符（覆盖实测四种变体）；先归一化再 clean_publish_markdown
5. **代理**：session.trust_env=False（127.0.0.1 不能走系统代理）
6. **路径默认值**：D:\tmp\hyocr15\llamacpp\*（实验安装位），卡片 extra / 环境变量
   HUNYUAN_SERVER_EXE / HUNYUAN_MODEL_PATH / HUNYUAN_MMPROJ_PATH / HUNYUAN_OCR_PORT 可覆盖
7. **子进程日志**：output/logs/hunyuan_server.log（append），CREATE_NO_WINDOW 防闪窗

## 改动面

| 文件 | 改动 |
|---|---|
| core/hunyuan_ocr_adapter.py | 新增（~230 行） |
| main.py | import + hunyuan enable + engine_map 装配 + _DEFAULT_FALLBACK_ORDER 插入 + usage engine_order |
| core/ocr_router.py | get_recommended_dpi 加 hunyuan→120 |
| config.yaml | engines.hunyuan 块 + fallback_order 插入 hunyuan-ocr |
| model_cards.json | hunyuan-ocr 卡（is_local, builtin, extra 带路径） |
| tests/test_hunyuan_engine.py | 新增（归一化/错误/mock 成功/装配顺序） |

## 风险与回退

- 权重路径硬编码实验目录 → 卡片 extra 可改；权重被删则 available=False 自动跳过，链路退回 paddle
- config `ocr.engines.hunyuan.enabled: false` 一键关闭，链序即恢复原状
