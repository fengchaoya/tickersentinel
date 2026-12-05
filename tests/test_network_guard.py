"""conftest 的联网拦截：连外网 / 解析外部域名被拦下并记账（测试结束时判失败），本机照常放行。"""

import asyncio
import socket

import httpx
import pytest

import conftest
from conftest import NetworkBlocked


def _forget_attempts():
    conftest._NET_ATTEMPTS.clear()  # 本测试故意联网：清掉记账，免得 _no_network 判它失败


def test_external_connections_and_lookups_are_blocked():
    try:
        with pytest.raises(NetworkBlocked):
            socket.getaddrinfo("finnhub.io", 443)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            with pytest.raises(NetworkBlocked):
                s.connect(("93.184.216.34", 80))
        finally:
            s.close()
        with pytest.raises(httpx.ConnectError):  # httpx 把它当成连不上
            httpx.get("https://finnhub.io/api/v1/quote", timeout=2)
        assert any("finnhub.io" in a for a in conftest._NET_ATTEMPTS)
    finally:
        _forget_attempts()


async def test_local_sockets_still_work():
    """asyncio 的事件循环、本机回环连接不受影响。"""
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.close()
    server.close()
    await server.wait_closed()
    assert socket.getaddrinfo("localhost", port)
    assert conftest._NET_ATTEMPTS == []
