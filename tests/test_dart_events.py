"""韩国 DART 的事件源（业绩说明会 → 财报确认时间、内部人交易计划 → 拟减持）、和其他来源的合并、只看持仓的范围、
日历显示（韩元金额）、配置与接线。夹具是 tests/fixtures/dart/ 里的真实原文（已脱敏），用 httpx.MockTransport 回放，不联网。"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import zipfile
from datetime import date

import pytest

import tickersentinel.sources as sources_pkg
from tickersentinel.config import PROJECT_ROOT, DartCfg, Secrets, load_settings
from tickersentinel.events.hub import EventHub
from tickersentinel.feishu.calendar_sync import SOURCE_NAMES, describe
from tickersentinel.models import EVENT_SOURCE_RANK, Event, earnings_key
from tickersentinel.sources import build_dart, build_event_sources, build_news_sources, dart_symbols
from tickersentinel.sources.base import SourceError
from tickersentinel.sources.dart import DartClient
from tickersentinel.sources.events_dart import DartInsiderEvents, DartIREvents, insider_key, ir_period
from tickersentinel.sources.events_sec import Form144Events
from tickersentinel.storage import Storage
from tickersentinel.web import calendar_view as cv

from conftest import utc
from test_dart import HYNIX, FakeDart, Clock, fx, kst, make_client
from test_korea_holding import OneShot
from test_korea_segments import korea_holding

SAMSUNG = "00126380"
CODES = {"000660": HYNIX, "005930": SAMSUNG}
NAMES = {"000660.KS": "SK海力士", "005930.KS": "三星电子", "SKHY": "SK海力士"}


def listing(*rows: dict) -> dict:
    return {"status": "000", "message": "정상", "page_no": 1, "page_count": 100, "total_count": len(rows),
            "total_page": 1, "list": list(rows)}


def row(rcept_no: str, report_nm: str, *, rm: str = "유", corp: str = HYNIX, flr: str = "") -> dict:
    name, stock = ("SK하이닉스", "000660") if corp == HYNIX else ("삼성전자", "005930")
    return {"corp_code": corp, "corp_name": name, "stock_code": stock, "corp_cls": "Y", "report_nm": report_nm,
            "rcept_no": rcept_no, "flr_nm": flr or name, "rcept_dt": rcept_no[:8], "rm": rm}


def rezip(rcept_no: str, transform) -> bytes:
    """把样本 zip 里的原文改一下再打包（做 (-) 计划、非业绩会的 IR、更正报告这些没有现成样本的情形）。"""
    src = zipfile.ZipFile(io.BytesIO(fx(f"doc_{rcept_no}.zip")))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for n in src.namelist():
            z.writestr(n, transform(src.read(n).decode("utf-8")).encode("utf-8"))
    return out.getvalue()


IR = "기업설명회(IR)개최(안내공시)"
PLAN = "임원ㆍ주요주주특정증권등거래계획보고서"


def sale(text: str) -> str:
    """三星 20260909000516（장외매수(+) 7,188,793 股 @269,500）改成卖出。"""
    return text.replace("장외매수(+)", "장외매도(-)").replace('ENG="Acquisition in OTC(+)"', 'ENG="Disposal in OTC(-)"')


def correction(text: str) -> str:
    return sale(text).replace('<BODY ATOCID="13">', '<BODY ATOCID="13"><CORRECTION><P>1. 정정대상 공시서류 : '
                              '임원ㆍ주요주주특정증권등거래계획보고서</P><P>2. 정정대상 공시서류의 최초제출일 : '
                              '2026년 09월 09일</P></CORRECTION>', 1)


def ir_source(tmp_path, fake, *, now, read_only=False) -> DartIREvents:
    return DartIREvents(make_client(fake, tmp_path, now=now, codes=CODES, read_only=read_only), dict(NAMES), now=Clock(now))


def insider_source(tmp_path, fake, *, now, read_only=False) -> DartInsiderEvents:
    return DartInsiderEvents(make_client(fake, tmp_path, now=now, codes=CODES, read_only=read_only), dict(NAMES),
                             now=Clock(now))


WIDE = (date(2026, 9, 1), date(2027, 3, 1))


# ───────── 业绩说明会（IR）→ 财报 ─────────


def test_ir_period():
    assert ir_period("2026년 3분기 경영실적 발표") == "2026Q3"
    assert ir_period("2025년 4분기 및 연간 경영실적 발표") == "2025Q4"
    assert ir_period("2026년 상반기 실적발표") == "2026H1"
    assert ir_period("2026년 연간 실적") == "FY2026" and ir_period("경영실적 발표") is None


async def test_ir_events_earnings_only_latest_and_us_date(tmp_path):
    now = kst(2026, 10, 20, 9)
    samsung_overseas = rezip("20261008800028", lambda t: t.replace("2026년 3분기 경영실적 발표", "해외 기관투자자 대상 기업설명회"))
    fake = FakeDart(
        lists={HYNIX: listing(row("20261028800052", f"[기재정정]{IR}"), row("20261014800385", IR, rm="유정"),
                              row("20260715800456", IR, rm="철"),  # 撤回的：不下原文、不生成
                              row("20261020800001", "연결재무제표기준영업(잠정)실적(공정공시)")),  # 不是 IR
               SAMSUNG: listing(row("20261008800028", IR, corp=SAMSUNG), row("20261113801115", IR, corp=SAMSUNG))},
        docs={"20261028800052": fx("doc_20261028800052.zip"), "20261014800385": fx("doc_20261014800385.zip"),
              "20261008800028": fx("doc_20261008800028.zip"), "20261113801115": samsung_overseas},
    )
    src = ir_source(tmp_path, fake, now=now)
    events = await src.collect(["MU", "000660.KS", "005930.KS"], *WIDE)
    by_sym = {e.symbol: e for e in events}
    assert len(events) == 2  # 海力士原件 + 更正是同一个 key；三星的新加坡投资者会议不是业绩会
    hy = by_sym["000660.KS"]
    assert hy.kind == "earnings" and hy.confirmed and hy.source == "dart_ir"
    assert hy.at == utc(2026, 10, 28, 0, 0) and hy.day == date(2026, 10, 27)  # 10-28 09:00 KST = 美东 10-27 20:00
    assert hy.key == earnings_key("000660.KS", date(2026, 10, 27)) and hy.title == "SK海力士 2026 年三季度业绩发布"
    d = hy.details
    assert d["rcept_no"] == "20261028800052" and d["local_time"] == "2026-10-28 09:00 KST" and d["period"] == "2026Q3"
    assert d["conference_call"] and d["filed"] == "2026-10-28" and "place" not in d
    assert hy.url == d["url"] == "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261028800052" and "crtfc" not in hy.url
    sam = by_sym["005930.KS"]
    assert sam.day == date(2026, 10, 28) and sam.at == utc(2026, 10, 29, 1, 0) and sam.title.startswith("三星电子 ")
    # 请求：I003、只要最终版、KST 今天 − 45 天 ~ 今天 + 14 天；撤回的和不是 IR 的没下原文
    params = fake.paths("/list.json")[0].url.params
    assert (params["pblntf_detail_ty"], params["last_reprt_at"]) == ("I003", "Y")
    assert (params["bgn_de"], params["end_de"]) == ("20260905", "20261103")
    docs = {r.url.params["rcept_no"] for r in fake.paths("/document.xml")}
    assert docs == {"20261028800052", "20261008800028", "20261113801115"}  # 被更正过的原件（rm 유정）不下
    # 解析结果按 rcept_no 缓存：再收集一次不再下原文
    await src.collect(["000660.KS", "005930.KS"], *WIDE)
    assert len(fake.paths("/document.xml")) == 3
    # 窗口外的不返回
    assert await src.collect(["000660.KS"], date(2026, 11, 1), date(2026, 12, 31)) == []


async def test_ir_without_time_uses_kst_date(tmp_path):
    now = kst(2026, 10, 20, 9)
    doc = rezip("20261008800028", lambda t: t.replace(">10:00<", ">-<"))
    fake = FakeDart(lists={SAMSUNG: listing(row("20261008800028", IR, corp=SAMSUNG))}, docs={"20261008800028": doc})
    (e,) = await ir_source(tmp_path, fake, now=now).collect(["005930.KS"], *WIDE)
    assert e.at is None and e.day == date(2026, 10, 29) and e.details["local_time"].startswith("2026-10-29")


async def test_dart_event_source_failures(tmp_path):
    now = kst(2026, 10, 20, 9)
    # 单个代码的目录失败：只记日志，其他代码照常
    fake = FakeDart(lists={HYNIX: {"status": "100", "message": "필드의 부적절한 값"},
                           SAMSUNG: listing(row("20261008800028", IR, corp=SAMSUNG))},
                    docs={"20261008800028": fx("doc_20261008800028.zip")})
    (tmp_path / "a").mkdir()
    events = await ir_source(tmp_path / "a", fake, now=now).collect(["000660.KS", "005930.KS"], *WIDE)
    assert [e.symbol for e in events] == ["005930.KS"]
    # 全部代码都失败：整个来源失败
    (tmp_path / "b").mkdir()
    bad = FakeDart(lists={HYNIX: {"status": "100", "message": "x"}, SAMSUNG: {"status": "100", "message": "x"}})
    with pytest.raises(SourceError, match="dart_ir"):
        await ir_source(tmp_path / "b", bad, now=now).collect(["000660.KS", "005930.KS"], *WIDE)
    # key 不能用：直接失败；013（没有数据）不是失败
    (tmp_path / "c").mkdir()
    key = FakeDart(lists={HYNIX: {"status": "010", "message": "등록되지 않은 키입니다."}})
    with pytest.raises(SourceError, match="key"):
        await ir_source(tmp_path / "c", key, now=now).collect(["000660.KS"], *WIDE)
    (tmp_path / "d").mkdir()
    assert await ir_source(tmp_path / "d", FakeDart(), now=now).collect(["000660.KS", "005930.KS"], *WIDE) == []
    # 原文下载失败（还不能下）：这一份跳过、下次再试（不缓存）
    (tmp_path / "e").mkdir()
    late = FakeDart(lists={SAMSUNG: listing(row("20261008800028", IR, corp=SAMSUNG))})
    src = ir_source(tmp_path / "e", late, now=now)
    assert await src.collect(["005930.KS"], *WIDE) == []
    late.docs["20261008800028"] = fx("doc_20261008800028.zip")
    assert len(await src.collect(["005930.KS"], *WIDE)) == 1
    # 不是首尔代码：不发请求
    (tmp_path / "f").mkdir()
    none = FakeDart()
    assert await ir_source(tmp_path / "f", none, now=now).collect(["MU", "SKHY"], *WIDE) == [] and not none.requests


@pytest.mark.parametrize("layout", ["adr_holding", "seoul_holding"])
async def test_ir_merges_with_yfinance_into_one_confirmed_event(settings, tmp_path, layout):
    """DART IR + yfinance（000660.KS，同季度、美东同一天）→ 一条确认的事件；先有 yfinance 估计、再来 DART 时推“确认”，不推“改期”。
    两种持仓写法（SKHY 持仓、000660.KS 是 underlying / 000660.KS 持仓、SKHY 只盯盘）都只剩一条。"""
    if layout == "seoul_holding":
        korea_holding(settings)
    holder = "SKHY" if layout == "adr_holding" else "000660.KS"
    day = date(2026, 10, 27)
    yf = Event(kind="earnings", symbol="000660.KS", day=day, title="SK海力士 财报", key=earnings_key("000660.KS", day),
               source="yfinance")
    six_k = Event(kind="earnings", symbol="SKHY", day=day, title="SK海力士 业绩发布", key=earnings_key("SKHY", day),
                  at=utc(2026, 10, 28), confirmed=True, source="sec_6k")
    storage = Storage(":memory:")
    now = kst(2026, 10, 15, 9)
    first = await EventHub(settings, [OneShot("yfinance", [yf])], storage).refresh(now=now)
    assert [(e.symbol, c) for e, c in first.changes] == [(holder, "new")]
    fake = FakeDart(lists={HYNIX: listing(row("20261014800385", IR))}, docs={"20261014800385": fx("doc_20261014800385.zip")})
    dart = ir_source(tmp_path, fake, now=now, read_only=True)
    hub = EventHub(settings, [OneShot("yfinance", [yf]), OneShot("sec_6k", [six_k]), dart], storage)
    res = await hub.refresh(now=kst(2026, 10, 15, 10))
    assert res.per_source["dart_ir"] == 1 and not res.errors
    earn = [e for e in res.events if e.kind == "earnings" and e.symbol == holder]
    assert len(earn) == 1 and len([e for e in res.events if e.kind == "earnings"]) == 1
    (e,) = earn
    assert e.key == earnings_key(holder, day) and e.day == day and e.confirmed and e.at == utc(2026, 10, 28)
    assert [c for ev, c in res.changes if ev.key == e.key] == ["confirmed"]
    (stored,) = [x for x in storage.events_between(date(2026, 10, 1), date(2026, 11, 30)) if x.kind == "earnings"]
    assert stored.confirmed and stored.day == day and stored.symbol == holder


# ───────── 内部人交易计划（D005）→ 拟减持 ─────────


async def test_trade_plans_with_only_purchases_make_no_events(tmp_path):
    now = kst(2026, 10, 20, 9)
    fake = FakeDart(lists={SAMSUNG: json.loads(fx("list_samsung_D005_p1.json"))},
                    docs={"20261013000379": fx("doc_20261013000379.zip"), "20260909000516": fx("doc_20260909000516.zip")})
    src = insider_source(tmp_path, fake, now=now)
    assert await src.collect(["005930.KS"], *WIDE) == []  # 受赠（+）、场外买入（+）不进日历
    assert len(fake.paths("/document.xml")) == 2
    params = fake.paths("/list.json")[0].url.params
    assert (params["pblntf_detail_ty"], params["last_reprt_at"]) == ("D005", "Y")
    assert (params["bgn_de"], params["end_de"]) == ("20260622", "20261103")  # 今天 − 120 天 ~ 今天 + 14 天


async def test_trade_plan_sale_becomes_insider_sale(tmp_path):
    now = kst(2026, 9, 20, 9)
    fake = FakeDart(lists={SAMSUNG: listing(row("20260909000516", PLAN, corp=SAMSUNG, flr="이재용"),
                                            row("20260915000001", "임원ㆍ주요주주특정증권등거래계획철회보고서",
                                                corp=SAMSUNG, flr="이재용"))},
                    docs={"20260909000516": rezip("20260909000516", sale)})
    (e,) = await insider_source(tmp_path, fake, now=now).collect(["005930.KS"], *WIDE)
    assert e.kind == "insider_sale" and e.confirmed and e.source == "dart_insider" and e.symbol == "005930.KS"
    assert e.day == date(2026, 10, 12) and e.at is None
    assert e.key == f"insider_sale:005930.KS:dart:20260909:{hashlib.sha1('이재용'.encode()).hexdigest()[:8]}"
    assert e.key == insider_key("005930.KS", date(2026, 9, 9), "이재용")
    assert e.title == "三星电子 内部人拟减持：이재용（회장）7,188,793 股（约 1.9 万亿韩元），2026-10-12"
    d = e.details
    assert d["shares"] == 7_188_793 and d["market_value_krw"] == 1_937_379_713_500 and d["pct_outstanding"] == 0.11
    assert d["approx_sale_date"] == "2026-10-12" and d["plan_end"] == "2026-10-12" and d["method"] == "장외매도(-)"
    assert d["person"] == "이재용" and d["relationship"] == "회장、사실상지배주주" and d["form"] == "D005"
    assert d["filed"] == "2026-09-09" and d["rcept_no"] == "20260909000516" and d["withdrawn"] is False
    assert "first_filed" not in d and e.url == "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20260909000516"
    # 撤回报告本身不下原文
    assert {r.url.params["rcept_no"] for r in fake.paths("/document.xml")} == {"20260909000516"}


async def test_trade_plan_withdrawn_and_correction(tmp_path):
    now = kst(2026, 10, 1, 9)
    doc = rezip("20260909000516", sale)
    # 原件被撤回（rm 含 철）：照样生成，标题标“已撤回”
    fake = FakeDart(lists={SAMSUNG: listing(row("20260909000516", PLAN, rm="철", corp=SAMSUNG, flr="이재용"))},
                    docs={"20260909000516": doc})
    (tmp_path / "w").mkdir()
    (w,) = await insider_source(tmp_path / "w", fake, now=now).collect(["005930.KS"], *WIDE)
    assert w.title.startswith("已撤回：三星电子 内部人拟减持：") and w.details["withdrawn"] is True
    original_key = w.key
    # 更正报告：key 按 <CORRECTION> 里的最初提交日，对上原件；原件和更正同时出现时保留 rcept_no 大的
    (tmp_path / "c").mkdir()
    fixed = FakeDart(lists={SAMSUNG: listing(row("20261030000667", f"[기재정정]{PLAN}", corp=SAMSUNG, flr="이재용"),
                                             row("20260909000516", PLAN, rm="정", corp=SAMSUNG, flr="이재용"))},
                     docs={"20260909000516": doc, "20261030000667": rezip("20260909000516", correction)})
    (c,) = await insider_source(tmp_path / "c", fixed, now=now).collect(["005930.KS"], *WIDE)
    assert c.key == original_key and c.details["rcept_no"] == "20261030000667"
    assert c.details["first_filed"] == "2026-09-09" and c.details["filed"] == "2026-10-30"
    assert not c.title.startswith("已撤回")


@pytest.mark.parametrize("layout", ["adr_holding", "seoul_holding"])
async def test_insider_scope_is_holdings_only(settings, tmp_path, layout):
    if layout == "seoul_holding":
        korea_holding(settings)
    u = settings.universe
    assert "000660.KS" in u.holding_listings and "005930.KS" not in u.holding_listings
    assert "005930.KS" in u.event_symbols  # 三星是相关公司：IR 照收，内部人交易计划不看
    holder = "SKHY" if layout == "adr_holding" else "000660.KS"
    now = kst(2026, 9, 20, 9)
    fake = FakeDart(lists={HYNIX: listing(row("20260909000516", PLAN, flr="이재용")),
                           SAMSUNG: listing(row("20260909000517", PLAN, corp=SAMSUNG, flr="이재용"))},
                    docs={"20260909000516": rezip("20260909000516", sale), "20260909000517": rezip("20260909000516", sale)})
    insider = insider_source(tmp_path, fake, now=now, read_only=True)
    insider.rescope(u)
    assert insider.scope == set(u.holding_listings)
    hub = EventHub(settings, [insider], Storage(":memory:"))
    res = await hub.refresh(now=now)
    (e,) = res.events
    assert e.symbol == holder and e.key == insider_key(holder, date(2026, 9, 9), "이재용")
    assert e.title.startswith("SK海力士 内部人拟减持：") and hub.in_scope(e)
    assert [c for _, c in res.changes] == ["new"]
    assert {r.url.params["corp_code"] for r in fake.paths("/list.json")} == {HYNIX}  # 三星不在范围里，不查


def test_update_scope_resets_holdings_only_sources(settings):
    insider = DartInsiderEvents.__new__(DartInsiderEvents)
    insider.names, insider.scope = {}, {"X"}
    form144 = Form144Events(None, {})  # 只测 scope，不发请求
    form144.scope = {"Y"}
    hub = EventHub(settings, [insider, form144], Storage(":memory:"))
    korea_holding(settings)
    hub.update_scope()
    u = settings.universe
    assert insider.scope == set(u.holding_listings) and "000660.KS" in insider.scope
    assert form144.scope == set(u.filing_symbols)  # Form 144 照旧：持仓 + 持仓的美国 ADR


# ───────── 显示 ─────────


def insider_event(**details) -> Event:
    d = {"person": "이재용", "relationship": "회장、사실상지배주주", "shares": 7_188_793, "market_value_krw": 1_937_379_713_500,
         "pct_outstanding": 0.11, "approx_sale_date": "2026-10-12", "plan_end": "2026-11-10", "method": "장외매도(-)",
         "form": "D005", "filed": "2026-09-09", "rcept_no": "20260909000516", "withdrawn": False, **details}
    return Event(kind="insider_sale", symbol="000660.KS", day=date(2026, 10, 12), title="SK海力士 内部人拟减持：…",
                 key="insider_sale:000660.KS:dart:20260909:abcd1234", confirmed=True, source="dart_insider",
                 url="https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20260909000516", details=d)


def test_describe_and_detail_rows_format_krw(settings):
    text = describe(insider_event(), settings)
    assert "状态：已确认（来源：DART 公告（内部人交易计划））" in text
    assert "申报人：이재용（회장、사실상지배주주）" in text and "拟出售：7,188,793 股，约 1.9 万亿韩元" in text
    assert "预计出售日：2026-10-12 ~ 2026-11-10" in text and "方式：장외매도(-)" in text and "撤回" not in text
    assert "这份计划已撤回" in describe(insider_event(withdrawn=True), settings)
    rows = dict(cv.detail_rows(cv.classify(insider_event(), settings, settings.tz), settings))
    assert rows["拟出售"].endswith("，约 1.9 万亿韩元") and rows["状态"] == "已确认（来源：DART 公告（内部人交易计划））"
    assert rows["计划截止日"] == "2026-11-10" and rows["方式"] == "장외매도(-)" and rows["表格"] == "D005"
    assert rows["占流通股"] == "0.110%"
    # 美元（Form 144）照旧
    usd = Event(kind="insider_sale", symbol="MU", day=date(2026, 10, 12), title="美光 内部人拟减持", key="insider_sale:MU:1",
                confirmed=True, source="sec_144", details={"person": "X", "shares": 1000, "market_value_usd": 2.5e6})
    assert "拟出售：1,000 股，约 $2.5M" in describe(usd, settings)
    assert dict(cv.detail_rows(cv.classify(usd, settings, settings.tz), settings))["拟出售"].endswith("万美元")
    assert SOURCE_NAMES["dart_ir"] == "DART 公告（业绩说明会）"
    assert EVENT_SOURCE_RANK["dart_ir"] == EVENT_SOURCE_RANK["dart_insider"] == EVENT_SOURCE_RANK["sec_6k"] == 1


# ───────── 配置与接线 ─────────


def test_config_loads_dart_settings(settings):
    for s in (settings, load_settings(PROJECT_ROOT / "config" / "settings.yaml", load_env=False)):
        assert isinstance(s.sources.filings.dart, DartCfg) and s.sources.filings.dart.enabled
        assert s.events.sources.dart_ir and s.events.sources.dart_insider
    assert dart_symbols(settings) == ["000660.KS", "005930.KS"]


def test_build_dart_needs_key_and_warns_once(settings, monkeypatch, caplog):
    monkeypatch.setattr(sources_pkg, "_dart_key_warned", False)
    with caplog.at_level(logging.WARNING, logger="tickersentinel.sources"):
        assert build_dart(settings, read_only=False) is None
        assert build_dart(settings, read_only=False) is None
    assert sum("OPENDART_API_KEY" in r.getMessage() for r in caplog.records) == 1
    assert "dart" not in [s.name for s in build_news_sources(settings)]
    assert not {"dart_ir", "dart_insider"} & {s.name for s in build_event_sources(settings)}
    settings.secrets = Secrets(opendart_api_key="k")
    settings.sources.filings.dart.enabled = False
    assert build_dart(settings, read_only=False) is None


async def test_build_sources_with_key(settings, tmp_path):
    settings.secrets = Secrets(opendart_api_key="k")
    dart = build_dart(settings, read_only=True)
    try:
        assert isinstance(dart, DartClient) and dart.read_only
        assert dart.codes.path == tmp_path / "dart_corp_codes.json"  # 和正式库同一个 data 目录
        assert "dart" in [s.name for s in build_news_sources(settings, None, dart)]
        evs = {s.name: s for s in build_event_sources(settings, None, dart)}
        assert evs["dart_ir"].client is dart and evs["dart_insider"].client is dart
        assert evs["dart_ir"].scope is None and evs["dart_insider"].scope == set(settings.universe.holding_listings)
        settings.events.sources.dart_insider = False
        assert "dart_insider" not in {s.name for s in build_event_sources(settings, None, dart)}
        settings.events.sources.dart_ir = False
        assert not {"dart_ir", "dart_insider"} & {s.name for s in build_event_sources(settings, None, dart)}
    finally:
        await dart.aclose()


async def test_app_shares_one_read_only_client_in_preview(settings):
    from tickersentinel.app import App

    async with App(settings, dry_run=True) as app:
        assert app.dart is None  # 没有 key：不建客户端，也不崩
    settings.secrets = Secrets(opendart_api_key="k")
    async with App(settings, dry_run=True) as app:
        assert app.dart is not None and app.dart.read_only
        news = next(s for s in app.news.sources if s.name == "dart")
        assert news.client is app.dart
        assert all(s.client is app.dart for s in app.events.sources if s.name.startswith("dart_"))


# ───────── 2026-11-21 审查的回归测试 ─────────


async def test_ndr_and_overseas_ir_do_not_replace_the_results_call(tmp_path):
    """同一季度：业绩会 + 第二天的国内 NDR + 之后的海外 / Corp Day 会议，개최목적 都写着“3분기 실적”：只认业绩会那一场
    （한화 000880 那样，原来 rcept_no 最大的海外 NDR 顶掉业绩会，时间按 KST 读，还推一次假“改期”，审查 events-1）。"""
    now = kst(2026, 10, 20, 9)
    base = "20261014800385"  # 海力士 10-28 09:00 业绩会
    ndr = rezip(base, lambda t: t.replace("2026-10-28", "2026-10-29").replace("2026년 3분기 경영실적 발표", "2026년 3분기 실적 NDR"))
    corp_day = rezip(base, lambda t: t.replace("2026-10-28", "2026-11-10").replace(
        "2026년 3분기 경영실적 발표", "3분기 실적 및 사업 설명 (Corp Day)"))
    later_call = rezip(base, lambda t: t.replace("2026-10-28", "2026-10-30"))  # 同季度又一份“业绩发布”：会议晚的不顶掉早的
    fake = FakeDart(
        lists={HYNIX: listing(row(base, IR), row("20261015800001", IR), row("20261016800002", IR), row("20261017800003", IR))},
        docs={base: fx(f"doc_{base}.zip"), "20261015800001": ndr, "20261016800002": corp_day, "20261017800003": later_call},
    )
    events = await ir_source(tmp_path, fake, now=now).collect(["000660.KS"], *WIDE)
    by_key = {e.key: e for e in events}
    q4 = by_key[earnings_key("000660.KS", date(2026, 10, 27))]
    assert q4.details["rcept_no"] == base and q4.at == utc(2026, 10, 28, 0, 0)
    assert all(e.details["rcept_no"] in (base,) for e in events)


def test_ir_earnings_detection():
    from tickersentinel.sources.dart import IrNotice

    def ir(purpose, method="Conference Call", place=""):
        return IrNotice(day=date(2026, 10, 28), time=None, purpose=purpose, method=method, place=place)

    assert ir("2026년 3분기 경영실적 발표").is_earnings
    assert ir("2026년 3분기 기업설명회").is_earnings  # 포스코인터내셔널 20261020800513 的写法（原来认不出）
    assert ir("2026년 3분기 경영실적 발표 (컨퍼런스콜)").is_earnings  # 电话会不是“投资者大会”
    assert not ir("3분기 실적 NDR").is_earnings
    assert not ir("3분기 실적 및 사업 설명", place="싱가포르, 만다린오리엔탈 호텔").is_earnings
    assert not ir("국내외 기관투자자 대상 실적 설명", method="NDR").is_earnings
    assert not ir("글로벌 투자자 컨퍼런스 참가 (3분기 실적 설명)").is_earnings
    assert not ir("해외 기관투자자 대상 기업설명회").is_earnings


def negative_sale(text: str) -> str:
    """实际申报里卖出行的股数写成负数（2026-09～11 全市场 28 份卖出计划里 10 份）。"""
    return sale(text).replace(">7,188,793</TE>", ">-7,188,793</TE>")


async def test_negative_counts_in_sale_rows_are_read_as_magnitudes(tmp_path):
    """原来标题写成“拟减持 -7,188,793 股”，合计还会正负抵消（审查 events-2）。"""
    now = kst(2026, 9, 20, 9)
    doc = rezip("20260909000516", negative_sale)
    assert b"-7,188,793" in zipfile.ZipFile(io.BytesIO(doc)).read(zipfile.ZipFile(io.BytesIO(doc)).namelist()[0])
    fake = FakeDart(lists={SAMSUNG: listing(row("20260909000516", PLAN, corp=SAMSUNG, flr="이재용"))},
                    docs={"20260909000516": doc})
    (e,) = await insider_source(tmp_path, fake, now=now).collect(["005930.KS"], *WIDE)
    assert e.details["shares"] == 7_188_793 and e.details["market_value_krw"] == 1_937_379_713_500
    assert "-" not in e.title.split("：", 1)[1].split("，")[0]


async def test_gift_plans_are_not_labelled_as_market_sales(tmp_path, settings):
    """减持方式是赠与（증여(-)）：日历写“拟减持（转让 / 赠与）”“计划开始日”，不写“拟出售 / 预计出售日”（审查 events-5）。"""
    now = kst(2026, 9, 20, 9)
    gift = rezip("20260909000516", lambda t: t.replace("장외매수(+)", "증여(-)"))
    fake = FakeDart(lists={SAMSUNG: listing(row("20260909000516", PLAN, corp=SAMSUNG, flr="이재용"))},
                    docs={"20260909000516": gift})
    (e,) = await insider_source(tmp_path, fake, now=now).collect(["005930.KS"], *WIDE)
    assert e.details["market_sale"] is False and e.title.startswith("三星电子 内部人拟减持：")
    text = describe(e, settings)
    assert "拟减持（转让 / 赠与）" in text and "计划开始日" in text and "拟出售" not in text
    rows = dict(cv.detail_rows(cv.classify(e, settings, settings.tz), settings))
    assert "拟减持（转让 / 赠与）" in rows and "计划开始日" in rows and "预计出售日" not in rows
    (tmp_path / "s").mkdir()
    sold = FakeDart(lists={SAMSUNG: listing(row("20260909000516", PLAN, corp=SAMSUNG, flr="이재용"))},
                    docs={"20260909000516": rezip("20260909000516", sale)})
    (s,) = await insider_source(tmp_path / "s", sold, now=now).collect(["005930.KS"], *WIDE)
    assert s.details["market_sale"] is True and "拟出售" in describe(s, settings)


def test_withdrawn_plan_is_reported_as_a_change():
    """撤回只改了标题和 details（日期不变）：原来 upsert_event 返回 None，读者不会被告知（审查 events-6）。"""
    st = Storage(":memory:")
    base = dict(kind="insider_sale", symbol="005930.KS", day=date(2026, 12, 18), key="insider_sale:005930.KS:dart:20261117:ab",
                confirmed=True, source="dart_insider")
    now = utc(2026, 11, 20, 12)
    assert st.upsert_event(Event(title="三星电子 内部人拟减持：…", details={"withdrawn": False}, **base), now=now) == "new"
    assert st.upsert_event(Event(title="三星电子 内部人拟减持：…", details={"withdrawn": False}, **base), now=now) is None
    assert st.upsert_event(Event(title="已撤回：三星电子 内部人拟减持：…", details={"withdrawn": True}, **base),
                           now=now) == "withdrawn"
    assert st.upsert_event(Event(title="已撤回：三星电子 内部人拟减持：…", details={"withdrawn": True}, **base),
                           now=now) is None
    from tickersentinel.events.digest import CHANGE_NAMES
    assert CHANGE_NAMES["withdrawn"] == "已撤回"


def test_plan_in_progress_is_still_collected():
    """已经开始、还没到截止日的计划（开始日早于窗口）照样收集：执行中途撤回 / 更正时库里那条才会跟着改（审查 events-6）。"""
    e = Event(kind="insider_sale", symbol="005930.KS", day=date(2026, 10, 1), title="t", key="k", confirmed=True,
              source="dart_insider", details={"plan_end": "2026-12-31"})
    assert DartInsiderEvents._in_window(e, date(2026, 11, 14), date(2027, 2, 1))
    assert not DartInsiderEvents._in_window(Event(**{**e.__dict__, "details": {"plan_end": "2026-11-01"}}),
                                            date(2026, 11, 14), date(2027, 2, 1))
    assert not DartIREvents._in_window(e, date(2026, 11, 14), date(2027, 2, 1))


def test_key_present_but_dart_disabled_is_flagged(settings, monkeypatch, caplog):
    """旧版示例配置里 dart.enabled: false 是“尚未实现”的占位，复制出来的 config.local 升级后还是 false：填了 key 也拿不到 DART，
    原来没有任何提示（审查 safety-1）。"""
    monkeypatch.setattr(sources_pkg, "_dart_key_warned", False)
    settings.secrets = Secrets(opendart_api_key="k")
    settings.sources.filings.dart.enabled = False
    with caplog.at_level(logging.WARNING, logger="tickersentinel.sources"):
        assert build_dart(settings, read_only=False) is None
        assert build_dart(settings, read_only=False) is None
    hits = [r.getMessage() for r in caplog.records if "dart.enabled" in r.getMessage()]
    assert len(hits) == 1 and "改成 true" in hits[0]
