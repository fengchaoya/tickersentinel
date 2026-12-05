"""共享 HTTP 工具：统一超时、User-Agent、简单重试（429 / 5xx / 网络错误）。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from tickersentinel.sources.base import SourceError

log = logging.getLogger(__name__)

DEFAULT_UA = "Mozilla/5.0 (compatible; tickersentinel/0.1)"
_RETRY_STATUS = {429, 500, 502, 503, 504}


def make_client(timeout: float = 12.0, headers: dict[str, str] | None = None, **kw: Any) -> httpx.AsyncClient:
    h = {"User-Agent": DEFAULT_UA}
    h.update(headers or {})
    # 带密钥请求头的来源（Alpaca）传 follow_redirects=False：httpx 跨域重定向只去掉 Authorization / Cookie，
    # 自定义的密钥头会原样带到重定向目标（审查 prices-7）
    kw.setdefault("follow_redirects", True)
    return httpx.AsyncClient(timeout=timeout, headers=h, **kw)


async def request(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    retries: int = 2,
    backoff: float = 1.5,
    source: str = "",
) -> httpx.Response:
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = await client.get(url, params=params, headers=headers)
            if resp.status_code in _RETRY_STATUS and attempt < retries:
                await asyncio.sleep(backoff ** (attempt + 1))
                continue
            if resp.status_code >= 400:
                raise SourceError(f"[{source}] HTTP {resp.status_code}：{_redact(str(resp.url))} {resp.text[:200]!r}",
                                  status=resp.status_code)
            if resp.is_redirect:  # 不跟随重定向的客户端（follow_redirects=False）：当作取数失败
                raise SourceError(f"[{source}] HTTP {resp.status_code} 重定向到 {_redact(resp.headers.get('location', ''))}，"
                                  f"不跟随：{_redact(str(resp.url))}", status=resp.status_code)
            return resp
        except httpx.HTTPError as exc:
            last_exc = exc
            if attempt < retries:
                await asyncio.sleep(backoff ** (attempt + 1))
                continue
    raise SourceError(f"[{source}] 网络错误：{_redact(url)}（{type(last_exc).__name__}: {last_exc}）")


async def get_json(client: httpx.AsyncClient, url: str, **kw: Any) -> Any:
    resp = await request(client, url, **kw)
    try:
        return resp.json()
    except ValueError as exc:
        raise SourceError(f"[{kw.get('source', '')}] 返回的不是 JSON：{resp.text[:200]!r}") from exc


async def post_json(client: httpx.AsyncClient, url: str, payload: Any, *, retries: int = 2, backoff: float = 1.5,
                    source: str = "") -> Any:
    """POST 一个 JSON、取回 JSON（Hyperliquid 的 info 接口这样用）；重试规则同 request。"""
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = await client.post(url, json=payload)
            if resp.status_code in _RETRY_STATUS and attempt < retries:
                await asyncio.sleep(backoff ** (attempt + 1))
                continue
            if resp.status_code >= 400:
                raise SourceError(f"[{source}] HTTP {resp.status_code}：{_redact(url)} {resp.text[:200]!r}", status=resp.status_code)
            try:
                return resp.json()
            except ValueError as exc:
                raise SourceError(f"[{source}] 返回的不是 JSON：{resp.text[:200]!r}") from exc
        except httpx.HTTPError as exc:
            last_exc = exc
            if attempt < retries:
                await asyncio.sleep(backoff ** (attempt + 1))
                continue
    raise SourceError(f"[{source}] 网络错误：{_redact(url)}（{type(last_exc).__name__}: {last_exc}）")


async def get_bytes(client: httpx.AsyncClient, url: str, **kw: Any) -> bytes:
    return (await request(client, url, **kw)).content


def _redact(url: str) -> str:
    """日志里隐藏 token / apikey。"""
    import re

    return re.sub(r"(token|apikey|api_key|crtfc_key)=[^&]+", r"\1=***", url)
