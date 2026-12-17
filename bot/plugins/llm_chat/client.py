"""LLM Chat 插件 — LLM API 客户端（支持 DeepSeek / Gemini）"""

import json
import time
from typing import Optional

import httpx
from nonebot import logger as nb_logger

from config import config
from utils.http import new_client

# 官方接受的等级是 low / high / max，其余写法按官方映射折算
_EFFORT_MAP = {
    "minimal": "low",
    "low": "low",
    "medium": "high",
    "high": "high",
    "xhigh": "high",
    "max": "max",
    "ultra": "max",
}


_GEMINI_EFFORT_MAP = {
    "none": "none",
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "high",
    "ultra": "high",
}


def normalize_effort(value: Optional[str]) -> str:
    """把各种推理等级写法折算成 DeepSeek 服务端认识的 low / high / max

    官方映射：minimal→low、low→low、medium→high、high→high、xhigh→high、
    max→max、ultra→max。无法识别时退回 low（**不是** high —— 默认别给她最贵的档）。
    """
    if not value:
        return "low"
    return _EFFORT_MAP.get(str(value).strip().lower(), "low")


def normalize_gemini_effort(
    model: str,
    enable_thinking: bool,
    value: Optional[str],
) -> str:
    """把思考开关与等级折算成 Gemini OpenAI 兼容层接受的 reasoning_effort

    实测与官方文档约定：
    - Gemini 2.5 支持 `"none"` 彻底关闭思考；
    - Gemini 4（如 gemini-4-hydrogen / neon / carbon）不支持 `"none"` 与 `"minimal"`
      （会返回 400 INVALID_ARGUMENT），最低档为 `"low"`，支持 `"low"` / `"medium"` / `"high"` / `"xhigh"`；
    - Gemini 3.x 默认以 `"low"` 为关闭思考时的安全最低档，确保全系不 400。
    """
    low_model = (model or "").strip().lower()
    is_g25 = low_model.startswith("gemini-2.5")
    is_g4 = low_model.startswith("gemini-4")

    if not enable_thinking:
        return "none" if is_g25 else "low"

    mapped = _GEMINI_EFFORT_MAP.get((str(value or "").strip().lower()), "low")
    if mapped == "none":
        return "none" if is_g25 else "low"
    if mapped == "minimal" and is_g4:
        return "low"
    if mapped == "xhigh" and not is_g4:
        return "high"
    return mapped


def normalize_messages_for_gemini(messages: list[dict]) -> list[dict]:
    """规整发往 Gemini OpenAI 兼容层的 messages 数组

    Gemini OpenAI 兼容层只保留**最后一条** `role="system"` 作为 `system_instruction`，
    此前所有 `role="system"`（包括 PERSONA_PROMPT 与长期记忆）会被静默丢弃！
    同时如果整个请求只有 system 消息没有 user 消息（如每日现炒公告），Gemini 会报 400。

    规整策略（仅 Gemini 生效，不改动 DeepSeek）：
    1. 将开头的连续 system 块（persona → 长期记忆 → 群环境，不含时间分隔符 `── `）
       按原顺序合并为唯一一条 `role="system"`，既保留完整人设与记忆，又维持隐式前缀缓存；
    2. 对话体内部的时间分隔符 `── ... ──` 与末尾的 `【指令】...` 等后续 system 消息，
       转为 `role="user"` 保留在原时间线位置，避免覆盖顶部的 `system_instruction`；
    3. 若整个列表没有对话体（纯 system 请求），合并后以 `role="user"` 发送，防止 400。
    """
    sys_parts: list[str] = []
    body: list[dict] = []
    in_body = False

    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if not in_body and role == "system" and isinstance(content, str):
            if content.lstrip().startswith("── "):
                in_body = True
                body.append({"role": "user", "content": content})
            else:
                if content.strip():
                    sys_parts.append(content)
            continue

        in_body = True
        if role == "system":
            body.append({"role": "user", "content": content})
        else:
            body.append(msg)

    if sys_parts and not body:
        return [{"role": "user", "content": "\n\n".join(sys_parts)}]
    if sys_parts:
        return [{"role": "system", "content": "\n\n".join(sys_parts)}] + body
    return body


class LLMClient:
    """多供应商 LLM API 封装"""

    def __init__(self):
        self.reload_from_config()

    def reload_from_config(self):
        """从 config 同步当前激活供应商连接参数"""
        self._api_key: Optional[str] = config.llm_api_key or None
        self._model: str = config.llm_model
        self._base_url: str = config.llm_base_url
        self._is_gemini: bool = config.is_gemini
        self._proxy: Optional[str] = (config.llm_proxy or None) if self._is_gemini else None

    @property
    def available(self) -> bool:
        return bool(self._api_key)

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

    @staticmethod
    def _record_usage(model: str,
                      prompt_tokens: int,
                      completion_tokens: int,
                      cache_hit_tokens: int = 0,
                      cache_miss_tokens: int = 0):
        """记录 token 用量到数据库（缓存字段缺失时按 0 记）"""
        from .database import log_token_usage
        log_token_usage(
            model, prompt_tokens, completion_tokens,
            cache_hit_tokens=cache_hit_tokens,
            cache_miss_tokens=cache_miss_tokens,
        )

    def _build_payload(
        self,
        messages: list[dict],
        temperature: float,
        max_tokens: int,
        tools: Optional[list[dict]],
        enable_thinking: bool,
        effort: str,
        tool_choice: Optional[str] = None,
    ) -> dict:
        """组装请求体（单独抽出来是为了能脱离网络单测）

        thinking 的开关方式：
        - DeepSeek：开时发 `reasoning_effort`（low/high/max），关时发 `thinking: disabled`；
        - Gemini OpenAI 兼容层：统一走 `reasoning_effort`（不发 DeepSeek 专用的 `thinking` 字段）；
          关闭时 Gemini 2.5 发 `none`，Gemini 3/4 发 `minimal`。
        """
        effective_max_tokens = max_tokens
        if self._is_gemini:
            gemini_effort = normalize_gemini_effort(
                self._model, enable_thinking, effort
            )
            # Gemini 3/4 即使在 low 档也会产出 100~600+ 思考 token（计入 max_tokens），
            # 尤其在带完整人设+记忆的 ~5000 prompt 下容易吃满 512 导致正文为空；
            # 统一抬高下限到 1024（上限不额外计费），彻底避免短任务与中转润色截断。
            if gemini_effort != "none" and effective_max_tokens < 1024:
                effective_max_tokens = 1024

        req_messages = normalize_messages_for_gemini(messages) if self._is_gemini else messages
        payload: dict = {
            "model": self._model,
            "messages": req_messages,
            "temperature": temperature,
            "stream": False,
            "max_tokens": effective_max_tokens,
        }
        if self._is_gemini:
            payload["reasoning_effort"] = gemini_effort
        else:
            if enable_thinking:
                payload["reasoning_effort"] = effort
            else:
                payload["thinking"] = {"type": "disabled"}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice or "auto"
        return payload

    async def chat(
        self,
        messages: list[dict],
        temperature: float = None,
        max_tokens: int = 512,
        tools: Optional[list[dict]] = None,
        enable_thinking: Optional[bool] = None,
        thinking_effort: Optional[str] = None,
        tool_choice: Optional[str] = None,
    ) -> dict:
        """发送聊天请求

        `enable_thinking` / `thinking_effort` 传 None 时取 config 里的全局设置
        （`LLM_ENABLE_THINKING` / `LLM_THINKING_EFFORT`），所以对话主路径不必逐处传参。

        ⚠️ 开启 thinking 后 DeepSeek 会忽略 `temperature`，且 DeepSeek / Gemini 的
        思考 token 均计入 `max_tokens`，额度太小会导致 content 为空。
        """
        if temperature is None:
            temperature = config.chat_temperature
        if enable_thinking is None:
            enable_thinking = config.llm_enable_thinking
        raw_effort = thinking_effort if thinking_effort is not None else config.llm_thinking_effort
        effort = raw_effort if self._is_gemini else normalize_effort(raw_effort)
        if not self.available:
            return {"content": "", "error": "API Key 未配置", "usage": {"prompt_tokens": 0, "completion_tokens": 0}}

        payload = self._build_payload(
            messages, temperature, max_tokens, tools, enable_thinking, effort,
            tool_choice=tool_choice,
        )

        start = time.monotonic()
        try:
            async with new_client(proxy=self._proxy, timeout=45) as client:
                resp = await client.post(
                    f"{self._base_url}/chat/completions",
                    headers=self._headers(),
                    json=payload,
                )
                resp.raise_for_status()
                data = resp.json()
        except httpx.HTTPStatusError as e:
            status = e.response.status_code if e.response is not None else 0
            body = ""
            if e.response is not None:
                try:
                    body = e.response.text[:500]
                except Exception:
                    pass
            if status == 429:
                err_msg = "HTTP 429 触发接口限流（RPM/RPD 或配额不足）" + (f" | 响应: {body}" if body else "")
                nb_logger.warning(f"LLM API 触发限流 [{self._model}]: {err_msg}")
            elif status == 402:
                err_msg = "HTTP 402 预充值余额不足（Payment Required）" + (f" | 响应: {body}" if body else "")
                nb_logger.error(f"LLM API 余额耗尽 [{self._model}]: {err_msg}")
            else:
                err_msg = f"{e}" + (f" | 响应: {body}" if body else "")
                nb_logger.error(f"LLM API 请求失败 [{self._model}]: {err_msg}")
            return {"content": "", "error": err_msg, "usage": {"prompt_tokens": 0, "completion_tokens": 0}}
        except httpx.HTTPError as e:
            err_msg = str(e)
            if hasattr(e, "response") and e.response is not None:
                try:
                    err_msg = f"{e} | 响应: {e.response.text[:500]}"
                except Exception:
                    pass
            nb_logger.error(f"LLM API 请求失败 [{self._model}]: {err_msg}")
            return {"content": "", "error": err_msg, "usage": {"prompt_tokens": 0, "completion_tokens": 0}}
        except Exception as e:
            nb_logger.error(f"LLM API 未知错误 [{self._model}]: {e}")
            return {"content": "", "error": str(e), "usage": {"prompt_tokens": 0, "completion_tokens": 0}}

        elapsed = time.monotonic() - start
        choice = data.get("choices", [{}])[0]
        message = choice.get("message", {})
        finish_reason = choice.get("finish_reason") or ""
        usage = data.get("usage", {})

        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        total_tokens = int(usage.get("total_tokens") or 0)
        # Gemini OpenAI 兼容层的 completion_tokens 只含可见正文，思考 token 仅计入 total_tokens，
        # 但官方计费按输出价收取思考 token；并入 billed_completion_tokens 保证用量与账单真实准确。
        thinking_tokens = 0
        if self._is_gemini and total_tokens > prompt_tokens + completion_tokens:
            thinking_tokens = total_tokens - prompt_tokens - completion_tokens
        billed_completion_tokens = completion_tokens + thinking_tokens
        # DeepSeek 前缀缓存：顶层 prompt_cache_hit_tokens / prompt_cache_miss_tokens；
        # Gemini OpenAI 兼容层隐式缓存：prompt_tokens_details.cached_tokens。
        raw_hit = usage.get("prompt_cache_hit_tokens")
        raw_miss = usage.get("prompt_cache_miss_tokens")
        if raw_hit is None and raw_miss is None:
            details = usage.get("prompt_tokens_details")
            cached = details.get("cached_tokens") if isinstance(details, dict) else None
            if cached is not None:
                cache_hit_tokens = int(cached or 0)
                cache_miss_tokens = max(0, int(prompt_tokens or 0) - cache_hit_tokens)
            else:
                cache_hit_tokens = 0
                cache_miss_tokens = 0
        else:
            cache_hit_tokens = int(raw_hit or 0)
            cache_miss_tokens = int(raw_miss or 0)

        # 思考内容走独立的 reasoning_content 字段（不计入 content）。
        # 区分两种「有思考但正文为空」：
        # 1. finish_reason == "length"：思考真的吃光了 max_tokens；
        # 2. 非 length（deepseek-flash 偶发在思考结束后返回空正文）：
        #    记下本次用量后，自动用 enable_thinking=False 重试一次兜底。
        reasoning = message.get("reasoning_content") or ""
        content = message.get("content") or ""
        tool_calls = message.get("tool_calls")
        if reasoning:
            nb_logger.info(f"LLM 思考内容 {len(reasoning)} 字符（不计入 content）")

        should_retry_no_thinking = False
        should_retry_gemini_low = False
        effective_gemini_effort = (
            payload.get("reasoning_effort") if self._is_gemini else None
        )
        if (reasoning or thinking_tokens > 0) and not content.strip() and not tool_calls:
            if self._is_gemini and finish_reason == "length":
                if effective_gemini_effort not in (None, "none", "low"):
                    should_retry_gemini_low = True
                    nb_logger.warning(
                        f"LLM 只输出了思考、正文为空（Gemini 思考 {thinking_tokens} tokens 吃光了 "
                        f"max_tokens={payload['max_tokens']}，effort={effective_gemini_effort}），"
                        f"自动降档到 low 重试一次"
                    )
                else:
                    nb_logger.warning(
                        f"LLM 只输出了思考、正文为空（Gemini 思考 {thinking_tokens} tokens 吃光了 "
                        f"max_tokens={payload['max_tokens']}，effort={effective_gemini_effort}）。"
                        f"请调大 max_tokens"
                    )
            elif finish_reason == "length":
                nb_logger.warning(
                    f"LLM 只输出了思考、正文为空：思考 {len(reasoning)} 字符吃光了 "
                    f"max_tokens={max_tokens}（finish_reason=length）。"
                    f"请调大 max_tokens，或设 LLM_ENABLE_THINKING=false"
                )
            elif enable_thinking and not self._is_gemini:
                should_retry_no_thinking = True
                nb_logger.warning(
                    f"LLM 只输出了思考、正文为空（思考 {len(reasoning)} 字符，"
                    f"completion={completion_tokens}/{max_tokens}，"
                    f"finish_reason={finish_reason or 'unknown'}），"
                    f"自动关闭思考重试一次"
                )
            else:
                nb_logger.warning(
                    f"LLM 只输出了思考、正文为空（思考 {len(reasoning)} 字符 / "
                    f"{thinking_tokens} tokens，completion={completion_tokens}/{max_tokens}，"
                    f"finish_reason={finish_reason or 'unknown'}）"
                )

        comp_log = (
            f"{completion_tokens}+think={thinking_tokens}"
            if thinking_tokens > 0
            else str(completion_tokens)
        )
        nb_logger.info(
            f"LLM 请求完成 [{self._model}] "
            f"prompt={prompt_tokens} completion={comp_log} "
            f"cache={cache_hit_tokens}/{cache_miss_tokens} "
            f"finish={finish_reason or '-'} 耗时={elapsed:.1f}s"
        )

        self._record_usage(
            self._model, prompt_tokens, billed_completion_tokens,
            cache_hit_tokens, cache_miss_tokens,
        )

        if should_retry_no_thinking:
            return await self.chat(
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                tools=tools,
                enable_thinking=False,
                thinking_effort=thinking_effort,
                tool_choice=tool_choice,
            )

        if should_retry_gemini_low:
            return await self.chat(
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                tools=tools,
                enable_thinking=True,
                thinking_effort="low",
                tool_choice=tool_choice,
            )

        return {
            "content": content,
            "tool_calls": tool_calls,
            "reasoning_chars": len(reasoning),
            "finish_reason": finish_reason,
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": billed_completion_tokens,
                "visible_completion_tokens": completion_tokens,
                "thinking_tokens": thinking_tokens,
                "prompt_cache_hit_tokens": cache_hit_tokens,
                "prompt_cache_miss_tokens": cache_miss_tokens,
            },
        }


# 全局单例
llm_client = LLMClient()
