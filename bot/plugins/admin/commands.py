"""群管理命令 - add / list / remove / status"""

import random
from pathlib import Path

from nonebot import on_message, on_notice, get_bot, logger as nb_logger
from nonebot.adapters.onebot.v11 import (
    Bot, GroupMessageEvent, Message, MessageSegment, PokeNotifyEvent,
)
from nonebot.rule import to_me, startswith

from config import config, VERSION, SENSEI_QQ
from ..monitor.database import (
    add_target, find_target, remove_target, list_targets,
    get_setting, set_setting, update_target_name,
)
from ..monitor.scheduler import reload_targets, SOURCE_FACTORY as _SOURCE_FACTORY

# 平台别名：用户能少打几个字。内部一律存完整 key。
PLATFORM_ALIASES = {
    "pixiv": "pixiv_illust",
    "px": "pixiv_illust",
}

# 平台上显示用的短名
PLATFORM_SHORT_NAMES = {
    "bilibili_dynamic": "B站动态",
    "bilibili_live": "B站直播",
    "douyu_live": "斗鱼直播",
    "pixiv_illust": "Pixiv",
}

# ─── 命令规则：@机器人 + 命令前缀 ─────────────────────────────
status_cmd = on_message(rule=to_me() & startswith("status"), priority=3)
# 余额查询：仅 Sensei，直接打一次官方接口拿真实值（用于刚充完钱懒得等轮询的场景）
balance_cmd = on_message(rule=to_me() & startswith("balance"), priority=3)
add_cmd = on_message(rule=to_me() & startswith("add"), priority=5)
list_cmd = on_message(rule=to_me() & startswith("list"), priority=5)
# Pixiv 订阅单独一条命令：订阅数可能上百，不能和 list 混在一起
pixivlist_cmd = on_message(rule=to_me() & startswith("pixivlist"), priority=5)
remove_cmd = on_message(rule=to_me() & startswith("remove"), priority=5)
help_cmd = on_message(rule=to_me() & startswith("help"), priority=5)
hello_cmd = on_message(rule=to_me() & startswith("hello"), priority=5)
chat_cmd = on_message(rule=to_me() & startswith("chat"), priority=5)
suicide_cmd = on_message(rule=to_me() & startswith("kawaii"), priority=5)
# 兜底：被 @ 但无匹配指令
unknown_cmd = on_message(rule=to_me(), priority=99)


async def add_monitor_target(
    group_id: int,
    platform_raw: str,
    target_id_raw: str,
) -> tuple[bool, str]:
    """校验并添加本群监测目标、解析显示名并刷新调度器（供 @Kei add 与 add_monitor 工具共用）"""
    platform = PLATFORM_ALIASES.get(platform_raw.strip().lower(), platform_raw.strip().lower())
    target_id = str(target_id_raw).strip()

    valid_platforms = {"bilibili_dynamic", "bilibili_live", "douyu_live", "pixiv_illust"}
    if platform not in valid_platforms:
        return (
            False,
            f"不支持的平台: {platform_raw}\n"
            f"支持: {', '.join(sorted(valid_platforms))}（也可直接用 pixiv 指代 pixiv_illust）",
        )

    try:
        target_id_int = int(target_id)
    except ValueError:
        return False, "目标ID必须是数字"

    # 先查一次：重复订阅在库层面不可能发生（UNIQUE 会把它退化成 UPDATE），
    # 但提示语要说得准 ——「本来就在订阅里」和「新加成功」是两件事
    existing = find_target(group_id, platform, str(target_id_int))

    rid = add_target(group_id, platform, str(target_id_int), "")
    name_text = (existing or {}).get("target_name") or str(target_id_int)

    # 尝试解析显示名（主播名/用户名）
    try:
        cls = _SOURCE_FACTORY.get(platform)
        if cls:
            source = cls(str(target_id_int), group_id)
            display = await source.get_display_name()
            if display and display != str(target_id_int):
                update_target_name(rid, display)
                name_text = display
    except Exception:
        pass

    if existing is None:
        reply = f"Sensei，已添加监测目标。[{platform}] {name_text} ({target_id_int})"
    elif existing.get("enabled") == 1:
        reply = f"Sensei，[{platform}] {name_text} ({target_id_int}) 本来就在订阅里，没有重复添加。"
    else:
        reply = f"Sensei，已重新启用之前的订阅。[{platform}] {name_text} ({target_id_int})"

    await reload_targets()
    return True, reply


@add_cmd.handle()
async def handle_add(event: GroupMessageEvent):
    """添加监测目标

    格式: add <platform> <target_id>
    示例: add bilibili_dynamic 436742
          add bilibili_live 436742
          add douyu_live 617916
    """
    text = event.get_plaintext().strip()
    parts = text.split()
    if len(parts) < 3:
        await add_cmd.finish(
            Message("格式: add <平台> <目标ID>\n"
                    "示例: add bilibili_dynamic 436742\n"
                    "      add bilibili_live 436742\n"
                    "      add douyu_live 617916\n"
                    "      add pixiv 38297201   （Pixiv 画师 UID）"),
            at_sender=True,
        )

    ok, reply = await add_monitor_target(event.group_id, parts[1], parts[2])
    await add_cmd.finish(Message(f"\n{reply}" if ok else reply), at_sender=True)


def get_list_text(group_id: int) -> str:
    """生成本群 B站/斗鱼 监测列表文本（供 @Kei list 与 list_monitors 工具共用）"""
    all_t = list_targets()
    targets = [
        t for t in all_t
        if t["group_id"] == group_id and t["platform"] != "pixiv_illust"
    ]
    pixiv_total = sum(
        1 for t in all_t
        if t["group_id"] == group_id and t["platform"] == "pixiv_illust"
    )

    if not targets and not pixiv_total:
        return "\nSensei，目前暂无监测目标。"

    lines = ["\nSensei，以下是正在监测的目标。"]
    for idx, t in enumerate(targets, 1):
        tid = t["target_id"]
        name = t.get("target_name") or ""
        if name and name != tid:
            display = f"{name} ({tid})"
        else:
            display = tid
        plat = t["platform"]
        plat_short = PLATFORM_SHORT_NAMES.get(plat, plat)
        lines.append(f"  {idx}. [{plat_short}] {display}")

    if pixiv_total:
        lines.append("")
        lines.append(f"另有 {pixiv_total} 个 Pixiv 订阅，用 pixivlist 查看。")

    return "\n".join(lines)


@list_cmd.handle()
async def handle_list(event: GroupMessageEvent):
    """列出本群监测目标（**不含 Pixiv**，Pixiv 走 pixivlist）"""
    await list_cmd.finish(
        Message(get_list_text(event.group_id)),
        at_sender=True,
    )


# ─── Pixiv 订阅列表（分页）────────────────────────────────

PIXIV_LIST_PAGE_SIZE = 50


def paginate_pixiv(targets: list[dict], page: int,
                   page_size: int = PIXIV_LIST_PAGE_SIZE) -> dict:
    """把 Pixiv 订阅切成页（纯函数，方便单测）

    返回 dict：
      empty=True            → 该群没有 Pixiv 订阅
      ok=False（非 empty）  → 页码越界，带 pages/total 供提示
      ok=True               → items / start / end / pages / total / offset
    """
    total = len(targets)
    if total == 0:
        return {"ok": False, "empty": True, "total": 0, "pages": 0}

    pages = (total + page_size - 1) // page_size
    if page < 1 or page > pages:
        return {"ok": False, "empty": False, "total": total,
                "pages": pages, "page": page}

    start = (page - 1) * page_size
    end = min(start + page_size, total)
    return {
        "ok": True, "empty": False, "page": page, "pages": pages,
        "total": total, "start": start + 1, "end": end,
        "offset": start, "items": targets[start:end],
    }


async def send_pixiv_list_page(
    group_id: int,
    bot: Bot,
    page: int = 1,
) -> tuple[bool, str, int]:
    """发送本群 Pixiv 订阅指定页（优先单层 QQ 合并转发卡片，失败回退文本）

    返回 `(sent_forward, text_payload, total_pages)`：
    - 若已通过合并转发直接发出，`sent_forward=True`；
    - 若空列表、页码越界或转发失败需文本回复，`sent_forward=False`，`text_payload` 为文本内容。
    """
    targets = [
        t for t in list_targets()
        if t["group_id"] == group_id and t["platform"] == "pixiv_illust"
    ]
    info = paginate_pixiv(targets, page)

    if info.get("empty"):
        return False, "Sensei，本群还没有 Pixiv 订阅。\n用 add pixiv <画师UID> 添加。", 0

    if not info["ok"]:
        return (
            False,
            f"页码超出范围。共 {info['pages']} 页（{info['total']} 个订阅），请用 1 ~ {info['pages']}。",
            info["pages"],
        )

    lines = [f"Pixiv 订阅  {info['start']}–{info['end']} / 共 {info['total']}"]
    for i, t in enumerate(info["items"], start=info["offset"] + 1):
        name = (t.get("target_name") or "").strip()
        tid = t["target_id"]
        lines.append(f"{i}. {name} ({tid})" if name and name != tid else f"{i}. {tid}")

    nav = []
    if info["page"] > 1:
        nav.append(f"上一页：pixivlist {info['page'] - 1}")
    if info["page"] < info["pages"]:
        nav.append(f"下一页：pixivlist {info['page'] + 1}")
    lines.append("")
    lines.append("  |  ".join(nav) if nav else "这是唯一一页。")

    body = "\n".join(lines)
    node = {
        "type": "node",
        "data": {
            "name": "Kei",
            "uin": str(bot.self_id),
            "content": [MessageSegment.text(body)],
        },
    }
    preview = {
        "source": f"Pixiv 订阅 {info['start']}–{info['end']} / 共 {info['total']}",
        "news": [{"text": f"第 {info['page']}/{info['pages']} 页"}],
        "summary": "查看 1 条转发消息",
    }

    try:
        await bot.call_api(
            "send_group_forward_msg",
            group_id=group_id,
            messages=[node],
            **preview,
        )
        return True, body, info["pages"]
    except Exception as e:
        nb_logger.warning(f"pixivlist 合并转发失败，回退文本: {e!r}")
        return False, body, info["pages"]


@pixivlist_cmd.handle()
async def handle_pixivlist(event: GroupMessageEvent, bot: Bot):
    """Pixiv 订阅列表，合并转发 + 分页

    不带参数 = 第 1 页；每页 50 个；排序按添加顺序（id 升序）——
    这样新增订阅只追加到末尾，前面的页永远稳定。
    """
    text = event.get_plaintext().strip()
    parts = text.split()

    page = 1
    if len(parts) >= 2:
        if not parts[1].isdigit():
            await pixivlist_cmd.finish(
                Message("格式: pixivlist [页码]\n例如 pixivlist 2"),
                at_sender=True,
            )
        page = int(parts[1])

    sent_forward, body, _ = await send_pixiv_list_page(event.group_id, bot, page=page)
    if not sent_forward:
        await pixivlist_cmd.finish(Message("\n" + body), at_sender=True)

    await pixivlist_cmd.finish()


@remove_cmd.handle()
async def handle_remove(event: GroupMessageEvent):
    """移除监测目标（仅群主/管理员可用）

    两种格式：
      remove <序号>          → 序号来自 list（不含 Pixiv）
      remove pixiv <UID>     → 按画师 UID 精确移除，也可以用名字模糊匹配
    """
    # 权限校验：仅群主或管理员可用
    if event.sender.role not in ("owner", "admin"):
        await remove_cmd.finish(
            Message("\n正因如此，你没有资格啊。"),
            at_sender=True,
        )

    text = event.get_plaintext().strip()
    parts = text.split()

    # ── 形式一：remove pixiv <uid / 名字> ──
    if len(parts) >= 3 and parts[1].lower() in PLATFORM_ALIASES:
        key = parts[2].strip()
        pixiv = [
            t for t in list_targets()
            if t["group_id"] == event.group_id and t["platform"] == "pixiv_illust"
        ]
        match = [t for t in pixiv if t["target_id"] == key]
        if not match:
            match = [t for t in pixiv if key in (t.get("target_name") or "")]

        if not match:
            await remove_cmd.finish(
                Message(f"❌ 本群没有订阅 {key}\n用 pixivlist 查看当前订阅"),
                at_sender=True,
            )
        if len(match) > 1:
            names = "\n".join(
                f"  · {t.get('target_name') or t['target_id']} ({t['target_id']})"
                for t in match[:10]
            )
            await remove_cmd.finish(
                Message(f"匹配到 {len(match)} 个，请改用 UID 精确移除：\n{names}"),
                at_sender=True,
            )

        target = match[0]
        remove_target(target["id"])
        display = target.get("target_name") or target["target_id"]
        await remove_cmd.send(
            Message(f"\nSensei，已移除 Pixiv 订阅。{display} ({target['target_id']})"),
            at_sender=True,
        )
        await reload_targets()
        return

    # ── 形式二：remove <序号>（只数 list 里显示的目标）──
    if len(parts) < 2 or not parts[1].strip().isdigit():
        await remove_cmd.finish(
            Message("格式: remove <序号>        使用 list 查看\n"
                    "      remove pixiv <UID>  用 pixivlist 查看"),
            at_sender=True,
        )

    idx = int(parts[1].strip())
    # 必须和 list 用同一套过滤，否则序号错位会删错目标
    targets = [
        t for t in list_targets()
        if t["group_id"] == event.group_id and t["platform"] != "pixiv_illust"
    ]

    if idx < 1 or idx > len(targets):
        await remove_cmd.finish(
            Message(f"❌ 序号 {idx} 不存在，使用 list 查看有效序号"),
            at_sender=True,
        )

    target = targets[idx - 1]
    remove_target(target["id"])
    await remove_cmd.send(
        Message(f"\nSensei，已移除监测目标。[{target['platform']}] {target['target_id']}"),
        at_sender=True,
    )

    # 刷新调度器
    await reload_targets()


CHAT_MSGS = [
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
]

@chat_cmd.handle()
async def handle_chat(event: GroupMessageEvent):
    """闲聊模式"""
    await chat_cmd.finish(
        Message(f"\n{random.choice(CHAT_MSGS)}"),
        at_sender=True,
    )

SUICIDE_GIF = Path(__file__).resolve().parent.parent.parent / "kei_suicide.gif"


@suicide_cmd.handle()
async def handle_suicide(event: GroupMessageEvent):
    """自杀指令：禁言指令者 1 分钟 + 发送 GIF"""
    # 先发文字消息
    await suicide_cmd.send(
        Message("呜……今天必须要跟老师同归于尽！我要先杀了老师再自杀！"),
        at_sender=True,
    )

    # 禁言指令者 1 分钟
    try:
        bot = get_bot()
        await bot.call_api(
            "set_group_ban",
            group_id=event.group_id,
            user_id=event.user_id,
            duration=60,
        )
    except Exception:
        pass  # 禁言失败不阻断（bot 可能没有管理员权限）

    # 发送 GIF
    if SUICIDE_GIF.exists():
        await suicide_cmd.send(
            MessageSegment.image(str(SUICIDE_GIF.resolve())),
        )
    await suicide_cmd.finish()

STATUS_MSGS = [
    "えっ？私がちゃんといるのか確認するのが仕事？\n诶？确认我是否好好待着就是你的工作内容吗？",
    "心配しないでください。私が消えることはありません。\n别担心。我是不会消失的。",
    "この身体……結構よくできた気がします。\n这个身体……感觉做的相当不错呢。",
    "自分の身体を持つのは……不便なことでもあるんですね……\n拥有自己的身体……也有不方便的地方呢……",
]

def get_status_text(group_id: int) -> str:
    """生成系统运行状态文本（供 @Kei status 与 get_status 工具共用）"""
    import time as _time
    from ..monitor import _startup_time

    all_targets = list_targets()
    group_targets = [t for t in all_targets if t["group_id"] == group_id]

    if _startup_time is None:
        uptime = "刚刚启动"
    else:
        minutes = int((_time.time() - _startup_time) / 60)
        if minutes < 1:
            uptime = "不到1分钟"
        elif minutes < 60:
            uptime = f"{minutes} 分钟"
        else:
            h = minutes // 60
            m = minutes % 60
            uptime = f"{h} 小时 {m} 分钟"

    lines = [
        "\nSensei，以下是监测系统状态。",
        "",
        f"系统内核: v{VERSION}",
        f"对话引擎: {config.llm_provider_label} ({config.llm_model})",
        f"监测目标: {len(all_targets)} 个",
        f"本群目标: {len(group_targets)} 个",
        f"运行时长: {uptime}",
        "",
        random.choice(STATUS_MSGS),
    ]
    return "\n".join(lines)


@status_cmd.handle()
async def handle_status(event: GroupMessageEvent):
    """查看机器人运行状态"""
    await status_cmd.finish(
        Message(get_status_text(event.group_id)),
        at_sender=True,
    )


@balance_cmd.handle()
async def handle_balance(event: GroupMessageEvent):
    """查看当前 LLM 供应商的余额 / 账务估算（仅 Sensei）

    - DeepSeek：**直接打官方接口**，不读本地快照 —— 刚充完钱懒得等下一次轮询时用。
    - Gemini：无官方余额接口，自动切换为本地 Gemini 月度账务与用量估算。
    """
    if str(event.user_id) != SENSEI_QQ:
        await balance_cmd.finish(
            Message("\n这个只有老师能看。"),
            at_sender=True,
        )

    if config.is_gemini:
        from ..llm_chat import get_gemini_billing_summary

        summary = get_gemini_billing_summary()
        await balance_cmd.finish(
            Message(
                "\nSensei，以下是当前 Gemini API 账务与用量估算。\n\n"
                f"{summary}"
            ),
            at_sender=True,
        )

    # 延迟导入：monitor.balance 会在导入时读 config，放函数里不影响插件加载顺序
    from ..monitor.balance import fetch_balance

    snap = await fetch_balance()
    if snap is None:
        await balance_cmd.finish(
            Message(
                "\nSensei，余额查询失败。\n"
                "可能是 API Key 未配置、当前供应商不是 DeepSeek，或者网络不通。"
            ),
            at_sender=True,
        )

    lines = [
        "\nSensei，DeepSeek 账户余额如下。",
        "",
        f"当前余额: ¥{snap.total:.2f}",
        f"充值额度: ¥{snap.topped_up:.2f}",
        f"赠送额度: ¥{snap.granted:.2f}",
        f"可用状态: {'正常' if snap.is_available else '额度已耗尽'}",
        "",
        f"播报群: {', '.join(str(g) for g in config.balance_alert_groups) or '未配置'}",
        f"提醒阈值: ¥{config.balance_low_threshold:.2f}"
        f"（严重 ¥{config.balance_critical_threshold:.2f}）",
        f"轮询间隔: {config.balance_poll_interval // 60} 分钟"
        f"（低于严重阈值 ¥{config.balance_critical_threshold:.2f} 后 "
        f"{config.balance_wait_poll_interval} 秒）",
    ]
    await balance_cmd.finish(
        Message("\n".join(lines)),
        at_sender=True,
    )


@hello_cmd.handle()
async def handle_hello(event: GroupMessageEvent):
    """开关启动问候"""
    text = event.get_plaintext().strip()
    parts = text.split()
    if len(parts) < 2:
        await hello_cmd.finish(
            Message("格式: hello ON 或 hello OFF"),
            at_sender=True,
        )
    arg = parts[1].upper()
    key = f"greeting_{event.group_id}"
    if arg == "ON":
        set_setting(key, "1")
        await hello_cmd.finish(
            Message("\nSensei，监测系统启动确认已开启。"),
            at_sender=True,
        )
    elif arg == "OFF":
        set_setting(key, "0")
        await hello_cmd.finish(
            Message("\nSensei，监测系统启动确认已关闭。"),
            at_sender=True,
        )
    else:
        await hello_cmd.finish(
            Message("格式: hello ON 或 hello OFF"),
            at_sender=True,
        )


def get_help_text() -> str:
    """生成公开帮助菜单文本（供 @Kei help 显式指令与自然语言 show_help 工具共用）"""
    lines = [
        "\n先生の頼みなら……仕方ありませんね。\n既然是老师的请求……那就没办法了呢。",
        "",
        "help  -  显示帮助信息",
        "status  -  显示系统运行状态",
        "chat  -  和Kei聊天",
        "kawaii  -  夸一夸Kei",
        "hello ON/OFF  -  开关启动问候",
        "list  -  显示本群监测列表（B站/斗鱼）",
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
        "私は力になれましたか？\n我能帮上忙吗？",
    ]
    return "\n".join(lines)


@help_cmd.handle()
async def handle_help(event: GroupMessageEvent):
    """显示帮助信息"""
    await help_cmd.finish(
        Message(get_help_text()),
        at_sender=True,
    )




UNKNOWN_MSGS = [
    "何ですか？用がないなら呼ばないでください。\n什么事？如果没事的话请不要叫我。",
    "どうかしました？えっ？呼んでみただけ……ですか？\n怎么了？诶？只是喊我一下……是吗？",
    "特に用がないなら呼ばないでください！\n没什么特别的事就别喊我！",
    "な、なんですか！？何か言ってほしいんですか！？\n干什么！？想让我说点什么吗！？",
    "なんでいきなり撫でるんですか！？\n突然摸我干什么！？",
    "他に必要な物はありませんか？あまり悩む時間は残されていません。\n请问还要其他东西吗？我们还能犹豫的时间不多了。",
]


# 拍一拍处理
poke_handler = on_notice()


@poke_handler.handle()
async def handle_poke(event: PokeNotifyEvent):
    """群内 Kei 被拍一拍时回拍 + 回复"""
    if not event.group_id:
        return
    if str(event.target_id) != str(event.self_id):
        return  # 拍的别人，不回复
    # 先回拍
    try:
        from nonebot import get_bot
        bot = get_bot()
        await bot.call_api(
            "group_poke",
            group_id=event.group_id,
            user_id=event.user_id,
        )
    except Exception:
        pass  # 回拍失败不阻断
    await poke_handler.finish(
        Message(f"{MessageSegment.at(event.user_id)}\n{random.choice(UNKNOWN_MSGS)}"),
    )


@unknown_cmd.handle()
async def handle_unknown(event: GroupMessageEvent):
    """兜底：被 @ 但无匹配指令"""
    await unknown_cmd.finish(
        Message(f"\n{random.choice(UNKNOWN_MSGS)}"),
        at_sender=True,
    )
