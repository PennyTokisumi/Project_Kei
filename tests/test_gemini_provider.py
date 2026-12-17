"""双供应商切换（DeepSeek <-> Gemini API）回归测试

覆盖：
1. Gemini 客户端：OpenAI 兼容层 `prompt_tokens_details.cached_tokens` 解析与 HTTP 429 识别
2. 数据库按模型前缀分流统计（today / yesterday / month / total / rows）与自然月跨年边界
3. Gemini 计价：无峰谷折算、按模型内置表匹配、.env 单价覆盖、免费层 ¥0
4. 自动切换：`get_llm_usage_summary`、`get_gemini_billing_summary`、`get_balance` 工具、
   `get_status_text`、`scheduler._register_balance_job`
"""

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from config import config
from plugins.llm_chat import client as client_mod
from plugins.llm_chat.client import LLMClient, normalize_gemini_effort
from plugins.llm_chat.database import (
    _beijing_month_utc_bounds,
    get_usage_month,
    get_usage_rows,
    get_usage_today,
    get_usage_total,
    init_llm_db,
    log_token_usage,
)
from plugins.llm_chat.pricing import resolve_gemini_prices_cny, row_cost, total_cost


class TestGeminiClientFeatures:
    def test_normalize_gemini_effort(self):
        assert normalize_gemini_effort("gemini-4-hydrogen", False, "high") == "low"
        assert normalize_gemini_effort("gemini-4-hydrogen", True, "minimal") == "low"
        assert normalize_gemini_effort("gemini-2.5-flash", False, "high") == "none"
        assert normalize_gemini_effort("gemini-4-hydrogen", True, "medium") == "medium"
        assert normalize_gemini_effort("gemini-4-neon", True, "xhigh") == "xhigh"
        assert normalize_gemini_effort("gemini-3.8-flash", True, "xhigh") == "high"
        assert normalize_gemini_effort("gemini-4-hydrogen", True, "max") == "high"

    def test_reads_gemini_cached_tokens_from_prompt_tokens_details(self, monkeypatch):
        recorded: list[tuple] = []

        class _FakeResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "choices": [{"finish_reason": "stop", "message": {"content": "你好呀"}}],
                    "usage": {
                        "prompt_tokens": 2000,
                        "completion_tokens": 120,
                        "prompt_tokens_details": {"cached_tokens": 1600},
                    },
                }

        class _FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, *a, **kw):
                return _FakeResp()

        c = LLMClient()
        c._api_key = "gem-key"
        c._model = "gemini-4-hydrogen"
        c._base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
        c._is_gemini = True
        monkeypatch.setattr(client_mod, "new_client", lambda **kw: _FakeClient())
        monkeypatch.setattr(c, "_record_usage", lambda *a: recorded.append(a))

        res = asyncio.run(c.chat([{"role": "user", "content": "hi"}], enable_thinking=False))
        assert res["content"] == "你好呀"
        assert res["usage"]["prompt_cache_hit_tokens"] == 1600
        assert res["usage"]["prompt_cache_miss_tokens"] == 400
        assert recorded == [("gemini-4-hydrogen", 2000, 120, 1600, 400)]

    def test_429_rate_limit_reports_clear_error(self, monkeypatch):
        class _FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, **kw):
                req = httpx.Request("POST", url)
                resp = httpx.Response(429, text="RESOURCE_EXHAUSTED", request=req)
                raise httpx.HTTPStatusError("429 Too Many Requests", request=req, response=resp)

        c = LLMClient()
        c._api_key = "gem-key"
        c._model = "gemini-4-hydrogen"
        c._base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
        c._is_gemini = True
        monkeypatch.setattr(client_mod, "new_client", lambda **kw: _FakeClient())

        res = asyncio.run(c.chat([{"role": "user", "content": "hi"}], enable_thinking=False))
        assert res["content"] == ""
        assert "429" in res["error"]
        assert "限流" in res["error"]

    def test_402_payment_required_reports_clear_error(self, monkeypatch):
        class _FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, **kw):
                req = httpx.Request("POST", url)
                resp = httpx.Response(402, text="Payment Required", request=req)
                raise httpx.HTTPStatusError("402 Payment Required", request=req, response=resp)

        c = LLMClient()
        c._api_key = "gem-key"
        c._model = "gemini-4-hydrogen"
        c._base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
        c._is_gemini = True
        monkeypatch.setattr(client_mod, "new_client", lambda **kw: _FakeClient())

        res = asyncio.run(c.chat([{"role": "user", "content": "hi"}], enable_thinking=False))
        assert res["content"] == ""
        assert "402" in res["error"]
        assert "余额不足" in res["error"]

    def test_normalize_messages_for_gemini_merges_leading_systems_and_preserves_timeline(self):
        from plugins.llm_chat.client import normalize_messages_for_gemini

        msgs = [
            {"role": "system", "content": "PERSONA"},
            {"role": "system", "content": "LONG_TERM_MEM"},
            {"role": "system", "content": "ENV_TIME"},
            {"role": "system", "content": "── 12-17 20:00 ──"},
            {"role": "user", "content": "老师: 你好"},
            {"role": "assistant", "content": "哼，找我什么事"},
            {"role": "system", "content": "【指令】请自行决定是否回复"},
        ]
        out = normalize_messages_for_gemini(msgs)
        # 仅保留开头 1 条合并后的 system，避免 Gemini 覆盖掉人设和记忆
        assert sum(1 for m in out if m["role"] == "system") == 1
        assert out[0] == {"role": "system", "content": "PERSONA\n\nLONG_TERM_MEM\n\nENV_TIME"}
        assert out[1] == {"role": "user", "content": "── 12-17 20:00 ──"}
        assert out[2] == {"role": "user", "content": "老师: 你好"}
        assert out[3] == {"role": "assistant", "content": "哼，找我什么事"}
        assert out[4] == {"role": "user", "content": "【指令】请自行决定是否回复"}

        # 纯 system 请求（如每日现炒公告）转为单条 user，避免 Gemini 报 contents 为空 400
        only_sys = normalize_messages_for_gemini([{"role": "system", "content": "每日早安播报"}])
        assert only_sys == [{"role": "user", "content": "每日早安播报"}]

    def test_gemini_includes_hidden_thinking_tokens_in_billed_completion(self, monkeypatch):
        recorded: list[tuple] = []

        class _FakeResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "choices": [{"finish_reason": "stop", "message": {"content": "哼，辛苦了"}}],
                    "usage": {
                        "prompt_tokens": 2000,
                        "completion_tokens": 50,
                        "total_tokens": 2450,  # 含 400 个思考 token
                    },
                }

        class _FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, *a, **kw):
                return _FakeResp()

        c = LLMClient()
        c._api_key = "gem-key"
        c._model = "gemini-4-hydrogen"
        c._base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
        c._is_gemini = True
        monkeypatch.setattr(client_mod, "new_client", lambda **kw: _FakeClient())
        monkeypatch.setattr(c, "_record_usage", lambda *a: recorded.append(a))

        res = asyncio.run(c.chat([{"role": "user", "content": "hi"}], enable_thinking=True))
        assert res["usage"]["visible_completion_tokens"] == 50
        assert res["usage"]["thinking_tokens"] == 400
        assert res["usage"]["completion_tokens"] == 450
        assert recorded == [("gemini-4-hydrogen", 2000, 450, 0, 0)]

    def test_gemini_retries_once_at_low_when_thinking_exhausts_max_tokens(self, monkeypatch):
        """Gemini 在 medium/high 下思考吃光 max_tokens 吐空正文时，自动降档 low 重试一次，且 low 仍空不死循环"""
        sent: list[dict] = []
        recorded: list[tuple] = []
        responses = [
            {
                "choices": [{"finish_reason": "length", "message": {"content": ""}}],
                "usage": {"prompt_tokens": 3000, "completion_tokens": 0, "total_tokens": 5048},
            },
            {
                "choices": [{"finish_reason": "stop", "message": {"content": "降档后成功回复"}}],
                "usage": {"prompt_tokens": 3000, "completion_tokens": 20, "total_tokens": 3220},
            },
        ]

        class _FakeResp:
            def __init__(self, data):
                self._data = data

            def raise_for_status(self):
                return None

            def json(self):
                return self._data

        class _FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, headers=None, json=None):
                sent.append(json)
                return _FakeResp(responses[len(sent) - 1])

        c = LLMClient()
        c._api_key = "gem-key"
        c._model = "gemini-4-hydrogen"
        c._base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
        c._is_gemini = True
        monkeypatch.setattr(client_mod, "new_client", lambda **kw: _FakeClient())
        monkeypatch.setattr(c, "_record_usage", lambda *a: recorded.append(a))

        res = asyncio.run(
            c.chat(
                [{"role": "user", "content": "hi"}],
                max_tokens=2048,
                enable_thinking=True,
                thinking_effort="medium",
            )
        )
        assert len(sent) == 2
        assert sent[0]["reasoning_effort"] == "medium"
        assert sent[1]["reasoning_effort"] == "low"
        assert res["content"] == "降档后成功回复"
        assert recorded == [
            ("gemini-4-hydrogen", 3000, 2048, 0, 0),
            ("gemini-4-hydrogen", 3000, 220, 0, 0),
        ]

        # 若已是 low 且仍 length 空正文，不再死循环
        sent.clear()
        responses[:] = [
            {
                "choices": [{"finish_reason": "length", "message": {"content": ""}}],
                "usage": {"prompt_tokens": 3000, "completion_tokens": 0, "total_tokens": 5048},
            }
        ]
        res2 = asyncio.run(
            c.chat(
                [{"role": "user", "content": "hi"}],
                max_tokens=2048,
                enable_thinking=True,
                thinking_effort="low",
            )
        )
        assert len(sent) == 1
        assert res2["content"] == ""


class TestUsagePartitioningAndPricing:
    def test_beijing_month_bounds_december_rollover(self):
        dec = datetime(2026, 12, 17, 20, 0, tzinfo=timezone(timedelta(hours=8)))
        assert _beijing_month_utc_bounds(dec) == (
            "2026-11-30 16:00:00",
            "2026-12-31 16:00:00",
        )

    def test_usage_filters_by_model_prefix(self):
        init_llm_db()
        log_token_usage("deepseek-flash", 1000, 50, cache_hit_tokens=800, cache_miss_tokens=200)
        log_token_usage("gemini-4-hydrogen", 3000, 200, cache_hit_tokens=2400, cache_miss_tokens=600)

        ds = get_usage_today("deepseek")
        gm = get_usage_today("gemini")
        all_today = get_usage_today()

        assert ds["calls"] == 1 and ds["prompt"] == 1000
        assert gm["calls"] == 1 and gm["prompt"] == 3000 and gm["cache_hit"] == 2400
        assert all_today["calls"] == 2 and all_today["prompt"] == 4000

        assert get_usage_month("gemini")["calls"] == 1
        assert get_usage_total("deepseek")["calls"] == 1
        assert len(get_usage_rows("month", model_prefix="gemini")) == 1
        assert get_usage_rows("today", model_prefix="gemini")[0]["model"] == "gemini-4-hydrogen"

    def test_gemini_pricing_has_no_peak_offpeak_and_respects_overrides(self, monkeypatch):
        monkeypatch.setattr(config, "gemini_free_tier", False)
        monkeypatch.setattr(config, "gemini_price_prompt", 0.0)
        monkeypatch.setattr(config, "gemini_price_cache_hit", 0.0)
        monkeypatch.setattr(config, "gemini_price_completion", 0.0)

        peak = row_cost(1000, 100, 0, 1000, "2026-10-26 08:00:00", model="gemini-4-hydrogen")
        off = row_cost(1000, 100, 0, 1000, "2026-10-26 12:00:00", model="gemini-4-hydrogen")
        assert peak == pytest.approx(off)
        assert peak > 0

        # Neon 比 Hydrogen 贵 2 倍
        neon = row_cost(1000, 100, 0, 1000, "2026-10-26 08:00:00", model="gemini-4-neon")
        assert neon / peak == pytest.approx(2.0, rel=1e-6)

        # 免费层为 0
        monkeypatch.setattr(config, "gemini_free_tier", True)
        assert resolve_gemini_prices_cny("gemini-4-hydrogen") == (0.0, 0.0, 0.0)
        assert row_cost(10000, 500, 0, 10000, model="gemini-4-hydrogen") == 0.0

        # .env 单价覆盖优先生效
        monkeypatch.setattr(config, "gemini_free_tier", False)
        monkeypatch.setattr(config, "gemini_price_prompt", 10.0)
        monkeypatch.setattr(config, "gemini_price_cache_hit", 1.0)
        monkeypatch.setattr(config, "gemini_price_completion", 20.0)
        assert resolve_gemini_prices_cny("gemini-4-hydrogen") == (10.0, 1.0, 20.0)
        assert total_cost([{
            "model": "gemini-4-hydrogen",
            "prompt_tokens": 1_000_000,
            "completion_tokens": 1_000_000,
            "cache_hit_tokens": 0,
            "cache_miss_tokens": 1_000_000,
        }]) == pytest.approx(30.0)


class TestDualProviderAutoSwitch:
    def test_usage_and_balance_switch_between_deepseek_and_gemini(self, monkeypatch):
        from plugins.admin.commands import get_status_text
        from plugins.llm_chat import get_gemini_billing_summary, get_llm_usage_summary
        from plugins.llm_chat.tools import ToolContext, execute_tool_call
        from plugins.monitor import balance as bal_mod
        from plugins.monitor.database import init_db

        init_db()
        init_llm_db()
        log_token_usage("deepseek-flash", 1000, 100, cache_hit_tokens=800, cache_miss_tokens=200)
        log_token_usage("gemini-4-hydrogen", 5000, 500, cache_hit_tokens=4000, cache_miss_tokens=1000)

        # 切到 Gemini 付费层 + 参考月预算
        monkeypatch.setattr(config, "llm_provider", "gemini")
        monkeypatch.setattr(config, "gemini_model", "gemini-4-hydrogen")
        monkeypatch.setattr(config, "gemini_free_tier", False)
        monkeypatch.setattr(config, "gemini_monthly_budget", 50.0)

        usage_gem = get_llm_usage_summary()
        assert "Gemini (gemini-4-hydrogen)" in usage_gem
        assert "5,500 tokens" in usage_gem
        assert "1,100 tokens" not in usage_gem

        billing = get_gemini_billing_summary()
        assert "付费按量" in billing
        assert "参考月预算 ¥50.00" in billing
        assert "aistudio.google.com/rate-limit" in billing

        status_gem = get_status_text(10001)
        assert "对话引擎: Gemini (gemini-4-hydrogen)" in status_gem

        # get_balance 工具在 Gemini 下自动返回 Gemini 账务摘要，不打 DeepSeek 余额接口
        called_ds = False

        async def _should_not_call():
            nonlocal called_ds
            called_ds = True
            return None

        monkeypatch.setattr(bal_mod, "fetch_balance", _should_not_call)
        res_gem = asyncio.run(
            execute_tool_call(
                {"function": {"name": "get_balance", "arguments": "{}"}},
                ToolContext(group_id=10001, user_id="823262716", sender_name="老师", is_sensei=True),
            )
        )
        assert called_ds is False
        assert "Gemini (gemini-4-hydrogen)" in res_gem.text
        assert "付费按量" in res_gem.text

        # Gemini 免费层显示 免费层 ¥0
        monkeypatch.setattr(config, "gemini_free_tier", True)
        assert "免费层 ¥0" in get_llm_usage_summary()
        assert "免费层 ¥0" in get_gemini_billing_summary()

        # 切回 DeepSeek：自动恢复 DeepSeek 用量与余额查询
        monkeypatch.setattr(config, "llm_provider", "deepseek")
        monkeypatch.setattr(config, "deepseek_model", "deepseek-flash")

        usage_ds = get_llm_usage_summary()
        assert "DeepSeek (deepseek-flash)" in usage_ds
        assert "1,100 tokens" in usage_ds
        assert "5,500 tokens" not in usage_ds

        async def _fake_ds_balance():
            return bal_mod.BalanceSnapshot("CNY", 33.23, 0.0, 33.23, True)

        monkeypatch.setattr(bal_mod, "fetch_balance", _fake_ds_balance)
        res_ds = asyncio.run(
            execute_tool_call(
                {"function": {"name": "get_balance", "arguments": "{}"}},
                ToolContext(group_id=10001, user_id="823262716", sender_name="老师", is_sensei=True),
            )
        )
        assert "¥33.23" in res_ds.text

    def test_scheduler_skips_deepseek_balance_job_under_gemini(self, monkeypatch):
        from plugins.monitor import scheduler as sched_mod

        added: list[str] = []

        class _FakeSched:
            def add_job(self, *a, **kw):
                added.append(kw.get("id", ""))

        monkeypatch.setattr(sched_mod, "scheduler", _FakeSched())
        monkeypatch.setattr(config, "balance_alert_enabled", True)

        monkeypatch.setattr(config, "llm_provider", "gemini")
        sched_mod._register_balance_job()
        assert added == []

        monkeypatch.setattr(config, "llm_provider", "deepseek")
        sched_mod._register_balance_job()
        assert added == ["balance_poll"]
