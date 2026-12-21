"""网页的英文界面（web/i18n.py）：

- 词表齐全：模板里的中文都包在 _() / _h() 里、脚本里的中文都包在 L() / tsen.t() 里，而且两份词表里都有英文；
  译文里不能多出原文没有的 {变量}（format 时会 KeyError），也不能还有中文。
- 英文页面上（除了语言按钮本身）没有中文：用一组只含英文内容的数据把每一页渲染一遍。
- 语言怎么定：?lang= > cookie > Accept-Language > 中文；?lang= 顺便写 cookie。
- 异动触发说明的英文版（web/alert_text.py）和 models.Trigger 的中文版数字一致。

全部离线。"""

import ast
import json
import re
from datetime import date, timedelta
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from tickersentinel.events.hub import LAST_REFRESH_KEY, EventHub  # noqa: E402
from tickersentinel.models import Event, Message, Trigger, earnings_key  # noqa: E402
from tickersentinel.storage import Storage  # noqa: E402
from tickersentinel.web import alert_text, i18n  # noqa: E402
from tickersentinel.web.i18n_en import EN, EN_MANY, EN_ONE  # noqa: E402

from conftest import TARGET_DAY, at, utc  # noqa: E402
from test_web_alerts import MACRO, _alert, _rapid  # noqa: E402
from web_support import client, make_ctx  # noqa: E402

WEB = Path(i18n.__file__).resolve().parent
CJK = re.compile(r"[　-〿一-鿿＀-￯]")
PLACEHOLDER = re.compile(r"\{(\w+)\}")
LANG_BUTTON = {"中", "切换到中文"}  # 英文页面上的语言按钮本来就写中文


def _js_catalog() -> dict[str, str]:
    src = (WEB / "static/js/i18n.en.js").read_text(encoding="utf-8")
    body = src.split("window.TSEN_I18N = ", 1)[1].rsplit(";", 1)[0]
    return json.loads("\n".join(ln for ln in body.splitlines() if not ln.strip().startswith("//")))


def _literals(text: str, func: str) -> list[str]:
    """func("…") / func('…') 的第一个参数（字符串字面量）。"""
    out = []
    for q in ("'", '"'):
        for m in re.finditer(func + r"\(\s*" + q + r"((?:[^" + q + r"\\]|\\.)*)" + q, text):
            out.append(ast.literal_eval(q + m.group(1) + q))
    return out


def _js_strings(src: str) -> list[tuple[int, str, bool]]:
    """脚本里的字符串字面量：[(行号, 内容, 是否直接包在 L( / t( / tsen.t( 里)]。跳过注释，粗略认出正则字面量。"""
    i, n, line, out, prev = 0, len(src), 1, [], ""
    while i < n:
        c = src[i]
        if c == "\n":
            line += 1
            i += 1
            continue
        if src.startswith("//", i):
            j = src.find("\n", i)
            i = n if j < 0 else j
            continue
        if src.startswith("/*", i):
            j = src.find("*/", i + 2)
            line += src.count("\n", i, j)
            i = j + 2
            continue
        if c in "\"'`":
            j = i + 1
            while j < n and src[j] != c:
                j += 2 if src[j] == "\\" else 1
            lit = src[i:j + 1]
            wrapped = bool(re.search(r"(?:\bL|\bt|\bT\.t|tsen\.t)\(\s*$", src[max(0, i - 12):i]))
            out.append((line, lit, wrapped))
            line += lit.count("\n")
            i = j + 1
            prev = c
            continue
        if c == "/" and prev and prev in "(,=:[!&|?{};":
            j = i + 1
            while j < n and src[j] not in "/\n":
                j += 2 if src[j] == "\\" else 1
            out.append((line, src[i:j + 1], False))
            i = j + 1
            prev = "/"
            continue
        if not c.isspace():
            prev = c
        i += 1
    return out


# ───────── 词表齐全 ─────────


def test_templates_route_all_chinese_through_the_catalog():
    missing, loose = [], []
    for p in sorted((WEB / "templates").rglob("*.html")):
        text = re.sub(r"\{#.*?#\}", "", p.read_text(encoding="utf-8"), flags=re.S)
        text = re.sub(r"^\s*//.*$", "", text, flags=re.M)  # 内联脚本里的注释
        keys = _literals(text, r"(?<![\w.])_(?:h|many)?")
        missing += [f"{p.name}: {k}" for k in keys if CJK.search(k) and k not in EN]
        rest = re.sub(r"(?<![\w.])_(?:h|many)?\(\s*(['\"])(?:(?!\1)[^\\]|\\.)*\1", "", text)
        for k in LANG_BUTTON:
            rest = rest.replace(f"'{k}'", "")
        loose += [f"{p.relative_to(WEB)}:{i}: {ln.strip()[:120]}" for i, ln in enumerate(rest.splitlines(), 1)
                  if CJK.search(ln)]
    assert not missing, "词表里没有：\n" + "\n".join(missing)
    assert not loose, "模板里没包 _() 的中文：\n" + "\n".join(loose)


def test_plural_headings_are_separate_from_badges():
    """导航、标题上的“持仓”指整页（Holdings），徽标上的指一只（Holding）。"""
    assert set(EN_MANY) <= set(EN)
    assert i18n.many("持仓") == "持仓"
    tok = i18n.set_lang("en")
    try:
        assert (i18n.many("持仓"), i18n.t("持仓"), i18n.many("设置")) == ("Holdings", "Holding", "Settings")
    finally:
        i18n.reset_lang(tok)


def test_python_ui_strings_are_in_the_catalog():
    missing = []
    for p in sorted(WEB.rglob("*.py")):
        if p.name in ("i18n.py", "i18n_en.py"):
            continue
        text = p.read_text(encoding="utf-8")
        for k in _literals(text, r"(?:(?<![\w.])|(?<=i18n\.))t"):
            if CJK.search(k) and k not in EN:
                missing.append(f"{p.relative_to(WEB)}: {k}")
    assert not missing, "词表里没有：\n" + "\n".join(missing)


def test_scripts_wrap_all_chinese_and_the_catalog_has_it():
    cat = _js_catalog()
    loose, missing = [], []
    for p in sorted((WEB / "static/js").glob("*.js")):
        if p.name == "i18n.en.js":
            continue
        for line, lit, wrapped in _js_strings(p.read_text(encoding="utf-8")):
            if not CJK.search(lit):
                continue
            if not wrapped:
                loose.append(f"{p.name}:{line}: {lit[:100]}")
            elif lit[0] in "\"'" and ast.literal_eval(lit) not in cat:
                missing.append(f"{p.name}:{line}: {lit[:100]}")
    assert not loose, "脚本里没包 L() / tsen.t() 的中文：\n" + "\n".join(loose)
    assert not missing, "i18n.en.js 里没有：\n" + "\n".join(missing)


@pytest.mark.parametrize("name, cat", [("i18n_en.py", EN), ("i18n_en.py EN_ONE", EN_ONE), ("i18n.en.js", None)])
def test_translations_are_english_and_keep_placeholders(name, cat):
    cat = cat if cat is not None else _js_catalog()
    bad = []
    for k, v in cat.items():
        if CJK.search(v):
            bad.append(f"还有中文：{k!r} → {v!r}")
        extra = set(PLACEHOLDER.findall(v)) - set(PLACEHOLDER.findall(k))
        if extra:
            bad.append(f"译文多了 {sorted(extra)}：{k!r} → {v!r}")
    assert not bad, "\n".join(bad)


# ───────── 语言怎么定 ─────────


@pytest.mark.parametrize("query, cookie, accept, want", [
    ("", "", "", ("zh", False)),
    ("", "", "en-US,en;q=0.9", ("en", False)),
    ("", "", "zh-CN,zh;q=0.9,en;q=0.8", ("zh", False)),
    ("", "", "fr-FR, en;q=0.5, zh;q=0.7", ("zh", False)),
    ("", "other=1; tsen_lang=en", "zh-CN", ("en", False)),
    ("", "tsen_lang=zh", "en-US", ("zh", False)),
    ("", "tsen_lang=xx", "en", ("en", False)),
    ("lang=en&x=1", "tsen_lang=zh", "", ("en", True)),
    ("lang=bogus", "", "", ("zh", False)),
])
def test_resolve_language(query, cookie, accept, want):
    assert i18n.resolve(query, cookie, accept) == want


def test_t_formats_and_falls_back_to_the_original():
    tok = i18n.set_lang("en")
    try:
        assert i18n.t("总览") == "Overview"
        assert i18n.t("{n} 条", n=3) == "3 alerts" and i18n.t("{n} 条", n=1) == "1 alert"
        assert i18n.t("{n} 条异动", n=0) == "0 alerts" and i18n.t("{n} 条异动", n=1) == "1 alert"
        assert i18n.t("配置里自己写的名字") == "配置里自己写的名字"  # 词表里没有：原样
        assert i18n.t(None) == ""
    finally:
        i18n.reset_lang(tok)
    assert i18n.t("{n} 条", n=3) == "3 条"


async def test_switching_by_cookie_query_and_header(settings):
    ctx = make_ctx(settings, now=utc(2026, 10, 9, 20))
    async with client(ctx) as c:
        r = await c.get("/briefs")
        assert '<html lang="zh-CN"' in r.text and ">简报</a>" in r.text and "i18n.en.js" not in r.text
        assert 'data-action="toggle-lang" data-lang="en"' in r.text
        r = await c.get("/briefs", headers={"Accept-Language": "en-US,en;q=0.9"})
        assert '<html lang="en"' in r.text and ">Briefs</a>" in r.text and "i18n.en.js" in r.text
        r = await c.get("/briefs", headers={"Cookie": "tsen_lang=zh", "Accept-Language": "en"})
        assert '<html lang="zh-CN"' in r.text
        r = await c.get("/briefs?lang=en")
        assert '<html lang="en"' in r.text
        assert "tsen_lang=en" in r.headers.get("set-cookie", "")
        assert 'data-action="toggle-lang" data-lang="zh"' in r.text
        # 本机检查拒绝时的说明也按界面语言
        r = await c.post("/api/alerts/1/label", headers={"Cookie": "tsen_lang=en"}, data={"label": "x"})
        assert r.status_code == 403 and "X-Tsen-Token" in r.text and not CJK.search(r.text)
        r = await c.get("/api/alerts/999/bars", headers={"Cookie": "tsen_lang=en"})
        assert r.status_code == 404 and r.json()["detail"] == "This alert does not exist"


# ───────── 英文页面上没有中文 ─────────

NOW = utc(2026, 10, 9, 20, 0)


def _english_only_data(calendar) -> tuple[Storage, dict[str, int]]:
    """只有英文内容的一组数据：异动（结构化归因用的是中文的“主导 / 置信度”枚举，界面要翻）、事件、简报、推送。"""
    st = Storage(":memory:")
    s = calendar.session(TARGET_DAY)
    ts1 = at(s, 120)
    ids = {}
    a1 = _alert("MU", ts1, triggers=[_rapid(anchor=ts1 - timedelta(minutes=20)),
                                     Trigger(rule="day", direction=-1, move_pct=-5.4, level_pct=5.0)])
    ids["mu"] = st.record_alert(a1, "2026-10-09")
    st.save_attribution(ids["mu"], "**Summary**: peer cut guidance", {
        "summary": "Peer cut guidance; the sector fell", "driver": "板块", "watch": "Micron's call tomorrow",
        "causes": [{"cause": "WDC cut guidance", "confidence": "高", "evidence": ["https://search.example/b"],
                    "timing": "10 min before"}]})
    st.set_alert_macro(ids["mu"], MACRO)
    st.set_alert_message_id(ids["mu"], "m-1")
    a2 = _alert("SNDK", ts1 + timedelta(minutes=2), triggers=[_rapid(move=-3.0, anchor=ts1 - timedelta(minutes=15))])
    ids["sndk"] = st.record_alert(a2, "2026-10-09")
    st.save_attribution(ids["sndk"], "Same wave", {"summary": "Same wave", "same_wave_as": ids["mu"]})
    st.record_message(Message(title="🔻 MU -3.2", body="MU dropped\n\n🌐 macro", kind="alert", alert_ids=[ids["mu"]]),
                      channel="feishu", message_id="m-1", ok=True, at=ts1)
    title = f"☀️ 盘前简报 · {NOW:%m-%d} 周五"
    st.record_message(Message(title=title, body="**Pre-market**: memory names higher.", kind="brief"),
                      channel="feishu", message_id="om_1", ok=True, at=NOW - timedelta(hours=8))
    st.record_brief("premarket", title, "**Pre-market**: memory names higher.", "om_1", at=NOW - timedelta(hours=8))
    today = NOW.date()
    events = [
        Event(kind="earnings", symbol="WDC", day=today + timedelta(days=1), title="WDC earnings",
              key=earnings_key("WDC", today + timedelta(days=1)), time_hint="盘后", confirmed=False, source="yfinance",
              details={"eps_avg": 1.53, "eps_low": 1.4, "eps_high": 1.7, "revenue_avg": 2.61e9, "period": "Q3 2026"}),
        Event(kind="insider_sale", symbol="MU", day=today, title="MU Form 144", key="insider_sale:MU:1",
              confirmed=True, source="sec_144", details={"person": "J. Doe", "relationship": "CEO", "shares": 100000,
                                                         "market_value_usd": 12_500_000}),
        Event(kind="macro", symbol="FED", day=today, title="FOMC decision", key="macro:fomc:2026-7",
              at=utc(2026, 10, 9, 18, 0), confirmed=True, source="fed", details={"group": "FED", "sep": True}),
    ]
    for e in events:
        st.upsert_event(e, now=NOW - timedelta(days=5))
    st.kv_set(LAST_REFRESH_KEY, (NOW - timedelta(hours=3)).isoformat())
    return st, ids


def _visible(html: str) -> str:
    """去掉脚本、样式、注释、简报原文（复制用的隐藏文本框）和语言按钮。"""
    html = re.sub(r"<(script|style)\b.*?</\1>", "", html, flags=re.S | re.I)
    html = re.sub(r"<!--.*?-->", "", html, flags=re.S)
    html = re.sub(r'<textarea id="brief-raw".*?</textarea>', "", html, flags=re.S)
    return re.sub(r'<button[^>]*data-action="toggle-lang".*?</button>', "", html, flags=re.S)


async def test_english_pages_have_no_chinese(settings, calendar):
    st, ids = _english_only_data(calendar)
    ctx = make_ctx(settings, storage=st, calendar=calendar, events=EventHub(settings, [], st), now=NOW)
    pages = ["/", "/partials/overview/feed", "/partials/overview/events", "/partials/overview/holdings",
             "/partials/overview/macro", "/partials/chat", "/partials/status-dot",
             "/alerts", "/alerts?range=all", f"/alerts/{ids['mu']}", f"/alerts/{ids['sndk']}", "/alerts/99999",
             "/briefs", "/calendar", "/calendar?view=list&days=30", "/calendar?month=2026-11",
             f"/partials/calendar/event?key={earnings_key('WDC', NOW.date() + timedelta(days=1))}",
             "/partials/calendar/event?key=insider_sale:MU:1", "/partials/calendar/event?key=macro:fomc:2026-7",
             "/partials/calendar/event?key=nope", "/macro", "/macro?alert=99999", "/tune", "/tune?code=MU",
             "/partials/tune/table", "/settings", "/holdings", "/setup", "/setup/repair", "/nope"]
    bad = []
    async with client(ctx) as c:
        briefs = await c.get("/briefs", headers={"Cookie": "tsen_lang=en"})
        key = re.search(r'href="/briefs/(b\d+)', briefs.text).group(1)
        for url in [*pages, f"/briefs/{key}"]:
            r = await c.get(url, headers={"Cookie": "tsen_lang=en"})
            assert r.status_code == (404 if "nope" in url or "99999" in url and "alerts" in url else 200), url
            text = _visible(r.text)
            for m in CJK.finditer(text):
                bad.append(f"{url} [{r.status_code}]: …{text[max(0, m.start() - 60):m.end() + 40]!r}…")
                break
        for url in [f"/api/alerts/{ids['mu']}/bars", "/api/overview/chart?symbol=MU", "/api/events"]:
            r = await c.get(url, headers={"Cookie": "tsen_lang=en"})
            if url.startswith(("/api/alerts", "/api/overview")):
                assert CJK.search(r.json()["reason"]) is None, r.json()["reason"]
    assert not bad, "英文页面上还有中文：\n" + "\n".join(bad)


async def test_chinese_stays_the_default(settings, calendar):
    st, ids = _english_only_data(calendar)
    ctx = make_ctx(settings, storage=st, calendar=calendar, events=EventHub(settings, [], st), now=NOW)
    async with client(ctx) as c:
        r = await c.get(f"/alerts/{ids['mu']}")
        assert "归因" in r.text and "主导 <b>板块</b>" in r.text and "分钟内从高点回落" in r.text
        r = await c.get("/briefs")
        assert "盘前简报 · " in r.text and "周五" in r.text
        r = await c.get(f"/alerts/{ids['mu']}", headers={"Cookie": "tsen_lang=en"})
        assert "Driver <b>Sector</b>" in r.text and "Pullback of 3.2 pts from the high in 20 min" in r.text
        r = await c.get("/briefs", headers={"Cookie": "tsen_lang=en"})
        assert "Pre-market brief · " in r.text and " Fri" in r.text


# ───────── 触发说明的英文版 ─────────


def _numbers(s: str) -> list[str]:
    return sorted(re.findall(r"\d+(?:\.\d+)?", s.replace("−", "-")))


TRIGGERS = [
    Trigger(rule="rapid", direction=-1, move_pct=-3.2, window_minutes=30, z=-4.1, anchor_ts=utc(2026, 10, 9, 15),
            anchor_pct=1.0, minutes=20),
    Trigger(rule="rapid", direction=1, move_pct=2.5, window_minutes=15, z=3.3, anchor_ts=utc(2026, 10, 9, 15),
            anchor_pct=None, minutes=12),
    Trigger(rule="rapid", direction=1, move_pct=2.5, window_minutes=15, z=3.3),  # 旧记录：没有 minutes
    Trigger(rule="idio", direction=-1, move_pct=-2.2, window_minutes=30, z=-3.5),
    Trigger(rule="day", direction=-1, move_pct=-5.4, level_pct=5.0),
    Trigger(rule="day", direction=1, move_pct=6.1, level_pct=5.0, anchor_ts=utc(2026, 10, 9, 14), anchor_pct=-2.0,
            minutes=95, anchor_kind="pre"),
    Trigger(rule="level", direction=-1, move_pct=-3.1, level_pct=3.0),
]


@pytest.mark.parametrize("tr", TRIGGERS, ids=lambda tr: f"{tr.rule}{tr.direction:+d}")
@pytest.mark.parametrize("ref", ["较昨收", "较今日收盘"])
def test_trigger_text_in_english_keeps_the_numbers(tr, ref):
    assert alert_text.describe(tr, ref) == tr.describe(ref)  # 中文就是原来的
    assert alert_text.short(tr, ref) == tr.short(ref)
    tok = i18n.set_lang("en")
    try:
        long_en, short_en = alert_text.describe(tr, ref), alert_text.short(tr, ref)
    finally:
        i18n.reset_lang(tok)
    assert not CJK.search(long_en) and not CJK.search(short_en), (long_en, short_en)
    assert _numbers(long_en) == _numbers(tr.describe(ref)), (long_en, tr.describe(ref))
    assert _numbers(short_en) == _numbers(tr.short(ref)), (short_en, tr.short(ref))


def test_brief_titles_and_labels_in_english():
    tok = i18n.set_lang("en")
    try:
        assert i18n.brief_title("盘前简报 · 12-11 周四") == "Pre-market brief · 12-11 Thu"
        assert i18n.brief_title("周报") == "Weekly report"
        assert i18n.move_label(-25) == "Cut 25bp" and i18n.move_label(0) == "Hold"
        assert i18n.kalshi_label(50) == "Hike >25bp"
    finally:
        i18n.reset_lang(tok)
    assert i18n.brief_title("盘前简报 · 12-11 周四") == "盘前简报 · 12-11 周四"
    assert i18n.move_label(25) == "加息 25bp"


def test_month_and_relative_labels(settings):
    from tickersentinel.web import calendar_view as cv

    tok = i18n.set_lang("en")
    try:
        assert cv.month_title(date(2026, 12, 1)) == "December 2026"
        assert cv.relative_label(date(2026, 12, 14), date(2026, 12, 11)) == "in 3 days"
        assert cv.period_cn("Q3 2026") == "FY2026 Q3"
    finally:
        i18n.reset_lang(tok)
    assert cv.month_title(date(2026, 12, 1)) == "2026 年 12 月"
    assert cv.period_cn("Q3 2026") == "2026 财年三季度"


# ───────── 事件标题的英文（按来源的模板认） ─────────


@pytest.mark.parametrize("zh, en", [
    ("西部数据 财报", "Western Digital earnings"),
    ("Lumentum 财报", "Lumentum earnings"),
    ("SK海力士 三季度业绩发布", "SK hynix Q3 results"),
    ("SK海力士 2026 年三季度业绩发布", "SK hynix 2026 Q3 results"),
    ("美光 2026 财年一季度业绩发布", "Micron FY2026 Q1 results"),
    ("美光 内部人拟减持：Sumit Sadana（高管）1.4 万股（约 $1,141 万）",
     "Micron insider planned sale: Sumit Sadana (officer) 14,000 shares (~$11.4M)"),
    ("美光 内部人拟减持：Deboer Scott J（高管）约 2.9 万股（约 $2,605 万）",
     "Micron insider planned sale: Deboer Scott J (officer) ~29,000 shares (~$26.1M)"),
    ("美光 内部人拟减持：Deboer Scott J（董事兼高管）约 5.7 万股（约 $4,605 万）",
     "Micron insider planned sale: Deboer Scott J (director, officer) ~57,000 shares (~$46.0M)"),
    ("美光 内部人拟减持：Doe J（持股 10% 以上股东、其他关联人）3,500 股", "Micron insider planned sale: Doe J (10% owner, other affiliate) 3,500 shares"),
    ("美国 CPI（11 月）", "US CPI (Nov)"),
    ("美国非农就业与失业率（11 月）", "US Nonfarm payrolls & unemployment (Nov)"),
    ("美国 GDP（2026 年三季度修正值）", "US GDP (Q3 2026, second estimate)"),
    ("美国 10 年期国债拍卖（续发，390 亿美元）", "US 10-year Treasury auction (reopening, $39B)"),
    ("美联储议息决议 + 记者会（含点阵图与经济预测）", "FOMC decision + press conference (with dot plot & projections)"),
    ("美联储会议纪要（12 月会议）", "FOMC minutes (Dec meeting)"),
    ("美联储主席 Kevin Warsh 讲话：Opening Remarks", "Fed Chair Kevin Warsh speaks: Opening Remarks"),
    ("日本央行议息决议（含展望报告；时间不固定，约为东京中午）",
     "BOJ policy decision (with Outlook Report; time varies, around noon Tokyo)"),
    ("美股季度期权到期（四巫日）", "US quarterly options expiration (quad witching)"),
    ("美股休市（圣诞节）", "US market closed (Christmas)"),
    ("美股提前收盘（美东 13:00 收盘，盘后交易也提前结束）", "US early close (13:00 ET; after-hours also ends early)"),
    ("韩国 12 月前 20 天出口（关税厅）", "Korea exports, first 20 days of Dec (KCS)"),
    ("美光 解禁：最多约 3.03 亿股", "Micron lock-up release: up to ~303M shares"),
    ("美光 解禁（有条件）：最多约 96.31 万股", "Micron lock-up release (conditional): up to ~963,100 shares"),
    ("美光 解禁：其余全部锁定股份", "Micron lock-up release: all remaining locked-up shares"),
    ("美光 锁定期到期（180 天）", "Micron lock-up expires (180 days)"),
    ("美光 解禁安排：共 23 批，16 批要等财报日确定", "Micron lock-up schedule: 23 tranches, 16 awaiting earnings dates"),
    ("美光 解禁安排：招股书里没有解析出来，请打开原文核对",
     "Micron lock-up schedule: could not be parsed, please check the prospectus"),
    ("美光 从标普中盘 400 调入标普 500", "Micron moves from the S&P MidCap 400 to the S&P 500"),
    ("美光 纳入纳斯达克 100", "Micron joins the Nasdaq-100"),
    ("美光 被移出罗素 1000", "Micron removed from the Russell 1000"),
    ("标普指数季度调仓、纳斯达克 100 年度调整", "S&P quarterly rebalance & Nasdaq-100 annual reconstitution"),
    ("罗素指数半年度重组", "Russell semi-annual reconstitution"),
    ("MSCI 指数季度调整", "MSCI quarterly index review"),
    ("<script>alert(1)</script>发布会", "<script>alert(1)</script>发布会"),  # 认不出：原样
])
def test_event_titles_in_english(zh, en):
    from tickersentinel.web.event_text import event_title

    assert event_title(zh) == zh
    tok = i18n.set_lang("en")
    try:
        assert event_title(zh) == en
    finally:
        i18n.reset_lang(tok)


def test_lockup_details_have_no_chinese_left_in_english():
    import re

    from tickersentinel.sources.events_lockup import Batch, amount_cn, rule_cn
    from tickersentinel.web.event_text import lockup_text

    batches = [Batch("date", day="2027-01-05", shares=3.03e8), Batch("days", n=180, maybe_earlier=True, remaining=True),
               Batch("listing", n=2, conditional=True, shares=2.5e6), Batch("release", n=13, period_end="2026-12-31"),
               Batch("release", n=2, sessions=True, nth=1, limit_op="later", limit_days=180),
               Batch("release", n=2, sessions=True, period_end="2027-03-31", limit_op="earlier", limit_days=180)]
    texts = [f"2027-01-05（预计）：{amount_cn(b)}（有条件）；{rule_cn(b)}" for b in batches]
    texts += ["招股书没有列出分批时间，只写了锁定期长度，并且可能提前解除（例如财报发布后）", "没解析出日期：x",
              "招股书有分批解禁的表，但一行日期都没认出来；这里只按正文里的锁定期长度推算",
              "3 家媒体的标题提到；日期按指数的定期调仓规则推算，以指数公司公告为准"]
    assert lockup_text(texts[0]) == texts[0]
    tok = i18n.set_lang("en")
    try:
        for t in texts:
            assert not re.search(r"[\u4e00-\u9fff（）：；，]", lockup_text(t)), lockup_text(t)
    finally:
        i18n.reset_lang(tok)
