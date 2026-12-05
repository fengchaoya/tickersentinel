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


async def test_overview_board_fed_row(settings):
    from test_web_overview import FakeMacro, macro_snapshot

    snap: MacroSnapshot = macro_snapshot()
    snap.fed = await make(settings).snapshot()
    async with client(make_ctx(settings, now=NOW, macro=FakeMacro(snap))) as c:
        r = (await c.get("/partials/overview/macro")).text
    assert "议息预期" in r and "12-09 会议，现在 3.75–4.00%" in r
    assert "加息 25bp <strong class=\"num\">78%</strong>" in r and "24h +6" in r and "Kalshi 加息 25bp" in r
    snap.fed = None
    async with client(make_ctx(settings, now=NOW, macro=FakeMacro(snap))) as c:
        assert "议息预期" not in (await c.get("/partials/overview/macro")).text


def _links_outside_rows(html: str) -> list[str]:
    """宏观看板里带 mq-link 的元素，不在 tr.mq-row 里的（按标签栈数，模板是我们自己的、标签都闭合）。"""
    from html.parser import HTMLParser

    void = {"br", "img", "input", "col", "meta", "link", "hr", "wbr", "polyline", "path", "circle", "line", "rect"}

    class P(HTMLParser):
        def __init__(self):
            super().__init__()
            self.stack: list[tuple[str, set[str]]] = []
            self.bad: list[str] = []

        def handle_starttag(self, tag, attrs):
            cls = set((dict(attrs).get("class") or "").split())
            if "mq-link" in cls and not any(t == "tr" and "mq-row" in c for t, c in self.stack):
                self.bad.append(f"<{tag} class={' '.join(sorted(cls))}>")
            if tag not in void:
                self.stack.append((tag, cls))

        def handle_startendtag(self, tag, attrs):
            self.handle_starttag(tag, attrs)
            if tag not in void:
                self.stack.pop()

        def handle_endtag(self, tag):
            for i in range(len(self.stack) - 1, -1, -1):
                if self.stack[i][0] == tag:
                    del self.stack[i:]
                    break

    p = P()
    p.feed(html)
    return p.bad


async def test_overview_board_links_stay_inside_rows(settings):
    """mq-link 的 ::after 铺满它所在的表格行；放到表格行外面（2026-11-07 议息预期那一行）会铺满整页，
    盖住“对话”选项卡等按钮，点哪儿都跳到宏观页。离线测不了布局，只查结构和 CSS 选择器。"""
    from pathlib import Path

    from test_web_overview import FakeMacro, macro_snapshot

    snap: MacroSnapshot = macro_snapshot()
    snap.fed = await make(settings).snapshot()
    async with client(make_ctx(settings, now=NOW, macro=FakeMacro(snap))) as c:
        r = (await c.get("/partials/overview/macro")).text
    assert "mq-fed" in r and "mq-link" in r
    assert _links_outside_rows(r) == []

    import tickersentinel.web as web

    css = (Path(web.__file__).parent / "static" / "css" / "overview.css").read_text(encoding="utf-8")
    rules = [ln for ln in css.splitlines() if "mq-link" in ln and "::after" in ln]
    assert rules and all("tr.mq-row" in ln for ln in rules), rules


def test_links_outside_rows_helper():
    assert _links_outside_rows('<table><tr class="mq-row"><td><a class="mq-link">x</a></td></tr></table>') == []
    assert _links_outside_rows('<div><a class="mq-fed mq-link">x</a></div>') == ["<a class=mq-fed mq-link>"]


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
