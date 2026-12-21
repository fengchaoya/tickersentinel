"""简报存档页（/briefs）：briefs 表与推送记录合并去重、筛选、分页、搜索、详情的上一份 / 下一份、问一下的交接。全部离线。"""

import re
from datetime import date, timedelta

import pytest

pytest.importorskip("fastapi")

from tickersentinel.models import Message  # noqa: E402
from tickersentinel.storage import Storage  # noqa: E402
from tickersentinel.web import briefs_data as bd  # noqa: E402

from conftest import utc  # noqa: E402
from web_support import client, make_ctx  # noqa: E402

NOW = utc(2026, 11, 7, 16, 0)  # 芝加哥 10:00（周六）
BODY = "**盘前要点**：存储板块高开。\n- MU 盘前 +3.1%，[路透](https://example.com/a)\n- [坏链接](javascript:alert(1))\n<script>x</script>"


def add_brief(st: Storage, kind: str, at, *, title: str | None = None, body: str = BODY, mid: str | None = "om_1",
              sent=None, channel: str = "feishu", record: bool = True, ok: bool = True, error: str | None = None) -> int | None:
    """模拟 App.run_brief：先推送（messages 表），成功了再记 briefs 表。sent=False 时只记 briefs（推送记录启用之前）。"""
    names = {"premarket": "☀️ 盘前简报", "close": "🌙 收盘简报", "weekly": "📅 周报"}
    title = title or f"{names[kind]} · {at.strftime('%m-%d')}"
    if sent is not False:
        st.record_message(Message(title=title, body=body, kind="brief"), channel=channel, message_id=mid if ok else None,
                          ok=ok, error=error, at=sent or at + timedelta(minutes=1))
    if record and ok:
        return st.record_brief(kind, title, body, mid, at=at)
    return None


def test_merge_dedupes_and_keeps_message_only_and_failed():
    st = Storage(":memory:")
    old = add_brief(st, "close", utc(2026, 10, 23, 22), sent=False, mid="om_old")  # 推送记录之前：只在 briefs 表
    b1 = add_brief(st, "premarket", utc(2026, 11, 6, 13, 30), mid="om_a", sent=utc(2026, 11, 6, 13, 49))  # 晚 19 分钟
    # 渠道消息 ID 不一致（console 重启后计数重复等）：靠标题 + 正文长度对上
    b2 = add_brief(st, "close", utc(2026, 11, 6, 21, 15), mid="om_b")
    st._exec("UPDATE messages SET message_id = 'console-1' WHERE message_id = 'om_b'")
    # 没送达：只在 messages 表（ok = 0）；看门狗之后重发成功
    add_brief(st, "weekly", utc(2026, 11, 7, 15), ok=False, error="TimeoutError: 飞书超时")
    b3 = add_brief(st, "weekly", utc(2026, 11, 7, 15, 15), title="📅 周报 · 11-07", mid="om_c")
    # 推送成功但 briefs 表没记上（例如记库前出错）：只在 messages 表
    st.record_message(Message(title="☀️ 盘前简报 · 11-05", body="短", kind="brief"), channel="feishu", message_id="om_d",
                      at=utc(2026, 11, 5, 13, 31))
    # 别的消息不算
    st.record_message(Message(title="🔻 MU", body="x", kind="alert"), channel="feishu", message_id="om_e", at=NOW)

    es = bd.load_entries(st)
    keys = [e.key for e in es]
    assert len(es) == 6 and keys[-1] == f"b{old}" and keys[-2].startswith("m")
    by = {e.key: e for e in es}
    assert by[f"b{b1}"].message_ids and by[f"b{b1}"].delay_minutes == 19 and by[f"b{b1}"].channel_name == "飞书"
    assert by[f"b{b2}"].message_ids and by[f"b{b2}"].channel == "feishu"
    assert by[f"b{b3}"].status_name == "已推送 · 飞书"
    failed = [e for e in es if not e.ok]
    assert len(failed) == 1 and failed[0].kind == "weekly" and failed[0].status_name == "未送达"
    assert "飞书超时" in failed[0].error and failed[0].brief_id is None
    lone = by[keys[-2]]
    assert lone.kind == "premarket" and lone.ok and lone.brief_id is None
    assert by[f"b{old}"].message_ids == [] and by[f"b{old}"].status_name == "已推送"
    # 合并了的推送记录也找得到（跳到 b<id>）；纯数字当简报 id
    mid_of_b1 = by[f"b{b1}"].message_ids[0]
    assert es[bd.find(es, f"m{mid_of_b1}")].key == f"b{b1}"
    assert es[bd.find(es, str(b1))].key == f"b{b1}"
    assert bd.find(es, "x1") is None and bd.find(es, "b999") is None and bd.find(es, "../etc") is None


def test_console_ids_repeat_across_restarts_need_title_and_time():
    st = Storage(":memory:")
    # 两次运行的 console 渠道都返回 "1"：消息 ID 一样，但标题、时间对不上的不能合并
    a = add_brief(st, "premarket", utc(2026, 11, 2, 13, 30), mid="1")
    b = add_brief(st, "premarket", utc(2026, 11, 3, 13, 30), mid="1", body=BODY + "\n第二天")
    es = bd.load_entries(st)
    assert sorted(e.key for e in es) == sorted([f"b{a}", f"b{b}"])
    assert all(len(e.message_ids) == 1 for e in es)
    assert {e.key: e.message_ids[0] for e in es}[f"b{a}"] < {e.key: e.message_ids[0] for e in es}[f"b{b}"]


def test_filters_parse_and_apply(settings):
    st = Storage(":memory:")
    tz = settings.tz
    add_brief(st, "premarket", utc(2026, 10, 30, 13, 30), body="十月 盘前 SNDK")
    add_brief(st, "close", utc(2026, 11, 2, 21, 15), body="十一月 收盘 100%_涨")
    add_brief(st, "weekly", utc(2026, 11, 7, 15), body="周报 MU 强势")
    # 芝加哥 11-01 00:30 前的 UTC 时刻：本地还是 10-31
    add_brief(st, "close", utc(2026, 11, 1, 4, 0), body="本地 10-31")
    es = bd.load_entries(st)

    f = bd.Filters.parse({"kind": "close"})
    assert [e.kind for e in bd.apply(es, f, tz, st)] == ["close", "close"]
    f = bd.Filters.parse({"month": "2026-10"})
    assert len(bd.apply(es, f, tz, st)) == 2  # 10-30 和本地 10-31 那份
    f = bd.Filters.parse({"from": "2026-11-07", "to": "2026-11-01"})  # 前后颠倒自动换过来
    assert f.start == date(2026, 11, 1) and f.end == date(2026, 11, 7)
    assert len(bd.apply(es, f, tz, st)) == 2
    assert len(bd.apply(es, bd.Filters.parse({"q": "mu"}), tz, st)) == 1  # 英文不分大小写
    assert len(bd.apply(es, bd.Filters.parse({"q": "%_"}), tz, st)) == 1  # % 和 _ 按字面匹配
    assert bd.apply(es, bd.Filters.parse({"q": "_"}), tz, st)[0].kind == "close"
    assert bd.apply(es, bd.Filters.parse({"q": "不存在的词"}), tz, st) == []
    # 写错的参数当没写
    bad = bd.Filters.parse({"kind": "x", "month": "2026-13", "from": "abc", "page": "-3"})
    assert not bad.active and bad.page == 1
    assert bd.Filters.parse({"month": "2026-1"}).month == "2026-01"
    # 查询串：改了筛选回到第 1 页；翻页保留筛选
    f = bd.Filters.parse({"kind": "close", "q": "存储 板块", "page": "3"})
    assert f.query(page=4) == "?kind=close&q=%E5%AD%98%E5%82%A8+%E6%9D%BF%E5%9D%97&page=4"
    assert "page" not in f.query(kind="weekly") and f.keep() == "?kind=close&q=%E5%AD%98%E5%82%A8+%E6%9D%BF%E5%9D%97"
    ms = bd.months(es, tz)
    assert [m["value"] for m in ms] == ["2026-11", "2026-10"] and [m["count"] for m in ms] == [2, 2]


def test_paginate_and_group():
    es = [bd.BriefEntry(key=f"b{i}", kind="close", title="t", at=utc(2026, 11, 1 + i // 3, 21 - i % 3)) for i in range(7)]
    es.sort(key=lambda e: e.at, reverse=True)
    p = bd.paginate(es, 2, size=3)
    assert p.page == 2 and p.pages == 3 and p.total == 7 and p.has_prev and p.has_next and len(p.items) == 3
    assert bd.paginate(es, 99, size=3).page == 3 and bd.paginate([], 1).pages == 1
    import zoneinfo

    groups = bd.group_by_day(es, zoneinfo.ZoneInfo("America/Chicago"))
    assert [len(g["rows"]) for g in groups] == [1, 3, 3] and groups[0]["title"].startswith("2026-11-03")


async def test_list_page(settings):
    st = Storage(":memory:")
    add_brief(st, "premarket", utc(2026, 11, 6, 13, 30), mid="om_a")
    add_brief(st, "close", utc(2026, 11, 6, 21, 15), mid="om_b")
    add_brief(st, "weekly", utc(2026, 11, 7, 15), ok=False, error="boom")
    ctx = make_ctx(settings, storage=st, now=NOW)
    async with client(ctx) as c:
        r = await c.get("/briefs")
        assert r.status_code == 200
        html = r.text
        assert 'href="/briefs" class="tab active"' in html  # 导航
        assert "2026-11-07 周六" in html and "2026-11-06 周五" in html
        assert html.index("2026-11-07") < html.index("2026-11-06")  # 新的在前
        assert "07:30" in html and "15:15" in html  # 芝加哥时间（11-01 起冬令时 CST）
        assert "未送达" in html and "1 份未送达" in html and "已推送 · 飞书" in html
        assert "<script>x</script>" not in html  # 摘要转义
        r = await c.get("/briefs?kind=close")
        assert "收盘简报" in r.text and "盘前简报 · 11-06" not in r.text
        r = await c.get("/briefs?q=没有这个词")
        assert "这个筛选条件下没有简报" in r.text
        empty = make_ctx(settings, now=NOW)
    async with client(empty) as c:
        assert "还没有简报" in (await c.get("/briefs")).text


async def test_list_pagination_links(settings, monkeypatch):
    monkeypatch.setattr(bd, "PAGE_SIZE", 2)
    st = Storage(":memory:")
    for d in range(5):
        add_brief(st, "close", utc(2026, 11, 2 + d, 21, 15), mid=f"om_{d}")
    ctx = make_ctx(settings, storage=st, now=NOW)
    async with client(ctx) as c:
        r = await c.get("/briefs?kind=close")
        assert "第 1 / 3 页" in r.text and 'href="/briefs?kind=close&amp;page=2"' in r.text
        r = await c.get("/briefs?kind=close&page=3")
        assert "第 3 / 3 页" in r.text and r.text.count('class="br-row') == 1


async def test_detail_page_prev_next_and_safe_markdown(settings):
    st = Storage(":memory:")
    a = add_brief(st, "premarket", utc(2026, 11, 5, 13, 30), mid="om_a")
    b = add_brief(st, "close", utc(2026, 11, 5, 21, 15), mid="om_b", sent=utc(2026, 11, 5, 21, 46))
    c_ = add_brief(st, "premarket", utc(2026, 11, 6, 13, 30), mid="om_c")
    ctx = make_ctx(settings, storage=st, now=NOW)
    async with client(ctx) as c:
        r = await c.get(f"/briefs/b{b}")
        assert r.status_code == 200
        html = r.text
        assert "<strong>盘前要点</strong>" in html and 'href="https://example.com/a"' in html
        assert 'href="javascript' not in html and "<script>x</script>" not in html
        assert f'href="/briefs/b{a}" data-nav="older"' in html and f'href="/briefs/b{c_}" data-nav="newer"' in html
        assert "晚 31 分钟" in html and "2026-11-05 15:15 CST" in html
        assert f'href="/?ask_brief=b{b}"' in html and 'data-copy="brief-raw"' in html
        raw = re.search(r'<textarea id="brief-raw"[^>]*>(.*?)</textarea>', html, re.S).group(1)
        assert "🌙 收盘简报" in raw and "&lt;script&gt;" in raw  # 原文（转义后放进 textarea）
        # 带着筛选：上一份 / 下一份只在筛选结果里走
        r = await c.get(f"/briefs/b{c_}?kind=premarket")
        assert f'href="/briefs/b{a}?kind=premarket" data-nav="older"' in r.text and "（筛选结果）" in r.text
        assert 'data-nav="newer"' not in r.text
        # 合并了的推送记录、纯数字：跳到规范地址
        mid = bd.load_entries(st)[1].message_ids[0]
        r = await c.get(f"/briefs/m{mid}", follow_redirects=False)
        assert r.status_code == 307 and r.headers["location"] == f"/briefs/b{b}"
        r = await c.get(f"/briefs/{a}?kind=close", follow_redirects=False)
        assert r.headers["location"] == f"/briefs/b{a}?kind=close"
        # 不存在的
        assert (await c.get("/briefs/b999")).status_code == 404
        assert (await c.get("/briefs/zz")).status_code == 404
        assert "页面不存在" in (await c.get("/briefs/b999")).text


async def test_api_brief_for_ask_handoff(settings):
    st = Storage(":memory:")
    b = add_brief(st, "close", utc(2026, 11, 6, 21, 15), body="**要点**\n- [链接](https://example.com)\n" + "长" * 7000)
    ctx = make_ctx(settings, storage=st, now=NOW)
    async with client(ctx) as c:
        r = await c.get(f"/api/briefs/b{b}")
        assert r.status_code == 200
        d = r.json()
        assert d["key"] == f"b{b}" and d["kind"] == "close" and d["title"].startswith("收盘简报")
        assert d["text"].startswith("🌙 收盘简报") and "**" not in d["text"] and "链接" in d["text"]
        assert len(d["text"]) == bd.ASK_MAX
        assert (await c.get("/api/briefs/b42")).status_code == 404
        # 总览页的脚本认 ask_brief 参数
        js = (await c.get("/static/js/overview.js")).text
        assert "ask_brief" in js and "/api/briefs/" in js


async def test_overview_feed_links_to_archive(settings):
    st = Storage(":memory:")
    add_brief(st, "close", utc(2026, 11, 6, 21, 15))
    mid = st.recent_messages(1)[0]["id"]
    ctx = make_ctx(settings, storage=st, now=NOW)
    async with client(ctx) as c:
        html = (await c.get("/")).text
        assert f'href="/briefs/m{mid}"' in html and "在简报存档里打开" in html
        r = await c.get(f"/briefs/m{mid}", follow_redirects=True)  # 跟着跳到 b<id>
        assert r.status_code == 200 and "收盘简报" in r.text


# ───────── 正文分节（详情页：总览 + 左边小标题、右边正文） ─────────


def _shape(body):
    lead, intro, secs = bd.split_sections(body)
    return lead, intro, [(x.title, x.note, x.body) for x in secs]


def test_split_sections_bold_lines_and_headings():
    lead, intro, secs = _shape("**总览**：财报超预期，**指引**保守。\n\n**MU（美光）**\n- **财报解读**：第一条\n- 第二条\n\n"
                               "### 行业·存储芯片\n- 现货价回落\n\n**联动体检**（近 120 个交易日）：\n- SKHY")
    assert lead == "财报超预期，**指引**保守。" and intro == ""
    assert secs == [("MU", "美光", "- **财报解读**：第一条\n- 第二条"),  # 节里的粗体标签是正文，不再拆
                    ("行业·存储芯片", "", "- 现货价回落"), ("联动体检", "近 120 个交易日", "- SKHY")]


def test_split_sections_bullet_headings():
    # 小标题是列表项、正文是缩进的子项：缩进提到最外层
    lead, _, secs = _shape("总览：板块回落\n\n- **MU**\n  - 第一条\n    - 更细的\n- **SNDK**：\n  - 第二条")
    assert lead == "板块回落"
    assert secs == [("MU", "", "- 第一条\n  - 更细的"), ("SNDK", "", "- 第二条")]
    # 子项忘了缩进
    assert [t for t, _, _ in _shape("总览\n\n- **MU**\n- 第一条\n- **SNDK**\n- 第二条")[2]] == ["MU", "SNDK"]
    # 一项一节：- **MU**：一句话
    _, _, secs = _shape("总览一句\n\n- **MU**：涨\n- **明日关注（12-09 周三）**：CPI\n  - 子项")
    assert secs == [("MU", "", "涨"), ("明日关注", "12-09 周三", "CPI\n- 子项")]
    # 列表项只有粗体名字开出来的节，里面带标签的子项（没缩进）不另成一节
    _, _, secs = _shape("总览\n\n- **MU**\n- **公告**：减持\n- **LITE**\n- **公告**：并购")
    assert [(t, b) for t, _, b in secs] == [("MU", "- **公告**：减持"), ("LITE", "- **公告**：并购")]


def test_split_sections_mixed_styles():
    # 有的带子项、有的一句话：后一节不能并进上一只股票里
    _, _, secs = _shape("总览\n\n- **MU**\n  - 财报超预期\n- **SNDK**：无重要新闻\n- **LITE**\n  1. 订单\n- **明日关注**：CPI")
    assert secs == [("MU", "", "- 财报超预期"), ("SNDK", "", "无重要新闻"), ("LITE", "", "1. 订单"), ("明日关注", "", "CPI")]
    # 最后一节没有内容
    assert [t for t, _, _ in _shape("总览\n\n- **MU**\n  一段话\n- **SNDK**")[2]] == ["MU", "SNDK"]
    # 紧跟在 **MU** 后面的标签行是它的正文；隔开的、列表后面的是下一节
    _, _, secs = _shape("总览\n\n**MU**\n**财报**：超预期\n**减持**：卖出\n\n**SNDK**\n- 无重要新闻\n**明日关注**：CPI")
    assert secs == [("MU", "", "**财报**：超预期\n**减持**：卖出"), ("SNDK", "", "- 无重要新闻"), ("明日关注", "", "CPI")]


def test_split_sections_lead_line():
    for head in ("**总览**\n存储回落。", "## 总览\n\n存储回落。", "总览：\n存储回落。", "**总览：存储回落。**", "**总览：**存储回落。"):
        lead, intro, secs = _shape(head + "\n\n**MU**\n- a\n\n**SNDK**\n- b")
        assert (lead, intro, len(secs)) == ("存储回落。", "", 2), head
    # 漏写了总览、第一行就是股票
    lead, _, secs = _shape("**MU**：涨 3%\n**SNDK / SKHY（存储）**：跌 2%")
    assert lead == "" and secs == [("MU", "", "涨 3%"), ("SNDK / SKHY", "存储", "跌 2%")]


def test_split_sections_falls_back_when_there_is_no_structure():
    for body in (None, "", "只有一段话。", "**只有一节**\n- 一条", "一段话\n\n- 第一条\n- 第二条",
                 "**这一句很长很长很长很长很长很长很长很长很长很长很长很长很长是结论不是小标题**\n\n正文"):
        assert bd.split_sections(body) == ("", "", [])


async def test_long_link_titles_are_not_source_chips(settings):
    """没用大模型的简报把整条新闻标题当链接：按普通链接显示（.is-long），来源名才是小标签。"""
    st = Storage(":memory:")
    title = "Micron guides below the most optimistic estimates"
    bid = add_brief(st, "premarket", utc(2026, 11, 6, 13, 30), body=f"**行情**\n- MU\n\n**新闻**（仅列标题）\n- [{title}](https://n.example/1) [Yahoo](https://n.example/2)")
    async with client(make_ctx(settings, storage=st, now=NOW)) as c:
        html = (await c.get(f"/briefs/b{bid}")).text
    assert f'<a class="is-long" href="https://n.example/1" target="_blank" rel="noopener noreferrer">{title}</a>' in html
    assert '<a href="https://n.example/2" target="_blank"' in html


async def test_detail_sections_render_lead_names_and_links(settings):
    st = Storage(":memory:")
    body = ("**总览**：<b>板块</b>回落 [路透](https://r.example/a)\n\n**MU**\n- 财报 [Yahoo](https://y.example/b)\n\n"
            "**明日关注**\n- CPI <script>alert(1)</script>")
    bid = add_brief(st, "premarket", utc(2026, 11, 6, 13, 30), body=body)
    async with client(make_ctx(settings, storage=st, now=NOW)) as c:
        html = (await c.get(f"/briefs/b{bid}")).text
    assert 'class="ov-why br-lead"' in html and "总览" not in html.split('class="ov-why br-lead"')[1].split("</section>")[0]
    assert "&lt;b&gt;板块&lt;/b&gt;" in html and "<script>alert" not in html
    assert "美光 Micron" in html and 'href="https://y.example/b"' in html and html.count('class="br-sec"') == 2


# ───────── 列表里每份的一句话 ─────────


def test_lead_line_drops_source_links():
    body = ("**总览**：美光大跌 [路透](https://a.example/1)（[SEC EDGAR](https://b.example/2)、[彭博](https://c.example/3)），**SNDK** 跟跌。"
            "\n\n**MU**\n- x\n\n**SNDK**\n- y")
    assert bd.lead_line(body) == "美光大跌，SNDK 跟跌。"
    long = "A very long headline that is the story itself"
    assert long in bd.lead_line(f"总览：[{long}](https://a.example/1)\n\n**MU**\n- x\n\n**SNDK**\n- y")
    assert bd.lead_line("只有一段话，没有小标题。") == "" == bd.lead_line(None)


def test_snippet_around_the_hit():
    body = "**MU**\n- " + "前" * 80 + " HBM4 产能 [路透](https://a.example/hidden) " + "后" * 80
    pre, hit, post = bd.snippet(body, "hbm4")
    assert hit == "HBM4" and pre.startswith("…前") and post.endswith("后…") and len(pre) <= bd.SNIPPET_SIDE + 1
    assert bd.snippet(body, "hidden") is None  # 只在网址里命中
    assert bd.snippet(body, "(") is None and bd.snippet(body, " ") is None and bd.snippet(None, "x") is None


async def test_list_shows_leads_facets_and_hits(settings):
    st = Storage(":memory:")
    body = "总览：存储板块<b>大跌</b>。\n\n**MU**\n- 受 HBM <i>价格</i>拖累\n\n**SNDK**\n- 跟跌"
    add_brief(st, "close", utc(2026, 11, 6, 21, 15), body=body, mid="om_a")
    add_brief(st, "premarket", utc(2026, 10, 6, 13, 30), mid="om_b")
    async with client(make_ctx(settings, storage=st, now=NOW)) as c:
        html = (await c.get("/briefs")).text
        hit = (await c.get("/briefs?q=hbm")).text
        oct_ = (await c.get("/briefs?month=2026-10")).text
        none = (await c.get("/briefs?month=2025-01&kind=weekly")).text
    assert '<span class="br-l">存储板块&lt;b&gt;大跌&lt;/b&gt;。</span>' in html and "<b>大跌" not in html
    assert "受 <mark>HBM</mark> &lt;i&gt;价格" in hit
    assert 'title="取消：2026 年 10 月"' in oct_ and 'href="/briefs?month=2026-11"' in oct_  # 选了一个月还能直接换
    assert 'title="取消：2025 年 1 月"' in none and 'title="取消：周报"' in none and "这个筛选条件下没有简报" in none


def test_snippet_leaves_out_runs_of_source_names():
    body = "**MU**\n- 支撑业绩 [路透](https://a.example/1)[彭博](https://a.example/2)[SEC](https://a.example/3)，HBM4 量产"
    assert "".join(bd.snippet(body, "hbm4")) == "MU 支撑业绩，HBM4 量产"
    assert "".join(bd.snippet(body, "彭博")) == "MU 支撑业绩 路透 彭博 SEC，HBM4 量产"  # 搜的就是来源名


async def test_list_filters_keep_each_other(settings):
    st = Storage(":memory:")
    add_brief(st, "close", utc(2026, 11, 6, 21, 15), mid="om_a")
    add_brief(st, "premarket", utc(2026, 11, 6, 13, 30), mid="om_b")
    async with client(make_ctx(settings, storage=st, now=NOW)) as c:
        html = (await c.get("/briefs?kind=close&month=2026-11&from=2026-11-01")).text
    n = dict(re.findall(r'class="ls-fi[^>]*><span>([^<]+)</span><span class="n">(\d+)</span>', html))
    assert n["盘前"] == "1" and n["收盘"] == "1"  # 种类的份数不受自己这一组影响
    search, dates = re.findall(r"<form.*?</form>", html, re.S)[:2]
    for form in (search, dates):
        assert '<input type="hidden" name="kind" value="close">' in form and '<input type="hidden" name="month" value="2026-11">' in form
    assert '<input type="hidden" name="from" value="2026-11-01">' in search and 'type="hidden" name="from"' not in dates
