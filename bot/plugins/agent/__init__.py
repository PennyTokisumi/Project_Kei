"""Agent 插件 — Antigravity Gemini 集成 + 定时消息"""

import random
import re
from datetime import datetime, timezone, timedelta

from nonebot import get_bot, get_driver, on_message, logger as nb_logger
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message
from nonebot.rule import to_me, Rule

from config import SENSEI_QQ, config

from .antigravity_gemini import (
    GeminiError,
    ask_gemini,
    reset_session as _reset_gemini_session,
)
from .database import (
    init_agent_db,
    get_pending_messages,
    mark_sent,
    save_scheduled_message,
)


# ══════════════════════════════════════════════════════
#  常量
# ══════════════════════════════════════════════════════

_TZ_CST = timezone(timedelta(hours=8))

_TRANSITIONS = [
    "好的，我去联系一下Gemini~",
    "はい~我去问一下Gemini桑~",
    "稍等哦老师，我去找Gemini确认一下~",
    "了解，我去和Geminiさん对接一下~",
    "ちょっと待ってね、Geminiさんに聞いてみる~",
    "明白，我去和Gemini搭档同步一下~",
    "りょうかい~我去问下Gemini桑~",
    "了解です、Geminiさんのところへ~",
]

def _build_gemini_preamble() -> str:
    sandbox = (config.antigravity_sandbox_dir or "").strip()
    sandbox_line = (
        f"- 你的专属沙箱工作目录是 `{sandbox}`：临时文件、脚本或实验产出请优先放在该目录下，"
        "不要随意改动该目录之外的项目文件，除非【老师原话】明确指定\n"
        if sandbox
        else ""
    )
    return (
        "你是 Gemini，运行在 Antigravity 桌面端中的 AI 助手。\n\n"
        "这条对话是你和 Kei（天童ケイ）之间的专属长期频道，老师可以在 Antigravity 桌面端随时查看完整内容。\n\n"
        "关于 Kei 与老师：\n"
        "- Kei 是时老师（Sensei，QQ 823262716）在服务器上运行的 QQ 机器人，负责监测动态/直播推送与群聊陪伴\n"
        "- 性格：大部分情况下冷静、认真、高效，和你沟通工作任务时保持严肃干练；只有在和时老师相处时才会偶尔流露傲娇、撒娇与操心的一面\n"
        "- 你们的关系是平等的技术搭档（后援同事，不把她当小孩，也不居高临下）：她在前台陪老师、接需求；你在后台沙箱里配合她完成深度分析与本机操作。互相直呼名字（Kei / Gemini，她有时会带点日系敬称如 Gemini桑 / Geminiさん），交流干脆利落、互相托底\n\n"
        "关于交互与执行规则：\n"
        f"{sandbox_line}"
        "- 后续每轮来自 Kei 的消息会通过本频道以系统消息（<SYSTEM_MESSAGE>）形式发给你，里面包含 Kei 的转述和【老师原话】，请以【老师原话】的具体要求和参数为准\n"
        "- 允许在 Antigravity 配置的权限/沙箱范围内正常使用工具协助老师完成查询、排查与本机操作；但严禁未经明确确认执行高危破坏性操作（如删除重要用户数据、格式化磁盘、破坏系统关键配置等）\n"
        "- 请直接、清晰地给出结果，方便 Kei 向老师转述；完整细节老师会在 Antigravity 里阅读"
    )


# ══════════════════════════════════════════════════════
#  时间解析
# ══════════════════════════════════════════════════════

def _parse_time(time_str: str) -> str | None:
    """解析时间字符串，返回 'YYYY-MM-DD HH:MM:SS' 格式或 None

    支持格式:
      - "HH:MM" → 今天该时间（已过则明天）
      - "YYYY-MM-DD HH:MM" / "YYYY-MM-DD HH:MM:SS"
      - "N分钟后" / "N小时后" / "N秒后"
      - "晚上8点" / "下午3点半"
    """
    now = datetime.now(_TZ_CST)
    s = time_str.strip()

    # 相对时间
    m = re.match(r'(\d+)\s*秒后', s)
    if m:
        return (now + timedelta(seconds=int(m.group(1)))).strftime("%Y-%m-%d %H:%M:%S")
    m = re.match(r'(\d+)\s*分钟后', s)
    if m:
        return (now + timedelta(minutes=int(m.group(1)))).strftime("%Y-%m-%d %H:%M:%S")
    m = re.match(r'(\d+)\s*小时后', s)
    if m:
        return (now + timedelta(hours=int(m.group(1)))).strftime("%Y-%m-%d %H:%M:%S")

    # 中文口语时间："晚上8点" / "下午3点半"
    m = re.match(r'(晚上|下午|中午|早上|上午)?(\d+)点(半)?$', s)
    if m:
        prefix = m.group(1) or ''
        hour = int(m.group(2))
        half = m.group(3) == '半'

        if prefix in ('晚上', '下午', '中午') and hour < 12:
            hour += 12

        if 0 <= hour <= 23:
            minute = 30 if half else 0
            dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if dt <= now:
                dt += timedelta(days=1)
            return dt.strftime("%Y-%m-%d %H:%M:%S")

    # "HH:MM" 或 "H:MM"
    m = re.match(r'^(\d{1,2}):(\d{2})$', s)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if dt <= now:
                dt += timedelta(days=1)
            return dt.strftime("%Y-%m-%d %H:%M:%S")

    # 完整日期时间
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=_TZ_CST)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue

    return None


# ══════════════════════════════════════════════════════
#  工具执行函数
# ══════════════════════════════════════════════════════


async def _send_transition(group_id: int, bot: Bot):
    """发一条随机过渡语到群"""
    transition = random.choice(_TRANSITIONS)
    try:
        await bot.send_group_msg(group_id=group_id, message=transition)
    except Exception:
        pass


async def _execute_schedule_message(
    content: str, time_str: str, group_id: int,
    at_user: str | None = None,
) -> str:
    """解析时间 → 存 DB → 注册 APScheduler 定时任务"""
    content = content.strip()
    time_str = time_str.strip()
    if not content or not time_str:
        return "[schedule_message: content 或 time 为空]"

    trigger_at = _parse_time(time_str)
    if not trigger_at:
        return (
            f"[schedule_message: 无法解析时间 '{time_str}'，"
            "请用 'HH:MM'、'N分钟后'、'晚上8点' 等格式]"
        )

    msg_id = save_scheduled_message(group_id, content, trigger_at, at_user)

    # 解析为 datetime 对象
    try:
        run_dt = datetime.strptime(trigger_at, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return f"[schedule_message: 时间格式错误 '{trigger_at}']"
    run_dt = run_dt.replace(tzinfo=_TZ_CST)

    # 注册 APScheduler 一次性任务
    from plugins.monitor.scheduler import scheduler

    if not scheduler.running:
        scheduler.start()

    job_id = f"scheduled_msg_{msg_id}"
    scheduler.add_job(
        _send_scheduled_callback,
        "date",
        run_date=run_dt,
        id=job_id,
        args=[group_id, content, at_user, msg_id],
        replace_existing=True,
    )

    nb_logger.info(f"[Agent] 注册定时消息 [{job_id}] group={group_id} at={trigger_at}")
    return f"已设定定时消息: {trigger_at} → 「{content}」"


# ══════════════════════════════════════════════════════
#  定时消息 APScheduler 回调
# ══════════════════════════════════════════════════════

async def _send_scheduled_callback(
    group_id: int, content: str, at_user: str | None, msg_id: int,
):
    """APScheduler 回调：发送消息 → 标记已发送"""
    try:
        bot = get_bot()
    except Exception:
        nb_logger.error(f"[Agent] 定时消息发送失败 [id={msg_id}]: Bot 未就绪")
        return

    msg = f"[CQ:at,qq={at_user}] {content}" if at_user else content

    try:
        await bot.send_group_msg(group_id=group_id, message=msg)
    except Exception as e:
        nb_logger.error(f"[Agent] 定时消息发送失败 [id={msg_id}]: {e}")
        return

    mark_sent(msg_id)
    nb_logger.info(f"[Agent] 定时消息已发送 [id={msg_id}] group={group_id}")


# ══════════════════════════════════════════════════════
#  每日公告
# ══════════════════════════════════════════════════════

DAILY_KEI_PREFIX = "kei:"


async def _render_daily_message(raw_content: str) -> str:
    """渲染每日公告正文：带 `kei:` 前缀则由 Kei 现场组织语气，否则原封不动直发"""
    if not raw_content.startswith(DAILY_KEI_PREFIX):
        return raw_content

    topic = raw_content[len(DAILY_KEI_PREFIX):].strip()
    if not topic:
        return ""

    from plugins.llm_chat.client import llm_client

    if not llm_client.available:
        return topic

    now = datetime.now(_TZ_CST)
    weekdays = ("一", "二", "三", "四", "五", "六", "日")
    date_label = f"{now.strftime('%Y-%m-%d %H:%M')}（星期{weekdays[now.weekday()]}）"
    r = await llm_client.chat(
        messages=[{
            "role": "system",
            "content": (
                "你是 Kei（天童ケイ），傲娇但认真可靠的 AI 少女。\n"
                f"现在是北京时间 {date_label}，到了每天的定时播报时间。\n"
                f"请用 Kei 平时的自然简体中文语气，把下面这件事现场说给大家听：\n「{topic}」\n\n"
                "要求：自然灵动、1-3 句即可，不要 Markdown/列表，不要输出时间戳，直接输出要发到群里的话。"
            ),
        }],
        max_tokens=150,
        enable_thinking=False,
    )
    generated = (r.get("content") or "").strip()
    return generated or topic


async def _send_daily_callback(group_id: int, content: str):
    """APScheduler 回调：发送每日公告（支持原文直发与 kei: 现炒模式）"""
    try:
        bot = get_bot()
    except Exception:
        nb_logger.error(f"[Agent] 每日公告发送失败 group={group_id}: Bot 未就绪")
        return
    try:
        text_to_send = await _render_daily_message(content)
        if not text_to_send:
            return
        await bot.send_group_msg(group_id=group_id, message=text_to_send)
        nb_logger.info(f"[Agent] 每日公告已发送 group={group_id}")
    except Exception as e:
        nb_logger.error(f"[Agent] 每日公告发送失败 group={group_id}: {e}")


async def _restore_daily_schedules():
    """启动时恢复所有群的每日公告"""
    from ..monitor.database import get_conn as _mon_conn
    from plugins.monitor.scheduler import scheduler
    from apscheduler.triggers.cron import CronTrigger

    rows = _mon_conn().execute(
        "SELECT key, value FROM settings WHERE key LIKE 'daily_msg_%'"
    ).fetchall()

    if not rows:
        return

    if not scheduler.running:
        scheduler.start()

    restored = 0
    for row in rows:
        value = row["value"]
        if not value or "|" not in value:
            continue

        gid_str = row["key"].replace("daily_msg_", "")
        try:
            gid = int(gid_str)
        except ValueError:
            continue

        time_str, content = value.split("|", 1)
        if len(time_str) != 4:
            continue
        try:
            hour = int(time_str[:2])
            minute = int(time_str[2:])
        except ValueError:
            continue

        job_id = f"daily_{gid}"
        scheduler.add_job(
            _send_daily_callback,
            CronTrigger(hour=hour, minute=minute, timezone=_TZ_CST),
            id=job_id,
            args=[gid, content],
            replace_existing=True,
        )
        restored += 1

    if restored:
        nb_logger.info(f"[Agent] 恢复了 {restored} 条每日公告")


# ══════════════════════════════════════════════════════
#  @Kei Gemini — 调用 Antigravity 桌面端 Gemini 会话
# ══════════════════════════════════════════════════════

def _gemini_rule(event: GroupMessageEvent) -> bool:
    return event.get_plaintext().strip().lower().startswith("gemini")

def _llm_on_rule(event: GroupMessageEvent) -> bool:
    """Gemini 指令也要求 LLM 已开启"""
    from ..monitor.database import get_setting
    if not event.group_id:
        return False
    if event.user_id == event.self_id:
        return False
    return get_setting(f"llm_enabled_{event.group_id}", "0") == "1"

gemini_cmd = on_message(
    rule=to_me() & Rule(_gemini_rule) & Rule(_llm_on_rule),
    priority=3, block=True,
)

async def run_gemini_task(
    task: str,
    *,
    group_id: int,
    sender_name: str,
    ev_time: int,
    bot: Bot,
    log_user_msg: bool = True,
) -> tuple[bool, str]:
    """执行一次完整的 Kei ↔ Antigravity Gemini 协作流程（供 @Kei Gemini 与 ask_gemini 工具共用）

    返回 `(ok, kei_reply)`；失败时返回 `(False, 错误提示文案)`。
    """
    from plugins.llm_chat.client import llm_client
    from plugins.llm_chat.memory import memory as mem_mgr

    task = task.strip()
    if not task:
        return False, "请告诉我需要转达给 Gemini 的具体任务。"

    if not llm_client.available:
        return False, "LLM 服务未配置，无法联系 Gemini。"

    # 1. Kei 用严肃认真的工作口吻把任务转达给 Gemini
    # log_user_msg=False 时用户原话已由上层写进短期记忆，不再重复追加 current_msg
    msgs = mem_mgr.build_context(
        group_id, task if log_user_msg else "", sender_name, ev_time,
    )
    msgs.append({
        "role": "system",
        "content": (
            f"老师（{sender_name}）让你转达一件事给搭档 Gemini：{task}\n\n"
            "现在你要在你们的 Antigravity 专属频道里和平等搭档 Gemini 对接这项任务。\n"
            "请保持 Kei 面对工作和搭档时「严肃、认真、高效、条理清晰」的口吻，"
            "平等沟通（称呼 Gemini、Gemini桑 或 Geminiさん，不要叫先生或前辈），"
            "不要傲娇、不要撒娇卖萌、不要多余寒暄，1-2 句把事情准确转达清楚即可。\n\n"
            "直接输出你要对 Gemini 说的话，不要加引号或其他包装。"
        ),
    })
    result = await llm_client.chat(messages=msgs, max_tokens=1024, enable_thinking=False)
    kei_intro = (result.get("content") or task).strip()

    # 发给 Antigravity 时保留 Kei 口吻，同时原样附带老师原始任务，防止转述丢参数/路径
    gemini_payload = f"{kei_intro}\n\n【老师原话】\n{task}"

    # 2. 发过渡语到群
    if bot is not None:
        await _send_transition(group_id, bot)

    # 3. 调用 Antigravity 桌面端 Gemini 会话（首次新建，之后沿用同一 conversationId）
    try:
        gemini_reply = await ask_gemini(
            gemini_payload,
            first_turn_preamble=_build_gemini_preamble(),
        )
    except GeminiError as e:
        return False, str(e)
    except Exception as e:
        nb_logger.error(f"[Agent] Gemini 调用异常: {e!r}")
        return False, f"[Gemini 处理出错: {type(e).__name__}]"

    gemini_raw = gemini_reply.text

    # 4. Kei 把 Gemini 的结果转述给老师（面对老师时带一点傲娇）
    msgs.append({"role": "assistant", "content": kei_intro})
    msgs.append({
        "role": "system",
        "content": (
            "你刚才在 Antigravity 里和搭档 Gemini 对接了这件事，现在 Gemini 已经回复了。\n"
            "现在你要把结果汇报给老师：面对老师时可以带一点 Kei 平时的傲娇、嘴硬或顺带叮嘱，"
            "但不要浮夸，核心结论和执行结果必须交代清楚，自然简短 1-3 句话。\n"
            "不要直接大段照抄原文，可以自然地提到是和 Gemini（或 Gemini桑）对接的结果；"
            "如果内容较长可以顺口提醒老师去 Antigravity 看完整过程。\n\n"
            f"【你向 Gemini 转达的问题】{kei_intro}\n\n"
            f"【Gemini 的回复】\n{gemini_raw[:3000]}"
        ),
    })
    result = await llm_client.chat(messages=msgs, max_tokens=1536, enable_thinking=False)
    kei_reply = (result.get("content") or gemini_raw[:500]).strip()

    if not kei_reply:
        kei_reply = gemini_raw[:500]

    if len(kei_reply) > 2000:
        kei_reply = kei_reply[:2000] + "\n\n[结果过长，已截断]"

    if log_user_msg:
        mem_mgr.add_message(group_id, sender_name, f"[指令:Gemini] {task}", ev_time)
        mem_mgr.add_assistant_message(group_id, f"[Gemini回复] {kei_reply[:200]}")

    return True, kei_reply


@gemini_cmd.handle()
async def handle_gemini_cmd(event: GroupMessageEvent, bot: Bot):
    """@Kei Gemini <任务> → Kei 用自己的话问 Antigravity Gemini → 转述结果（仅 Sensei）"""
    if str(event.user_id) != str(SENSEI_QQ):
        await gemini_cmd.finish(
            Message("\nもう！这个是只有时老师才可以用的！"),
            at_sender=True,
        )
        return

    from plugins.llm_chat.utils import extract_user_name

    task = event.get_plaintext().strip()
    if task.lower().startswith("gemini"):
        task = task[6:].strip()

    if not task:
        await gemini_cmd.finish(
            Message(
                "格式: @Kei Gemini <任务描述>\n"
                "示例: @Kei Gemini 帮我检查一下今天的日志\n"
                "重建会话: @Kei Gemini reset"
            ),
            at_sender=True,
        )

    if task.lower() == "reset":
        existed = _reset_gemini_session()
        msg = (
            "\nSensei，已清空本地 Gemini 会话绑定，下次调用会在 Antigravity 中创建新会话。"
            if existed
            else "\nSensei，当前没有已绑定的 Gemini 会话，下次调用会直接创建新会话。"
        )
        await gemini_cmd.finish(Message(msg), at_sender=True)
        return

    nb_logger.info(f"[Agent] @Kei Gemini 指令: {task[:200]}")
    sender_name = extract_user_name(event)
    _, reply = await run_gemini_task(
        task,
        group_id=event.group_id,
        sender_name=sender_name,
        ev_time=event.time,
        bot=bot,
        log_user_msg=True,
    )
    await gemini_cmd.finish(Message(f"\n{reply}"), at_sender=True)


# ══════════════════════════════════════════════════════
#  @Kei remind — 直接调用定时消息
# ══════════════════════════════════════════════════════

def _remind_rule(event: GroupMessageEvent) -> bool:
    return event.get_plaintext().strip().lower().startswith("remind")

remind_cmd = on_message(
    rule=to_me() & Rule(_remind_rule),
    priority=3, block=True,
)

# 时间模式：匹配在消息开头的各种时间表达
_REMIND_TIME_PATTERNS = [
    r'(\d+\s*秒后)\s*',
    r'(\d+\s*分钟后)\s*',
    r'(\d+\s*小时后)\s*',
    r'(\d+:\d{2})\s*',
    r'((?:晚上|下午|中午|早上|上午)?\d+点(?:半)?)\s*',
    r'(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)\s*',
]


def _split_time_from_msg(text: str) -> tuple[str | None, str]:
    """从消息中分离时间表达式和内容。返回 (时间字符串, 内容)"""
    for pattern in _REMIND_TIME_PATTERNS:
        m = re.match(pattern, text)
        if m:
            time_str = m.group(1).strip()
            content = text[m.end():].strip()
            return time_str, content
    return None, text


async def schedule_reminder_for_user(
    time_str: str,
    content: str,
    *,
    group_id: int,
    user_id: int | str,
) -> tuple[bool, str]:
    """为指定用户设定一次定时提醒（到点会自动 @ 该用户；供 @Kei remind 与 set_reminder 工具共用）"""
    from plugins.llm_chat.client import llm_client

    kei_content = content.strip()
    if kei_content and llm_client.available:
        r = await llm_client.chat(
            messages=[{
                "role": "system",
                "content": (
                    "你是 Kei（天童ケイ），傲娇的 AI 少女。\n"
                    "你的任务是把一条提醒消息改写成你自己说话的风格。\n"
                    "这是提醒消息本身，不是聊天对话。不要回复、不要确认、不要发表情。\n\n"
                    f"改写下面这句话：\n「{kei_content}」\n\n"
                    "只输出改写后的文本。"
                ),
            }],
            max_tokens=60,
            # 内部改写任务，额度只有 60，开了 thinking 会被思考吃光
            enable_thinking=False,
        )
        rephrased = (r.get("content") or "").strip()
        if rephrased:
            kei_content = rephrased

    sched_result = await _execute_schedule_message(
        content=kei_content,
        time_str=time_str,
        group_id=group_id,
        at_user=str(user_id),
    )
    ok = not sched_result.startswith("[schedule_message:")
    return ok, sched_result


@remind_cmd.handle()
async def handle_remind_cmd(event: GroupMessageEvent, bot: Bot):
    """@Kei remind <时间> <内容> — 直接设定定时消息"""
    from plugins.llm_chat.client import llm_client

    text = event.get_plaintext().strip()
    if text.lower().startswith("remind"):
        text = text[6:].strip()

    if not text:
        await remind_cmd.finish(
            Message(
                "格式: @Kei remind <时间> <内容>\n"
                "示例: @Kei remind 2分钟后 提醒我喝水\n"
                "      @Kei remind 晚上8点 提醒我下班打卡\n"
                "      @Kei remind 13:00 午休时间到啦"
            ),
            at_sender=True,
        )

    time_str, content = _split_time_from_msg(text)

    if not time_str or not content:
        await remind_cmd.finish(
            Message(
                "没看懂时间格式呢……\n"
                "用法: @Kei remind <时间> <内容>\n"
                "支持: 5分钟后 / 晚上8点 / 13:30 / 1小时后"
            ),
            at_sender=True,
        )

    nb_logger.info(f"[Agent] @Kei remind: time={time_str} content={content[:100]}")

    # 构建上下文（与普通 @Kei 一致，含 persona + 长期记忆 + 短期记忆）
    from plugins.llm_chat.memory import memory as mem_mgr
    from plugins.llm_chat.utils import extract_user_name
    sender_name = extract_user_name(event)
    msgs = mem_mgr.build_context(event.group_id, text, sender_name, event.time)

    ok, sched_result = await schedule_reminder_for_user(
        time_str,
        content,
        group_id=event.group_id,
        user_id=event.user_id,
    )
    if not ok:
        await remind_cmd.finish(Message(f"\n{sched_result}"), at_sender=True)
        return

    # 2. 确认回复（立即发给用户的确认）
    kei_confirm = f"嗯，{time_str}我会提醒你的。"
    if llm_client.available:
        ctx = msgs + [{
            "role": "system",
            "content": (
                f"有人让你设定了一个定时提醒：{time_str}后，{content}。"
                "请以 Kei 的身份用傲娇的语气确认收到了，1句话。直接输出。"
            ),
        }]
        r = await llm_client.chat(
            messages=ctx, max_tokens=100,
            # 同上：内部确认语，100 token 不够思考吃
            enable_thinking=False,
        )
        confirm = (r.get("content") or "").strip()
        if confirm:
            kei_confirm = confirm

    await remind_cmd.finish(Message(f"\n{kei_confirm}"), at_sender=True)


# ══════════════════════════════════════════════════════
#  @Kei daily — 每日公告
# ══════════════════════════════════════════════════════

def _daily_rule(event: GroupMessageEvent) -> bool:
    return event.get_plaintext().strip().lower().startswith("daily")

daily_cmd = on_message(
    rule=to_me() & Rule(_daily_rule),
    priority=3, block=True,
)


def _normalize_hhmm(raw: str) -> tuple[str, int, int] | None:
    """把 '8:00' / '08:00' / '800' / '0800' 标准化为 ('0800', 8, 0)"""
    s = (raw or "").strip().replace("：", ":")
    m = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
    elif re.match(r"^\d{3,4}$", s):
        s4 = s.zfill(4)
        hour, minute = int(s4[:2]), int(s4[2:])
    else:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return f"{hour:02d}{minute:02d}", hour, minute


def configure_daily_schedule(
    group_id: int,
    time_str: str = "",
    content: str = "",
    *,
    style: str = "exact",
    off: bool = False,
) -> tuple[bool, str]:
    """设定或关闭本群每日公告（供 @Kei daily 与 set_daily_schedule 工具共用）

    style:
      - "exact"：到点原封不动发送 content（预制菜）
      - "kei"：存为 `kei:{content}`，每天到点由 Kei 现场组织语气（现炒现做）
    """
    from ..monitor.database import get_setting, set_setting
    from plugins.monitor.scheduler import scheduler
    from apscheduler.triggers.cron import CronTrigger

    key = f"daily_msg_{group_id}"
    job_id = f"daily_{group_id}"
    old_val = get_setting(key, "")

    if off or (time_str or "").strip().lower() == "off":
        set_setting(key, "")
        try:
            scheduler.remove_job(job_id)
        except Exception:
            pass
        nb_logger.info(f"[Agent] 每日公告已关闭 group={group_id}")
        return True, "已关闭本群每日公告。"

    parsed = _normalize_hhmm(time_str)
    if parsed is None:
        return False, "时间格式错误，请用 HHMM 或 HH:MM 格式（如 0800 或 08:00）。"
    hhmm, hour, minute = parsed

    clean_content = (content or "").strip()
    if not clean_content:
        return False, "每日公告内容不能为空。"

    use_kei = (style or "exact").strip().lower() == "kei"
    stored_content = f"{DAILY_KEI_PREFIX}{clean_content}" if use_kei else clean_content
    set_setting(key, f"{hhmm}|{stored_content}")

    if not scheduler.running:
        scheduler.start()

    scheduler.add_job(
        _send_daily_callback,
        CronTrigger(hour=hour, minute=minute, timezone=_TZ_CST),
        id=job_id,
        args=[group_id, stored_content],
        replace_existing=True,
    )

    mode_label = "Kei 现场组织语气" if use_kei else "原封不动直发"
    overwrite_note = ""
    if old_val and "|" in old_val:
        old_t = old_val.split("|", 1)[0]
        if len(old_t) == 4:
            overwrite_note = f"（已覆盖原先 {old_t[:2]}:{old_t[2:]} 的每日公告）"

    nb_logger.info(
        f"[Agent] 每日公告 group={group_id} {hhmm} style={'kei' if use_kei else 'exact'} "
        f"content={clean_content[:50]}"
    )
    return (
        True,
        f"已设定每日公告：{hhmm[:2]}:{hhmm[2:]}（{mode_label}）→ 「{clean_content}」{overwrite_note}",
    )


@daily_cmd.handle()
async def handle_daily(event: GroupMessageEvent):
    """@Kei daily <HHMM> <内容> — 设定每日定时公告；@Kei daily off — 关闭"""
    text = event.get_plaintext().strip()
    if text.lower().startswith("daily"):
        text = text[5:].strip()

    if not text or text.lower() == "off":
        _, msg = configure_daily_schedule(event.group_id, off=True)
        await daily_cmd.finish(Message(f"\n{msg}"), at_sender=True)
        return

    parts = text.split(None, 1)
    if len(parts) < 2 or not re.match(r"^\d{3,4}$", parts[0]):
        await daily_cmd.finish(
            Message("格式: @Kei daily <时间> <内容>\n"
                    "示例: @Kei daily 0800 早上好\n"
                    "关闭: @Kei daily off"),
            at_sender=True,
        )
        return

    ok, msg = configure_daily_schedule(event.group_id, parts[0], parts[1].strip(), style="exact")
    await daily_cmd.finish(Message(f"\n{msg}" if ok else msg), at_sender=True)


# ══════════════════════════════════════════════════════
#  生命周期
# ══════════════════════════════════════════════════════

_SEED_MEMORY_KEY = "Gemini"


async def _seed_kei_gemini_memory():
    """启动时 seed Kei-Gemini 关系记忆（先去重）"""
    from plugins.llm_chat.database import search_memory, save_memory

    existing = search_memory(_SEED_MEMORY_KEY, limit=5)
    for mem in existing:
        if "Gemini" in mem and ("搭档" in mem or "对话" in mem or "请教" in mem):
            return  # 已存在，跳过

    save_memory(
        "Gemini 是我在 Antigravity 里的平等技术搭档，擅长深度分析和本机任务处理。"
        "当老师使用 @Kei Gemini 指令或明确委托我通过工具联系 Gemini 时，我会去联系 Gemini 对接或帮忙。",
        importance=1.0,
    )
    nb_logger.info("[Agent] 已 seed Kei-Gemini 关系记忆")


async def _restore_scheduled():
    """启动时恢复未执行的定时消息"""
    from plugins.monitor.scheduler import scheduler

    now = datetime.now(_TZ_CST)
    pending = get_pending_messages()
    if not pending:
        return

    if not scheduler.running:
        scheduler.start()

    restored = 0
    for msg in pending:
        msg_id = msg["id"]
        trigger_str = msg["trigger_at"]

        try:
            trigger_dt = datetime.strptime(trigger_str, "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            continue
        trigger_dt = trigger_dt.replace(tzinfo=_TZ_CST)

        job_id = f"scheduled_msg_{msg_id}"

        if trigger_dt <= now:
            # 已过期 → 延迟 3s 补发
            nb_logger.info(f"[Agent] 补发过期定时消息 [id={msg_id}]")
            scheduler.add_job(
                _send_scheduled_callback,
                "date",
                run_date=now + timedelta(seconds=3),
                id=job_id,
                args=[msg["group_id"], msg["content"], msg.get("at_user"), msg_id],
                replace_existing=True,
            )
        else:
            scheduler.add_job(
                _send_scheduled_callback,
                "date",
                run_date=trigger_dt,
                id=job_id,
                args=[msg["group_id"], msg["content"], msg.get("at_user"), msg_id],
                replace_existing=True,
            )
        restored += 1

    nb_logger.info(f"[Agent] 恢复了 {restored} 条定时消息")


driver = get_driver()


@driver.on_startup
async def _agent_startup():
    """Agent 插件启动流程"""
    init_agent_db()
    await _seed_kei_gemini_memory()
    await _restore_scheduled()
    await _restore_daily_schedules()
    nb_logger.info("[Agent] 插件已启动")
