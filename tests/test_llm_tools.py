"""LLM 自然语言工具注册、权限隔离与 show_help 端到端测试"""

import asyncio

from plugins.admin.commands import get_help_text
from plugins.llm_chat import (
    _buffer,
    _buffer_first_ts,
    _buffer_tasks,
    _buffer_version,
    _flush_buffer,
    tools as tools_mod,
)
from plugins.llm_chat.memory import _last_speak_time, _short_term
from plugins.llm_chat.database import init_llm_db
from plugins.llm_chat.tools import (
    ToolContext,
    ToolResult,
    ToolSpec,
    execute_tool_call,
    get_openai_tools,
    register_tool,
)


def _ctx(*, is_sensei: bool = True, user_id: int = 823262716) -> ToolContext:
    return ToolContext(
        group_id=1031343674,
        user_id=user_id,
        is_sensei=is_sensei,
        sender_name=f"QQ{user_id}(测试)",
    )


class TestToolRegistryAndPermissions:
    def test_show_help_registered_and_public(self):
        pub_names = {t["function"]["name"] for t in get_openai_tools(is_sensei=False)}
        assert "show_help" in pub_names

    def test_sensei_only_tool_hidden_and_blocked_for_non_sensei(self):
        async def _secret(args, ctx):
            return ToolResult(text="SECRET")

        register_tool(
            ToolSpec(
                name="_test_secret_tool",
                description="仅 Sensei 测试工具",
                parameters={"type": "object", "properties": {}},
                handler=_secret,
                sensei_only=True,
            )
        )
        try:
            pub_names = {t["function"]["name"] for t in get_openai_tools(is_sensei=False)}
            sen_names = {t["function"]["name"] for t in get_openai_tools(is_sensei=True)}
            assert "_test_secret_tool" not in pub_names
            assert "_test_secret_tool" in sen_names

            # 即使模型幻觉出受限工具名，非 Sensei 也会被二次硬拦截
            denied = asyncio.run(
                execute_tool_call(
                    {"function": {"name": "_test_secret_tool", "arguments": "{}"}},
                    _ctx(is_sensei=False, user_id=123456),
                )
            )
            assert denied is None

            allowed = asyncio.run(
                execute_tool_call(
                    {"function": {"name": "_test_secret_tool", "arguments": "{}"}},
                    _ctx(is_sensei=True),
                )
            )
            assert allowed is not None and allowed.text == "SECRET"
        finally:
            tools_mod._REGISTRY.pop("_test_secret_tool", None)

    def test_show_help_returns_same_text_as_help_command(self):
        res = asyncio.run(
            execute_tool_call(
                {"function": {"name": "show_help", "arguments": "{}"}},
                _ctx(is_sensei=False, user_id=123456),
            )
        )
        assert res is not None
        assert res.direct is True
        assert res.text == get_help_text().strip()
        assert "help  -" in res.text
        assert "status  -" in res.text
        # 不得泄漏 Sensei 专用指令
        assert "balance  -" not in res.text
        assert "KEI ON" not in res.text
        assert res.memory_summary

    def test_unknown_tool_and_bad_json_handled_gracefully(self):
        res = asyncio.run(
            execute_tool_call(
                {"function": {"name": "nonexistent_tool", "arguments": "{}"}},
                _ctx(),
            )
        )
        assert res is None

        # show_help 收到非法 JSON 参数时回退为空字典，不崩溃
        res2 = asyncio.run(
            execute_tool_call(
                {"function": {"name": "show_help", "arguments": "{bad json"}},
                _ctx(),
            )
        )
        assert res2 is not None and res2.text == get_help_text().strip()


class TestFlushBufferToolIntegration:
    def test_free_chat_direct_tool_sends_help_in_single_llm_call(self, monkeypatch):
        """自由聊触发 show_help → 仅 1 次 LLM 调用，直接发送帮助菜单并写简短记忆摘要"""
        init_llm_db()
        _short_term.clear()
        _last_speak_time.clear()

        gid = 1031343674
        sent: list[tuple[int, str]] = []
        llm_calls: list[dict] = []

        class _FakeBot:
            async def send_group_msg(self, group_id: int, message):
                sent.append((group_id, str(message)))

        async def _fake_chat(messages, max_tokens=512, tools=None, **kwargs):
            llm_calls.append({"messages": messages, "tools": tools})
            return {
                "content": "",
                "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "show_help", "arguments": "{}"}}
                ],
                "finish_reason": "tool_calls",
                "usage": {"prompt_tokens": 100, "completion_tokens": 10},
            }

        import plugins.llm_chat as lc_mod
        monkeypatch.setattr(lc_mod.llm_client, "chat", _fake_chat)
        monkeypatch.setattr(lc_mod, "Message", lambda s: s)
        monkeypatch.setattr(lc_mod, "IDLE_TIMEOUT", 0.01)

        _buffer[gid] = [{
            "sender_name": "QQ823262716(朔夜時雨)",
            "user_id": 823262716,
            "msg_text": "凯伊，你都能做些什么呀",
            "ev_time": 1797400000,
        }]
        _buffer_first_ts[gid] = 0.0
        _buffer_version[gid] = 1
        _buffer_tasks.pop(gid, None)

        try:
            asyncio.run(_flush_buffer(gid, _FakeBot(), 1))
            assert len(llm_calls) == 1
            assert llm_calls[0]["tools"] is not None
            assert any(t["function"]["name"] == "show_help" for t in llm_calls[0]["tools"])
            assert len(sent) == 1
            assert sent[0][0] == gid
            assert sent[0][1] == get_help_text().strip()
            # 短期记忆记录的是精简摘要而非整墙帮助菜单
            last_entry = _short_term[gid][-1]
            assert last_entry[1] == "assistant"
            assert "帮助菜单" in last_entry[2]
        finally:
            _buffer.pop(gid, None)
            _buffer_first_ts.pop(gid, None)
            _buffer_version.pop(gid, None)
            _short_term.clear()

    def test_ask_gemini_is_sensei_only_and_delegates_to_run_gemini_task(self, monkeypatch):
        """ask_gemini 仅对 Sensei 开放，且复用 agent.run_gemini_task"""
        from plugins import agent as agent_mod

        pub_names = {t["function"]["name"] for t in get_openai_tools(is_sensei=False)}
        sen_names = {t["function"]["name"] for t in get_openai_tools(is_sensei=True)}
        assert "ask_gemini" not in pub_names
        assert "ask_gemini" in sen_names

        # 非 Sensei 二次硬拦截
        denied = asyncio.run(
            execute_tool_call(
                {"function": {"name": "ask_gemini", "arguments": '{"task": "搜硬盘"}'}},
                _ctx(is_sensei=False, user_id=999999),
            )
        )
        assert denied is None

        seen = {}

        async def _fake_run_gemini(task, *, group_id, sender_name, ev_time, bot, log_user_msg=True):
            seen.update(task=task, group_id=group_id, log_user_msg=log_user_msg)
            return True, "已经问过 Gemini桑了，文件在 H 盘。"

        monkeypatch.setattr(agent_mod, "run_gemini_task", _fake_run_gemini)
        res = asyncio.run(
            execute_tool_call(
                {"function": {"name": "ask_gemini", "arguments": '{"task": "搜一下 xxx.mp4"}'}},
                _ctx(is_sensei=True),
            )
        )
        assert res is not None
        assert res.direct is True
        assert res.text == "已经问过 Gemini桑了，文件在 H 盘。"
        assert res.memory_summary.startswith("[Gemini回复]")
        assert seen == {"task": "搜一下 xxx.mp4", "group_id": 1031343674, "log_user_msg": False}

    def test_set_reminder_free_chat_relays_and_ats_speaker(self, monkeypatch):
        """自由聊触发 set_reminder → 首次确认先 @ 发言人，且到点提醒注册 at_user=发言人"""
        from plugins import agent as agent_mod
        import plugins.llm_chat as lc_mod

        init_llm_db()
        _short_term.clear()
        _last_speak_time.clear()

        gid = 795185048
        uid = 2607971199
        sent: list[tuple[int, str]] = []
        llm_calls: list[dict] = []
        sched_calls: list[dict] = []

        class _FakeBot:
            async def send_group_msg(self, group_id: int, message):
                sent.append((group_id, str(message)))

        async def _fake_schedule(time_str, content, *, group_id, user_id):
            sched_calls.append({"time_str": time_str, "content": content, "group_id": group_id, "user_id": user_id})
            return True, f"已设定定时消息: 2026-12-16 23:55:00 → 「{content}」"

        async def _fake_chat(messages, max_tokens=512, tools=None, enable_thinking=None, tool_choice=None, **kwargs):
            llm_calls.append({
                "messages": messages,
                "tools": tools,
                "enable_thinking": enable_thinking,
                "tool_choice": tool_choice,
            })
            if len(llm_calls) == 1:
                return {
                    "content": "",
                    "tool_calls": [{
                        "id": "call_rem_1",
                        "type": "function",
                        "function": {
                            "name": "set_reminder",
                            "arguments": '{"time_str": "20分钟后", "content": "记得喝水"}',
                        },
                    }],
                    "finish_reason": "tool_calls",
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                }
            return {
                "content": "知道了，20 分钟后我会叫你喝水的。",
                "tool_calls": None,
                "finish_reason": "stop",
                "usage": {"prompt_tokens": 150, "completion_tokens": 15},
            }

        monkeypatch.setattr(agent_mod, "schedule_reminder_for_user", _fake_schedule)
        monkeypatch.setattr(lc_mod.llm_client, "chat", _fake_chat)
        monkeypatch.setattr(lc_mod, "Message", lambda s: s)
        monkeypatch.setattr(lc_mod, "MessageSegment", type("_MS", (), {"at": staticmethod(lambda u: f"[AT:{u}]")}))
        monkeypatch.setattr(lc_mod, "IDLE_TIMEOUT", 0.01)

        _buffer[gid] = [{
            "sender_name": f"QQ{uid}(群友A)",
            "user_id": uid,
            "msg_text": "凯伊，20分钟后提醒我喝水",
            "ev_time": 1797400000,
        }]
        _buffer_first_ts[gid] = 0.0
        _buffer_version[gid] = 1
        _buffer_tasks.pop(gid, None)

        try:
            asyncio.run(_flush_buffer(gid, _FakeBot(), 1))
            assert len(sched_calls) == 1
            assert sched_calls[0]["user_id"] == uid
            assert sched_calls[0]["time_str"] == "20分钟后"

            assert len(llm_calls) == 2
            # 第二轮回灌必须显式关闭 thinking、透传 tools + tool_choice="none" 保住前缀缓存，并携带 role=tool
            assert llm_calls[1]["enable_thinking"] is False
            assert llm_calls[1]["tools"] == llm_calls[0]["tools"]
            assert llm_calls[1]["tool_choice"] == "none"
            assert llm_calls[1]["messages"][-1]["role"] == "tool"
            assert llm_calls[1]["messages"][-1]["tool_call_id"] == "call_rem_1"

            # 首次确认在自由聊里也必须先 @ 发言人
            assert len(sent) == 1
            assert sent[0][0] == gid
            assert sent[0][1].startswith(f"[AT:{uid}] ")
            assert "喝水" in sent[0][1]
        finally:
            _buffer.pop(gid, None)
            _buffer_first_ts.pop(gid, None)
            _buffer_version.pop(gid, None)
            _short_term.clear()


class TestBatch2Tools:
    """Batch 2 工具：get_status / get_balance / get_llm_usage / list_monitors"""

    def test_get_status_is_public_and_direct(self):
        from plugins.monitor.database import init_db

        init_db()
        pub_names = {t["function"]["name"] for t in get_openai_tools(is_sensei=False)}
        assert "get_status" in pub_names

        res = asyncio.run(
            execute_tool_call(
                {"function": {"name": "get_status", "arguments": "{}"}},
                _ctx(is_sensei=False, user_id=123456),
            )
        )
        assert res is not None
        assert res.direct is True
        assert "系统内核: v" in res.text

    def test_get_balance_and_llm_usage_are_sensei_only(self, monkeypatch):
        from types import SimpleNamespace
        from config import config as _cfg
        from plugins.monitor import balance as bal_mod

        monkeypatch.setattr(_cfg, "llm_provider", "deepseek")

        pub_names = {t["function"]["name"] for t in get_openai_tools(is_sensei=False)}
        sen_names = {t["function"]["name"] for t in get_openai_tools(is_sensei=True)}
        assert "get_balance" not in pub_names
        assert "get_llm_usage" not in pub_names
        assert "get_balance" in sen_names
        assert "get_llm_usage" in sen_names

        async def _fake_fetch_balance():
            return SimpleNamespace(total=42.5, topped_up=40.0, granted=2.5, is_available=True)

        monkeypatch.setattr(bal_mod, "fetch_balance", _fake_fetch_balance)

        # 非 Sensei 硬拦截
        assert asyncio.run(
            execute_tool_call(
                {"function": {"name": "get_balance", "arguments": "{}"}},
                _ctx(is_sensei=False, user_id=123456),
            )
        ) is None

        # Sensei 正常拿到精确数字，且为回灌模式
        res_bal = asyncio.run(
            execute_tool_call(
                {"function": {"name": "get_balance", "arguments": "{}"}},
                _ctx(is_sensei=True),
            )
        )
        assert res_bal is not None
        assert res_bal.direct is False
        assert "¥42.50" in res_bal.text

        init_llm_db()
        res_usage = asyncio.run(
            execute_tool_call(
                {"function": {"name": "get_llm_usage", "arguments": "{}"}},
                _ctx(is_sensei=True),
            )
        )
        assert res_usage is not None
        assert res_usage.direct is False
        assert "[今日]" in res_usage.text and "[累计]" in res_usage.text

    def test_list_monitors_pixiv_all_pages_sends_sequential_flat_forwards(self, monkeypatch):
        """问 Pixiv 全部画师 → 依次直出全部页数的单层合并转发卡片，不嵌套"""
        from plugins.admin import commands as admin_cmd_mod

        gid = 795185048
        # 构造 120 个 Pixiv 订阅（50/页 → 共 3 页）+ 1 个 B站直播
        fake_targets = [
            {"group_id": gid, "platform": "bilibili_live", "target_id": "100", "target_name": "测试主播"}
        ] + [
            {"group_id": gid, "platform": "pixiv_illust", "target_id": str(i), "target_name": f"画师{i}"}
            for i in range(1, 121)
        ]
        monkeypatch.setattr(admin_cmd_mod, "list_targets", lambda: fake_targets)

        async def _no_sleep(_):
            return None

        monkeypatch.setattr(tools_mod.asyncio, "sleep", _no_sleep)

        forward_calls: list[dict] = []
        text_calls: list[str] = []

        class _FakeBot:
            self_id = 3246711597

            async def call_api(self, api: str, **kwargs):
                assert api == "send_group_forward_msg"
                forward_calls.append(kwargs)
                return {"message_id": len(forward_calls)}

            async def send_group_msg(self, group_id: int, message):
                text_calls.append(str(message))

        ctx = ToolContext(
            group_id=gid,
            user_id=823262716,
            is_sensei=True,
            sender_name="QQ823262716(老师)",
            bot=_FakeBot(),
        )
        res = asyncio.run(
            execute_tool_call(
                {"function": {"name": "list_monitors", "arguments": '{"kind": "pixiv", "all_pages": true}'}},
                ctx,
            )
        )
        assert res is not None
        assert res.direct is True
        assert res.already_sent is True
        assert len(forward_calls) == 3
        assert [c["news"][0]["text"] for c in forward_calls] == ["第 1/3 页", "第 2/3 页", "第 3/3 页"]
        assert text_calls == []

        # 再测 kind="all", page=1：1 条平级普通文本 + 1 张单层 Pixiv 转发卡片
        forward_calls.clear()
        res_all = asyncio.run(
            execute_tool_call(
                {"function": {"name": "list_monitors", "arguments": '{"kind": "all", "page": 1}'}},
                ctx,
            )
        )
        assert res_all is not None and res_all.already_sent is True
        assert len(text_calls) == 1
        assert len(forward_calls) == 1
        assert forward_calls[0]["news"][0]["text"] == "第 1/3 页"


class TestBatch3Tools:
    """Batch 3 工具：set_daily_schedule（预制菜/现炒双模式）/ add_monitor / remember_fact"""

    def test_daily_schedule_exact_and_kei_modes(self, monkeypatch):
        from plugins import agent as agent_mod
        from plugins.monitor.database import get_setting, init_db
        from plugins.monitor import scheduler as sched_mod

        init_db()
        gid = 795185048
        jobs: list[dict] = []

        class _FakeSched:
            running = True

            def add_job(self, func, trigger, id=None, args=None, replace_existing=True):
                jobs.append({"id": id, "args": args, "trigger": trigger})

            def remove_job(self, id):
                jobs[:] = [j for j in jobs if j["id"] != id]

        monkeypatch.setattr(sched_mod, "scheduler", _FakeSched())

        # 1. 预制菜模式（exact）：原封不动
        res_exact = asyncio.run(
            execute_tool_call(
                {
                    "function": {
                        "name": "set_daily_schedule",
                        "arguments": '{"action": "set", "time_hhmm": "08:00", "content": "早上好，记得抽免费单抽", "style": "exact"}',
                    }
                },
                _ctx(is_sensei=False, user_id=2607971199),
            )
        )
        assert res_exact is not None and res_exact.direct is False
        assert "原封不动" in res_exact.text
        assert get_setting(f"daily_msg_{1031343674}") == "0800|早上好，记得抽免费单抽"
        # _render_daily_message 原封不动返回，不调 LLM
        assert asyncio.run(agent_mod._render_daily_message("早上好，记得抽免费单抽")) == "早上好，记得抽免费单抽"

        # 2. 现炒现做模式（kei）：存 kei: 前缀，且提示覆盖原先 08:00
        res_kei = asyncio.run(
            execute_tool_call(
                {
                    "function": {
                        "name": "set_daily_schedule",
                        "arguments": '{"action": "set", "time_hhmm": "0800", "content": "打个招呼并提醒大家记得抽免费单抽", "style": "kei"}',
                    }
                },
                _ctx(is_sensei=False, user_id=2607971199),
            )
        )
        assert res_kei is not None
        assert "覆盖原先 08:00" in res_kei.text
        assert get_setting(f"daily_msg_{1031343674}") == "0800|kei:打个招呼并提醒大家记得抽免费单抽"

        # 到点渲染时调轻量 LLM（enable_thinking=False）现场生成 Kei 语气
        from plugins.llm_chat import client as client_mod

        called_thinking = []

        async def _fake_chat(messages, max_tokens=150, enable_thinking=None, **kwargs):
            called_thinking.append(enable_thinking)
            return {"content": "早上好各位，别忘了今天的免费单抽哦。"}

        monkeypatch.setattr(client_mod.llm_client, "_api_key", "test-key")
        monkeypatch.setattr(client_mod.llm_client, "chat", _fake_chat)
        rendered = asyncio.run(agent_mod._render_daily_message("kei:打个招呼并提醒大家记得抽免费单抽"))
        assert rendered == "早上好各位，别忘了今天的免费单抽哦。"
        assert called_thinking == [False]

        # 3. 关闭每日公告
        res_off = asyncio.run(
            execute_tool_call(
                {"function": {"name": "set_daily_schedule", "arguments": '{"action": "off"}'}},
                _ctx(is_sensei=False, user_id=2607971199),
            )
        )
        assert res_off is not None and "已关闭" in res_off.text
        assert get_setting(f"daily_msg_{1031343674}") == ""

    def test_add_monitor_validates_id_and_reloads(self, monkeypatch):
        from plugins.admin import commands as admin_cmd_mod
        from plugins.monitor.database import init_db, list_targets

        init_db()
        reloaded = []

        async def _fake_reload():
            reloaded.append(True)

        monkeypatch.setattr(admin_cmd_mod, "reload_targets", _fake_reload)
        monkeypatch.setattr(admin_cmd_mod, "_SOURCE_FACTORY", {})

        # 非数字 ID 应被拒，不写库
        res_bad = asyncio.run(
            execute_tool_call(
                {"function": {"name": "add_monitor", "arguments": '{"platform": "pixiv_illust", "target_id": "abc"}'}},
                _ctx(is_sensei=False, user_id=123456),
            )
        )
        assert res_bad is not None and "数字" in res_bad.text
        assert reloaded == []

        # 合法数字 ID 成功写入并热重载
        res_ok = asyncio.run(
            execute_tool_call(
                {"function": {"name": "add_monitor", "arguments": '{"platform": "pixiv_illust", "target_id": "38297201"}'}},
                _ctx(is_sensei=False, user_id=123456),
            )
        )
        assert res_ok is not None and "已添加" in res_ok.text
        assert len(reloaded) == 1
        assert any(t["target_id"] == "38297201" for t in list_targets())

    def test_remember_fact_is_sensei_only_and_saves_memory(self):
        from plugins.llm_chat.database import get_all_memories

        init_llm_db()
        pub_names = {t["function"]["name"] for t in get_openai_tools(is_sensei=False)}
        sen_names = {t["function"]["name"] for t in get_openai_tools(is_sensei=True)}
        assert "remember_fact" not in pub_names
        assert "remember_fact" in sen_names

        # 非 Sensei 硬拦截
        assert asyncio.run(
            execute_tool_call(
                {"function": {"name": "remember_fact", "arguments": '{"content": "乱写一条"}'}},
                _ctx(is_sensei=False, user_id=123456),
            )
        ) is None

        # Sensei 正常写入长期记忆
        res = asyncio.run(
            execute_tool_call(
                {"function": {"name": "remember_fact", "arguments": '{"content": "老师下周三去出差", "importance": 0.9}'}},
                _ctx(is_sensei=True),
            )
        )
        assert res is not None and res.direct is False
        assert any("下周三去出差" in m for m in get_all_memories(limit=50))

    def test_total_registered_tools_count_is_ten(self):
        """确认 10 个目标工具全部注册就位"""
        names = {t["function"]["name"] for t in get_openai_tools(is_sensei=True)}
        assert names == {
            "show_help",
            "ask_gemini",
            "set_reminder",
            "get_status",
            "get_balance",
            "get_llm_usage",
            "list_monitors",
            "set_daily_schedule",
            "add_monitor",
            "remember_fact",
        }
