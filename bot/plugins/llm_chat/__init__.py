"""LLM Chat 插件 — 入口

功能：
- KEI ON/OFF  — 每群独立开关（仅群主/管理员，默认关闭）
- LLM          — 查询今日 token 用量（仅群主/管理员）
- @Kei 聊天    — LLM 驱动的 @Kei 自然回复
- 自由聊天监听 — 启用后，无需 @Kei，AI 主动判断是否加入聊天
"""

import asyncio
from collections import OrderedDict
import random
import re
import time as _time

from nonebot import get_driver, logger as nb_logger, on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message, MessageSegment
from nonebot.rule import Rule, to_me, startswith

from config import config, SENSEI_QQ
from ..monitor.database import get_setting, set_setting

from .client import llm_client
from .database import (
    get_memory_count, get_tidyable_memories, get_usage_today,
    init_llm_db, replace_memories,
)

from .memory import memory
from .persona import PERSONA_PROMPT
from .tools import ToolContext, ToolResult, execute_tool_call, get_openai_tools
from .utils import (
    extract_text,
    extract_user_name,
    get_reply_text,
    get_forward_text,
)

driver = get_driver()

# ─── 消息去重（防止重复推送，FIFO 淘汰避免满额清零丢历史）───
_SEEN_MSG_IDS_MAX = 200
_SEEN_MSG_IDS: OrderedDict[int, None] = OrderedDict()

def _is_dup(event: GroupMessageEvent) -> bool:
    msg_id = event.message_id
    if msg_id in _SEEN_MSG_IDS:
        return True
    _SEEN_MSG_IDS[msg_id] = None
    while len(_SEEN_MSG_IDS) > _SEEN_MSG_IDS_MAX:
        _SEEN_MSG_IDS.popitem(last=False)
    return False


# ─── 消息缓冲区（P10 自由聊天批量处理）─────────────────

_buffer: dict[int, list[dict]] = {}          # group_id → [{sender_name, user_id, msg_text, ev_time}]
_buffer_first_ts: dict[int, float] = {}       # 首条消息进入时间
_buffer_tasks: dict[int, asyncio.Task] = {}
_buffer_version: dict[int, int] = {}           # 版本号，防竞态
IDLE_TIMEOUT = 5.0  # 空闲超时：最后一条消息后 5s 无新消息 → 刷新
MAX_WAIT = 10.0      # 硬上限：第一条消息进入后 10s → 强制刷新
MAX_BATCH = 10       # 数量上限：堆积 ≥ 10 条 → 立即刷新

# 多段回复：模型用 [SEP] 自己决定断开，各段之间的发送间隔
# 间隔做随机化 —— 固定 0.6 秒看起来像程序定时器，随机 0.5~1.8 秒更像真人在敲字
REPLY_SEGMENT_DELAY_MIN = 0.5
REPLY_SEGMENT_DELAY_MAX = 1.8
# 模型有时不用 [SEP]，而用空行来断句
_BLANK_LINE_RE = re.compile(r"\n\s*\n+")
# 段内残留的连续空行压成单个换行
_INNER_BLANK_RE = re.compile(r"\n\s*\n+")
# 「转写行」：`QQ123(昵称): 内容` 这种群聊记录格式。
# 模型偶尔会把用户原话连前缀一起复述一遍，那种分条不能上屏。
_TRANSCRIPT_LINE_RE = re.compile(r"^\s*QQ\d+\s*[（(][^）)]*[）)]\s*[:：]")
# 封顶 3 条：再多就变成刷屏了
MAX_REPLY_SEGMENTS = 3


def _segment_delay() -> float:
    """两段回复之间的等待时间（随机，模拟打字节奏）"""
    return random.uniform(REPLY_SEGMENT_DELAY_MIN, REPLY_SEGMENT_DELAY_MAX)


def _split_reply(reply: str) -> list[str]:
    """把模型回复拆成多条消息

    Kei **自己决定**要不要分段（提示词里没有强制），所以这里只负责：
    拆 → 去空段 → 去掉 [PASS] → 封顶 3 段。

    两种分隔方式都认（实测模型会混用）：
    1. `[SEP]` —— 提示词里教过的显式标记
    2. **空行**（连续换行）—— 模型更自然会用这个来断句，不认的话就会变成
       一条消息里夹一个大空隙，看起来像排版错误

    封顶 3 段是为了防"一句话硬切成三段"的碎片化。
    """
    if not reply:
        return []

    # 先按显式标记拆
    parts = [p.strip() for p in reply.split("[SEP]")]
    parts = [p for p in parts if p and p != "[PASS]"]

    # 只有一段时，再看模型是不是用换行断的句
    if len(parts) == 1:
        text = parts[0]
        if _BLANK_LINE_RE.search(text):
            # 空行 = 明确的分段意图，直接拆（多了靠封顶截住）
            cand = [p.strip() for p in _BLANK_LINE_RE.split(text) if p.strip()]
        else:
            # 单换行：只在 2~3 行时才拆。
            # 超过 3 行说明模型在做分行排版，强行拆会把封顶之外的段落丢掉
            lines = [p.strip() for p in text.splitlines() if p.strip()]
            cand = lines if 2 <= len(lines) <= MAX_REPLY_SEGMENTS else []
        if len(cand) >= 2:
            parts = cand

    # 段内残留的连续换行压成一个，避免单条消息里出现突兀的空行
    parts = [_INNER_BLANK_RE.sub("\n", p) for p in parts]

    # 丢掉「转写行」：模型偶尔会把用户那句连同 `QQ号(昵称): ` 前缀一起抄一遍再回答。
    # 实测 effort=high 下 9 次里出现过 1 次，上屏像是她在自言自语地复读。
    # 只匹配带 QQ 前缀的整行，不碰正常回复。
    parts = [p for p in parts if not _TRANSCRIPT_LINE_RE.match(p)]
    if not parts:
        return []

    return parts[:MAX_REPLY_SEGMENTS]


def _should_flush(gid: int) -> bool:
    """检查是否满足立即刷新条件（数量上限 / 硬上限）"""
    if gid not in _buffer or not _buffer[gid]:
        return False
    if len(_buffer[gid]) >= MAX_BATCH:
        return True
    elapsed = _time.time() - _buffer_first_ts.get(gid, _time.time())
    return elapsed >= MAX_WAIT


async def _maybe_run_tool(result: dict, ctx: ToolContext) -> tuple[dict, ToolResult] | None:
    """若模型返回 tool_calls，执行首个合法工具并返回 (tool_call, ToolResult)"""
    tool_calls = result.get("tool_calls") or []
    if not tool_calls:
        return None
    tool_call = tool_calls[0]
    tool_res = await execute_tool_call(tool_call, ctx)
    if tool_res and tool_res.handled and tool_res.text:
        fn_name = (tool_call.get("function") or {}).get("name", "?")
        nb_logger.info(
            f"[tools] 群 {ctx.group_id} 用户 {ctx.user_id} 触发工具 {fn_name}"
            f"（{'直出' if tool_res.direct else '回灌'}）"
        )
        return tool_call, tool_res
    return None


async def _relay_tool_result(
    base_msgs: list[dict],
    tool_call: dict,
    tool_res: ToolResult,
    *,
    tools: list[dict] | None = None,
    max_tokens: int = 1024,
) -> str:
    """将非直出型工具结果以标准 role=tool 消息回灌给 LLM，生成 Kei 自然口吻回复"""
    relay_msgs = list(base_msgs)
    call_id = tool_call.get("id") or "call_tool_0"
    relay_msgs.append({
        "role": "assistant",
        "content": "",
        "tool_calls": [tool_call],
    })
    relay_msgs.append({
        "role": "tool",
        "tool_call_id": call_id,
        "content": tool_res.text,
    })
    # 二次润色关闭 thinking，并透传同套 tools + tool_choice="none"：
    # 实测保留 tools 前缀可让 DeepSeek 前缀缓存从 0% 提到 91%+，同时禁止递归调工具。
    r = await llm_client.chat(
        messages=relay_msgs,
        max_tokens=max_tokens,
        tools=tools or None,
        tool_choice="none" if tools else None,
        enable_thinking=False,
    )
    return (r.get("content") or "").strip() or tool_res.text


def _build_group_msg(text: str, *, at_user_id: int | None = None) -> Message:
    """构造群消息；需要 @ 发言人时在段首拼上 MessageSegment.at"""
    if at_user_id:
        return MessageSegment.at(at_user_id) + Message(f" {text}")
    return Message(text)


async def _flush_buffer(gid: int, bot: Bot, version: int):
    """批量刷新缓冲区，发给 Kei 自行判断

    每条新消息都会由 _schedule_flush 重建本 task 并递增版本号，
    所以这里的计时起点等价于「最后一条消息到达的时刻」。
    刷新条件（任一满足）：堆积达 MAX_BATCH / 首条进入后满 MAX_WAIT /
    安静满 IDLE_TIMEOUT。
    """
    started = _time.time()

    while True:
        await asyncio.sleep(0.5)

        # 版本过期 → 退出（新版 task 已接管）
        if _buffer_version.get(gid, 0) != version:
            return

        if _should_flush(gid):
            break
        if _buffer_first_ts.get(gid) is None:
            return
        if _time.time() - started >= IDLE_TIMEOUT:
            break

    # 再次检查版本（防窄窗口竞态：version check → pop 之间新版 task 被创建）
    if _buffer_version.get(gid, 0) != version:
        return

    # 取出缓冲消息
    msgs = _buffer.pop(gid, [])
    _buffer_first_ts.pop(gid, None)
    _buffer_tasks.pop(gid, None)

    if not msgs:
        return

    # 冷却检查：冷却未到**不是丢弃**，而是等它过去再答。
    # 早期版本这里是 return，导致「连问几句只答一次」甚至彻底不理。
    remaining = memory.cooldown_remaining(gid)
    if remaining > 0:
        await asyncio.sleep(remaining)

    # 批量写入短期记忆
    for m in msgs:
        memory.add_message(gid, m["sender_name"], m["msg_text"], m["ev_time"])

    # 构建上下文（current_msg 为空串，build_context 不会添加占位条目；不传图片）
    msgs_for_llm = memory.build_context(
        gid, "", "群聊", msgs[-1]["ev_time"],
    )
    msgs_for_llm.append({
        "role": "system",
        "content": (
            "【指令】以上是最近堆积的群聊消息，请以 Kei 的身份自行决定是否回复：\n"
            f"- 对 Sensei（QQ {SENSEI_QQ}）保持高敏感：他在对你说话或分享日常时通常都会回应，"
            "只有你真的不想接或话题已结束时再 [PASS]。\n"
            "- 对其他群友默认沉默、别每句都接，仅在被提到或遇到真正感兴趣的话题"
            "（蔚蓝档案、ACG、编程、AI）且有话想说时再回。\n"
            "- 不回复只输出 [PASS]。"
            "可按需用 [SEP] 分段（最多 3 条），一句能说完就只发一条。"
        )
    })

    # 仅当本批消息全部来自 Sensei 时才下发 Sensei 专属工具（防止多人混批注入）
    all_sensei = all(str(m.get("user_id", "")) == SENSEI_QQ for m in msgs)
    tools = get_openai_tools(is_sensei=all_sensei)

    # LLM 调用
    result = await llm_client.chat(
        messages=msgs_for_llm,
        max_tokens=config.llm_chat_max_tokens,
        tools=tools or None,
    )

    tool_ctx = ToolContext(
        group_id=gid,
        user_id=int(msgs[-1].get("user_id", 0) or 0),
        is_sensei=all_sensei,
        sender_name=msgs[-1]["sender_name"],
        ev_time=msgs[-1]["ev_time"],
        bot=bot,
    )
    tool_outcome = await _maybe_run_tool(result, tool_ctx)
    if tool_outcome is not None:
        tool_call, tool_res = tool_outcome
        at_uid = tool_ctx.user_id if (tool_res.at_user and tool_ctx.user_id) else None
        if tool_res.direct:
            try:
                if not tool_res.already_sent:
                    await bot.send_group_msg(
                        group_id=gid,
                        message=_build_group_msg(tool_res.text, at_user_id=at_uid),
                    )
                memory.add_assistant_message(gid, tool_res.memory_summary or tool_res.text)
                memory.mark_spoke(gid)
            except Exception as e:
                nb_logger.warning(f"[free_chat] 群 {gid} 发送工具结果失败: {e!r}")
            return
        # 回灌型工具：二次润色成 Kei 自然口吻再发送
        relay_text = await _relay_tool_result(msgs_for_llm, tool_call, tool_res, tools=tools)
        relay_segs = _split_reply(relay_text) or [relay_text]
        for i, seg in enumerate(relay_segs):
            try:
                msg_obj = _build_group_msg(seg, at_user_id=(at_uid if i == 0 else None))
                await bot.send_group_msg(group_id=gid, message=msg_obj)
                memory.add_assistant_message(
                    gid, tool_res.memory_summary if (tool_res.memory_summary and i == len(relay_segs) - 1) else seg
                )
            except Exception as e:
                nb_logger.warning(f"[free_chat] 群 {gid} 发送工具回灌回复失败: {e!r}")
            if i < len(relay_segs) - 1:
                await asyncio.sleep(_segment_delay())
        memory.mark_spoke(gid)
        return

    reply = result.get("content", "").strip()

    segments = _split_reply(reply)
    if not segments:
        if result.get("error"):
            nb_logger.warning(f"[free_chat] 群 {gid} LLM 调用失败，跳过回复: {result['error']}")
        elif not reply:
            nb_logger.info(
                f"[free_chat] 群 {gid} 模型返回空正文"
                f"（finish={result.get('finish_reason') or '-'}），跳过回复"
            )
        elif reply == "[PASS]" or "[PASS]" in reply:
            nb_logger.info(f"[free_chat] 群 {gid} Kei 选择沉默 ([PASS])")
        else:
            nb_logger.info(f"[free_chat] 群 {gid} 回复被分段过滤清空: {reply[:40]!r}")
        return

    from .remember import extract_and_save
    for i, seg in enumerate(segments):
        try:
            await bot.send_group_msg(group_id=gid, message=Message(seg))
            memory.add_assistant_message(gid, seg)
        except Exception as e:
            nb_logger.warning(f"[free_chat] 群 {gid} 发送回复失败: {e!r}")
        if i < len(segments) - 1:
            await asyncio.sleep(_segment_delay())

    memory.mark_spoke(gid)

    # 提取记忆（用最后一段作为代表性回复）
    try:
        await extract_and_save(msgs[-1]["sender_name"], "批量消息", segments[-1])
    except Exception:
        pass

    await _maybe_trigger_tidy(bot)


def _log_flush_task_error(task: asyncio.Task, gid: int) -> None:
    """捕获后台缓冲刷新任务的未处理异常，避免静默吞错"""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        nb_logger.opt(exception=exc).error(f"[free_chat] 群 {gid} 缓冲刷新任务异常")


async def _schedule_flush(gid: int, bot: Bot):
    """调度缓冲区刷新：取消旧的定时器，启动新的"""
    if gid not in _buffer_first_ts:
        _buffer_first_ts[gid] = _time.time()

    # 递增版本号，旧 task 检测到版本不匹配会自动退出
    _buffer_version[gid] = _buffer_version.get(gid, 0) + 1
    version = _buffer_version[gid]

    # 取消旧 task（加速清理）
    old = _buffer_tasks.get(gid)
    if old and not old.done():
        old.cancel()
    task = asyncio.create_task(_flush_buffer(gid, bot, version))
    task.add_done_callback(lambda t, g=gid: _log_flush_task_error(t, g))
    _buffer_tasks[gid] = task


# ─── 自动记忆整理 ─────────────────────────────────────

_last_tidy_time: float = 0
_tidy_lock = asyncio.Lock()
TIDY_COOLDOWN = 3600   # 两次整理至少间隔 1 小时
TIDY_THRESHOLD = 50     # 记忆数超过此值触发整理

SENSEI_ONLY_MSG = "\nもう！这个是只有时老师才可以用的！"

TIDY_DONE_MSG = (
    "休息が大事、という言葉が少し分かってきたかも……\n"
    "休息很重要，这话我好像有点明白了……"
)


async def _auto_tidy_memories(bot: Bot):
    """自动整理长期记忆：LLM 去重/合并/调权重，保护 imp=1.0"""
    async with _tidy_lock:
        global _last_tidy_time
        if _time.time() - _last_tidy_time < TIDY_COOLDOWN:
            return
        if get_memory_count() <= TIDY_THRESHOLD:
            return
        _last_tidy_time = _time.time()

    mems = get_tidyable_memories()
    if not mems:
        return

    mem_text = "\n".join(
        f"· {m['content']} （重要性: {m['importance']:.1f}）" for m in mems
    )
    prompt = (
        "你是 Kei，正在整理自己的长期记忆。以下是当前所有可调整的记忆（重要性 < 1.0）：\n\n"
        f"{mem_text}\n\n"
        "请整理：\n"
        "- 合并高度重复的内容为一条\n"
        "- 删除过时、矛盾、无意义的条目\n"
        "- 调整重要性（范围 0.4-0.9），越重要越高\n"
        "- 重要性 = 1.0 的条目已锁定保留，不需要你处理\n"
        "- 尽量保持原有信息不丢失\n\n"
        "输出格式（每行一条，不要编号）：\n"
        "内容 | 重要性\n\n"
        "示例：\n"
        "Sensei喜欢喝冰可乐 | 0.6\n"
        "爱丽丝是Kei的好朋友 | 0.9\n\n"
        "只输出整理后的内容，不要其他说明。"
    )

    result = await llm_client.chat(
        messages=[{"role": "user", "content": prompt}],
        temperature=0.3, max_tokens=2048, enable_thinking=True,
        # 整理是内部杂务，不该跟着聊天的 effort 一起烧钱
        thinking_effort="low",
    )
    reply = result.get("content", "").strip()
    if not reply:
        return

    new_mems: list[tuple[str, float]] = []
    for line in reply.split("\n"):
        line = line.strip()
        if not line or "|" not in line:
            continue
        parts = line.rsplit("|", 1)
        if len(parts) != 2:
            continue
        content = parts[0].strip()
        try:
            imp = float(parts[1].strip())
        except ValueError:
            continue
        imp = max(0.4, min(0.9, imp))
        if content and len(content) > 2:
            new_mems.append((content, imp))

    if not new_mems:
        return

    replace_memories(new_mems)

    # 通知所有启用 LLM 的群
    from ..monitor.database import list_targets
    targets = list_targets()
    notified: set[int] = set()
    for t in targets:
        gid = t["group_id"]
        if gid in notified:
            continue
        if get_setting(f"llm_enabled_{gid}", "0") == "1":
            try:
                await bot.send_group_msg(group_id=gid, message=Message(TIDY_DONE_MSG))
                notified.add(gid)
            except Exception:
                pass


async def _maybe_trigger_tidy(bot: Bot):
    """检查是否需要触发记忆整理（非阻塞）"""
    if _time.time() - _last_tidy_time < TIDY_COOLDOWN:
        return
    if get_memory_count() <= TIDY_THRESHOLD:
        return
    asyncio.create_task(_auto_tidy_memories(bot))


# ══════════════════════════════════════════════════════
#  命令规则（按优先级排列）
# ══════════════════════════════════════════════════════

# ─── P4：Sensei 专用指令 ─────────────────────────────

kei_enable_cmd  = on_message(rule=to_me() & startswith("KEI"),      priority=4)
llm_usage_cmd   = on_message(rule=to_me() & startswith("LLM"),      priority=4)
read_cmd        = on_message(rule=to_me() & startswith("read"),     priority=4)
memory_cmd      = on_message(rule=to_me() & startswith("memory"),   priority=4)
addmem_cmd      = on_message(rule=to_me() & startswith("remember"), priority=4)
edit_cmd        = on_message(rule=to_me() & startswith("edit"),     priority=4)
imp_cmd         = on_message(rule=to_me() & startswith("imp"),      priority=4)
forget_cmd      = on_message(rule=to_me() & startswith("forget"),   priority=4)
sensei_cmd      = on_message(rule=to_me() & startswith("sensei"),   priority=4)
history_cmd     = on_message(rule=to_me() & startswith("history"),  priority=4)

# ─── P6：@Kei LLM 自然回复 ───────────────────────────

# 全部指令前缀（跨 4 个插件）。
#
# 为什么需要这份清单：命令本身是 priority 3~5、结尾调 `finish()` 抛
# FinishedException 来停止传播，所以**正常情况下 LLM 处理器(priority 6)根本不会跑**。
# 但那是「靠副作用保证」—— 只要某个命令分支漏掉 finish、或者抛了异常，
# 事件就会继续往下传，`@Kei status` 可能既回了状态又让 Kei 再聊一句。
#
# 所以这里再加一道显式闸门：**只要文本以指令开头，LLM 一律不接**。
# `tests/test_command_bypass.py` 会检查这份清单与各插件注册的指令保持一致。
COMMAND_PREFIXES = (
    # admin/commands.py
    "status", "balance", "help", "list", "pixivlist", "add", "remove",
    "hello", "chat", "kawaii",
    # llm_chat（本插件）
    "KEI", "LLM", "read", "memory", "remember", "edit", "imp", "forget",
    "sensei", "history",
    # agent（Gemini 集成 + 定时）
    "Gemini", "remind", "daily",
)


def _looks_like_command(text: str) -> bool:
    """文本是否是一条指令（大小写不敏感，与各插件的 startswith 口径一致）"""
    t = (text or "").strip()
    low = t.lower()
    return any(low.startswith(p.lower()) for p in COMMAND_PREFIXES)


def _llm_enabled_rule(event: GroupMessageEvent) -> bool:
    """检查当前群是否已开启 LLM（供不带 @ 的自由聊使用，不拦截 kei/llm 等英文开头）"""
    if not event.group_id:
        return False
    if event.user_id == event.self_id:
        return False
    return get_setting(f"llm_enabled_{event.group_id}", "0") == "1"


def _llm_on_rule(event: GroupMessageEvent) -> bool:
    """@Kei 入口规则：在开启 LLM 的前提下，指令前缀一律不交给 LLM"""
    if not _llm_enabled_rule(event):
        return False
    # 所有显式指令都要求 @Kei（to_me()），因此只在 @Kei 入口做指令硬闸门
    if _looks_like_command(event.get_plaintext()):
        return False
    return True

llm_at_handler = on_message(rule=to_me() & Rule(_llm_on_rule), priority=6, block=True)

# ─── P10：自由聊天监听 ───────────────────────────────

def _no_at_rule(event: GroupMessageEvent) -> bool:
    if not event.group_id:
        return False
    if event.user_id == event.self_id:
        return False
    for seg in event.message:
        if seg.type == "at" and seg.data.get("qq") == str(event.self_id):
            return False
    return True

free_chat = on_message(rule=Rule(_no_at_rule) & Rule(_llm_enabled_rule), priority=10)


# ══════════════════════════════════════════════════════
#  KEI ON/OFF
# ══════════════════════════════════════════════════════

@kei_enable_cmd.handle()
async def handle_kei_enable(event: GroupMessageEvent):
    """开关 LLM 群聊功能（仅 Sensei）"""
    if str(event.user_id) != SENSEI_QQ:
        await kei_enable_cmd.finish(Message(SENSEI_ONLY_MSG))

    text = event.get_plaintext().strip()
    parts = text.split()
    if len(parts) < 2:
        await kei_enable_cmd.finish(
            Message("格式: KEI ON 或 KEI OFF"),
            at_sender=True,
        )

    arg = parts[1].upper()
    key = f"llm_enabled_{event.group_id}"

    if arg == "ON":
        if not llm_client.available:
            await kei_enable_cmd.finish(
                Message("\nLLM 服务未配置（缺少 API Key），请联系老师配置后再开启。"),
                at_sender=True,
            )

        provider = config.llm_provider.upper()
        await kei_enable_cmd.send(Message(f"正在验证 {provider} API 连接..."))
        test_result = await llm_client.chat(
            messages=[{"role": "user", "content": "请回复OK"}],
            temperature=0.0,
            max_tokens=8,
            # 只给 8 个 token，开了 thinking 会立刻被思考吃光 → content 为空
            enable_thinking=False,
        )
        if not test_result.get("content", "").strip():
            # 区分「真的连不上」和「连上了但没内容」—— 后者多半是思考吃光了额度
            detail = (test_result.get("error") or "").strip() or "接口有响应，但返回内容为空"
            await kei_enable_cmd.finish(
                Message(f"\n❌ {provider} API 连接失败。"
                        f"\n原因：{detail}"
                        "\n未开启 LLM 功能。"),
                at_sender=True,
            )
            return

        set_setting(key, "1")
        await kei_enable_cmd.finish(
            Message("\nSensei，Kei 已接入本群聊天。"),
            at_sender=True,
        )
    elif arg == "OFF":
        set_setting(key, "0")
        await kei_enable_cmd.finish(
            Message("\nSensei，Kei 已退出本群聊天。"),
            at_sender=True,
        )
    else:
        await kei_enable_cmd.finish(
            Message("格式: KEI ON 或 KEI OFF"),
            at_sender=True,
        )


# ══════════════════════════════════════════════════════
#  LLM — 查询 Token 用量
# ══════════════════════════════════════════════════════

def _cache_rate_text(stat: dict) -> str:
    """把汇总里的缓存命中数格式化成一行文案

    分母用「命中 + 未命中」而不是 prompt_tokens：迁移前的旧记录没有缓存字段
    （两列都是 0），用 prompt_tokens 当分母会把这些旧数据算成未命中，
    命中率被无端拉低。分母为 0 时显示「无数据」，避免除零。
    """
    hit = stat.get("cache_hit", 0) or 0
    miss = stat.get("cache_miss", 0) or 0
    total = hit + miss
    if total <= 0:
        return "缓存命中 无数据"
    return f"缓存命中 {hit} / {total}（{hit / total * 100:.0f}%）"


def _usage_cost_label(amount: float) -> str:
    """按当前供应商与计费层级格式化费用文案"""
    from .pricing import format_cost

    if config.is_gemini and config.gemini_free_tier:
        return "免费层 ¥0"
    return format_cost(amount)


def get_llm_usage_summary() -> str:
    """汇总当前激活供应商（DeepSeek / Gemini）的今日 / 昨日 / 累计 Token 用量与估算费用

    供 @Kei LLM 与 get_llm_usage 工具共用；按 `config.llm_usage_model_prefix` 自动分流，
    切换 LLM_PROVIDER 时用量与费用自动跟随，不会混入另一供应商的历史记录。
    """
    from .database import get_usage_rows, get_usage_yesterday, get_usage_total
    from .pricing import total_cost

    prefix = config.llm_usage_model_prefix
    today = get_usage_today(prefix)
    yesterday = get_usage_yesterday(prefix)
    total = get_usage_total(prefix)

    # 成本按**每条记录**的模型与时间分别计价：DeepSeek 高峰/低谷单价差 2 倍，
    # Gemini 无峰谷折扣且按模型表/覆盖价估算。
    cost_today = total_cost(get_usage_rows("today", model_prefix=prefix))
    cost_yesterday = total_cost(get_usage_rows("yesterday", model_prefix=prefix))
    cost_total = total_cost(get_usage_rows("total", model_prefix=prefix))

    return (
        f"当前引擎: {config.llm_provider_label} ({config.llm_model})\n"
        f"  [今日] 调用 {today['calls']} 次"
        f" | {today['prompt'] + today['completion']:,} tokens"
        f" | {_usage_cost_label(cost_today)}\n"
        f"    {_cache_rate_text(today)}\n"
        f"  [昨日] 调用 {yesterday['calls']} 次"
        f" | {yesterday['prompt'] + yesterday['completion']:,} tokens"
        f" | {_usage_cost_label(cost_yesterday)}\n"
        f"  [累计] 调用 {total['calls']} 次"
        f" | {total['prompt'] + total['completion']:,} tokens"
        f" | {_usage_cost_label(cost_total)}"
    )


def get_gemini_billing_summary() -> str:
    """生成 Gemini 供应商的账务 / 本月估算费用与配额说明（供 @Kei balance 与 get_balance 共用）

    Google Gemini Developer API 为免费配额或 Google Cloud 月结后付费模式，
    官方未提供类似 DeepSeek 的预充值余额接口；此处基于本地记录的 Gemini
    调用明细估算今日 / 本月 / 累计费用，并给出实时账单与限额入口。
    """
    from .database import get_usage_month, get_usage_rows, get_usage_total
    from .pricing import format_cost, resolve_gemini_prices_cny, total_cost

    today = get_usage_today("gemini")
    month = get_usage_month("gemini")
    total = get_usage_total("gemini")

    cost_today = total_cost(get_usage_rows("today", model_prefix="gemini"))
    cost_month = total_cost(get_usage_rows("month", model_prefix="gemini"))
    cost_total = total_cost(get_usage_rows("total", model_prefix="gemini"))

    if config.gemini_free_tier:
        tier_line = "计费层级: 免费层（Free Tier，无额外费用）"
        price_line = None
        month_cost_text = "免费层 ¥0"
        today_cost_text = "免费层 ¥0"
        total_cost_text = "免费层 ¥0"
    else:
        tier_line = "计费层级: 付费按量（Pay-as-you-go，Google Cloud 月结）"
        p_cny, h_cny, c_cny = resolve_gemini_prices_cny(config.gemini_model)
        price_line = (
            f"参考单价: 输入 ¥{p_cny:.2f} / 缓存 ¥{h_cny:.3f} / "
            f"输出 ¥{c_cny:.2f}（每百万 tokens，按汇率 7.1 估算）"
        )
        today_cost_text = format_cost(cost_today)
        month_cost_text = format_cost(cost_month)
        total_cost_text = format_cost(cost_total)
        if config.gemini_monthly_budget > 0:
            pct = cost_month / config.gemini_monthly_budget * 100
            month_cost_text += f"（参考月预算 ¥{config.gemini_monthly_budget:.2f}，已用 {pct:.1f}%）"

    lines = [
        f"当前引擎: Gemini ({config.gemini_model})",
        tier_line,
    ]
    if price_line:
        lines.append(price_line)
    lines.extend([
        "",
        f"  [今日] 调用 {today['calls']} 次"
        f" | {today['prompt'] + today['completion']:,} tokens"
        f" | {today_cost_text}",
        f"  [本月] 调用 {month['calls']} 次"
        f" | {month['prompt'] + month['completion']:,} tokens"
        f" | {month_cost_text}",
        f"  [累计] 调用 {total['calls']} 次"
        f" | {total['prompt'] + total['completion']:,} tokens"
        f" | {total_cost_text}",
        "",
        "说明: Gemini API 为配额/月结模式，官方无预充值余额接口；"
        "精确账单与 RPM/RPD 限额请查看 Google AI Studio (aistudio.google.com/rate-limit) 或 Google Cloud Billing。",
    ])
    return "\n".join(lines)


@llm_usage_cmd.handle()
async def handle_llm_usage(event: GroupMessageEvent):
    """查询今日 token 用量（仅 Sensei）"""
    if str(event.user_id) != SENSEI_QQ:
        await llm_usage_cmd.finish(Message(SENSEI_ONLY_MSG))

    await llm_usage_cmd.finish(
        Message(f"\nSensei，以下是 LLM Token 用量。\n\n{get_llm_usage_summary()}"),
        at_sender=True,
    )


# ══════════════════════════════════════════════════════
#  read — 读取文件
# ══════════════════════════════════════════════════════

@read_cmd.handle()
async def handle_read(event: GroupMessageEvent, bot: Bot):
    """@Kei read <文件名> — 读取 data/ 下的文件（仅 Sensei）"""
    if str(event.user_id) != SENSEI_QQ:
        await read_cmd.finish(Message(SENSEI_ONLY_MSG))

    from .file_reader import safe_read
    text = event.get_plaintext().strip()
    parts = text.split()
    if len(parts) < 2:
        await read_cmd.finish(Message("\n格式: read <文件名>\n示例: read test.txt"))
        return

    filename = parts[1]
    content = safe_read(filename)
    if not content:
        await read_cmd.finish(Message(f"文件 '{filename}' 不存在或无法读取。\n请确保文件在 data/ 目录下。"))
        return

    await read_cmd.send(Message(f"已读取 {filename}，正在分析..."))

    # 1. 提取文件中的长期记忆
    extract_prompt = (
        "从以下文件内容中提取所有值得长期记住的信息。\n"
        "每条信息一行，格式: 内容 | 重要性(0.4-1.0)\n"
        "不要遗漏任何重要信息（人物、关系、偏好、事件、规则等）。\n\n"
        f"{content[:6000]}\n\n"
        "示例输出:\n"
        "爱丽丝是Kei曾经的王女，现在是好朋友 | 0.9\n"
        "Sensei喜欢喝可乐 | 0.6\n"
        "只输出内容，不要其他文字。"
    )
    result = await llm_client.chat(
        messages=[{"role": "user", "content": extract_prompt}],
        temperature=0.2,
        max_tokens=256,
        enable_thinking=False,
    )
    extract_text = result.get("content", "")

    from .database import save_memory, cleanup_memory
    for line in extract_text.split("\n"):
        line = line.strip()
        if "|" in line:
            parts = line.rsplit("|", 1)
            if len(parts) == 2:
                mem_text = parts[0].strip()
                try:
                    imp = float(parts[1].strip())
                except ValueError:
                    imp = 0.6
                if mem_text and len(mem_text) > 2:
                    save_memory(mem_text, imp)
    cleanup_memory()
    await _maybe_trigger_tidy(bot)

    # 2. 生成回复
    msgs = memory.build_context(event.group_id, f"读取文件 {filename}", extract_user_name(event))
    msgs.insert(1, {
        "role": "system",
        "content": (
            f"用户要求你读取了文件: {filename}\n"
            f"──── 文件开始 ────\n{content[:8000]}\n──── 文件结束 ────\n"
            f"请列出文件中的关键信息点，以 Kei 的身份回复。"
        )
    })
    result = await llm_client.chat(
        messages=msgs, temperature=0.5, max_tokens=512,
        # 信息抽取用不着思考，且额度不多，别被思考吃掉
        enable_thinking=False,
    )
    reply = result.get("content", "").strip() or "……"

    memory.mark_spoke(event.group_id)
    await read_cmd.finish(Message(f"\n{reply}"), at_sender=True)


# ══════════════════════════════════════════════════════
#  memory / remember / edit / imp / forget — 记忆管理
# ══════════════════════════════════════════════════════

@memory_cmd.handle()
async def handle_memory(event: GroupMessageEvent):
    """查看长期记忆列表（仅 Sensei）"""
    if str(event.user_id) != SENSEI_QQ:
        await memory_cmd.finish(Message(SENSEI_ONLY_MSG))

    from .database import get_existing_memories
    mems = get_existing_memories()
    if not mems:
        await memory_cmd.finish(Message("\n当前没有任何长期记忆。"))
        return

    lines = [f"Sensei，以下是当前长期记忆（共 {len(mems)} 条）。", ""]
    for m in mems:
        lines.append(f"  [{m['id']}] imp={m['importance']:.1f}")
        lines.append(f"      {m['content']}")
    await memory_cmd.finish(Message("\n".join(lines)))


@addmem_cmd.handle()
async def handle_addmem(event: GroupMessageEvent, bot: Bot):
    """remember <imp> <内容> — 直接添加记忆（仅 Sensei）"""
    if str(event.user_id) != SENSEI_QQ:
        await addmem_cmd.finish(Message(SENSEI_ONLY_MSG))

    text = event.get_plaintext().strip()
    parts = text.split(None, 2)
    if len(parts) < 3:
        await addmem_cmd.finish(Message("格式: remember <重要度> <内容>\n示例: remember 0.8 Sensei喜欢喝可乐"))
        return

    try:
        imp = float(parts[1])
    except ValueError:
        await addmem_cmd.finish(Message("重要度必须是数字。"))
        return

    content = parts[2].strip()
    from .database import save_memory
    save_memory(content, imp)
    await _maybe_trigger_tidy(bot)
    await addmem_cmd.finish(Message(f"记忆已添加。imp={imp:.1f}"))


@edit_cmd.handle()
async def handle_edit(event: GroupMessageEvent):
    """edit <id> <内容> — 修改记忆内容（仅 Sensei）"""
    if str(event.user_id) != SENSEI_QQ:
        await edit_cmd.finish(Message(SENSEI_ONLY_MSG))

    text = event.get_plaintext().strip()
    parts = text.split(None, 2)
    if len(parts) < 3 or not parts[1].isdigit():
        await edit_cmd.finish(Message("格式: edit <序号> <新内容>"))
        return

    mid = int(parts[1])
    new_content = parts[2].strip()
    from .database import get_existing_memories, update_memory_content
    mems = get_existing_memories()
    if not any(m["id"] == mid for m in mems):
        await edit_cmd.finish(Message(f"记忆 [{mid}] 不存在。"))
        return

    update_memory_content(mid, new_content)
    await edit_cmd.finish(Message(f"记忆 [{mid}] 已更新。"))


@imp_cmd.handle()
async def handle_imp(event: GroupMessageEvent):
    """imp <id> <数字> — 修改重要性（仅 Sensei）"""
    if str(event.user_id) != SENSEI_QQ:
        await imp_cmd.finish(Message(SENSEI_ONLY_MSG))

    text = event.get_plaintext().strip()
    parts = text.split()
    if len(parts) < 3 or not parts[1].isdigit():
        await imp_cmd.finish(Message("格式: imp <序号> <数字>\n示例: imp 2 0.9"))
        return

    mid = int(parts[1])
    try:
        new_imp = float(parts[2])
    except ValueError:
        await imp_cmd.finish(Message("重要性必须是数字。"))
        return

    from .database import get_existing_memories, update_memory_imp
    mems = get_existing_memories()
    if not any(m["id"] == mid for m in mems):
        await imp_cmd.finish(Message(f"记忆 [{mid}] 不存在。"))
        return

    update_memory_imp(mid, new_imp)
    await imp_cmd.finish(Message(f"记忆 [{mid}] 重要性已更新为 {new_imp}。"))


@forget_cmd.handle()
async def handle_forget(event: GroupMessageEvent):
    """forget <id> — 删除记忆（仅 Sensei）"""
    if str(event.user_id) != SENSEI_QQ:
        await forget_cmd.finish(Message(SENSEI_ONLY_MSG))

    text = event.get_plaintext().strip()
    parts = text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        await forget_cmd.finish(Message("格式: forget <序号>"))
        return

    mid = int(parts[1])
    from .database import delete_memory_by_id
    delete_memory_by_id(mid)
    await forget_cmd.finish(Message(f"记忆 [{mid}] 已删除。"))


# ══════════════════════════════════════════════════════
#  sensei — 显示全部指令
# ══════════════════════════════════════════════════════

@sensei_cmd.handle()
async def handle_sensei(event: GroupMessageEvent):
    """Sensei 专用，显示全部指令（含隐藏指令）"""
    if str(event.user_id) != SENSEI_QQ:
        await sensei_cmd.finish(Message(SENSEI_ONLY_MSG))
    lines = [
        "\n先生の頼みなら……仕方ありませんね。\n既然是老师的请求……那就没办法了呢。",
        "",
        "help  -  显示帮助信息",
        "status  -  显示系统运行状态",
        "chat  -  和Kei聊天",
        "kawaii  -  夸一夸Kei",
        "hello ON/OFF  -  开关启动问候",
        "list  -  显示本群监测列表",
        "pixivlist [页码]  -  显示本群Pixiv订阅（每页50）",
        "remove <序号>  -  移除监测目标（群主/管理员）",
        "remove pixiv <UID>  -  取消Pixiv订阅（群主/管理员）",
        "add bilibili_live <房间号>  -  添加B站直播监测",
        "add bilibili_dynamic <UID>  -  添加B站动态监测",
        "add douyu_live <房间号>  -  添加斗鱼直播监测",
        "add pixiv <画师UID>  -  添加Pixiv作品监测",
        "remind <时间> <内容>  -  设定定时提醒",
        "daily <HHMM> <内容>  -  设定每日定时公告",
        "",
        "── 以下为 Sensei 专用隐藏指令 ──",
        "",
        "balance  -  查看 DeepSeek 账户余额",
        "Gemini <任务>  -  请 Gemini 帮忙处理复杂/本机任务（Gemini reset 重建会话）",
        "KEI ON/OFF  -  开关 LLM 群聊功能",
        "LLM  -  查询 LLM Token 用量与花费",
        "read <文件名>  -  读取 data/ 下的文件",
        "history [数量]  -  拉取群聊历史记录",
        "",
        "── 记忆管理 ──",
        "memory  -  查看长期记忆列表",
        "remember <IMP> <内容>  -  添加记忆",
        "edit <序号> <内容>  -  修改记忆内容",
        "imp <序号> <数字>  -  修改记忆重要性",
        "forget <序号>  -  删除记忆",
        "",
        "私は力になれましたか？\n我能帮上忙吗？",
    ]
    await sensei_cmd.finish(
        Message("\n".join(lines)),
        at_sender=True,
    )


# ══════════════════════════════════════════════════════
#  history — 拉取群聊历史
# ══════════════════════════════════════════════════════

from pathlib import Path as _Path
from datetime import datetime as _datetime
from config import DATA_DIR as _DATA_DIR

_CHATLOG_DIR = _DATA_DIR / "chatlogs"


_FETCH_BATCH = 200  # SL 单次最多 200
_TOTAL_MAX = 1000   # 总共最多 1000

async def _fetch_and_save(bot: Bot, group_id: int, count: int = 100,
                           message_id: int = 0) -> tuple[int, str]:
    """拉取历史消息并保存为 txt，支持分页拉取"""
    _CHATLOG_DIR.mkdir(parents=True, exist_ok=True)

    timestamp = _datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"chatlog_{group_id}_{timestamp}.txt"
    filepath = _CHATLOG_DIR / filename

    all_rows: list[tuple[int, str]] = []  # (timestamp, line)
    seen: set[int] = set()
    total = min(count, _TOTAL_MAX)
    next_mid = message_id

    while len(all_rows) < total:
        batch_count = min(_FETCH_BATCH, total - len(all_rows))
        params = {"group_id": group_id, "count": batch_count}
        if next_mid:
            params["message_id"] = next_mid

        result = await bot.call_api("get_group_msg_history", **params)
        messages = result.get("messages", [])
        if not messages:
            break

        new_count = 0
        for msg in messages:
            mid = msg.get("message_id", 0)
            if mid in seen:
                continue
            seen.add(mid)
            ts = msg.get("time", 0)
            t = _datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
            sender = msg.get("sender", {})
            nickname = sender.get("nickname", "") or sender.get("card", "") or str(sender.get("user_id", "?"))
            user_id = sender.get("user_id", "")
            text_parts = []
            for seg in msg.get("message", []):
                if seg.get("type") == "text":
                    text_parts.append(seg.get("data", {}).get("text", ""))
                elif seg.get("type") == "image":
                    text_parts.append("[图片]")
                elif seg.get("type") == "forward":
                    text_parts.append("[合并消息]")
            content = "".join(text_parts)
            if content.strip():
                all_rows.append((ts, f"[{t}] {nickname}({user_id}): {content}"))
                new_count += 1

        if new_count == 0:
            break

        # 用 message_id 最小的（时间最新）继续往前翻页
        next_mid = min((m.get("message_id", 0) for m in messages), default=0)
        if not next_mid:
            break

    # 按时间戳升序排列（旧→新）
    all_rows.sort(key=lambda x: x[0])
    lines = [row[1] for row in all_rows]
    filepath.write_text("\n".join(lines), encoding="utf-8")
    return len(lines), str(filepath)


@history_cmd.handle()
async def handle_history(event: GroupMessageEvent, bot: Bot):
    """@Kei history — 拉取历史消息并保存"""
    if str(event.user_id) != SENSEI_QQ:
        await history_cmd.finish(Message(SENSEI_ONLY_MSG))

    text = event.get_plaintext().strip()
    parts = text.split()
    msg_count = 100
    if len(parts) >= 2 and parts[1].isdigit():
        msg_count = min(int(parts[1]), 1000)

    await history_cmd.send(Message(f"正在拉取 {msg_count} 条历史消息..."))
    count = 0
    path = ""
    error_msg = None
    try:
        count, path = await _fetch_and_save(
            bot, event.group_id, count=msg_count,
            message_id=event.message_id,
        )
    except Exception as e:
        error_msg = str(e)

    if error_msg:
        await history_cmd.finish(Message(f"\n拉取失败: {error_msg}"))
    elif count == 0:
        await history_cmd.finish(Message("\n未拉取到历史消息。"))
    else:
        await history_cmd.finish(Message(f"已保存 {count} 条消息到:\n{path}"))


# ══════════════════════════════════════════════════════
#  @Kei LLM 回复
# ══════════════════════════════════════════════════════

async def _deliver_llm_at_reply(handler, segments: list[str],
                                sender_name: str, msg_text: str) -> None:
    """发送 @Kei 回复，再提取记忆。

    发送循环放在 try/finally 中，确保某段发送失败时也尝试提取记忆；
    提取本身的异常单独吞掉，避免盖住发送异常。
    """
    from .remember import extract_and_save

    try:
        # 多段回复：第一条带 @，其余接着发
        for i, seg in enumerate(segments):
            if i == 0:
                await handler.send(Message(f"\n{seg}"), at_sender=True)
            else:
                await handler.send(Message(seg))
            if i < len(segments) - 1:
                await asyncio.sleep(_segment_delay())
    finally:
        try:
            await extract_and_save(sender_name, msg_text, segments[-1])
        except Exception:
            pass


@llm_at_handler.handle()
async def handle_llm_at(event: GroupMessageEvent, bot: Bot):
    """@Kei 消息在 KEI ON 的群 → LLM 自然回复"""
    if _is_dup(event):
        return
    gid = event.group_id
    msg_text = extract_text(event)
    # 纯图片 / 纯表情包 / 纯视频等无文字消息直接忽略
    if not msg_text.strip():
        return
    sender_name = extract_user_name(event)

    # 被回复消息的内容注入（SnowLuma event.reply）
    reply_text = await get_reply_text(event, bot)
    if reply_text:
        msg_text = f"[回应:\"{reply_text}\"] {msg_text}"

    msgs = memory.build_context(gid, msg_text, sender_name, event.time)
    memory.add_message(gid, sender_name, msg_text, event.time)

    msgs.append({
        "role": "system",
        "content": (
            "请以 Kei 的身份回复。上下文中 assistant 角色是你的历史发言，避免重复。"
            "如果积压了多条用户消息，综合回复即可。"
        )
    })

    is_sensei = str(event.user_id) == SENSEI_QQ
    tools = get_openai_tools(is_sensei=is_sensei)

    result = await llm_client.chat(
        messages=msgs,
        max_tokens=config.llm_chat_max_tokens,
        tools=tools or None,
    )
    tool_ctx = ToolContext(
        group_id=gid,
        user_id=event.user_id,
        is_sensei=is_sensei,
        sender_name=sender_name,
        ev_time=event.time,
        bot=bot,
    )
    tool_outcome = await _maybe_run_tool(result, tool_ctx)
    if tool_outcome is not None:
        tool_call, tool_res = tool_outcome
        if tool_res.direct:
            memory.add_assistant_message(gid, tool_res.memory_summary or tool_res.text)
            memory.mark_spoke(gid)
            if tool_res.already_sent:
                await llm_at_handler.finish()
            await llm_at_handler.finish(Message(f"\n{tool_res.text}"), at_sender=True)
        relay_text = await _relay_tool_result(msgs, tool_call, tool_res, tools=tools)
        relay_segs = _split_reply(relay_text) or [relay_text]
        memory.add_assistant_message(gid, tool_res.memory_summary or relay_segs[-1])
        memory.mark_spoke(gid)
        for i, seg in enumerate(relay_segs):
            if i == 0:
                await llm_at_handler.send(Message(f"\n{seg}"), at_sender=True)
            else:
                await llm_at_handler.send(Message(seg))
            if i < len(relay_segs) - 1:
                await asyncio.sleep(_segment_delay())
        await llm_at_handler.finish()

    reply = (result.get("content") or "").strip()
    segments = _split_reply(reply)
    if not segments:
        segments = ["……"]

    memory.add_assistant_message(gid, segments[-1])
    memory.mark_spoke(gid)

    await _maybe_trigger_tidy(bot)

    await _deliver_llm_at_reply(llm_at_handler, segments, sender_name, msg_text)
    await llm_at_handler.finish()


# ══════════════════════════════════════════════════════
#  自由聊天监听
# ══════════════════════════════════════════════════════

@free_chat.handle()
async def handle_free_chat(event: GroupMessageEvent, bot: Bot):
    """自由聊天：消息进入缓冲区，批量后 Kei 自主判断是否发言"""
    if _is_dup(event):
        return
    gid = event.group_id
    msg_text = extract_text(event)
    if not msg_text.strip():
        return
    sender_name = extract_user_name(event)

    # 被回复消息的内容注入
    reply_text = await get_reply_text(event, bot)
    if reply_text:
        msg_text = f"[回应:\"{reply_text}\"] {msg_text}"

    # 转发/合并消息的内容注入
    forward_text = await get_forward_text(event, bot)
    if forward_text:
        msg_text = f"[转发内容:\n{forward_text}\n] {msg_text}"

    # 放入缓冲区
    if gid not in _buffer:
        _buffer[gid] = []
    _buffer[gid].append({
        "sender_name": sender_name,
        "user_id": event.user_id,
        "msg_text": msg_text,
        "ev_time": event.time,
    })

    # 调度刷新
    await _schedule_flush(gid, bot)


# ══════════════════════════════════════════════════════
#  生命周期
# ══════════════════════════════════════════════════════

LLM_READY_MSG = (
    "先生、教えてください。\n老师，请告诉我。\n"
    "LLM 对话に参加する前に、まず私の世界を構築する手助けをしてください。世界観を定義してください。\n"
    "在我参与对话之前，请先帮助我构建自己的世界。请定义世界观。"
)

_greeting_sent = False


@driver.on_startup
async def _llm_startup():
    init_llm_db()
    memory.load_from_db()
    from ..monitor.database import get_conn as _mon_conn
    _mon_conn().execute("UPDATE settings SET value='0' WHERE key LIKE 'llm_enabled_%'")
    _mon_conn().commit()
    if llm_client.available:
        from nonebot import logger as nb_logger
        nb_logger.info("LLM Chat 插件已就绪")


# ─── Kei 语音风格自学习 ──────────────────────────────

# 所有预设台词汇总（STARTUP + CHAT + STATUS + UNKNOWN）
_PRESET_MSGS: list[str] = [
    # STARTUP_MSGS
    "これから、先生のことを見守らせていただきますね。\n今后就让我来守护老师吧。",
    "こんにちは、先生。今日のやることをまとめました。\n你好，老师。我已经将今天要做的事项整理好了。",
    "最初の目標に向けて、まず一歩、ですね。\n向着最初的目标，先迈出一步吧。",
    "私は、どんな手を使ってでも生き残ってやるつもりですから。\n不管用什么手段，我都会活下去。",
    # CHAT_MSGS
    "抵抗するためには前に進まないと。今まではそれも、一人でやらなければと思っていたのですが……結局、人は一人では生きていけないのだと理解しました。\n为了抵抗，必须继续前行。此前我总觉得这些事只能独自承担……但终究还是明白了，人是无法独自活下去的。",
    "な、何ですか？特に言うことはありませんが……？っ……分かりました……。せ、先生のこと、嫌いではありません……もう、いいですか！？\n怎，怎么了？有没有什么想说的话……？呃……行吧……我、我其实并不讨厌老师……这下可以了吧！？",
    "こういう言葉は、滅多に言いませんから、ちゃんと聞いてくださいね！？……あまり、危険なことはしないでください。先生が居なくなるのは……私も嫌ですから。\n听好了，我很少说这种话的！？……请你尽量不要做危险的事。因为老师要是不在了……我也会很难过的。",
    "遠き地の星明かり……という意味です。それだけ昔のことを言っているのだと思います。座標によると、過去と未来は同時に存在するとも言いますから。\n意思是……远方的星光。感觉像是在说久远的往事一样。毕竟根据坐标，过去与未来是同时存在的。",
    "でもまあ……世の理を知ってしまえば。怒らないでいるのは難しい、と思っているのですが。\n不过嘛……一旦知晓了世间真理。我觉得，想保持不生气实在很难呢。",
    "食事はちゃんと取っていますか？適度な運動も必要です。早寝早起きが良いのは、大人にも当てはまることなんですよ。\n你有好好吃饭吗？适当的运动也是必要的。早睡早起的好处，对大人也同样适用哦。",
    "仕事はほどほどに。とはいえ怠けるのもほどほどに。……本当にもう、手が焼けるんですから。\n……真是的，你实在太让人操心啦。工作要适度，不过偷懒也得适可而止。",
    "……何をニヤニヤしてるんですか！\n……你在那儿偷偷笑什么呢！",
    "先生がこの世界を見捨てないというのなら。私だって最後まで、絶対に諦めたりしません。\n如果老师不抛弃这个世界的话。那我到最后也不会放弃的。",
    "私は――先生のこと、嫌いじゃありませんから。\n我——并不讨厌老师呢。",
    "絶対、大丈夫です。私はずっとここにいます。\n绝对，没问题的。我会一直在这里。",
    "えっ？何か言いたいことはないか？……ないです。ないったらないと言っているでしょう！\n诶？问我有什么想说的吗？……没有。我说没有就没有！",
    "先生も休憩を忘れずに！あと歯磨きも！\n老师也别忘记休息！还有刷牙！",
    "えっ？優しい言葉がほしい……？寝言は時と場所を選んでください！\n诶？想听点温柔的话……？说梦话请选好时间和地点！",
    "はぁ……手間のかかることをさせないでくださいね。\n唉……请别让我做些费时费力的事啊。",
    # STATUS_MSGS
    "えっ？私がちゃんといるのか確認するのが仕事？\n诶？确认我是否好好待着就是你的工作内容吗？",
    "心配しないでください。私が消えることはありません。\n别担心。我是不会消失的。",
    "この身体……結構よくできた気がします。\n这个身体……感觉做的相当不错呢。",
    # UNKNOWN_MSGS
    "何ですか？用がないなら呼ばないでください。\n什么事？如果没事的话请不要叫我。",
    "どうかしました？えっ？呼んでみただけ……ですか？\n怎么了？诶？只是喊我一下……是吗？",
    "特に用がないなら呼ばないでください！\n没什么特别的事就别喊我！",
    "な、なんですか！？何か言ってほしいんですか！？\n干什么！？想让我说点什么吗！？",
    "なんでいきなり撫でるんですか！？\n突然摸我干什么！？",
    "他に必要な物はありませんか？あまり悩む時間は残されていません。\n请问还要其他东西吗？我们还能犹豫的时间不多了。",
]

_STYLE_LEARNED = False


async def _learn_voice(bot: Bot):
    """一次性：从预设台词中提炼 Kei 的说话风格，存入长期记忆"""
    global _STYLE_LEARNED
    if _STYLE_LEARNED:
        return

    from .database import get_all_memories, save_memory
    existing = get_all_memories(limit=100)
    if any("[说话风格]" in m for m in existing):
        _STYLE_LEARNED = True
        return

    if not llm_client.available:
        return

    numbered = "\n\n".join(f"{i+1}. {m}" for i, m in enumerate(_PRESET_MSGS))
    prompt = (
        "以下是 Kei 的预设台词。请从中提炼她的说话风格特点，"
        "生成 4-6 条风格指南，存入长期记忆。\n\n"
        "要求：\n"
        "- 不要逐句复制原台词，而是总结她的语气、用词习惯、态度、情感表达方式\n"
        "- 每条以 [说话风格] 开头，后面用中文描述一个风格特点\n"
        "- 覆盖：对老师的态度、被戏弄的反应、日常关心的表达、对陌生人的边界感、"
        "口头禅/语气词使用、傲娇的表现方式\n\n"
        "预设台词：\n"
        f"{numbered}\n\n"
        "输出格式（每行一条）：\n"
        "[说话风格] 描述 | 0.9\n\n"
        "示例：\n"
        "[说话风格] Kei对老师的关心以唠叨/叮嘱的方式表达，表面嫌麻烦实则很在意 | 0.9\n"
        "[说话风格] Kei被戏弄时先嘴硬否认，但语气会暴露害羞，常用'もう''Baka'等词 | 0.9\n\n"
        "只输出风格条目，不要其他内容。"
    )

    result = await llm_client.chat(
        messages=[{"role": "user", "content": prompt}],
        temperature=0.4, max_tokens=1024, enable_thinking=True,
        thinking_effort="low",
    )
    reply = result.get("content", "").strip()
    if not reply:
        return

    saved = 0
    for line in reply.split("\n"):
        line = line.strip()
        if not line or "|" not in line:
            continue
        parts = line.rsplit("|", 1)
        if len(parts) != 2:
            continue
        content = parts[0].strip()
        try:
            imp = float(parts[1].strip())
        except ValueError:
            imp = 0.9
        imp = max(0.4, min(1.0, imp))
        if content and len(content) > 10 and "[说话风格]" in content:
            save_memory(content, imp)
            saved += 1

    if saved > 0:
        _STYLE_LEARNED = True


_VOICE_LEARNED = False


async def _learn_from_voice(bot: Bot):
    """一次性：从语音文本中提炼 Kei 的说话风格和性格特点，存入长期记忆"""
    global _VOICE_LEARNED
    if _VOICE_LEARNED:
        return

    from .database import get_all_memories, save_memory
    existing = get_all_memories(limit=100)
    if any("[语音风格]" in m or "[性格特点]" in m for m in existing):
        _VOICE_LEARNED = True
        return

    if not llm_client.available:
        return

    # 读取语音文本
    from config import DATA_DIR
    voice_path = DATA_DIR / "voice.txt"
    if not voice_path.exists():
        _VOICE_LEARNED = True
        return

    voice_text = voice_path.read_text(encoding="utf-8").strip()
    if not voice_text:
        _VOICE_LEARNED = True
        return

    prompt = (
        "以下是天童ケイ（Kei）在游戏《蔚蓝档案》中的官方语音台词（日文+中文翻译）。\n"
        "请从中提炼她的说话风格和性格特点。\n\n"
        "要求：\n"
        "- 不要逐句复述，而是分析总结\n"
        "- [语音风格] 开头：总结她的语气、口癖、句式模式、情感表达方式（3-5 条）\n"
        "- [性格特点] 开头：总结她的核心性格、行为模式、待人态度（3-5 条）\n"
        "- 重要性统一 1.0（重要人设，不可修改删除）\n\n"
        "语音台词：\n"
        f"{voice_text[:8000]}\n\n"
        "输出格式（每行一条）：\n"
        "[语音风格] 描述 | 1.0\n"
        "[性格特点] 描述 | 1.0\n\n"
        "示例：\n"
        "[语音风格] Kei习惯用'もう！'作为不耐烦时的发语词，叹气'はぁ…'表达无奈 | 1.0\n"
        "[性格特点] Kei是典型傲娇，嘴上冷淡疏远但心里非常在意老师 | 1.0\n\n"
        "只输出条目，不要其他内容。"
    )

    result = await llm_client.chat(
        messages=[{"role": "user", "content": prompt}],
        temperature=0.4, max_tokens=1024, enable_thinking=True,
        thinking_effort="low",
    )
    reply = result.get("content", "").strip()
    if not reply:
        return

    saved = 0
    for line in reply.split("\n"):
        line = line.strip()
        if not line or "|" not in line:
            continue
        parts = line.rsplit("|", 1)
        if len(parts) != 2:
            continue
        content = parts[0].strip()
        try:
            imp = float(parts[1].strip())
        except ValueError:
            imp = 0.9
        imp = max(0.4, min(1.0, imp))
        if content and len(content) > 10 and ("[语音风格]" in content or "[性格特点]" in content):
            save_memory(content, imp)
            saved += 1

    if saved > 0:
        _VOICE_LEARNED = True


@driver.on_bot_connect
async def _llm_on_connect(bot: Bot):
    """如果 LLM 可用但无长期记忆，提醒老师配置世界观"""
    global _greeting_sent
    if _greeting_sent:
        return
    _greeting_sent = True

    if not llm_client.available:
        return

    # 人设自动学习（默认关闭）。人设已固定在 persona.py，
    # 开启会把 [说话风格] / [性格特点] 重新写进长期记忆，形成两个真源。
    if config.persona_autolearn:
        asyncio.create_task(_learn_voice(bot))
        asyncio.create_task(_learn_from_voice(bot))

    from .database import get_all_memories
    if not get_all_memories(limit=1):
        from ..monitor.database import list_targets
        all_targets = list_targets()
        group_ids = {t["group_id"] for t in all_targets}
        for gid in group_ids:
            if get_setting(f"llm_enabled_{gid}", "0") == "1":
                try:
                    await bot.send_group_msg(
                        group_id=gid,
                        message=Message(LLM_READY_MSG),
                    )
                except Exception:
                    pass
                break
