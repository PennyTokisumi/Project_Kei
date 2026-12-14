"""@Kei 回复顺序回归：先发完回复，再提取记忆。"""

import pytest

from plugins.llm_chat import remember as remember_mod
from plugins.llm_chat import _deliver_llm_at_reply


class _FakeHandler:
    def __init__(self, events, fail_send=False):
        self.events = events
        self.fail_send = fail_send

    async def send(self, message, at_sender=False):
        self.events.append("send_failed" if self.fail_send else "send")
        if self.fail_send:
            raise RuntimeError("模拟发送失败")


@pytest.mark.asyncio
async def test_sends_reply_before_extracting_memory(monkeypatch):
    events = []

    async def fake_extract(sender_name, user_msg, kei_reply):
        events.append("extract")

    monkeypatch.setattr(remember_mod, "extract_and_save", fake_extract)
    handler = _FakeHandler(events)

    await _deliver_llm_at_reply(handler, ["你好"], "QQ1(测试)", "在吗")

    assert events == ["send", "extract"]


@pytest.mark.asyncio
async def test_extracts_memory_even_if_sending_fails(monkeypatch):
    events = []

    async def fake_extract(sender_name, user_msg, kei_reply):
        events.append("extract")

    monkeypatch.setattr(remember_mod, "extract_and_save", fake_extract)
    handler = _FakeHandler(events, fail_send=True)

    with pytest.raises(RuntimeError, match="模拟发送失败"):
        await _deliver_llm_at_reply(handler, ["你好"], "QQ1(测试)", "在吗")

    assert events == ["send_failed", "extract"]
