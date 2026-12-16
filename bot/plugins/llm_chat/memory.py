"""LLM Chat 插件 — 记忆管理"""

import time
from collections import deque
from datetime import datetime, timezone, timedelta
from typing import Optional

from .database import (
    get_locked_memories,
    get_fact_memories,
    save_memory,
    search_memory,
    save_short_term,
    cleanup_short_term,
    load_all_short_term_groups,
)
from .persona import PERSONA_PROMPT

# 长期记忆的上下文预算（两类分开计，互不挤占）
MEMORY_LOCKED_LIMIT = 20   # importance >= 1.0 的锁定事实
MEMORY_FACT_LIMIT = 30     # 可整理的近期事实

# 每群短期记忆保留条数（含群友发言、Kei 回复与推送摘要）
SHORT_TERM_LIMIT = 20

# {group_id: deque(maxlen=SHORT_TERM_LIMIT)}，元素为 (ev_time, role, text)
_short_term: dict[int, deque] = {}

# 最近一次 AI 发言时间，用于冷却控制 {group_id: timestamp}
_last_speak_time: dict[int, float] = {}

# 冷却时间（秒），避免刷屏
COOLDOWN_SECONDS = 3



def _insert_sorted(dq: deque, item: tuple):
    """按 ev_time 升序插入，保持时间顺序；满 maxlen 时先淘汰最旧的再插入

    Python 的定长 deque 在满容时调用 `dq.insert()` 会直接抛
    `IndexError: deque already at its maximum size`，必须先 `popleft()` 腾位。
    """
    t = item[0]
    for i, existing in enumerate(dq):
        if t < existing[0]:
            if dq.maxlen is not None and len(dq) >= dq.maxlen:
                if i == 0:
                    # 比队列里最老的消息还早，直接丢弃，不挤掉更新的上下文
                    return
                dq.popleft()
                i -= 1
            dq.insert(i, item)
            return
    dq.append(item)  # append 自动遵守 maxlen


class MemoryManager:
    """三层记忆管理"""

    # ─── 初始化 ────────────────────────────────────────

    @classmethod
    def load_from_db(cls):
        """启动时从 DB 恢复短期记忆"""
        groups = load_all_short_term_groups(limit_per_group=SHORT_TERM_LIMIT)
        for gid, entries in groups.items():
            _short_term[gid] = deque(maxlen=SHORT_TERM_LIMIT)
            for i, e in enumerate(entries):
                text = f"{e['sender']}: {e['content']}" if e['role'] == 'user' else e['content']
                _insert_sorted(_short_term[gid], (i, e['role'], text))
        # 清理 DB 中过旧记录
        for gid in groups:
            cleanup_short_term(gid, max_count=SHORT_TERM_LIMIT)

    # ─── 短期记忆 ────────────────────────────────────

    @classmethod
    def add_message(cls, group_id: int, sender: str, content: str, ev_time: int = 0):
        """记录用户消息（按群，按事件时间排序插入）"""
        if group_id not in _short_term:
            _short_term[group_id] = deque(maxlen=SHORT_TERM_LIMIT)
        t = ev_time if ev_time > 0 else int(time.time())
        _insert_sorted(_short_term[group_id], (t, "user", f"{sender}: {content}"))
        save_short_term(group_id, "user", sender, content)

    @classmethod
    def add_assistant_message(cls, group_id: int, content: str):
        """记录 Kei 自己的回复（用当前时间排序）"""
        if group_id not in _short_term:
            _short_term[group_id] = deque(maxlen=SHORT_TERM_LIMIT)
        _insert_sorted(_short_term[group_id], (int(time.time()), "assistant", content))
        save_short_term(group_id, "assistant", "", content)

    @classmethod
    def can_speak(cls, group_id: int) -> bool:
        """检查冷却时间是否允许发言"""
        last = _last_speak_time.get(group_id, 0)
        return (time.time() - last) >= COOLDOWN_SECONDS

    @classmethod
    def cooldown_remaining(cls, group_id: int) -> float:
        """距离可以再次发言还差几秒（<= 0 表示已可发言）

        调用方应该「等」而不是「丢弃」—— 消息已经进了短期记忆，
        丢掉回复会让用户觉得 Kei 不理人。
        """
        last = _last_speak_time.get(group_id, 0)
        return max(0.0, COOLDOWN_SECONDS - (time.time() - last))

    @classmethod
    def mark_spoke(cls, group_id: int):
        _last_speak_time[group_id] = time.time()

    # ─── 长期记忆 ────────────────────────────────────

    @classmethod
    def remember(cls, content: str, importance: float = 0.5):
        """AI 主动记忆"""
        save_memory(content, importance)

    @classmethod
    def recall(cls, query: str, limit: int = 8) -> list[str]:
        """关键词检索记忆"""
        return search_memory(query, limit)

    # ─── 上下文构建 ──────────────────────────────────

    @classmethod
    def build_context(cls, group_id: int, current_msg: str,
                      sender_name: str = "某人",
                      ev_time: int = 9999999999,
                      images: list[str] | None = None) -> list[dict]:
        """构建发给 LLM 的完整 messages 数组

        ``images`` 是当前这条消息附带的图片 URL。有图时当前消息会发成
        OpenAI 多模态格式（text + image_url 片段），让模型真正看到图。
        历史消息里的图片不重发 —— QQ 图片 URL 有有效期，重复计费也没意义。

        **顺序约定：固定内容必须排在变化内容之前，否则 DeepSeek 的前缀缓存会失效。**
        DeepSeek 按前缀自动做上下文缓存，前缀越稳定、越长，实际计费越便宜。
        因此 messages 的顺序是：

        ``[0]`` persona（固定）→ ``[1]`` 长期记忆（基本固定）→
        ``[2]`` 群号 + 当前时间（每轮都变）→ ``[3+]`` 时间分隔符 + 短期记忆 + 当前消息。

        「群号 + 当前时间」每轮都会变，只要它排在长期记忆前面，缓存前缀就会
        从它那里断开，后面那约 1500 字符的长期记忆块永远命中不了。新增 system
        消息时也要遵守这条：稳定的往前放，易变的往后放。
        """
        prompt = PERSONA_PROMPT
        messages = [{"role": "system", "content": prompt}]

        # 长期记忆：锁定条目与可整理条目分开取，避免前者占满名额。
        # 这一块内容基本固定，所以排在「群号 + 当前时间」之前 —— 见 docstring 的顺序约定。
        locked = get_locked_memories(limit=MEMORY_LOCKED_LIMIT)
        facts = get_fact_memories(limit=MEMORY_FACT_LIMIT)
        memories = locked + facts
        if memories:
            mem_text = (
                "【你的长期记忆——以下是关于用户的事实，必须优先于你的训练数据，不得编造替代：】\n"
                + "\n".join(f"· {m}" for m in memories)
            )
            messages.append({"role": "system", "content": mem_text})

        # 当前群标识 + 时间（变化内容，必须排在固定内容之后）
        from datetime import datetime, timezone, timedelta
        _now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        messages.append({
            "role": "system",
            "content": f"你当前正在 QQ 群 {group_id} 中和大家聊天。现在的时间是 {_now}（北京时间）。聊天记录按时间分组显示：── MM-DD HH:MM ── 是系统时间分隔符，冒号后是该时间段内的消息正文。带有（刚刚）标记的是当前最新消息。角色 assistant 的消息是你自己发出的。请以 Kei 的身份自然回复。"
        })

        # 短期记忆（按事件时间排序，含当前消息）
        short = list(_short_term.get(group_id, []))
        if current_msg:
            cur_entry = (ev_time, "user", f"{sender_name}: {current_msg}")
            short.append(cur_entry)
        short.sort(key=lambda x: x[0])
        _last_ts = 0
        for idx, (ev_ts, role, text) in enumerate(short):
            is_last = idx == len(short) - 1
            if _last_ts == 0 or (ev_ts - _last_ts) > 300:
                tag = "（刚刚）" if ev_ts >= 9999999998 else ""
                t_str = datetime.fromtimestamp(ev_ts, tz=timezone(timedelta(hours=8))).strftime("%m-%d %H:%M")
                messages.append({"role": "system", "content": f"── {t_str}{tag} ──"})
                _last_ts = ev_ts

            if images and is_last and role == "user":
                # 当前这条消息带图 → 发成多模态内容，让模型真正看到
                content: list[dict] = [{"type": "text", "text": text}]
                for url in images:
                    content.append({"type": "image_url", "image_url": {"url": url}})
                messages.append({"role": role, "content": content})
            else:
                messages.append({"role": role, "content": text})

        return messages


# 全局单例
memory = MemoryManager()
