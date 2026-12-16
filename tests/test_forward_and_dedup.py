"""转发消息解析收紧 + 消息去重 FIFO + 记忆重排原子提交测试"""

import asyncio
from types import SimpleNamespace

from plugins.llm_chat import _SEEN_MSG_IDS, _SEEN_MSG_IDS_MAX, _is_dup
from plugins.llm_chat.database import (
    delete_memory_by_id,
    init_llm_db,
    save_memory,
)
from plugins.llm_chat.utils import get_forward_text
from utils.db import get_conn


def _seg(seg_type: str, **data):
    return SimpleNamespace(type=seg_type, data=data)


def _event(*segments, message_id: int = 1001):
    return SimpleNamespace(message=list(segments), message_id=message_id)


class _FakeBot:
    def __init__(self, responses: dict):
        self.responses = responses
        self.calls: list[tuple[str, dict]] = []

    async def call_api(self, api: str, **kwargs):
        self.calls.append((api, kwargs))
        if api not in self.responses:
            raise RuntimeError(f"unexpected api {api}")
        val = self.responses[api]
        return val(kwargs) if callable(val) else val


class TestGetForwardTextTightening:
    def test_plain_text_skips_get_msg_completely(self):
        """普通纯文本 / @ / 表情 / 引用消息不再无条件打 get_msg"""
        bot = _FakeBot({})
        ev = _event(
            _seg("reply", id="999"),
            _seg("at", qq="123456"),
            _seg("text", text="晚上好凯伊"),
            _seg("face", id="1"),
            _seg("image", url="https://example.com/a.jpg"),
        )
        res = asyncio.run(get_forward_text(ev, bot))
        assert res == ""
        assert bot.calls == []

    def test_direct_forward_segment_uses_only_get_forward_msg(self):
        """SnowLuma 标准 [forward:id=...] 段直接调 get_forward_msg，不调 get_msg"""
        bot = _FakeBot({
            "get_forward_msg": {
                "data": {
                    "messages": [
                        {
                            "sender": {"nickname": "QQ用户", "user_id": 10001},
                            "content": [{"type": "text", "data": {"text": "第一条"}}],
                        },
                        {
                            "sender": {"nickname": "小明", "user_id": 10002},
                            "content": [
                                {"type": "text", "data": {"text": "看图"}},
                                {"type": "image", "data": {}},
                            ],
                        },
                    ]
                }
            }
        })
        ev = _event(_seg("forward", id="fwd-abc"))
        res = asyncio.run(get_forward_text(ev, bot))
        assert "QQ10001: 第一条" in res
        assert "小明: 看图[图片]" in res
        assert [c[0] for c in bot.calls] == ["get_forward_msg"]

    def test_json_or_placeholder_text_still_falls_back_to_get_msg(self):
        """遇到 json/node 段或 [聊天记录] 占位文本时仍走 get_msg 兜底"""
        responses = {
            "get_msg": {
                "message": [{"type": "forward", "data": {"id": "fwd-from-raw"}}]
            },
            "get_forward_msg": {
                "messages": [
                    {"sender": {"nickname": "老师", "user_id": 823262716}, "content": "合并内容"}
                ]
            },
        }
        # 1. json 段触发兜底
        bot1 = _FakeBot(responses)
        res1 = asyncio.run(get_forward_text(_event(_seg("json", data="{}")), bot1))
        assert res1 == "老师: 合并内容"
        assert [c[0] for c in bot1.calls] == ["get_msg", "get_forward_msg"]

        # 2. [聊天记录] 占位文本触发兜底
        bot2 = _FakeBot(responses)
        res2 = asyncio.run(get_forward_text(_event(_seg("text", text="[聊天记录]")), bot2))
        assert res2 == "老师: 合并内容"
        assert [c[0] for c in bot2.calls] == ["get_msg", "get_forward_msg"]

        # 3. 空段列表触发兜底
        bot3 = _FakeBot(responses)
        res3 = asyncio.run(get_forward_text(_event(), bot3))
        assert res3 == "老师: 合并内容"
        assert [c[0] for c in bot3.calls] == ["get_msg", "get_forward_msg"]


class TestDedupFifo:
    def test_evicts_oldest_instead_of_clearing_all(self):
        _SEEN_MSG_IDS.clear()
        try:
            for mid in range(1, _SEEN_MSG_IDS_MAX + 1):
                assert _is_dup(_event(message_id=mid)) is False

            # 第 201 条进入：仅淘汰最老的 1，保留刚见过的 200
            assert _is_dup(_event(message_id=_SEEN_MSG_IDS_MAX + 1)) is False
            assert len(_SEEN_MSG_IDS) == _SEEN_MSG_IDS_MAX
            assert _is_dup(_event(message_id=_SEEN_MSG_IDS_MAX)) is True
            assert _is_dup(_event(message_id=1)) is False
        finally:
            _SEEN_MSG_IDS.clear()


class TestRenumberMemoriesCommit:
    def test_sqlite_sequence_committed_after_delete(self):
        init_llm_db()
        save_memory("条目一", 0.5)
        save_memory("条目二", 0.5)
        save_memory("条目三", 0.5)

        delete_memory_by_id(2)

        conn = get_conn()
        # 不再有未提交事务
        assert not conn.in_transaction
        seq = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='llm_memory'"
        ).fetchone()[0]
        assert seq == 2

        save_memory("条目四", 0.5)
        ids = [r["id"] for r in conn.execute("SELECT id FROM llm_memory ORDER BY id").fetchall()]
        assert ids == [1, 2, 3]


class TestAgentParseTime:
    """agent._parse_time 常见格式与边界测试"""

    def test_relative_and_absolute_formats(self, monkeypatch):
        from datetime import datetime, timedelta, timezone
        from plugins import agent as agent_mod

        fixed_now = datetime(2026, 12, 16, 14, 0, 0, tzinfo=timezone(timedelta(hours=8)))

        class _FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now

        monkeypatch.setattr(agent_mod, "datetime", _FakeDatetime)

        assert agent_mod._parse_time("30秒后") == "2026-12-16 14:00:30"
        assert agent_mod._parse_time("15分钟后") == "2026-12-16 14:15:00"
        assert agent_mod._parse_time("2小时后") == "2026-12-16 16:00:00"
        assert agent_mod._parse_time("晚上8点") == "2026-12-16 20:00:00"
        assert agent_mod._parse_time("下午3点半") == "2026-12-16 15:30:00"
        # 已过时间自动顺延到明天
        assert agent_mod._parse_time("09:30") == "2026-12-17 09:30:00"
        assert agent_mod._parse_time("2026-12-20 18:00") == "2026-12-20 18:00:00"

    def test_invalid_hours_return_none_without_crashing(self):
        from plugins import agent as agent_mod

        assert agent_mod._parse_time("25点") is None
        assert agent_mod._parse_time("25:99") is None
        assert agent_mod._parse_time("随便写点啥") is None
