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

        async def _fake_chat(messages, max_tokens=512, tools=None, enable_thinking=None, **kwargs):
            llm_calls.append({"messages": messages, "tools": tools, "enable_thinking": enable_thinking})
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
            # 第二轮回灌必须显式关闭 thinking 且携带 role=tool 消息
            assert llm_calls[1]["enable_thinking"] is False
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
