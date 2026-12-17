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

import asyncio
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
    ev_time: int = 0
    bot: Any = None


@dataclass(frozen=True)
class ToolResult:
    """工具执行结果"""

    text: str
    direct: bool = True
    memory_summary: str = ""
    at_user: bool = False          # True 时在自由聊确认/发送时也会先 @ 触发该工具的发言人
    already_sent: bool = False     # True 时表示工具内部已直接发送消息（如合并转发卡片），调用方无需重发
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


async def _handle_ask_gemini(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """联络 Antigravity 里的搭档 Gemini（复用 @Kei Gemini 完整协作链路）"""
    from ..agent import run_gemini_task

    task = str(args.get("task") or "").strip()
    if not task:
        return ToolResult(text="老师没有说明具体要问 Gemini 什么事。", direct=False)

    nb_logger.info(f"[tools] ask_gemini: group={ctx.group_id} task={task[:160]}")
    _, reply = await run_gemini_task(
        task,
        group_id=ctx.group_id,
        sender_name=ctx.sender_name,
        ev_time=ctx.ev_time,
        bot=ctx.bot,
        log_user_msg=False,
    )
    return ToolResult(
        text=reply,
        direct=True,
        memory_summary=f"[Gemini回复] {reply[:200]}",
    )


register_tool(
    ToolSpec(
        name="ask_gemini",
        description=(
            "联络运行在 Antigravity 桌面端里的技术搭档 Gemini（Kei × Gemini 专属频道），"
            "请 Gemini 协助完成深度分析、资料排查、搜索本机硬盘文件、运行脚本或本机操作。"
            "仅当老师（Sensei）明确要求你去问 Gemini / 找 Gemini 帮忙 / 让 Gemini 查电脑或做某件事时调用。"
            "如果老师只是在闲聊中顺口提到 Gemini（如「昨天 Gemini 帮我修了个 bug」），绝对不要调用此工具。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "完整保留老师想交给 Gemini 处理的任务内容、文件名、路径或具体要求。",
                },
            },
            "required": ["task"],
            "additionalProperties": False,
        },
        handler=_handle_ask_gemini,
        sensei_only=True,
    )
)


async def _handle_set_reminder(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """设定一次性定时提醒（首次确认与到点提醒均 @ 发言人）"""
    from ..agent import schedule_reminder_for_user

    time_str = str(args.get("time_str") or "").strip()
    content = str(args.get("content") or "").strip()
    if not time_str or not content:
        return ToolResult(
            text="缺少提醒时间或提醒内容，请向用户确认具体时间和提醒事项。",
            direct=False,
            at_user=True,
        )

    nb_logger.info(
        f"[tools] set_reminder: group={ctx.group_id} user={ctx.user_id} "
        f"time={time_str} content={content[:80]}"
    )
    ok, result_text = await schedule_reminder_for_user(
        time_str,
        content,
        group_id=ctx.group_id,
        user_id=ctx.user_id,
    )
    if ok:
        return ToolResult(
            text=f"{result_text}（到点后会自动 @ 该用户提醒，请用 Kei 的语气简短确认已记住）",
            direct=False,
            at_user=True,
        )
    return ToolResult(
        text=f"定时提醒设定失败：{result_text}（请用 Kei 的语气告知用户需要更明确的时间格式）",
        direct=False,
        at_user=True,
    )


register_tool(
    ToolSpec(
        name="set_reminder",
        description=(
            "为当前发言人设定一个一次性定时提醒，到时间后 Kei 会自动 @ 发言人并提醒。"
            "当用户明确说「N分钟后提醒我…」「晚上8点叫我…」「明天早上9点半提醒我…」等"
            "设定一次性提醒时调用。"
            "如果是每天重复的定时公告/每日提醒，不要调用此工具；"
            "如果用户没说提醒时间，先追问时间再调用。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "time_str": {
                    "type": "string",
                    "description": (
                        "标准化时间表达式，支持：'N秒后'、'N分钟后'、'N小时后'、"
                        "'HH:MM'、'晚上8点'、'下午3点半'、'YYYY-MM-DD HH:MM'。"
                    ),
                },
                "content": {
                    "type": "string",
                    "description": "到点要提醒的具体事项内容（简洁清晰）。",
                },
            },
            "required": ["time_str", "content"],
            "additionalProperties": False,
        },
        handler=_handle_set_reminder,
        sensei_only=False,
    )
)


async def _handle_get_status(args: dict[str, Any], ctx: ToolContext) -> ToolResult:  # noqa: ARG001
    """复用 admin/commands.py 的系统运行状态文本（直出）"""
    from ..admin.commands import get_status_text

    return ToolResult(
        text=get_status_text(ctx.group_id).strip(),
        direct=True,
        memory_summary="[已发送系统运行状态]",
    )


register_tool(
    ToolSpec(
        name="get_status",
        description=(
            "查看 Kei 当前的内核版本、总监测目标数、本群目标数与已运行时长（等价于 @Kei status）。"
            "仅当用户明确询问系统运行状态、版本号、运行了多久或总监测数量时调用。"
        ),
        parameters={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        handler=_handle_get_status,
        sensei_only=False,
    )
)


async def _handle_get_balance(args: dict[str, Any], ctx: ToolContext) -> ToolResult:  # noqa: ARG001
    """查询当前 LLM 供应商余额或账务估算（DeepSeek 查实时余额 / Gemini 查月度估算，仅 Sensei）"""
    from config import config

    if config.is_gemini:
        from . import get_gemini_billing_summary

        summary = get_gemini_billing_summary()
        return ToolResult(
            text=(
                f"{summary}\n"
                "请用 Kei 的自然语气向老师汇报当前 Gemini API 的计费层级、今日/本月估算费用与配额查询提示，"
                "务必保留准确数字，并说明 Gemini 为月结/配额制没有预充值余额。"
            ),
            direct=False,
        )

    from ..monitor.balance import fetch_balance

    snap = await fetch_balance()
    if snap is None:
        return ToolResult(
            text="余额查询失败（可能是 API Key 未配置、当前供应商不是 DeepSeek，或网络不通）。",
            direct=False,
        )

    status_str = "正常" if snap.is_available else "额度已耗尽"
    summary = (
        f"DeepSeek 账户实时余额：当前总余额 ¥{snap.total:.2f}"
        f"（充值额度 ¥{snap.topped_up:.2f}，赠送额度 ¥{snap.granted:.2f}），"
        f"可用状态：{status_str}；提醒阈值：低余额 ¥{config.balance_low_threshold:.2f} / "
        f"严重 ¥{config.balance_critical_threshold:.2f}。"
        "请用 Kei 的自然语气向老师汇报，务必保留精确金额数字。"
    )
    return ToolResult(text=summary, direct=False)


register_tool(
    ToolSpec(
        name="get_balance",
        description=(
            "查询当前 LLM 供应商的账户余额、账单/预算与计费状态（DeepSeek 查实时余额，Gemini 查本月估算账务；"
            "等价于 @Kei balance，仅 Sensei）。"
            "仅当老师明确询问 API 余额、账单、还剩多少钱、本月花了多少或有没有欠费时调用。"
        ),
        parameters={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        handler=_handle_get_balance,
        sensei_only=True,
    )
)


async def _handle_get_llm_usage(args: dict[str, Any], ctx: ToolContext) -> ToolResult:  # noqa: ARG001
    """查询今日/昨日/累计 LLM Token 用量与估算费用（仅 Sensei，回灌由 Kei 自然汇报）"""
    from . import get_llm_usage_summary

    return ToolResult(
        text=(
            f"{get_llm_usage_summary()}\n"
            "请用 Kei 的自然语气向老师汇报上述今日/昨日/累计调用次数、token 与费用，保留准确数字。"
        ),
        direct=False,
    )


register_tool(
    ToolSpec(
        name="get_llm_usage",
        description=(
            "查询今日、昨日与累计的 LLM 调用次数、token 用量、缓存命中率与估算费用（等价于 @Kei LLM，仅 Sensei）。"
            "仅当老师明确询问今天/昨天/总共花了多少 token、调用了几次、花了多少钱时调用。"
        ),
        parameters={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        handler=_handle_get_llm_usage,
        sensei_only=True,
    )
)


MAX_PIXIV_ALL_PAGES = 5


async def _handle_list_monitors(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """直出本群监测列表：live 发普通文本，pixiv 发单层 QQ 合并转发卡片（支持全部页依次直出），绝不嵌套"""
    from nonebot.adapters.onebot.v11 import Message
    from ..admin.commands import get_list_text, send_pixiv_list_page

    kind = str(args.get("kind") or "live").strip().lower()
    if kind not in ("live", "pixiv", "all"):
        kind = "live"
    try:
        page = max(1, int(args.get("page") or 1))
    except (TypeError, ValueError):
        page = 1
    all_pages = bool(args.get("all_pages", False))

    if kind == "live":
        return ToolResult(
            text=get_list_text(ctx.group_id).strip(),
            direct=True,
            memory_summary="[已发送本群 B站/斗鱼 监测列表]",
        )

    # kind 为 pixiv 或 all：若需要依次发送合并转发卡片，直接通过 bot 发送避免二次包装
    sent_any_via_bot = False
    fallback_texts: list[str] = []

    if kind == "all":
        live_text = get_list_text(ctx.group_id).strip()
        if ctx.bot is not None:
            await ctx.bot.send_group_msg(group_id=ctx.group_id, message=Message(live_text))
            sent_any_via_bot = True
        else:
            fallback_texts.append(live_text)

    if ctx.bot is None:
        return ToolResult(
            text="\n\n".join(fallback_texts) or "当前无法获取 Pixiv 订阅卡片。",
            direct=True,
            memory_summary="[已发送本群监测列表]",
        )

    if all_pages:
        sent_fwd, body, total_pages = await send_pixiv_list_page(ctx.group_id, ctx.bot, page=1)
        if not sent_fwd:
            await ctx.bot.send_group_msg(group_id=ctx.group_id, message=Message(body))
        sent_any_via_bot = True
        if total_pages > 1:
            end_page = min(total_pages, MAX_PIXIV_ALL_PAGES)
            for p in range(2, end_page + 1):
                await asyncio.sleep(0.5)
                sf, b, _ = await send_pixiv_list_page(ctx.group_id, ctx.bot, page=p)
                if not sf:
                    await ctx.bot.send_group_msg(group_id=ctx.group_id, message=Message(b))
            if total_pages > MAX_PIXIV_ALL_PAGES:
                await ctx.bot.send_group_msg(
                    group_id=ctx.group_id,
                    message=Message(
                        f"已连续发出前 {MAX_PIXIV_ALL_PAGES} 页（共 {total_pages} 页），"
                        f"剩余页可用 @Kei pixivlist {MAX_PIXIV_ALL_PAGES + 1} 查看。"
                    ),
                )
        summary = f"[已依次发送本群 Pixiv 订阅列表全部 {min(total_pages, MAX_PIXIV_ALL_PAGES) or 1} 页]"
        if kind == "all":
            summary = f"[已发送本群 B站/斗鱼 列表及 Pixiv 全部 {min(total_pages, MAX_PIXIV_ALL_PAGES) or 1} 页]"
        return ToolResult(
            text=summary,
            direct=True,
            already_sent=sent_any_via_bot,
            memory_summary=summary,
        )

    # 单页 pixiv
    sent_fwd, body, total_pages = await send_pixiv_list_page(ctx.group_id, ctx.bot, page=page)
    if sent_fwd:
        summary = f"[已发送本群 Pixiv 订阅第 {page}/{total_pages} 页合并转发卡片]"
        if kind == "all":
            summary = f"[已发送本群 B站/斗鱼 列表及 Pixiv 第 {page}/{total_pages} 页]"
        return ToolResult(
            text=summary,
            direct=True,
            already_sent=True,
            memory_summary=summary,
        )
    if sent_any_via_bot:
        await ctx.bot.send_group_msg(group_id=ctx.group_id, message=Message(body))
        return ToolResult(
            text=body,
            direct=True,
            already_sent=True,
            memory_summary="[已发送本群监测列表]",
        )
    return ToolResult(
        text=body,
        direct=True,
        memory_summary=f"[已发送本群 Pixiv 订阅第 {page} 页]",
    )


register_tool(
    ToolSpec(
        name="list_monitors",
        description=(
            "查看本群正在监测的 B站/斗鱼 列表或 Pixiv 画师订阅列表（等价于 @Kei list 与 @Kei pixivlist）。"
            "用户问监测了哪些主播/B站/斗鱼 → kind='live'；"
            "用户问关注了哪些 Pixiv 画师 → kind='pixiv'（要求看「全部 / 全都发出来」时设 all_pages=true，"
            "要求看第 N 页时设 page=N）；"
            "用户问所有监测列表（既要直播/动态又要 Pixiv）→ kind='all'。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["live", "pixiv", "all"],
                    "description": "'live'=B站/斗鱼列表；'pixiv'=Pixiv画师列表；'all'=两者都要。",
                },
                "page": {
                    "type": "integer",
                    "description": "Pixiv 页码（从 1 开始，默认 1；all_pages=true 时忽略）。",
                },
                "all_pages": {
                    "type": "boolean",
                    "description": "用户明确要求查看「全部」Pixiv 画师时设为 true，会依次直出全部页数。",
                },
            },
            "required": ["kind"],
            "additionalProperties": False,
        },
        handler=_handle_list_monitors,
        sensei_only=False,
    )
)


async def _handle_set_daily_schedule(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """设定或关闭本群每日定时公告（公开；支持 exact 预制菜原文 / kei 每天现场组织语气双模式）"""
    from ..agent import configure_daily_schedule

    action = str(args.get("action") or "set").strip().lower()
    if action == "off":
        _, msg = configure_daily_schedule(ctx.group_id, off=True)
        return ToolResult(text=msg, direct=False)

    time_hhmm = str(args.get("time_hhmm") or "").strip()
    content = str(args.get("content") or "").strip()
    style = str(args.get("style") or "kei").strip().lower()
    if style not in ("exact", "kei"):
        style = "kei"

    nb_logger.info(
        f"[tools] set_daily_schedule: group={ctx.group_id} user={ctx.user_id} "
        f"time={time_hhmm} style={style} content={content[:80]}"
    )
    ok, msg = configure_daily_schedule(
        ctx.group_id,
        time_hhmm,
        content,
        style=style,
    )
    if ok:
        mode_hint = (
            "请用 Kei 的语气确认，并顺口点明这是「每天到点由你现场用自己的话来说」的模式。"
            if style == "kei"
            else "请用 Kei 的语气确认，并顺口点明这是「每天到点按原话一字不差发送」的模式。"
        )
        return ToolResult(text=f"{msg}\n{mode_hint}", direct=False)
    return ToolResult(text=f"每日公告设定失败：{msg}", direct=False)


register_tool(
    ToolSpec(
        name="set_daily_schedule",
        description=(
            "设定或关闭本群的「每天固定时间重复播报/每日公告」（等价于 @Kei daily）。"
            "仅当用户明确要求「每天」固定时间打招呼、发公告或提醒大家（或要求关闭每日公告）时调用；"
            "一次性提醒请用 set_reminder，不要用本工具。\n"
            "必须准确判断 style：\n"
            "- style='exact'（原封不动直发）：用户用【...】/「...」/引号给出了完整固定文案，"
            "或明确说「原封不动发 / 照这段发 / 发公告【...】」；此时 content 只填括号/引号内的纯正文（去掉外层【】）。\n"
            "- style='kei'（每天现场组织语气）：用户口语交代了一个日常打招呼或提醒意图"
            "（如「之后每天早上八点打个招呼然后提醒大家记得抽免费单抽」），没有要求逐字照搬固定文案；"
            "此时 content 填这个提醒主题，每天到点会由 Kei 用自己的语气现场发挥。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["set", "off"],
                    "description": "'set'=设定/更新每日公告；'off'=关闭本群每日公告。",
                },
                "time_hhmm": {
                    "type": "string",
                    "description": "每天触发的 24 小时制时间，如 '0800' 或 '08:00'（action='off' 时可省略）。",
                },
                "content": {
                    "type": "string",
                    "description": "style='exact' 时为去掉外层【】后的原话正文；style='kei' 时为要打招呼/提醒的主题。",
                },
                "style": {
                    "type": "string",
                    "enum": ["exact", "kei"],
                    "description": "'exact'=到点原封不动发原文；'kei'=到点由 Kei 现场用自己的语气组织。",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        handler=_handle_set_daily_schedule,
        sensei_only=False,
    )
)


async def _handle_add_monitor(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """添加本群监测目标（公开；必须明确给出数字 UID/房间号）"""
    from ..admin.commands import add_monitor_target

    platform = str(args.get("platform") or "").strip()
    target_id = str(args.get("target_id") or "").strip()
    if not platform or not target_id:
        return ToolResult(
            text="缺少平台或数字目标 ID，请让用户提供具体的平台和数字 UID/房间号。",
            direct=False,
        )

    nb_logger.info(
        f"[tools] add_monitor: group={ctx.group_id} user={ctx.user_id} "
        f"platform={platform} target_id={target_id}"
    )
    ok, msg = await add_monitor_target(ctx.group_id, platform, target_id)
    return ToolResult(text=msg, direct=False)


register_tool(
    ToolSpec(
        name="add_monitor",
        description=(
            "为本群添加一个新的 B站动态 / B站直播 / 斗鱼直播 / Pixiv 画师监测订阅（等价于 @Kei add）。"
            "严格限制：仅当用户在消息中明确给出了具体的数字 UID 或数字房间号时才调用；"
            "如果用户只说了主播/画师名字而没给数字 ID，严禁编造数字，直接反问用户要对应的 UID 或房间号。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "platform": {
                    "type": "string",
                    "enum": ["bilibili_dynamic", "bilibili_live", "douyu_live", "pixiv_illust"],
                    "description": "监测平台：B站动态/B站直播/斗鱼直播/Pixiv画师作品。",
                },
                "target_id": {
                    "type": "string",
                    "description": "用户明确给出的纯数字 UID 或房间号（绝不可编造）。",
                },
            },
            "required": ["platform", "target_id"],
            "additionalProperties": False,
        },
        handler=_handle_add_monitor,
        sensei_only=False,
    )
)


async def _handle_remember_fact(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """显式写入一条长期记忆（仅 Sensei）"""
    from . import _maybe_trigger_tidy
    from .database import save_memory

    content = str(args.get("content") or "").strip()
    if not content:
        return ToolResult(text="没有说明要记住的具体内容。", direct=False)

    try:
        imp = float(args.get("importance", 0.8))
    except (TypeError, ValueError):
        imp = 0.8
    imp = max(0.5, min(1.0, imp))

    nb_logger.info(f"[tools] remember_fact: imp={imp:.1f} content={content[:80]}")
    save_memory(content, imp)
    if ctx.bot is not None:
        try:
            await _maybe_trigger_tidy(ctx.bot)
        except Exception:
            pass

    return ToolResult(
        text=f"已将「{content}」写入长期记忆（重要度 {imp:.1f}）。请用 Kei 的自然语气简短确认记住了。",
        direct=False,
    )


register_tool(
    ToolSpec(
        name="remember_fact",
        description=(
            "显式将一条重要事实写入 Kei 的长期记忆（等价于 @Kei remember，仅 Sensei）。"
            "仅当老师明确要求你「记住这件事 / 牢牢记住 / 帮我记下来 xxx」时调用；"
            "平时普通聊天会自动后台提取记忆，绝对不要在日常闲聊中随手调用本工具。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "提炼后的清晰事实陈述（中文，不含客套话）。",
                },
                "importance": {
                    "type": "number",
                    "description": "重要度 0.5~1.0，默认 0.8；仅当老师强调「非常重要/永远记住/锁定」时才设 1.0。",
                },
            },
            "required": ["content"],
            "additionalProperties": False,
        },
        handler=_handle_remember_fact,
        sensei_only=True,
    )
)
