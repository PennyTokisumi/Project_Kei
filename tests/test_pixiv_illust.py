"""Pixiv 数据源与图片处理测试

重点覆盖：
- R18 过滤只认 xRestrict（sl 高不代表 R18）
- isMasked 作品跳过
- 分页图片数量裁剪（pixiv_max_images）
- 卡片外观参数（单条 vs 多条）
- 图片压缩：等比、长边上限、不放大
"""

import io

import pytest
from PIL import Image

from plugins.monitor.media import compress_to_jpeg
from plugins.monitor.sources.pixiv_illust import (
    ALL_AGES_RESTRICT,
    PixivIllust,
    parse_pub_ts,
)


# ─── 辅助 ──────────────────────────────────────────────────

def make_work(**overrides) -> dict:
    """构造一条 profile/top 里的作品记录"""
    work = {
        "id": "148404748",
        "title": "燐羽ちゃん!お姉ちゃんは渡さないよ!!",
        "userName": "にんげんまめ",
        "userId": "38297201",
        "xRestrict": 0,
        "sl": 2,
        "illustType": 0,
        "pageCount": 2,
        "createDate": "2026-08-14T01:50:00+00:00",
        "isMasked": False,
        "aiType": 0,
        # profile/top 的 tags 是字符串列表（详情接口才是 [{"tag": ...}]）
        "tags": ["ブルーアーカイブ", "伊落マリー"],
        "urls": {"regular": "https://i.pximg.net/x/master1200.jpg"},
    }
    work.update(overrides)
    return work


def make_source() -> PixivIllust:
    return PixivIllust("38297201", 795185048)


# ─── R18 过滤 ──────────────────────────────────────────────

class TestR18Filter:
    def test_all_ages_passes(self):
        item = make_source()._parse_work(make_work(xRestrict=0))
        assert item is not None

    def test_r18_rejected(self):
        assert make_source()._parse_work(make_work(xRestrict=1)) is None

    def test_r18g_rejected(self):
        assert make_source()._parse_work(make_work(xRestrict=2)) is None

    def test_high_sl_is_not_r18(self):
        """sl 高但 xRestrict=0 的作品必须放行

        实测见过全年龄作品 sl=6，项目约定只信 xRestrict。
        """
        item = make_source()._parse_work(make_work(xRestrict=0, sl=6))
        assert item is not None

    def test_masked_rejected(self):
        assert make_source()._parse_work(make_work(isMasked=True)) is None

    def test_empty_id_rejected(self):
        assert make_source()._parse_work(make_work(id="")) is None
        assert make_source()._parse_work(make_work(id=None)) is None

    def test_non_dict_rejected(self):
        assert make_source()._parse_work("not a dict") is None


# ─── 字段解析 ──────────────────────────────────────────────

class TestParseWork:
    def test_basic_fields(self):
        item = make_source()._parse_work(make_work())
        assert item is not None
        assert item.id == "148404748"
        assert item.platform == "pixiv"
        assert item.source_type == "illust"
        assert item.target_id == "38297201"
        assert item.nickname == "にんげんまめ"
        assert item.link == "https://www.pixiv.net/artworks/148404748"
        assert item.extra["page_count"] == 2

    def test_title_fallback(self):
        item = make_source()._parse_work(make_work(title="", id="999"))
        assert item is not None
        assert "999" in item.title

    def test_nickname_fallback(self):
        item = make_source()._parse_work(make_work(userName=""))
        assert item is not None
        assert item.nickname == "画师38297201"

    def test_illust_and_manga_both_parsed(self):
        """fetch 会把 illusts 和 manga 两个字典合并，两者结构一致"""
        for illust_type in (0, 1):
            item = make_source()._parse_work(make_work(illustType=illust_type))
            assert item is not None


class TestTagsParsing:
    """两种接口的 tags 结构不一样，必须都兼容

    profile/top → ["漫画", "C108"]（字符串列表）
    illust/{id} → [{"tag": "漫画"}]（对象列表）
    """

    def test_plain_string_list(self):
        item = make_source()._parse_work(make_work(tags=["漫画", "C108"]))
        assert item.extra["tags"] == ["漫画", "C108"]

    def test_object_list(self):
        item = make_source()._parse_work(
            make_work(tags=[{"tag": "漫画"}, {"tag": "C108"}])
        )
        assert item.extra["tags"] == ["漫画", "C108"]

    def test_missing_tags(self):
        item = make_source()._parse_work(make_work(tags=None))
        assert item.extra["tags"] == []

    def test_empty_and_bad_entries_dropped(self):
        item = make_source()._parse_work(make_work(tags=["", "  ", {"tag": ""}]))
        assert item.extra["tags"] == []


class TestParsePubTs:
    def test_valid(self):
        ts = parse_pub_ts("2026-08-14T01:50:00+00:00")
        assert ts > 0

    def test_invalid(self):
        assert parse_pub_ts("") == 0.0
        assert parse_pub_ts("not-a-date") == 0.0


class TestSourceIdentity:
    def test_platform_and_type(self):
        src = make_source()
        assert src.platform == "pixiv"
        assert src.source_type == "illust"

    def test_all_ages_constant(self):
        assert ALL_AGES_RESTRICT == 0


# ─── 卡片外观 ──────────────────────────────────────────────

class TestPixivPreview:
    def _items(self, n: int):
        src = make_source()
        items = []
        for i in range(n):
            items.append(src._parse_work(make_work(id=str(1000 + i), title=f"标题{i}")))
        return items

    def test_single_item(self):
        from plugins.monitor.formatter import build_pixiv_preview
        preview = build_pixiv_preview(self._items(1))
        assert preview["source"].endswith("投稿了P站")
        assert "にんげんまめ" in preview["source"]
        assert preview["news"] == [{"text": "标题0"}]
        assert preview["summary"] == "查看 1 条转发消息"

    def test_multi_items(self):
        from plugins.monitor.formatter import build_pixiv_preview
        preview = build_pixiv_preview(self._items(3))
        assert preview["source"] == "Pixiv · 3 条更新"
        assert len(preview["news"]) == 3
        assert preview["summary"] == "查看 3 条转发消息"


# ─── 图片压缩 ──────────────────────────────────────────────

def _png_bytes(size, color=(200, 30, 40)) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class TestCompress:
    def test_long_side_capped(self):
        out = compress_to_jpeg(_png_bytes((2400, 1200)), max_side=1200)
        assert out
        with Image.open(io.BytesIO(out)) as im:
            assert max(im.size) <= 1200
            assert im.format == "JPEG"

    def test_aspect_ratio_kept(self):
        out = compress_to_jpeg(_png_bytes((2400, 1200)), max_side=1200)
        with Image.open(io.BytesIO(out)) as im:
            assert im.size == (1200, 600)

    def test_small_image_not_upscaled(self):
        out = compress_to_jpeg(_png_bytes((300, 200)), max_side=1200)
        with Image.open(io.BytesIO(out)) as im:
            assert im.size == (300, 200)

    def test_rgba_flattened(self):
        img = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        out = compress_to_jpeg(buf.getvalue())
        assert out
        with Image.open(io.BytesIO(out)) as im:
            assert im.mode == "RGB"

    def test_garbage_returns_none(self):
        assert compress_to_jpeg(b"not an image") is None


# ─── 轮询间隔 ──────────────────────────────────────────────

class TestPollInterval:
    def test_pixiv_uses_own_interval(self):
        from plugins.monitor.scheduler import poll_interval_for
        from config import config

        src = make_source()
        assert poll_interval_for(src, 0) == max(60, config.pixiv_poll_interval)

    def test_pixiv_interval_has_floor(self):
        """即使配置成 1 秒也不允许，Pixiv 会被限流"""
        from plugins.monitor.scheduler import poll_interval_for
        from config import config

        original = config.pixiv_poll_interval
        try:
            config.pixiv_poll_interval = 1
            assert poll_interval_for(make_source(), 0) >= 60
        finally:
            config.pixiv_poll_interval = original

    def test_interval_scales_with_subscription_count(self):
        """订阅越多，单目标间隔越长，把总请求速率压在常数上"""
        from plugins.monitor.scheduler import (
            PIXIV_MIN_SECONDS_PER_TARGET,
            pixiv_interval_for,
        )

        assert pixiv_interval_for(0) == 300          # 下限
        assert pixiv_interval_for(20) == 300         # 20 × 6 仍在下限内
        assert pixiv_interval_for(100) == 100 * PIXIV_MIN_SECONDS_PER_TARGET  # 600
        assert pixiv_interval_for(100) > pixiv_interval_for(20)

    def test_jitter_larger_for_pixiv(self):
        """Pixiv 抖动要比其他平台大，削掉整齐划一的请求特征"""
        from plugins.monitor.scheduler import jitter_for

        assert jitter_for(make_source()) == 60


# ─── 失败退避 ──────────────────────────────────────────────

class TestBackoff:
    """403/429 不能静默当成「没更新」，必须退避并在日志里写清楚"""

    def test_rate_limit_starts_backoff(self):
        src = make_source()
        assert src.is_backing_off is False
        src._register_failure("HTTP 429", severe=True)
        assert src.is_backing_off is True

    def test_backoff_grows_exponentially(self):
        import time

        src = make_source()
        src._register_failure("HTTP 429", severe=True)
        first = src._backoff_until - time.time()
        src._register_failure("HTTP 429", severe=True)
        second = src._backoff_until - time.time()
        assert second > first

    def test_backoff_capped(self):
        import time

        from plugins.monitor.sources.pixiv_illust import BACKOFF_MAX_SECONDS

        src = make_source()
        for _ in range(12):
            src._register_failure("HTTP 429", severe=True)
        assert (src._backoff_until - time.time()) <= BACKOFF_MAX_SECONDS + 1

    def test_severe_longer_than_mild(self):
        import time

        severe, mild = make_source(), make_source()
        severe._register_failure("HTTP 429", severe=True)
        mild._register_failure("网络异常", severe=False)
        assert (mild._backoff_until - time.time()) < (severe._backoff_until - time.time())

    def test_reset_clears_state(self):
        src = make_source()
        src._register_failure("HTTP 403", severe=True)
        src._reset_backoff()
        assert src.is_backing_off is False
        assert src._fail_streak == 0

    def test_fetch_short_circuits_during_backoff(self):
        """退避期内直接返回空列表，不再发请求（也不应该抛异常）"""
        import asyncio

        src = make_source()
        src._register_failure("HTTP 429", severe=True)
        assert asyncio.run(src.fetch()) == []


# ─── 工厂注册 ──────────────────────────────────────────────

class TestFactory:
    def test_pixiv_registered(self):
        from plugins.monitor.scheduler import SOURCE_FACTORY
        assert "pixiv_illust" in SOURCE_FACTORY
        assert SOURCE_FACTORY["pixiv_illust"] is PixivIllust

    def test_alias_maps_to_full_key(self):
        from plugins.admin.commands import PLATFORM_ALIASES
        assert PLATFORM_ALIASES["pixiv"] == "pixiv_illust"


# ─── pixivlist 分页 ────────────────────────────────────────

class TestPixivListPagination:
    """pixivlist 每页 50 个，按添加顺序（id 升序）"""

    @staticmethod
    def _targets(n: int):
        return [
            {"id": 10000 + i, "target_id": str(1000 + i), "target_name": f"画师{i}"}
            for i in range(n)
        ]

    def test_empty(self):
        from plugins.admin.commands import paginate_pixiv

        info = paginate_pixiv([], 1)
        assert info["empty"] is True
        assert info["ok"] is False

    def test_first_page(self):
        from plugins.admin.commands import paginate_pixiv

        info = paginate_pixiv(self._targets(120), 1)
        assert info["ok"] is True
        assert info["pages"] == 3
        assert (info["start"], info["end"]) == (1, 50)
        assert len(info["items"]) == 50
        assert info["items"][0]["target_id"] == "1000"

    def test_last_page_partial(self):
        from plugins.admin.commands import paginate_pixiv

        info = paginate_pixiv(self._targets(120), 3)
        assert (info["start"], info["end"]) == (101, 120)
        assert len(info["items"]) == 20
        assert info["items"][-1]["target_id"] == "1119"

    def test_exact_multiple(self):
        from plugins.admin.commands import paginate_pixiv

        info = paginate_pixiv(self._targets(100), 2)
        assert info["pages"] == 2
        assert (info["start"], info["end"]) == (51, 100)
        assert len(info["items"]) == 50

    def test_out_of_range(self):
        from plugins.admin.commands import paginate_pixiv

        for bad in (0, 4, 999):
            info = paginate_pixiv(self._targets(120), bad)
            assert info["ok"] is False
            assert info["empty"] is False
            assert info["pages"] == 3
            assert info["total"] == 120

    def test_page_size_override(self):
        from plugins.admin.commands import paginate_pixiv

        info = paginate_pixiv(self._targets(10), 1, page_size=3)
        assert info["pages"] == 4
        assert len(info["items"]) == 3

    def test_default_page_size_is_50(self):
        from plugins.admin.commands import PIXIV_LIST_PAGE_SIZE

        assert PIXIV_LIST_PAGE_SIZE == 50


# ─── 静默同步 / 补推截断 ───────────────────────────────────

def _make_items(n: int, *, start_id: int = 2000,
                newest_ts: int = 1_800_000_000) -> list:
    """构造 n 条 Item，pub_ts 递减（和 fetch 的排序一致：新的在前）"""
    src = make_source()
    items = []
    for i in range(n):
        work = make_work(id=str(start_id + i), title=f"作品{i}")
        item = src._parse_work(work)
        item.pub_ts = newest_ts - i * 3600
        items.append(item)
    return items


class TestSyncPolicy:
    """Pixiv 同步：首次静默、旧作不重推、停机补推最多 3 条"""

    def test_first_subscription_is_silent(self):
        """新订阅时一条都不推，但全部标记为已推送并建立水位线"""
        from plugins.monitor.database import (
            get_pixiv_watermark, has_pushed_items, init_db,
        )
        from plugins.monitor.scheduler import _sync_pixiv_new_items

        init_db()
        src = make_source()
        items = _make_items(8)

        assert has_pushed_items("pixiv", "38297201") is False
        result = _sync_pixiv_new_items(src, items)

        assert result == []
        assert has_pushed_items("pixiv", "38297201") is True
        assert get_pixiv_watermark(795185048, "38297201") == 1_800_000_000

    def test_second_poll_pushes_new(self):
        """水位线之后发布的作品正常推送"""
        from plugins.monitor.database import init_db
        from plugins.monitor.scheduler import _sync_pixiv_new_items

        init_db()
        src = make_source()
        _sync_pixiv_new_items(src, _make_items(5))          # 首次静默

        fresh = _make_items(1, start_id=3000, newest_ts=1_800_000_000 + 3600)
        result = _sync_pixiv_new_items(src, fresh)
        assert [it.id for it in result] == ["3000"]

    def test_backlog_truncated_to_limit(self):
        """停机很久后一次冒出很多，只推最新 3 条"""
        from plugins.monitor.database import init_db
        from plugins.monitor.scheduler import PIXIV_BACKLOG_LIMIT, _sync_pixiv_new_items

        init_db()
        src = make_source()
        _sync_pixiv_new_items(src, _make_items(1))          # 建立水位线

        result = _sync_pixiv_new_items(
            src, _make_items(10, start_id=3000, newest_ts=1_800_000_000 + 36000))
        assert len(result) == PIXIV_BACKLOG_LIMIT
        # 保留的是最新的（列表头部）
        assert [it.id for it in result] == ["3000", "3001", "3002"]

    def test_small_backlog_passes_through(self):
        """不超过上限时全部推送"""
        from plugins.monitor.database import init_db
        from plugins.monitor.scheduler import _sync_pixiv_new_items

        init_db()
        src = make_source()
        _sync_pixiv_new_items(src, _make_items(1))

        result = _sync_pixiv_new_items(
            src, _make_items(2, start_id=3000, newest_ts=1_800_000_000 + 7200))
        assert len(result) == 2

    def test_purged_records_do_not_repush_old_works(self):
        """去重记录被 cleanup 删光后，旧作品也不能当成新作再推一次

        2026-11-23 事故：``start()`` 每次清掉 30 天前的记录，
        ``profile/top`` 里多年前的作品重新满足 ``is_new``，
        重启后一分钟内 7 个画师各推了 3 条旧作。
        """
        from plugins.monitor.database import (
            get_conn, get_pixiv_watermark, init_db,
        )
        from plugins.monitor.scheduler import _sync_pixiv_new_items

        init_db()
        src = make_source()
        _sync_pixiv_new_items(src, _make_items(3))
        watermark = get_pixiv_watermark(795185048, "38297201")

        # 模拟 cleanup_old_pushed：把这个目标的去重记录全删掉
        conn = get_conn()
        conn.execute(
            "DELETE FROM pushed_items WHERE platform=? AND target_id=?",
            ("pixiv", "38297201"),
        )
        conn.commit()

        assert _sync_pixiv_new_items(src, _make_items(5)) == []
        assert get_pixiv_watermark(795185048, "38297201") == watermark

    def test_same_artist_in_another_group_stays_silent(self):
        """水位线按群存：同一个画师在新群里首次订阅也必须静默"""
        from plugins.monitor.database import init_db
        from plugins.monitor.scheduler import _sync_pixiv_new_items

        init_db()
        _sync_pixiv_new_items(make_source(), _make_items(5))

        other_group = PixivIllust("38297201", 111)
        assert _sync_pixiv_new_items(other_group, _make_items(5)) == []


class TestWatermarkStorage:
    """水位线本身的行为：只增不减、没记录时为 0"""

    def test_only_advances(self):
        from plugins.monitor.database import (
            get_pixiv_watermark, init_db, set_pixiv_watermark,
        )

        init_db()
        set_pixiv_watermark(795185048, "38297201", 500.0)
        set_pixiv_watermark(795185048, "38297201", 100.0)

        assert get_pixiv_watermark(795185048, "38297201") == 500.0

    def test_unknown_target_is_zero(self):
        from plugins.monitor.database import get_pixiv_watermark, init_db

        init_db()

        assert get_pixiv_watermark(795185048, "123456789") == 0.0


# ─── 新目标首次轮询 ────────────────────────────────────────

class TestNewTargetImmediatePoll:
    """新加的监测目标要立刻跑一次，不能干等一个完整周期

    Pixiv 周期 300 秒，如果等满才第一次抓取，用户会以为 add 没生效。
    """

    def test_new_job_scheduled_almost_immediately(self, monkeypatch):
        import asyncio
        from datetime import datetime

        from plugins.monitor import scheduler as sched_mod
        from plugins.monitor.database import add_target, init_db

        init_db()
        add_target(group_id=999001, platform="pixiv_illust", target_id="38297201")

        captured: dict = {}

        class _FakeScheduler:
            running = True

            def get_jobs(self):
                return []

            def add_job(self, *args, **kwargs):
                captured.update(kwargs)

            def start(self):
                pass

            def remove_job(self, job_id):
                pass

        monkeypatch.setattr(sched_mod, "scheduler", _FakeScheduler())
        asyncio.run(sched_mod.reload_targets())

        assert "next_run_time" in captured, "新任务必须设置 next_run_time"
        delay = (captured["next_run_time"] - datetime.now()).total_seconds()
        assert 0 <= delay <= 15, f"首次延迟应接近 10 秒，实际 {delay:.1f}s"
        # 间隔仍然按平台走
        assert captured["seconds"] == 300


class TestReloadReschedulesPixivInterval:
    """订阅数变动时，已有 Pixiv 任务动态同步间隔，且保留原有 next_run_time 错峰"""

    @pytest.mark.asyncio
    async def test_existing_pixiv_jobs_update_interval_and_keep_stagger(
        self, monkeypatch
    ):
        from datetime import datetime, timedelta
        from apscheduler.schedulers.asyncio import AsyncIOScheduler

        from plugins.monitor import scheduler as sched_mod
        from plugins.monitor.database import add_target, init_db, remove_target

        init_db()
        ids = []
        # 先加 60 个 Pixiv 订阅（60 × 6 = 360s > 300s）和一个 B站直播订阅
        for i in range(60):
            ids.append(add_target(999003, "pixiv_illust", str(10000 + i)))
        add_target(999003, "bilibili_live", "7777")

        real_sched = AsyncIOScheduler()
        real_sched.start()
        try:
            monkeypatch.setattr(sched_mod, "scheduler", real_sched)

            # 模拟两个老 Pixiv 任务原先以 300s 间隔、各自错峰运行，
            # 以及一个 B站任务和一个 agent 每日任务
            t0 = datetime.now() + timedelta(seconds=111)
            t1 = datetime.now() + timedelta(seconds=222)
            t_bili = datetime.now() + timedelta(seconds=25)
            t_daily = datetime.now() + timedelta(seconds=500)

            async def _fake_daily():
                pass

            from plugins.monitor.sources.bilibili_live import BilibiliLive

            j0 = real_sched.add_job(
                sched_mod.poll_source, "interval", seconds=300, jitter=60,
                args=[PixivIllust("10000", 999003)],
                id="pixiv/10000/999003", next_run_time=t0,
            )
            j1 = real_sched.add_job(
                sched_mod.poll_source, "interval", seconds=300, jitter=60,
                args=[PixivIllust("10001", 999003)],
                id="pixiv/10001/999003", next_run_time=t1,
            )
            jb = real_sched.add_job(
                sched_mod.poll_source, "interval", seconds=30, jitter=5,
                args=[BilibiliLive("7777", 999003)],
                id="bilibili/7777/999003", next_run_time=t_bili,
            )
            jd = real_sched.add_job(
                _fake_daily, "interval", seconds=86400,
                id="daily_999003", next_run_time=t_daily,
            )
            orig_next_0 = j0.next_run_time
            orig_next_1 = j1.next_run_time
            orig_next_b = jb.next_run_time
            orig_next_d = jd.next_run_time

            await sched_mod.reload_targets()

            # 两个既有 Pixiv 任务同步升到 360s，且错峰时间纹丝不动
            after_0 = real_sched.get_job("pixiv/10000/999003")
            after_1 = real_sched.get_job("pixiv/10001/999003")
            assert after_0.trigger.interval.total_seconds() == 360
            assert after_1.trigger.interval.total_seconds() == 360
            assert after_0.next_run_time == orig_next_0
            assert after_1.next_run_time == orig_next_1
            assert after_0.next_run_time != after_1.next_run_time

            # 非 Pixiv 与 agent 任务完全不受影响
            assert real_sched.get_job("bilibili/7777/999003").next_run_time == orig_next_b
            assert real_sched.get_job("daily_999003").next_run_time == orig_next_d

            # 删除 50 个 Pixiv 订阅 → 剩 10 个，间隔回落到 300s 且继续保留原错峰时间
            for rid in ids[10:]:
                remove_target(rid)
            await sched_mod.reload_targets()

            shrunk_0 = real_sched.get_job("pixiv/10000/999003")
            assert shrunk_0.trigger.interval.total_seconds() == 300
            assert shrunk_0.next_run_time == orig_next_0
        finally:
            real_sched.shutdown(wait=False)

# ─── 批量并发下载 ──────────────────────────────────────────

class TestDownloadMany:
    """download_many_as_base64：并发、保序、失败项为 None"""

    def test_empty_returns_empty(self):
        import asyncio
        from plugins.monitor.media import download_many_as_base64

        assert asyncio.run(download_many_as_base64([], {})) == []

    def test_all_failures_keep_order_and_length(self):
        """全失败时也要返回等长列表，元素全是 None（不能塌缩）"""
        import asyncio
        from plugins.monitor.media import download_many_as_base64

        bad = ["http://127.0.0.1:1/a.jpg", "http://127.0.0.1:1/b.jpg"]
        out = asyncio.run(download_many_as_base64(bad, {}, concurrency=2))
        assert len(out) == 2
        assert out == [None, None]
