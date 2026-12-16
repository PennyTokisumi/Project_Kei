"""共享的 SSL 上下文 + 进程内 HTTP 连接池

## 为什么需要这个模块

1. **共享 SSL 上下文（2026-11-11 实测）**：httpx 每新建 `AsyncClient` 都会同步加载
   certifi CA 包（约 400 ms，会阻塞整个事件循环）；复用同一个 `ssl.SSLContext` 后
   构造耗时降到 0 ms。
2. **复用 TCP/TLS 连接池（v2.8.3）**：每轮 B站/斗鱼/Pixiv 轮询和 DeepSeek 对话
   原先都会新建并销毁 `AsyncClient`，每次重新做 TCP+TLS 握手。现在对常见调用自动
   按 `(proxy, trust_env, follow_redirects)` 复用连接池，并具备三项安全护栏：
   - **系统代理热感知**：`trust_env=True` 且未显式传 `proxy` 时，通过
     `urllib.request.getproxies()`（实测 ~0.01 ms）比对系统代理指纹；
     Clash 运行中开关或换端口时立即重建客户端并异步关闭旧池，无需重启。
   - **Cookie 零串扰**：池化客户端挂载无状态 CookiePolicy（忽略 `Set-Cookie`，
     不跨请求持久化 Cookie），各请求显式传入的 `headers={"Cookie": ...}` 照常生效。
   - **事件循环隔离 + 退出清理**：池按当前运行中的 asyncio loop 隔离（测试里多次
     `asyncio.run()` 互不污染）；进程退出时由 `bot.py` 调 `close_pooled_clients()` 关闭。
"""

from __future__ import annotations

import asyncio
import http.cookiejar
import ssl
import threading
import urllib.request
from typing import Any
from weakref import WeakKeyDictionary

import certifi
import httpx

_lock = threading.Lock()
_context: ssl.SSLContext | None = None

# 保存真实类引用，便于识别测试里对 httpx.AsyncClient 的 monkeypatch
_REAL_ASYNC_CLIENT = httpx.AsyncClient

# 仅这些参数组合走池化；出现 transport / headers / cookies / auth / 显式 verify 等特殊参数时
# 直接新建独立 AsyncClient，保持 100% 行为兼容。
_POOLABLE_KEYS = frozenset({"timeout", "proxy", "trust_env", "follow_redirects"})

# {loop: {base_key: (proxy_fp, client)}}
_loop_pools: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple, tuple[tuple, httpx.AsyncClient]]] = (
    WeakKeyDictionary()
)


class _DropAllCookies(http.cookiejar.DefaultCookiePolicy):
    """禁用客户端级 Cookie 持久化，防止复用连接池时跨请求串 Cookie"""

    def set_ok(self, cookie, request) -> bool:  # noqa: ARG002
        return False

    def return_ok(self, cookie, request) -> bool:  # noqa: ARG002
        return False


def _stateless_cookies() -> http.cookiejar.CookieJar:
    return http.cookiejar.CookieJar(policy=_DropAllCookies())


def _system_proxy_fingerprint() -> tuple[tuple[str, str], ...]:
    """读取当前系统/环境代理指纹（Windows 查注册表约 0.01 ms）"""
    try:
        proxies = urllib.request.getproxies()
    except Exception:
        return ()
    return tuple(sorted((str(k), str(v)) for k, v in proxies.items()))


def ssl_context() -> ssl.SSLContext:
    """进程内共享的 SSL 上下文（首次调用时构建，约 400 ms，之后为 0）"""
    global _context
    if _context is None:
        with _lock:
            if _context is None:
                _context = ssl.create_default_context(cafile=certifi.where())
    return _context


class _PooledClientLease:
    """对共享 AsyncClient 的轻量租约：透传本次调用的 timeout，退出时不关闭底层连接池"""

    def __init__(self, client: httpx.AsyncClient, timeout: Any = None):
        self._client = client
        self._timeout = timeout

    async def __aenter__(self) -> "_PooledClientLease":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    def _inject_timeout(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        if self._timeout is not None and "timeout" not in kwargs:
            kwargs = dict(kwargs)
            kwargs["timeout"] = self._timeout
        return kwargs

    async def request(self, method: str, url: Any, **kwargs) -> httpx.Response:
        return await self._client.request(method, url, **self._inject_timeout(kwargs))

    async def get(self, url: Any, **kwargs) -> httpx.Response:
        return await self._client.get(url, **self._inject_timeout(kwargs))

    async def post(self, url: Any, **kwargs) -> httpx.Response:
        return await self._client.post(url, **self._inject_timeout(kwargs))

    async def put(self, url: Any, **kwargs) -> httpx.Response:
        return await self._client.put(url, **self._inject_timeout(kwargs))

    async def delete(self, url: Any, **kwargs) -> httpx.Response:
        return await self._client.delete(url, **self._inject_timeout(kwargs))

    async def head(self, url: Any, **kwargs) -> httpx.Response:
        return await self._client.head(url, **self._inject_timeout(kwargs))

    async def patch(self, url: Any, **kwargs) -> httpx.Response:
        return await self._client.patch(url, **self._inject_timeout(kwargs))

    async def options(self, url: Any, **kwargs) -> httpx.Response:
        return await self._client.options(url, **self._inject_timeout(kwargs))

    def stream(self, method: str, url: Any, **kwargs):
        return self._client.stream(method, url, **self._inject_timeout(kwargs))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


def _get_or_create_pooled(
    loop: asyncio.AbstractEventLoop,
    *,
    proxy: str | None,
    trust_env: bool,
    follow_redirects: bool,
) -> httpx.AsyncClient:
    pool = _loop_pools.setdefault(loop, {})
    base_key = (proxy, trust_env, follow_redirects)
    proxy_fp = _system_proxy_fingerprint() if (trust_env and proxy is None) else ()

    entry = pool.get(base_key)
    if entry is not None:
        cached_fp, cached_client = entry
        if cached_fp == proxy_fp and not cached_client.is_closed:
            return cached_client
        # 系统代理已切换或旧客户端已关闭 → 异步清理旧池并重建
        if not cached_client.is_closed:
            try:
                loop.create_task(cached_client.aclose())
            except RuntimeError:
                pass

    client_kwargs: dict[str, Any] = {
        "verify": ssl_context(),
        "trust_env": trust_env,
        "follow_redirects": follow_redirects,
        "cookies": _stateless_cookies(),
        "limits": httpx.Limits(
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=45.0,
        ),
    }
    if proxy is not None:
        client_kwargs["proxy"] = proxy

    client = httpx.AsyncClient(**client_kwargs)
    pool[base_key] = (proxy_fp, client)
    return client


async def close_pooled_clients() -> None:
    """关闭当前事件循环下所有缓存的 HTTP 连接池（用于进程退出或测试收尾）"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    pool = _loop_pools.pop(loop, None)
    if not pool:
        return
    for _, client in list(pool.values()):
        if not client.is_closed:
            try:
                await client.aclose()
            except Exception:
                pass


def new_client(**kwargs) -> Any:
    """获取复用 SSL 上下文（并在异步运行时复用连接池）的 HTTP 客户端

    调用方保持原样 `async with new_client(timeout=10) as client:` 即可。
    遇到以下情况自动退回独立 `httpx.AsyncClient(**kwargs)`：
    - 无运行中的事件循环（如同步测试直接调用）
    - 测试对 `httpx.AsyncClient` 做了 monkeypatch
    - 传入了特殊参数（自定义 `verify` / `transport` / `headers` / `cookies` 等）
    """
    can_pool = (
        httpx.AsyncClient is _REAL_ASYNC_CLIENT
        and set(kwargs).issubset(_POOLABLE_KEYS)
    )
    if can_pool:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            proxy = kwargs.get("proxy")
            trust_env = kwargs.get("trust_env", True)
            follow_redirects = kwargs.get("follow_redirects", False)
            timeout = kwargs.get("timeout")
            client = _get_or_create_pooled(
                loop,
                proxy=proxy,
                trust_env=trust_env,
                follow_redirects=follow_redirects,
            )
            return _PooledClientLease(client, timeout=timeout)

    kwargs.setdefault("verify", ssl_context())
    return httpx.AsyncClient(**kwargs)
