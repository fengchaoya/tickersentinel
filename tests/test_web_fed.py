"""网页上的议息预期：宏观页卡片（概率表片段、小图接口）、总览宏观看板的一行。离线（ASGITransport + 假数据源）。"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")


from test_fed_odds import NOW, FakeFed, make, zq_bars  # noqa: E402
from web_support import client, make_ctx  # noqa: E402

from tickersentinel.barstore import BarStore  # noqa: E402
from tickersentinel.sources.base import SourceError  # noqa: E402
from tickersentinel.sources.macro import MacroSnapshot  # noqa: E402


def seeded(tmp_path):
    store = BarStore(tmp_path / "bars.sqlite3")
    for s, df in zq_bars().items():
        store.upsert(s, df, "yfinance")
    return store


async def test_macro_page_has_fed_card(settings, tmp_path):
    store = seeded(tmp_path)
    ctx = make_ctx(settings, now=NOW, bars=store, fed=make(settings, bars=store))
    async with client(ctx) as c:
        r = (await c.get("/macro")).text
    assert "议息预期" in r and 'hx-get="/partials/macro/fed"' in r and 'id="fd-chart"' in r
    assert "/static/js/fed.js?v=" in r and "/static/css/fed.css?v=" in r
    async with client(make_ctx(settings, now=NOW, bars=store)) as c:  # 没打开：不出卡片、不加载脚本
        r = (await c.get("/macro")).text
    assert "fd-table" not in r and "fed.js" not in r
    async with client(make_ctx(settings, now=NOW, fed=make(settings))) as c:  # 没有分钟线库：只有表格，没有小图
        r = (await c.get("/macro")).text
    assert 'id="fd-table"' in r and 'id="fd-chart"' not in r
    store.close()


async def test_fed_partial_table(settings):
    ctx = make_ctx(settings, now=NOW, fed=make(settings))
    async with client(ctx) as c:
        r = await c.get("/partials/macro/fed")
    assert r.status_code == 200
    t = r.text
    assert "目标区间 <strong class=\"num\">3.75–4.00%</strong>" in t and "EFFR" in t
    assert "加息 25bp 78% · 不变 22%" in t and "Kalshi" in t and "加息 25bp 77%" in t
    assert t.count("<tr>") == 1 + 4  # 表头 + 4 次会议
    assert "4.00–4.25%" in t and 'class="fd-seg b-h1"' in t and 'class="fd-seg b-hold"' in t
    assert ">+6<" in t  # 12 月加息概率较 24 小时前 +5.7 个点


async def test_fed_partial_disabled_and_error(settings):
    async with client(make_ctx(settings, now=NOW)) as c:
        assert "没有打开" in (await c.get("/partials/macro/fed")).text
        assert (await c.get("/api/macro/fed/history?window=24h")).status_code == 404
    async with client(make_ctx(settings, now=NOW, fed=FakeFed(error=SourceError("全都取不到")))) as c:
        r = await c.get("/partials/macro/fed")
    assert r.status_code == 200 and "暂时取不到" in r.text and "全都取不到" in r.text


async def test_fed_history_api(settings, tmp_path):
    store = seeded(tmp_path)
    ctx = make_ctx(settings, now=NOW, bars=store, fed=make(settings, bars=store))
    async with client(ctx) as c:
        r = await c.get("/api/macro/fed/history?window=5d&live=1")
    assert r.status_code == 200
    d = r.json()
    assert d["meeting"] == "2026-12-09" and d["store"] is True
    lines = {x["bp"]: x for x in d["zq"]}
    assert lines[25]["cls"] == "b-h1" and lines[0]["cls"] == "b-hold"
    assert lines[25]["points"][-1][1] == pytest.approx(77.5)
    store.close()


async def test_overview_fed_row(settings):
    """总览宏观一条下面的议息预期：下一次会议、期货概率最大的两档、较 24 小时的变化、Kalshi 最大的一档。"""
    from test_web_overview import FakeMacro, macro_snapshot

    from tickersentinel.web.overview_panels import macro_data

    snap: MacroSnapshot = macro_snapshot()
    snap.fed = await make(settings).snapshot()
    ctx = make_ctx(settings, now=NOW, macro=FakeMacro(snap))
    fed = (await macro_data(ctx))["fed"]
    assert f"{fed['day']:%m-%d}" == "12-09" and fed["range"] == "3.75–4.00%"
    assert fed["moves"][0] == ("加息 25bp", 78) and round(fed["change"]) == 6 and fed["kalshi"][0][0] == "加息 25bp"
    async with client(ctx) as c:
        r = (await c.get("/partials/overview/macro")).text
    assert "议息预期" in r and "12-09 会议" in r and "78%" in r
    snap.fed = None
    assert (await macro_data(ctx))["fed"] is None


async def test_fed_partial_shows_lagging_note(settings):
    """决议刚公布、期货还没跟上时，卡片头部标出“期货还停在 MM-DD 决议之前”。"""
    from datetime import date

    fed = make(settings)
    real = fed.snapshot

    async def lagging_snapshot(*a, **kw):
        snap = await real(*a, **kw)
        snap.lagging = date(2026, 10, 28)
        return snap

    fed.snapshot = lagging_snapshot
    async with client(make_ctx(settings, now=NOW, fed=fed)) as c:
        t = (await c.get("/partials/macro/fed")).text
    assert "期货还停在 10-28 决议之前" in t
