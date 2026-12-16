"""LLM Chat 插件 — 自然语言工具调用注册与调度层

设计原则：
1. 原有显式指令（@Kei help / @Kei status / @Kei Gemini 等）完全保留作为快车道，
   即使 KEI OFF 也能照常使用。
2. 权限隔离在代码层硬执行：`sensei_only=True` 的工具既不会下发给非 Sensei 的请求，
   也会在 `execute_tool_call` 执行前二次校验。
3. 支持两种返回模式：
   - `direct=True`（直出型）：如 `show_help` 等已有固定排版的指令，直接发送原文，
     只需 1 次 LLM 调用，避免二次润色破坏格式或拖慢延迟。
   - `direct=False`（回灌型）：预留给后续如 `ask_gemini` / 余额 / 查询类工具，
     执行结果回灌给 LLM 用 Kei 的口吻总结回复。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from nonebot import logger as nb_logger


@dataclass(frozen=True)
class ToolContext:
    group_id: int
    user_id: int
    is_sensei: bool
    sender_name: str
    bot: Any = None


@dataclass(frozen=True)
class ToolResult:
    """工具执行结果"""

    text: str
    direct: bool = True
    memory_summary: str = ""
    handled: bool = True


ToolHandler = Callable[[dict[str, Any], ToolContext], Awaitable[ToolResult]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler
    sensei_only: bool = False

    def to_openai_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


_REGISTRY: dict[str, ToolSpec] = {}


def register_tool(spec: ToolSpec) -> None:
    """注册一个自然语言可调用工具（按名称覆盖，便于测试与扩展）"""
    _REGISTRY[spec.name] = spec


def get_openai_tools(*, is_sensei: bool) -> list[dict[str, Any]]:
    """按调用者权限生成传给 OpenAI 兼容接口的 `tools` 列表"""
    tools: list[dict[str, Any]] = []
    for spec in _REGISTRY.values():
        if spec.sensei_only and not is_sensei:
            continue
        tools.append(spec.to_openai_tool())
    return tools


async def execute_tool_call(
    tool_call: dict[str, Any],
    ctx: ToolContext,
) -> ToolResult | None:
    """解析并安全执行模型返回的单个 tool_call"""
    fn = tool_call.get("function") if isinstance(tool_call, dict) else None
    if not isinstance(fn, dict):
        return None
    name = (fn.get("name") or "").strip()
    spec = _REGISTRY.get(name)
    if spec is None:
        nb_logger.warning(f"[tools] 未知工具调用: {name!r}")
        return None

    # 二次硬权限校验（即使模型幻觉出未下发的工具名也拦截）
    if spec.sensei_only and not ctx.is_sensei:
        nb_logger.warning(
            f"[tools] 拒绝非 Sensei (QQ {ctx.user_id}) 调用受限工具: {name}"
        )
        return None

    raw_args = fn.get("arguments")
    if isinstance(raw_args, dict):
        args = raw_args
    elif isinstance(raw_args, str) and raw_args.strip():
        try:
            parsed = json.loads(raw_args)
            args = parsed if isinstance(parsed, dict) else {}
        except Exception as e:
            nb_logger.warning(f"[tools] 解析工具参数失败 ({name}): {e!r}")
            args = {}
    else:
        args = {}

    try:
        return await spec.handler(args, ctx)
    except Exception as e:
        nb_logger.opt(exception=e).error(f"[tools] 执行工具 {name} 异常")
        return None


# ══════════════════════════════════════════════════════
#  内置工具注册
# ══════════════════════════════════════════════════════

async def _handle_show_help(args: dict[str, Any], ctx: ToolContext) -> ToolResult:  # noqa: ARG001
    """复用 admin/commands.py 的公开帮助文本（与 @Kei help 同一真源）"""
    from ..admin.commands import get_help_text

    return ToolResult(
        text=get_help_text().strip(),
        direct=True,
        memory_summary="[已发送 Kei 功能与指令帮助菜单]",
    )


register_tool(
    ToolSpec(
        name="show_help",
        description=(
            "向用户发送 Kei 的完整功能与指令帮助菜单（等价于 @Kei help）。"
            "仅当用户明确询问「你能做什么 / 有哪些功能 / 指令怎么用 / 怎么添加监测或提醒」等"
            "需要查看功能列表或用法时调用。"
            "如果用户只是日常闲聊（如「你在忙什么」）、情绪互动、或提出一个具体的聊天/陪伴请求"
            "（如「能帮我个忙陪我聊会儿吗」「帮我看看这句话」），绝对不要调用此工具，直接正常回复。"
        ),
        parameters={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        handler=_handle_show_help,
        sensei_only=False,
    )
)
