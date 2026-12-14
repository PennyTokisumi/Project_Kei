"""斗鱼直播源测试 — 官方 API / 备用回退"""

import pytest

from plugins.monitor.sources.douyu_live import DouyuLive


class TestDouyuFetch:
    """斗鱼 fetch 双 API 测试"""

    @pytest.mark.asyncio
    async def test_fetch_official_success(self, httpx_mock):
        """官方 betard API 正常返回（直播中）"""
        from plugins.monitor.sources.douyu_live import DOUYU_API_OFFICIAL

        url = DOUYU_API_OFFICIAL.format(room_id="617916")
        httpx_mock.add_response(
            url=url,
            json={
                "room": {
                    "room_id": 617916,
                    "room_name": "精彩直播",
                    "owner_name": "大主播",
                    "show_status": 1,
                    "coverSrc": "https://rpic.douyucdn.cn/cover.jpg",
                    "second_lvl_name": "英雄联盟",
                },
            },
            status_code=200,
        )
        # mock 房间页面（fetch 成功后触发 vipId 反向解析）
        httpx_mock.add_response(
            url="https://www.douyu.com/617916",
            text='<html><head><meta property="og:url" content="https://www.douyu.com/617916"></head>'
                 '<body>window.__NUXT__={"room_id":617916}</body></html>',
            status_code=200,
        )

        source = DouyuLive("617916", 123456)
        items = await source.fetch()

        assert len(items) == 1
        item = items[0]
        assert item.title == "精彩直播"
        assert item.nickname == "大主播"
        assert item.cover_url == "https://rpic.douyucdn.cn/cover.jpg"
        assert item.extra["game_name"] == "英雄联盟"
        assert "douyu.com/617916" in item.link

    @pytest.mark.asyncio
    async def test_fetch_official_offline(self, httpx_mock):
        """官方 API 返回未开播状态 → 空列表（不走回退）"""
        from plugins.monitor.sources.douyu_live import DOUYU_API_OFFICIAL

        # 官方：未开播
        httpx_mock.add_response(
            url=DOUYU_API_OFFICIAL.format(room_id="617916"),
            json={"room": {"room_id": 617916, "show_status": 2}},
            status_code=200,
        )

        source = DouyuLive("617916", 123456)
        items = await source.fetch()
        assert items == []

    @pytest.mark.asyncio
    async def test_fetch_fallback_on_official_fail(self, httpx_mock):
        """官方 API 网络故障 → 不回退，返回空（兜底不走fallback）"""
        from plugins.monitor.sources.douyu_live import DOUYU_API_OFFICIAL

        httpx_mock.add_exception(
            url=DOUYU_API_OFFICIAL.format(room_id="617916"),
            exception=Exception("连接超时"),
        )

        source = DouyuLive("617916", 123456)
        items = await source.fetch()
        assert items == []

    @pytest.mark.asyncio
    async def test_fetch_both_fail(self, httpx_mock):
        """官方 API 失败时不回退镜像 → 空列表

        契约见 _fetch_official：网络异常会把 _api_responded 置 True，
        因此 fetch() 不会再打 open.douyucdn.cn。这里故意只 mock 官方端点，
        若实现真的去请求镜像，httpx_mock 会直接报错。
        """
        from plugins.monitor.sources.douyu_live import DOUYU_API_OFFICIAL

        httpx_mock.add_exception(
            url=DOUYU_API_OFFICIAL.format(room_id="617916"),
            exception=Exception("官方挂了"),
        )

        source = DouyuLive("617916", 123456)
        items = await source.fetch()
        assert items == []

    @pytest.mark.asyncio
    async def test_fetch_fallback_offline(self, httpx_mock):
        """官方 API 故障 → 不回退，返回空"""
        from plugins.monitor.sources.douyu_live import DOUYU_API_OFFICIAL

        httpx_mock.add_exception(
            url=DOUYU_API_OFFICIAL.format(room_id="617916"),
            exception=Exception("超时"),
        )

        source = DouyuLive("617916", 123456)
        items = await source.fetch()
        assert items == []

    @pytest.mark.asyncio
    async def test_numeric_room_resolution_runs_once(self, httpx_mock):
        """普通数字房间确认无 vipId 后，后续轮询不再重复抓网页"""
        from plugins.monitor.sources.douyu_live import DOUYU_API_OFFICIAL

        api_url = DOUYU_API_OFFICIAL.format(room_id="617916")
        page_url = "https://www.douyu.com/617916"
        live_payload = {
            "room": {
                "room_id": 617916,
                "room_name": "精彩直播",
                "show_status": 1,
                "rst": 0,
            },
        }
        page_html = (
            '<html><head><meta property="og:url" '
            'content="https://www.douyu.com/617916"></head>'
            '<body>window.__NUXT__={"room_id":617916}</body></html>'
        )

        httpx_mock.add_response(url=api_url, json=live_payload, status_code=200)
        httpx_mock.add_response(url=page_url, text=page_html, status_code=200)
        httpx_mock.add_response(url=api_url, json=live_payload, status_code=200)

        source = DouyuLive("617916", 123456)
        assert len(await source.fetch()) == 1
        assert len(await source.fetch()) == 1
        assert source._resolution_done is True
        page_requests = [
            request for request in httpx_mock.get_requests()
            if str(request.url) == page_url
        ]
        assert len(page_requests) == 1

    @pytest.mark.asyncio
    async def test_resolution_http_error_is_retried(self, httpx_mock):
        """网页请求异常不置完成态，下一次轮询仍需重试"""
        from plugins.monitor.sources.douyu_live import DOUYU_API_OFFICIAL

        api_url = DOUYU_API_OFFICIAL.format(room_id="617916")
        page_url = "https://www.douyu.com/617916"
        live_payload = {"room": {"room_id": 617916, "show_status": 1, "rst": 0}}
        page_html = (
            '<html><head><meta property="og:url" '
            'content="https://www.douyu.com/617916"></head>'
            '<body>window.__NUXT__={"room_id":617916}</body></html>'
        )

        httpx_mock.add_response(url=api_url, json=live_payload, status_code=200)
        httpx_mock.add_response(url=page_url, text=page_html, status_code=503)
        httpx_mock.add_response(url=api_url, json=live_payload, status_code=200)
        httpx_mock.add_response(url=page_url, text=page_html, status_code=200)

        source = DouyuLive("617916", 123456)
        assert len(await source.fetch()) == 1
        assert source._resolution_done is False
        assert len(await source.fetch()) == 1
        assert source._resolution_done is True
        page_requests = [
            request for request in httpx_mock.get_requests()
            if str(request.url) == page_url
        ]
        assert len(page_requests) == 2


class TestDouyuDisplayName:
    """获取主播名"""

    @pytest.mark.asyncio
    async def test_get_display_name_official(self, httpx_mock):
        """通过官方 API 获取"""
        from plugins.monitor.sources.douyu_live import DOUYU_API_OFFICIAL

        httpx_mock.add_response(
            url=DOUYU_API_OFFICIAL.format(room_id="617916"),
            json={
                "room": {
                    "owner_name": "大主播",
                },
            },
            status_code=200,
        )
        # mock 房间页面（get_display_name 内部会懒解析 room_id）
        httpx_mock.add_response(
            url="https://www.douyu.com/617916",
            text='<html><head><meta property="og:url" content="https://www.douyu.com/617916"></head>'
                 '<body>window.__NUXT__={"room_id":617916}</body></html>',
            status_code=200,
        )

        source = DouyuLive("617916", 123456)
        name = await source.get_display_name()
        assert name == "大主播"

    @pytest.mark.asyncio
    async def test_get_display_name_fallback(self, httpx_mock):
        """官方失败，回退到备用 API"""
        from plugins.monitor.sources.douyu_live import (
            DOUYU_API_OFFICIAL,
            DOUYU_API_FALLBACK,
        )

        httpx_mock.add_exception(
            url=DOUYU_API_OFFICIAL.format(room_id="617916"),
            exception=Exception("超时"),
        )
        httpx_mock.add_response(
            url=DOUYU_API_FALLBACK.format(room_id="617916"),
            json={
                "error": 0,
                "data": {"owner_name": "备用名字"},
            },
            status_code=200,
        )
        # mock 房间页面（get_display_name 内部会懒解析 room_id）
        httpx_mock.add_response(
            url="https://www.douyu.com/617916",
            text='<html><head><meta property="og:url" content="https://www.douyu.com/617916"></head>'
                 '<body>window.__NUXT__={"room_id":617916}</body></html>',
            status_code=200,
        )

        source = DouyuLive("617916", 123456)
        name = await source.get_display_name()
        assert name == "备用名字"

    @pytest.mark.asyncio
    async def test_display_name_does_not_reresolve(self, httpx_mock):
        """已确认无 vipId 后，再次取显示名也不应重复抓网页"""
        from plugins.monitor.sources.douyu_live import DOUYU_API_OFFICIAL

        api_url = DOUYU_API_OFFICIAL.format(room_id="617916")
        page_url = "https://www.douyu.com/617916"
        page_html = (
            '<html><head><meta property="og:url" '
            'content="https://www.douyu.com/617916"></head>'
            '<body>window.__NUXT__={"room_id":617916}</body></html>'
        )

        httpx_mock.add_response(url=page_url, text=page_html, status_code=200)
        httpx_mock.add_response(
            url=api_url, json={"room": {"owner_name": "大主播"}}, status_code=200
        )
        httpx_mock.add_response(
            url=api_url, json={"room": {"owner_name": "大主播"}}, status_code=200
        )

        source = DouyuLive("617916", 123456)
        assert await source.get_display_name() == "大主播"
        assert await source.get_display_name() == "大主播"
        page_requests = [
            request for request in httpx_mock.get_requests()
            if str(request.url) == page_url
        ]
        assert len(page_requests) == 1
