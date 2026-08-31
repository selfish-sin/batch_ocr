# PRD：HunyuanOCR-1.5 本地引擎接入

日期：2026-08-31 ｜ 级别：M1 ｜ 前置：可行性已验证（docs/hyocr15_feasibility.md）

## 需求（用户原话）

「目前先替代 paddleocr 吧（把它放到他之前）」——把 HunyuanOCR-1.5 本地引擎插入逐页 fallback 链，位于 PaddleOCR 之前：

```
GLM → HunyuanOCR(本地) → PaddleOCR → RapidOCR
```

paddle 保留在链上作更深层兜底；MinerU 文档级补漏逻辑不变。

## 验收标准

1. 全新环境（无 llama-server 运行）下，GLM 熔断/失败时页级兜底自动落到 HunyuanOCR：适配器自动拉起 llama-server（首用约 12s），识别成功返回 markdown
2. llama-server 二进制/权重缺失时引擎优雅降级（available=False 不炸路由，错误带 error_type）
3. 记账：usage_calls 出现 engine=hunyuan 记录（token 数来自 llama-server usage 字段，真实值）
4. 质量门自动生效（纯文本乱码检测，路由层现有逻辑，无需改动即覆盖新引擎）
5. 圈码脚注 LaTeX 残渣（`$ {}^{①} $` / `\textcircled{1}` 等四种实测变体）归一化为 ①
6. 卡片出现在 GUI 卡片池（is_local，测试按钮显示「本地引擎」提示），config 可关（ocr.engines.hunyuan.enabled）
7. 单测覆盖：归一化、服务不可用错误路径、mock server 成功路径、装配顺序（hunyuan 在 paddle 前）
8. 真机集成验证：起 llama-server 跑一页真实书页过完整路由

## 非目标

- GUI 测试按钮的连通性探测（本地卡现有文案即可）
- DFlash 提速、并发多 slot、预热线程
- 移除 paddle（用户明确「替代」=顺位提前，paddle 保留兜底）
