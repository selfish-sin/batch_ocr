"""T1 单测：LLMCascade 层间降级 / 网络退避 / 围栏剥离 / 反馈重问 / 全失败 / usage 记账。"""

import json
import time
import unittest

from core.generation.providers import (
    LLMLayer,
    LLMCascade,
    _reset_shared_state,
    _SHARED_LIMITERS,
    _LAYER_COOLDOWNS,
    _cooldown_key,
    _limiter_key,
    _mark_layer_cooldown,
    classify_llm_error,
    load_struct_layers,
    parse_json_loose,
)

# 测试层统一超高速率，避免 RateLimiter 真睡眠拖慢单测
LAYER_KW = {"qpm": 1_000_000, "max_concurrent": 4}


def layer(n=1, **kw):
    d = {"base_url": f"https://layer{n}.test/v1", "api_key": f"k{n}", "model": f"m{n}"}
    d.update(LAYER_KW)
    d.update(kw)
    return LLMLayer(**d)


class FakeResp:
    def __init__(self, status_code=200, json_data=None, text=""):
        self.status_code = status_code
        self._json = json_data
        self.text = text or (json.dumps(json_data, ensure_ascii=False) if json_data is not None else "")

    def json(self):
        if self._json is None:
            raise ValueError("no json body")
        return self._json


def ok_resp(content, usage=None):
    """OpenAI-compatible 成功响应。"""
    return FakeResp(200, {
        "choices": [{"message": {"content": content}}],
        "usage": usage or {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    })


class FakeSession:
    """按序返回预设响应；Exception 则抛出。记录每次请求供断言。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, json=None, headers=None, timeout=None, proxies=None):
        self.calls.append({"url": url, "json": json, "headers": headers})
        if not self.responses:
            raise AssertionError("FakeSession 响应队列耗尽")
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class TestCascade(unittest.TestCase):
    def setUp(self):
        _reset_shared_state()

    SYS = "你是测试引擎。"
    USR = "分析这本书。"

    def test_layer_fallback(self):
        """层1 5xx → 层2 成功：层间降级，usage 记两条。"""
        s = FakeSession([FakeResp(500, text="boom"), ok_resp('{"a": 1}')])
        c = LLMCascade([layer(1), layer(2)], session=s, sleep=lambda *_: None)
        result = c.chat_json(self.SYS, self.USR, max_retries=0)
        self.assertEqual(result, {"a": 1})
        usage = c.take_usage()
        self.assertEqual(len(usage), 2)
        self.assertEqual(usage[0]["error_type"], "server_error")
        self.assertTrue(usage[1]["ok"])

    def test_shared_limiter_per_endpoint_model(self):
        """两本书同端点同模型共用限流器，不同端点互不共享。"""
        a = LLMCascade([layer(1, qpm=100, max_concurrent=2)])
        b = LLMCascade([layer(1, qpm=100, max_concurrent=2)])
        c = LLMCascade([layer(2, qpm=100, max_concurrent=2)])
        self.assertIs(a._limiters[0], b._limiters[0])
        self.assertIsNot(a._limiters[0], c._limiters[0])

    def test_shared_limiter_uses_conservative_limits(self):
        """同键配置漂移时取更保守的 QPM/并发，避免并发开大后放大限流。"""
        first = LLMCascade([layer(1, qpm=10, max_concurrent=5)])._limiters[0]
        second = LLMCascade([layer(1, qpm=60, max_concurrent=1)])._limiters[0]
        self.assertIs(second, first, "收紧限额不得替换对象，否则旧 cascade 会脱闸")
        entry = _SHARED_LIMITERS[_limiter_key(layer(1))]
        self.assertEqual((entry["qpm"], entry["max_concurrent"]), (10, 1))

    def test_auth_error_cooldown_skips_next_cascade(self):
        """鉴权错误冷却 30 分钟口径：后续同层零请求、仍发 skip 事件。"""
        s = FakeSession([FakeResp(401, text="unauthorized")])
        c = LLMCascade([layer(1)], session=s, sleep=lambda *_: None,
                       cooldown_sec=60)
        self.assertEqual(c.chat_json(self.SYS, self.USR, max_retries=0)["error_type"],
                         "auth_error")
        self.assertIn(_cooldown_key(layer(1)), _LAYER_COOLDOWNS)

        events = []
        s2 = FakeSession([ok_resp('{"a": 1}')])
        c2 = LLMCascade([layer(1)], session=s2, sleep=lambda *_: None,
                        cooldown_sec=60, on_event=events.append)
        result = c2.chat_json(self.SYS, self.USR)
        self.assertEqual(result["error_type"], "auth_error")
        self.assertEqual(s2.calls, [], "冷却期不得发请求")
        skips = [e for e in events if e.get("phase") == "skip"]
        self.assertEqual(skips[0]["reason"], "cooldown")
        self.assertGreater(skips[0]["cooldown_remaining_sec"], 0)
        self.assertEqual(c2.take_usage()[0]["error_type"], "auth_error")

    def test_cooldown_expired_recovers(self):
        _mark_layer_cooldown(_cooldown_key(layer(1)), "quota_error", -1)
        s = FakeSession([ok_resp('{"a": 1}')])
        c = LLMCascade([layer(1)], session=s, sleep=lambda *_: None, cooldown_sec=60)
        self.assertEqual(c.chat_json(self.SYS, self.USR), {"a": 1})
        self.assertEqual(len(s.calls), 1)

    def test_transient_error_does_not_cooldown(self):
        s = FakeSession([FakeResp(500, text="boom"), ok_resp('{"a": 1}')])
        c = LLMCascade([layer(1)], session=s, sleep=lambda *_: None, cooldown_sec=60)
        self.assertEqual(c.chat_json(self.SYS, self.USR), {"a": 1})
        self.assertEqual(_LAYER_COOLDOWNS, {})

    def test_network_retry_with_backoff(self):
        """网络错误层内退避重试一次后成功，sleep 收到指数退避值。"""
        import requests
        sleeps = []
        s = FakeSession([requests.ConnectionError("refused"), ok_resp('{"ok": 1}')])
        c = LLMCascade([layer(1)], session=s, sleep=sleeps.append)
        result = c.chat_json(self.SYS, self.USR, max_retries=1)
        self.assertEqual(result, {"ok": 1})
        self.assertEqual(sleeps, [1.0])  # 第一次失败退避 1s
        # 失败+成功各记一条
        self.assertEqual([u["ok"] for u in c.take_usage()], [False, True])

    def test_retry_exhausted_falls_to_next_layer(self):
        """可重试错误用尽后落到下一层。"""
        import requests
        s = FakeSession([
            requests.ConnectionError("e1"), requests.ConnectionError("e2"),
            ok_resp('{"from": "L2"}'),
        ])
        c = LLMCascade([layer(1), layer(2)], session=s, sleep=lambda *_: None)
        result = c.chat_json(self.SYS, self.USR, max_retries=1)
        self.assertEqual(result, {"from": "L2"})

    def test_timeout_hard_switches_without_retry(self):
        """单层超时不在本层重试，直接切下一层（120s 硬切，2026-12-05）。"""
        import requests
        s = FakeSession([requests.exceptions.ReadTimeout("read timed out"),
                         ok_resp('{"from": "L2"}')])
        c = LLMCascade([layer(1), layer(2)], session=s, sleep=lambda *_: None)
        result = c.chat_json(self.SYS, self.USR, max_retries=3)
        self.assertEqual(result, {"from": "L2"})
        self.assertEqual(len(s.calls), 2, "超时不允许同层重试")
        usage = c.take_usage()
        self.assertEqual(usage[0]["error_type"], "timeout")
        self.assertTrue(usage[1]["ok"])

    def test_hard_timeout_watchdog_switches_layer(self):
        """慢速吐字（read 不超时但总时长超限）也硬切：看门狗卡总时长，不是只卡读。"""
        import time as _time
        import core.generation.providers as providers

        class SlowThenOk(FakeSession):
            def post(self, url, json=None, headers=None, timeout=None, proxies=None):
                self.calls.append({"url": url})
                if len(self.calls) == 1:
                    _time.sleep(0.5)
                    return ok_resp('{"slow": 1}')
                return ok_resp('{"fast": 1}')

        old = providers._MIN_TIMEOUT_SEC
        providers._MIN_TIMEOUT_SEC = 0.2
        try:
            s = SlowThenOk([])
            c = LLMCascade([layer(1, timeout_sec=0.2), layer(2, timeout_sec=0.2)],
                           session=s, sleep=lambda *_: None)
            result = c.chat_json(self.SYS, self.USR, max_retries=0)
        finally:
            providers._MIN_TIMEOUT_SEC = old
        self.assertEqual(result, {"fast": 1})
        self.assertEqual(len(s.calls), 2)
        self.assertEqual(c.take_usage()[0]["error_type"], "timeout")

    def test_generation_budget_exhausted_before_request(self):
        """整本预算已过：零请求、发 llm_budget 事件、交上层降级。"""
        events = []
        s = FakeSession([ok_resp('{"a": 1}')])
        started = time.monotonic() - 10
        c = LLMCascade([layer(1)], session=s, sleep=lambda *_: None,
                       on_event=events.append, deadline=time.monotonic() - 1,
                       budget_limit_sec=300, budget_started=started)
        result = c.chat_json(self.SYS, self.USR)
        self.assertEqual(result["error_type"], "generation_budget_exceeded")
        self.assertEqual(s.calls, [], "预算到点后不得再发请求")
        self.assertEqual([e["event"] for e in events], ["llm_budget"])
        self.assertEqual(events[0]["phase"], "exhausted")
        self.assertEqual(events[0]["budget_sec"], 300,
                         "事件必须报整本预算，不是 cascade 创建后的剩余值")
        self.assertGreaterEqual(events[0]["elapsed_sec"], 9.9)
        self.assertEqual(c.take_usage()[0]["error_type"],
                         "generation_budget_exceeded")

    def test_generation_budget_cuts_inflight_without_next_layer(self):
        """请求在途时预算到点：结果作废，不重试也不切下一层。"""
        import core.generation.providers as providers

        class SlowThenOk(FakeSession):
            def post(self, url, json=None, headers=None, timeout=None, proxies=None):
                self.calls.append({"url": url})
                time.sleep(0.2)
                return ok_resp('{"slow": 1}')

        old = providers._MIN_TIMEOUT_SEC
        providers._MIN_TIMEOUT_SEC = 0.05
        try:
            s = SlowThenOk([])
            c = LLMCascade([layer(1, timeout_sec=1.0), layer(2, timeout_sec=1.0)],
                           session=s, sleep=lambda *_: None,
                           deadline=time.monotonic() + 0.12)
            result = c.chat_json(self.SYS, self.USR, max_retries=3)
        finally:
            providers._MIN_TIMEOUT_SEC = old
        self.assertEqual(result["error_type"], "generation_budget_exceeded")
        self.assertEqual(len(s.calls), 1, "预算到点后不得切下一层")

    def test_layer_events_expose_decisions(self):
        """逐层决策事件：开始/超时/下一层开始/成功，供前端日志展示。"""
        import requests
        events = []
        s = FakeSession([requests.exceptions.ReadTimeout("t"),
                         ok_resp('{"a": 1}')])
        c = LLMCascade([layer(1), layer(2)], session=s, sleep=lambda *_: None,
                       on_event=events.append)
        c.chat_json(self.SYS, self.USR)
        self.assertEqual([e["phase"] for e in events],
                         ["start", "timeout", "start", "ok"])
        self.assertEqual(events[0]["timeout"], 120)
        self.assertEqual(events[0]["index"], 1)
        self.assertEqual(events[1]["error_type"], "timeout")
        self.assertEqual(events[3]["index"], 2)

    def test_prefer_layer_starts_at_requested_index(self):
        """prefer_layer：从指定下标开始轮转，起始层拿到首发。

        质检门失败重试靠它换强层先上（2026-08-27）；默认 0 保持旧序。
        """
        s = FakeSession([ok_resp('{"from": "m3"}')])
        c = LLMCascade([layer(1), layer(2), layer(3)], session=s,
                       sleep=lambda *_: None)
        result = c.chat_json(self.SYS, self.USR, prefer_layer=2)
        self.assertEqual(result, {"from": "m3"})
        self.assertIn("layer3.test", s.calls[0]["url"], "首发应是第 3 层")

    def test_prefer_layer_wraps_full_cycle(self):
        """prefer_layer 全层都失败：按 [起点…末尾, 0…起点) 一圈走完再返回错误。"""
        s = FakeSession([FakeResp(400, text="no") for _ in range(4)])
        c = LLMCascade([layer(1), layer(2), layer(3)], session=s,
                       sleep=lambda *_: None)
        result = c.chat_json(self.SYS, self.USR, prefer_layer=1, max_retries=0)
        self.assertIn("error_type", result)
        urls = s.calls
        self.assertIn("layer2.test", urls[0]["url"])
        self.assertIn("layer3.test", urls[1]["url"])
        self.assertIn("layer1.test", urls[2]["url"], "超过末尾要绕回第 1 层")

    def test_json_fence_stripped(self):
        """markdown 围栏包裹的 JSON 能解析。"""
        s = FakeSession([ok_resp('```json\n{"chapters": 3}\n```')])
        c = LLMCascade([layer(1)], session=s, sleep=lambda *_: None)
        self.assertEqual(c.chat_json(self.SYS, self.USR), {"chapters": 3})

    def test_feedback_reask_once(self):
        """JSON 解析失败 + 有反馈 → 同层重问一次，反馈拼进 user。"""
        s = FakeSession([ok_resp("我觉得这本书没有目录。"), ok_resp('{"outline": []}')])
        c = LLMCascade([layer(1)], session=s, sleep=lambda *_: None)
        result = c.chat_json(self.SYS, self.USR, retry_feedback="证据含目录页但判定无章节")
        self.assertEqual(result, {"outline": []})
        self.assertEqual(len(s.calls), 2)
        second_user = s.calls[1]["json"]["messages"][1]["content"]
        self.assertIn("证据含目录页但判定无章节", second_user)
        # 第一次 user 不含反馈
        self.assertNotIn("证据含目录页", s.calls[0]["json"]["messages"][1]["content"])

    def test_feedback_reask_only_once(self):
        """重问仍解析失败 → 层失败（json_parse_error），不再三问。"""
        s = FakeSession([ok_resp("还是不想给 JSON"), ok_resp("依然不是")])
        c = LLMCascade([layer(1)], session=s, sleep=lambda *_: None)
        result = c.chat_json(self.SYS, self.USR, retry_feedback="请给 JSON")
        self.assertEqual(result["error_type"], "json_parse_error")
        self.assertEqual(len(s.calls), 2)

    def test_all_fail_returns_error_type_no_raise(self):
        """全层失败：返回 error_type 字典，不抛异常。"""
        import requests
        s = FakeSession([FakeResp(401, text="unauthorized"),
                         requests.ConnectionError("down")])
        c = LLMCascade([layer(1), layer(2)], session=s, sleep=lambda *_: None)
        result = c.chat_json(self.SYS, self.USR, max_retries=0)
        self.assertIn("error_type", result)
        self.assertEqual(result["error_type"], "network_error")  # 最后一层错误为准
        self.assertEqual(result["layer"], "m2")

    def test_missing_key_layer_skipped(self):
        """没配 api_key 的层跳过并记账 missing_api_key。"""
        s = FakeSession([ok_resp('{"x": 9}')])
        c = LLMCascade([layer(1, api_key=""), layer(2)], session=s, sleep=lambda *_: None)
        self.assertEqual(c.chat_json(self.SYS, self.USR), {"x": 9})
        usage = c.take_usage()
        self.assertEqual(usage[0]["error_type"], "missing_api_key")
        self.assertTrue(usage[1]["ok"])

    def test_usage_take_drains(self):
        """take_usage 取出后清空。"""
        s = FakeSession([ok_resp('{"a": 1}')])
        c = LLMCascade([layer(1)], session=s, sleep=lambda *_: None)
        c.chat_json(self.SYS, self.USR)
        usage = c.take_usage()
        self.assertEqual(len(usage), 1)
        self.assertEqual(usage[0]["model"], "m1")
        self.assertEqual(usage[0]["attempt"], 1)
        self.assertEqual(usage[0]["prompt_tokens"], 10)
        self.assertEqual(c.take_usage(), [])

    def test_url_building(self):
        """base_url 给 /v1 根自动补 /chat/completions，不重复拼接。"""
        s = FakeSession([ok_resp('{"a": 1}')])
        c = LLMCascade([layer(1)], session=s, sleep=lambda *_: None)
        c.chat_json(self.SYS, self.USR)
        self.assertTrue(s.calls[0]["url"].endswith("/chat/completions"))
        self.assertEqual(s.calls[0]["url"].count("/chat/completions"), 1)
        # Authorization 头不落日志（这里只验证存在，不打印值）
        self.assertTrue(s.calls[0]["headers"]["Authorization"].startswith("Bearer "))


class TestParseJsonLoose(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(parse_json_loose('{"a": 1}'), {"a": 1})

    def test_fenced(self):
        self.assertEqual(parse_json_loose('```json\n{"a": 1}\n```'), {"a": 1})

    def test_prose_around(self):
        self.assertEqual(parse_json_loose('好的，结果如下：{"a": 1} 以上。'), {"a": 1})

    def test_invalid(self):
        self.assertIsNone(parse_json_loose("这不是 JSON"))
        self.assertIsNone(parse_json_loose(""))
        self.assertIsNone(parse_json_loose(None))
        self.assertIsNone(parse_json_loose("[1, 2]"))  # 非 dict 不收


class TestClassifyError(unittest.TestCase):
    def test_mapping(self):
        self.assertEqual(classify_llm_error(429, "")["error_type"], "rate_limited")
        self.assertEqual(classify_llm_error(401, "")["error_type"], "auth_error")
        self.assertEqual(classify_llm_error(404, "")["error_type"], "endpoint_error")
        self.assertEqual(classify_llm_error(503, "")["error_type"], "server_error")
        self.assertEqual(
            classify_llm_error(exception=ConnectionError("timeout"))["error_type"],
            "network_error")
        self.assertEqual(classify_llm_error(400, "余额不足")["error_type"], "quota_error")
        self.assertEqual(classify_llm_error(400, "内容敏感")["error_type"], "sensitive_content")
        self.assertEqual(
            classify_llm_error(has_api_key=False)["error_type"], "missing_api_key")

    def test_empty_403_is_not_auth_failure(self):
        """空 body 的 403 是边缘/WAF 限流，不是鉴权失败。

        2026-12-01 MinerU 事故：三把 key 各吃一次空 403 被判死，整本 182 页白跑，
        事后 key 全部有效（quota 接口 200）。
        """
        self.assertEqual(classify_llm_error(403, "")["error_type"], "rate_limited")
        self.assertEqual(classify_llm_error(403, "   ")["error_type"], "rate_limited")
        # 带错误体的 403 仍然是鉴权/权限问题
        self.assertEqual(
            classify_llm_error(403, '{"code":-1,"msg":"forbidden"}')["error_type"],
            "auth_error")

    def test_glm_prefix_compat(self):
        """glm 前缀：error_code/unknown 兜底与旧口径一致。"""
        err = classify_llm_error(500, "", code_prefix="glm")
        self.assertEqual(err["error_code"], "glm_server_error")
        self.assertEqual(
            classify_llm_error(code_prefix="glm")["error_type"], "unknown_glm_error")

    def test_glm_prefix_error_codes_preserved(self):
        """code_prefix='glm' 的错误码口径不变（历史记账行与旧日志仍按此解读）。

        GLM-OCR 适配器已于 2026-10-08 删除，但它调用过的共享分类器仍在，
        这里锁住前缀行为，避免将来改 classify_llm_error 时误伤历史数据。
        """
        self.assertEqual(
            classify_llm_error(has_api_key=False, code_prefix="glm")["error_code"],
            "glm_missing_api_key")
        self.assertEqual(
            classify_llm_error(429, "rate", code_prefix="glm")["error_type"], "rate_limited")
        self.assertEqual(
            classify_llm_error(code_prefix="glm")["error_code"], "glm_unknown_glm_error")


class TestLoadStructLayers(unittest.TestCase):
    def test_layers_from_cards(self):
        import tempfile, os
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "cards.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"struct_cards": {"layers": [
                    {"base_url": "https://a/v1", "api_key": "k1", "model": "m1", "enabled": True},
                    {"base_url": "https://b/v1", "api_key": "k2", "model": "m2", "enabled": False},
                    {"base_url": "https://c/v1", "api_key": "", "model": "m3", "enabled": True},
                ]}}, f)
            layers = load_struct_layers(p)
            self.assertEqual(len(layers), 1)  # 禁用/缺 key 的都跳过
            self.assertEqual(layers[0].model, "m1")

    def test_layer_timeout_sec_loaded(self):
        """卡片可单独放宽层级硬超时；未配置默认 120s。"""
        import tempfile, os
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "cards.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"struct_cards": {"layers": [
                    {"base_url": "https://a/v1", "api_key": "k1", "model": "m1",
                     "timeout_sec": 90},
                    {"base_url": "https://b/v1", "api_key": "k2", "model": "m2"},
                    {"base_url": "https://c/v1", "api_key": "k3", "model": "m3",
                     "timeout_sec": "bad"},
                ]}}, f)
            layers = load_struct_layers(p)
            self.assertEqual([l.timeout_sec for l in layers], [90.0, 120.0, 120.0])

    def test_missing_struct_cards_backward_compat(self):
        """旧 model_cards.json 无 struct_cards 字段不崩（C10）。"""
        import tempfile, os
        saved = {k: os.environ.pop(k, None)
                 for k in ("STRUCT_LLM_BASE_URL", "STRUCT_LLM_API_KEY", "STRUCT_LLM_MODEL")}
        try:
            with tempfile.TemporaryDirectory() as td:
                p = os.path.join(td, "cards.json")
                with open(p, "w", encoding="utf-8") as f:
                    json.dump({"slots": {"ocr": "paddleocr"}}, f)
                self.assertEqual(load_struct_layers(p), [])
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

    def test_corrupted_file_returns_empty(self):
        import tempfile, os
        saved = {k: os.environ.pop(k, None)
                 for k in ("STRUCT_LLM_BASE_URL", "STRUCT_LLM_API_KEY", "STRUCT_LLM_MODEL")}
        try:
            with tempfile.TemporaryDirectory() as td:
                p = os.path.join(td, "cards.json")
                with open(p, "w", encoding="utf-8") as f:
                    f.write("{broken json")
                self.assertEqual(load_struct_layers(p), [])
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

    def test_env_fallback(self):
        import tempfile, os
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "none.json")
            os.environ["STRUCT_LLM_BASE_URL"] = "https://env/v1"
            os.environ["STRUCT_LLM_API_KEY"] = "envkey"
            os.environ["STRUCT_LLM_MODEL"] = "envmodel"
            try:
                layers = load_struct_layers(p)
                self.assertEqual(len(layers), 1)
                self.assertEqual(layers[0].model, "envmodel")
            finally:
                for k in ("STRUCT_LLM_BASE_URL", "STRUCT_LLM_API_KEY", "STRUCT_LLM_MODEL"):
                    os.environ.pop(k, None)


if __name__ == "__main__":
    unittest.main()
