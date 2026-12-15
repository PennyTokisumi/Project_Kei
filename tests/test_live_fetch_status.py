"""直播源「抓取失败 vs 确认下播」回归测试

背景：直播每 30 秒轮询一次、连续 2 次空结果就判定下播。
如果网络波动 / HTTP 限流 / 接口异常返回空列表也被算作「未开播」，
在播主播就会被误判下播，恢复后再次推送一条重复开播通知。
"""

import pytest

from plugins.monitor import scheduler as sched_mod
from plugins.monitor.database import get_live_status, init_db
from plugins.monitor.sources.base import Item, SourceBase
from plugins.monitor.sources.bilibili_live import (
    BILIBILI_LIVE_API,
    BILIBILI_USER_API,
    BilibiliLive,
)
from plugins.monitor.sources.douyu_live import DOUYU_API_OFFICIAL, DouyuLive


class TestBilibiliLiveFetchOk:
    @pytest.mark.asyncio
    async def test_live_and_offline_set_ok_true(self, httpx_mock):
        live_url = BILIBILI_LIVE_API.format(room_id="7777")
        user_url = BILIBILI_USER_API.format(uid=1001)
        httpx_mock.add_response(
            url=live_url,
            json={"code": 0, "data": {"room_id": 7777, "uid": 1001, "live_status": 1, "title": "开播了"}},
        )
        httpx_mock.add_response(
            url=user_url,
            json={"code": 0, "data": {"card": {"name": "测试主播"}}},
        )
        httpx_mock.add_response(
            url=live_url,
            json={"code": 0, "data": {"room_id": 7777, "uid": 1001, "live_status": 0, "title": ""}},
        )

        src = BilibiliLive("7777", 123456)
        assert src.last_fetch_ok is False

        items = await src.fetch()
        assert len(items) == 1
        assert src.last_fetch_ok is True

        items2 = await src.fetch()
        assert items2 == []
        assert src.last_fetch_ok is True

    @pytest.mark.asyncio
    async def test_errors_reset_ok_to_false(self, httpx_mock):
        live_url = BILIBILI_LIVE_API.format(room_id="7777")
        # 第 1 轮正常下播 → ok=True
        httpx_mock.add_response(
            url=live_url,
            json={"code": 0, "data": {"room_id": 7777, "live_status": 0}},
        )
        # 第 2 轮限流 code=-412 → ok 必须重置回 False（fail-closed）
        httpx_mock.add_response(
            url=live_url,
            json={"code": -412, "message": "风控拦截"},
        )
        # 第 3 轮网络异常 → ok=False
        httpx_mock.add_exception(url=live_url, exception=RuntimeError("timeout"))
        # 第 4 轮 data 为空 → ok=False
        httpx_mock.add_response(url=live_url, json={"code": 0, "data": {}})

        src = BilibiliLive("7777", 123456)
        assert await src.fetch() == []
        assert src.last_fetch_ok is True

        assert await src.fetch() == []
        assert src.last_fetch_ok is False

        assert await src.fetch() == []
        assert src.last_fetch_ok is False

        assert await src.fetch() == []
        assert src.last_fetch_ok is False


class TestDouyuLiveFetchOk:
    @pytest.mark.asyncio
    async def test_offline_and_replay_set_ok_true(self, httpx_mock):
        api_url = DOUYU_API_OFFICIAL.format(room_id="617916")
        httpx_mock.add_response(
            url=api_url,
            json={"room": {"room_id": 617916, "show_status": 2, "rst": 0}},
        )
        httpx_mock.add_response(
            url=api_url,
            json={"room": {"room_id": 617916, "show_status": 1, "rst": 3}},
        )

        src = DouyuLive("617916", 123456)
        assert await src.fetch() == []
        assert src.last_fetch_ok is True

        # rst=3 轮播明确不是真直播，同样算有效响应
        assert await src.fetch() == []
        assert src.last_fetch_ok is True

    @pytest.mark.asyncio
    async def test_network_error_and_empty_room_reset_ok_false(self, httpx_mock):
        api_url = DOUYU_API_OFFICIAL.format(room_id="617916")
        httpx_mock.add_response(
            url=api_url,
            json={"room": {"room_id": 617916, "show_status": 2}},
        )
        httpx_mock.add_exception(url=api_url, exception=RuntimeError("连接断开"))
        httpx_mock.add_response(url=api_url, json={"room": {}})

        src = DouyuLive("617916", 123456)
        assert await src.fetch() == []
        assert src.last_fetch_ok is True

        assert await src.fetch() == []
        assert src.last_fetch_ok is False

        assert await src.fetch() == []
        assert src.last_fetch_ok is False


class _ScriptedLiveSource(SourceBase):
    """按脚本序列返回 (ok, is_living) 的测试直播源"""

    def __init__(self, target_id: str, group_id: int, script: list[tuple[bool, bool]]):
        super().__init__(target_id, group_id)
        self._script = list(script)

    @property
    def platform(self) -> str:
        return "bilibili"

    @property
    def source_type(self) -> str:
        return "live"

    async def fetch(self) -> list[Item]:
        self.last_fetch_ok = False
        ok, living = self._script.pop(0)
        self.last_fetch_ok = ok
        if not ok or not living:
            return []
        return [
            Item(
                id=f"live_{self.target_id}",
                platform=self.platform,
                source_type=self.source_type,
                target_id=self.target_id,
                title="直播标题",
                nickname="测试主播",
                content="直播标题",
                link=f"https://live.bilibili.com/{self.target_id}",
            )
        ]

    async def get_display_name(self) -> str:
        return "测试主播"


class TestPollSourceLiveFailureIsolation:
    @pytest.mark.asyncio
    async def test_consecutive_fetch_failures_do_not_trigger_duplicate_push(
        self, monkeypatch
    ):
        """开播 → 连续 3 次抓取失败 → 恢复在播：绝不误判下播，只推 1 次"""
        init_db()
        sent = []

        async def fake_send(bot, group_id, item):
            sent.append((group_id, item.id))

        monkeypatch.setattr(sched_mod, "get_bot", lambda: object())
        monkeypatch.setattr(sched_mod, "send_live_notification", fake_send)

        src = _ScriptedLiveSource(
            "7777",
            999001,
            [
                (True, True),   # 首次开播 → 推送 1 次
                (False, False), # 失败 1
                (False, False), # 失败 2
                (False, False), # 失败 3
                (True, True),   # 恢复正常仍在播 → 不得重复推送
            ],
        )
        for _ in range(5):
            await sched_mod.poll_source(src)

        assert len(sent) == 1
        status = get_live_status("999001:7777", "bilibili")
        assert status["is_living"] == 1
        assert status["offline_count"] == 0

    @pytest.mark.asyncio
    async def test_confirmed_offline_still_allows_next_live_push(self, monkeypatch):
        """开播 → 连续 2 次确认未开播 → 再次开播：正常推送第 2 次"""
        init_db()
        sent = []

        async def fake_send(bot, group_id, item):
            sent.append((group_id, item.id))

        monkeypatch.setattr(sched_mod, "get_bot", lambda: object())
        monkeypatch.setattr(sched_mod, "send_live_notification", fake_send)

        src = _ScriptedLiveSource(
            "8888",
            999001,
            [
                (True, True),   # 第 1 次开播 → 推
                (True, False),  # 确认未开播 1
                (True, False),  # 确认未开播 2 → 确认下播
                (True, True),   # 第 2 次开播 → 再推
            ],
        )
        for _ in range(4):
            await sched_mod.poll_source(src)

        assert len(sent) == 2
