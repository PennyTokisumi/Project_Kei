"""SSL 上下文复用（性能回归防线）

背景：httpx 每建一个 AsyncClient 都会重新加载 certifi 的 CA 包，实测单次 400~500 ms，
且**同步执行**，会卡住整个事件循环。项目里有 17 处 AsyncClient，曾经让
`@Kei status` 慢到 0.5~1.5 秒、watchdog 报警 847~5191 ms。

这里锁死：`utils.http.ssl_context()` 必须复用同一个对象，
`new_client()` 必须把它传给 httpx。
"""

import asyncio
import ssl

import httpx
import pytest


class TestSslContextCached:
    def test_same_object_returned(self):
        from utils.http import ssl_context

        a = ssl_context()
        b = ssl_context()
        assert a is b, "SSL 上下文没有被复用 —— 每次新建会拖慢事件循环几百毫秒"

    def test_is_ssl_context(self):
        from utils.http import ssl_context

        assert isinstance(ssl_context(), ssl.SSLContext)


class TestNewClientPassesVerify:
    def test_verify_is_shared_context(self, monkeypatch):
        import utils.http as http_mod

        seen = {}

        class _Recorder:
            def __init__(self, **kwargs):
                seen.update(kwargs)

        monkeypatch.setattr(http_mod.httpx, "AsyncClient", _Recorder)
        http_mod.new_client(timeout=10)

        assert "verify" in seen, "new_client 没有传 verify，等于没复用上下文"
        assert seen["verify"] is http_mod.ssl_context()
        assert seen["timeout"] == 10

    def test_explicit_verify_wins(self, monkeypatch):
        """调用方显式给了 verify 就用它的（不要被默认值覆盖）"""
        import utils.http as http_mod

        seen = {}

        class _Recorder:
            def __init__(self, **kwargs):
                seen.update(kwargs)

        monkeypatch.setattr(http_mod.httpx, "AsyncClient", _Recorder)
        marker = object()
        http_mod.new_client(verify=marker)
        assert seen["verify"] is marker


class TestNoStrayAsyncClient:
    """防止有人新写代码时又直接用 httpx.AsyncClient，绕回复用"""

    def test_only_http_module_constructs_clients(self):
        import pathlib

        root = pathlib.Path(__file__).resolve().parent.parent / "bot"
        offenders = []
        for path in root.rglob("*.py"):
            if path.name == "http.py":
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for i, line in enumerate(text.splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                if "httpx.AsyncClient(" in line or (
                    "AsyncClient(" in line and "new_client(" not in line
                ):
                    offenders.append(f"{path.name}:{i}: {stripped[:70]}")

        assert not offenders, (
            "发现直接用 httpx.AsyncClient 的地方，应该改用 utils.http.new_client：\n  "
            + "\n  ".join(offenders)
        )


class TestPooledHttpClient:
    """连接池复用、代理热切换、隔离、无状态 Cookie 与退出关闭"""

    def test_reuses_same_client_within_loop(self):
        import utils.http as http_mod

        async def _run():
            try:
                async with http_mod.new_client(timeout=10) as c1:
                    async with http_mod.new_client(timeout=30) as c2:
                        assert c1._client is c2._client
                        assert c1._timeout == 10
                        assert c2._timeout == 30
            finally:
                await http_mod.close_pooled_clients()

        asyncio.run(_run())

    def test_isolates_proxy_trust_env_and_redirects(self):
        import utils.http as http_mod

        async def _run():
            try:
                async with http_mod.new_client(timeout=10) as c_default:
                    async with http_mod.new_client(timeout=10, trust_env=False) as c_local:
                        async with http_mod.new_client(timeout=10, follow_redirects=True) as c_redir:
                            async with http_mod.new_client(timeout=10, proxy="http://127.0.0.1:7890") as c_proxy:
                                ids = {
                                    id(c_default._client),
                                    id(c_local._client),
                                    id(c_redir._client),
                                    id(c_proxy._client),
                                }
                                assert len(ids) == 4
            finally:
                await http_mod.close_pooled_clients()

        asyncio.run(_run())

    def test_rebuilds_pool_when_system_proxy_changes(self, monkeypatch):
        """模拟 Clash 开关导致系统代理变化 → 自动重建客户端并关闭旧池"""
        import utils.http as http_mod

        state = {"fp": (("http", "http://127.0.0.1:7890"),)}
        monkeypatch.setattr(http_mod, "_system_proxy_fingerprint", lambda: state["fp"])

        async def _run():
            try:
                async with http_mod.new_client(timeout=10) as c1:
                    old_client = c1._client
                assert not old_client.is_closed

                # 模拟关闭系统代理
                state["fp"] = ()
                async with http_mod.new_client(timeout=10) as c2:
                    new_client_obj = c2._client
                assert new_client_obj is not old_client
                # 让事件循环跑完异步 aclose 任务
                await asyncio.sleep(0)
                assert old_client.is_closed
            finally:
                await http_mod.close_pooled_clients()

        asyncio.run(_run())

    def test_pooled_client_does_not_persist_cookies(self):
        """共享客户端不存储 Set-Cookie，避免跨请求串 Cookie"""
        import utils.http as http_mod

        async def _run():
            try:
                async with http_mod.new_client(timeout=10) as lease:
                    resp = httpx.Response(
                        200,
                        headers={"Set-Cookie": "sid=leak; Path=/"},
                        request=httpx.Request("GET", "https://example.com/"),
                    )
                    lease._client.cookies.extract_cookies(resp)
                    assert len(lease._client.cookies) == 0
            finally:
                await http_mod.close_pooled_clients()

        asyncio.run(_run())

    def test_close_pooled_clients_closes_all(self):
        import utils.http as http_mod

        async def _run():
            async with http_mod.new_client(timeout=10) as c1:
                async with http_mod.new_client(timeout=10, trust_env=False) as c2:
                    raw1, raw2 = c1._client, c2._client
            await http_mod.close_pooled_clients()
            assert raw1.is_closed
            assert raw2.is_closed

        asyncio.run(_run())
