"""LLM 客户端：模型名 / 温度 / 推理等级的配置与请求体组装

这几项都能在 .env 里覆盖，而且 thinking 与 temperature **互斥**
（官方明说 thinking 模式不支持 temperature），所以用测试把它们钉住。
"""

import asyncio
import pytest

from config import config
from plugins.llm_chat import client as client_mod
from plugins.llm_chat.client import LLMClient, normalize_effort


class TestConfigDefaults:
    def test_model_is_canonical_name(self):
        """用正式名 deepseek-flash，不要依赖退役别名 deepseek-v4-flash"""
        assert config.deepseek_model == "deepseek-flash"

    def test_thinking_off_by_default(self):
        """校验的是**代码默认值**，不是当前生效值 —— .env 会覆盖它"""
        assert type(config).model_fields["llm_enable_thinking"].default is False

    def test_default_effort_is_low(self):
        """同上：环境变量配置成 high 也不该让这条测试失败"""
        assert type(config).model_fields["llm_thinking_effort"].default == "low"

    def test_chat_max_tokens_default(self):
        """聊天输出预算默认 512；开 thinking 时要在 .env 调大（思考 token 也占这份额度）"""
        assert type(config).model_fields["llm_chat_max_tokens"].default == 512

    def test_temperature_default(self):
        assert config.chat_temperature == pytest.approx(0.7)

    def test_temperature_is_env_configurable(self):
        """温度必须是 Field，不能是写死的 property —— 否则 .env 覆盖不了"""
        assert "chat_temperature" in type(config).model_fields


class TestNormalizeEffort:
    @pytest.mark.parametrize("raw,expected", [
        ("minimal", "low"), ("low", "low"),
        ("medium", "high"), ("high", "high"), ("xhigh", "high"),
        ("max", "max"), ("ultra", "max"),
    ])
    def test_official_mapping(self, raw, expected):
        assert normalize_effort(raw) == expected

    def test_case_and_space_insensitive(self):
        assert normalize_effort("  HIGH  ") == "high"
        assert normalize_effort("Max") == "max"

    def test_unknown_falls_back_to_low(self):
        """无法识别时退回 low，不要默默升到最贵的 max"""
        assert normalize_effort("乱写的") == "low"

    def test_none_and_empty(self):
        assert normalize_effort(None) == "low"
        assert normalize_effort("") == "low"


class TestBuildPayload:
    def _client(self, gemini: bool = False) -> LLMClient:
        c = LLMClient()
        c._model = "deepseek-flash"
        c._is_gemini = gemini
        return c

    def test_thinking_disabled_explicitly(self):
        """关闭时必须发 thinking: disabled —— 服务端默认是开启的，
        不发这个字段等于没关掉"""
        p = self._client()._build_payload([], 0.7, 512, None, False, "low")
        assert p["thinking"] == {"type": "disabled"}
        assert "reasoning_effort" not in p

    def test_thinking_enabled_sends_effort(self):
        p = self._client()._build_payload([], 0.7, 512, None, True, "max")
        assert p["reasoning_effort"] == "max"
        assert "thinking" not in p

    def test_temperature_passed_through(self):
        p = self._client()._build_payload([], 0.55, 512, None, False, "low")
        assert p["temperature"] == 0.55

    def test_max_tokens_and_stream(self):
        p = self._client()._build_payload([], 0.7, 256, None, False, "low")
        assert p["max_tokens"] == 256
        assert p["stream"] is False

    def test_tools_attached_when_given(self):
        tools = [{"type": "function", "function": {"name": "x"}}]
        p = self._client()._build_payload([], 0.7, 512, tools, False, "low")
        assert p["tools"] == tools
        assert p["tool_choice"] == "auto"

    def test_tool_choice_override_for_relay_cache(self):
        tools = [{"type": "function", "function": {"name": "x"}}]
        p = self._client()._build_payload([], 0.7, 512, tools, False, "low", tool_choice="none")
        assert p["tools"] == tools
        assert p["tool_choice"] == "none"

    def test_gemini_uses_reasoning_effort_never_deepseek_thinking(self):
        """Gemini OpenAI 兼容层走 reasoning_effort，不发 DeepSeek 专用的 thinking 字段"""
        c4 = self._client(gemini=True)
        c4._model = "gemini-4-hydrogen"
        p_on = c4._build_payload([], 0.7, 512, None, True, "medium")
        assert "thinking" not in p_on
        assert p_on["reasoning_effort"] == "medium"
        assert p_on["max_tokens"] == 1024

        # Gemini 4 不支持 none/minimal，关闭思考时发 low，并对极小 max_tokens 抬高到 1024 防止被思考吃空
        p_off = c4._build_payload([], 0.0, 8, None, False, "high")
        assert "thinking" not in p_off
        assert p_off["reasoning_effort"] == "low"
        assert p_off["max_tokens"] == 1024

        # Gemini 2.5 支持 none 彻底关闭思考，不强制抬高 max_tokens
        c25 = self._client(gemini=True)
        c25._model = "gemini-2.5-flash"
        p25_off = c25._build_payload([], 0.0, 8, None, False, "low")
        assert "thinking" not in p25_off
        assert p25_off["reasoning_effort"] == "none"
        assert p25_off["max_tokens"] == 8

    def test_model_name_in_payload(self):
        p = self._client()._build_payload([], 0.7, 512, None, False, "low")
        assert p["model"] == "deepseek-flash"


class TestThinkingEmptyContentFallback:
    """开启 thinking 时「有思考但正文为空」的 finish_reason 分流与一次关闭思考重试"""

    @staticmethod
    def _make_fake_client(responses: list[dict], sent_payloads: list[dict]):
        class _FakeResp:
            def __init__(self, data: dict):
                self._data = data

            def raise_for_status(self):
                return None

            def json(self):
                return self._data

        class _FakeAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def post(self, url, headers=None, json=None):
                sent_payloads.append(json)
                return _FakeResp(responses[len(sent_payloads) - 1])

        return lambda **kwargs: _FakeAsyncClient()

    @staticmethod
    def _client(gemini: bool = False) -> LLMClient:
        c = LLMClient()
        c._api_key = "test-key"
        c._model = "deepseek-flash"
        c._base_url = "https://api.example.test/v1"
        c._is_gemini = gemini
        return c

    def test_retries_once_without_thinking_on_stop_empty_content(self, monkeypatch):
        """finish_reason=stop 且正文为空 → 自动关思考重试一次，并如实记录两次用量"""
        sent: list[dict] = []
        recorded: list[tuple] = []
        responses = [
            {
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"reasoning_content": "想了一堆话", "content": ""},
                }],
                "usage": {"prompt_tokens": 100, "completion_tokens": 60},
            },
            {
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": "知道啦，老师快去睡。"},
                }],
                "usage": {"prompt_tokens": 100, "completion_tokens": 15},
            },
        ]
        monkeypatch.setattr(client_mod, "new_client", self._make_fake_client(responses, sent))
        monkeypatch.setattr(LLMClient, "_record_usage", staticmethod(lambda *a, **kw: recorded.append((a, kw))))

        res = asyncio.run(self._client().chat(
            messages=[{"role": "user", "content": "晚安"}],
            max_tokens=2048,
            enable_thinking=True,
            thinking_effort="high",
        ))

        assert len(sent) == 2
        assert sent[0].get("reasoning_effort") == "high"
        assert sent[1].get("thinking") == {"type": "disabled"}
        assert "reasoning_effort" not in sent[1]
        assert res["content"] == "知道啦，老师快去睡。"
        assert res["finish_reason"] == "stop"
        assert len(recorded) == 2

    def test_retry_still_respects_pass(self, monkeypatch):
        """关思考重试后如果模型主动回 [PASS]，应原样返回而不是强行回复"""
        sent: list[dict] = []
        responses = [
            {
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"reasoning_content": "已经道过晚安了", "content": ""},
                }],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            },
            {
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": "[PASS]"},
                }],
                "usage": {"prompt_tokens": 100, "completion_tokens": 3},
            },
        ]
        monkeypatch.setattr(client_mod, "new_client", self._make_fake_client(responses, sent))
        monkeypatch.setattr(LLMClient, "_record_usage", staticmethod(lambda *a, **kw: None))

        res = asyncio.run(self._client().chat(
            messages=[{"role": "user", "content": "晚安"}],
            max_tokens=2048,
            enable_thinking=True,
        ))
        assert len(sent) == 2
        assert res["content"] == "[PASS]"

    def test_no_retry_when_finish_reason_is_length(self, monkeypatch):
        """真正吃光 max_tokens（finish_reason=length）时不重试"""
        sent: list[dict] = []
        responses = [
            {
                "choices": [{
                    "finish_reason": "length",
                    "message": {"reasoning_content": "很长的思考", "content": ""},
                }],
                "usage": {"prompt_tokens": 100, "completion_tokens": 512},
            },
        ]
        monkeypatch.setattr(client_mod, "new_client", self._make_fake_client(responses, sent))
        monkeypatch.setattr(LLMClient, "_record_usage", staticmethod(lambda *a, **kw: None))

        res = asyncio.run(self._client().chat(
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=512,
            enable_thinking=True,
        ))
        assert len(sent) == 1
        assert res["content"] == ""
        assert res["finish_reason"] == "length"

    def test_no_retry_when_tool_calls_present(self, monkeypatch):
        """工具调用时 content 本来就允许为空，不触发重试"""
        sent: list[dict] = []
        responses = [
            {
                "choices": [{
                    "finish_reason": "tool_calls",
                    "message": {
                        "reasoning_content": "需要调工具",
                        "content": "",
                        "tool_calls": [{"id": "1", "type": "function", "function": {"name": "foo", "arguments": "{}"}}],
                    },
                }],
                "usage": {"prompt_tokens": 100, "completion_tokens": 40},
            },
        ]
        monkeypatch.setattr(client_mod, "new_client", self._make_fake_client(responses, sent))
        monkeypatch.setattr(LLMClient, "_record_usage", staticmethod(lambda *a, **kw: None))

        res = asyncio.run(self._client().chat(
            messages=[{"role": "user", "content": "查一下"}],
            max_tokens=2048,
            enable_thinking=True,
        ))
        assert len(sent) == 1
        assert res["tool_calls"] is not None

    def test_no_retry_for_gemini_and_no_infinite_loop(self, monkeypatch):
        """Gemini 不走 DeepSeek 的 thinking 开关，且 DeepSeek 重试仍为空时不死循环"""
        sent_gemini: list[dict] = []
        empty_resp = [{
            "choices": [{
                "finish_reason": "stop",
                "message": {"reasoning_content": "思考", "content": ""},
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10},
        }]
        monkeypatch.setattr(client_mod, "new_client", self._make_fake_client(empty_resp, sent_gemini))
        monkeypatch.setattr(LLMClient, "_record_usage", staticmethod(lambda *a, **kw: None))

        asyncio.run(self._client(gemini=True).chat(
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=512,
            enable_thinking=True,
        ))
        assert len(sent_gemini) == 1

        sent_ds: list[dict] = []
        monkeypatch.setattr(
            client_mod, "new_client",
            self._make_fake_client([empty_resp[0], empty_resp[0]], sent_ds),
        )
        res = asyncio.run(self._client(gemini=False).chat(
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=512,
            enable_thinking=True,
        ))
        assert len(sent_ds) == 2
        assert res["content"] == ""
