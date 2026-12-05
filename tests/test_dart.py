"""韩国 DART：客户端（状态码、代码表缓存、目录翻页、原文缓存）、纯解析函数、新闻源、“时间仅到日”的显示。
夹具是 2026-11-21 采集的真实返回（已脱敏，见 .work/dart/samples.md），用 httpx.MockTransport 回放，不联网。"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from tickersentinel.agents.attribution import Attributor
from tickersentinel.agents.render import filing_label, item_time, render_attribution_fallback
from tickersentinel.llm.client import LLMClient
from tickersentinel.models import Alert, NewsItem, Trigger
from tickersentinel.news.hub import NewsHub
from tickersentinel.sources.base import NewsQuery, SourceError
from tickersentinel.sources.dart import (
    DartClient, DartCorpCodes, DartFiling, format_krw, is_noise, next_kst_midnight, parse_company_rss, parse_corp_codes,
    parse_ir, parse_preliminary, parse_trade_plan, read_document, report_label, table_rows,
)
from tickersentinel.sources.filings_dart import DartFilings, filing_title
from tickersentinel.timeutil import UTC

from conftest import utc

FIX = Path(__file__).parent / "fixtures" / "dart"
KST = ZoneInfo("Asia/Seoul")
KEY = "test-dart-key-000"
HYNIX = "00164779"


def kst(y, m, d, hh=0, mm=0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=KST).astimezone(UTC)


def fx(name: str) -> bytes:
    return (FIX / name).read_bytes()


def doc_text(rcept_no: str) -> tuple[str, str]:
    return read_document(fx(f"doc_{rcept_no}.zip"))


class Clock:
    def __init__(self, ts: datetime):
        self.ts = ts

    def __call__(self) -> datetime:
        return self.ts


class FakeDart:
    """按路径回放：list.json（按 corp_code / page_no）、document.xml、companyRSS.xml、corpCode.xml。记下每次请求。"""

    def __init__(self, lists: dict | None = None, docs: dict | None = None, rss: bytes | None = None,
                 corp_zip: bytes | None = None):
        self.lists = lists or {}  # corp_code → {page_no: dict} 或 dict（所有页同一份）
        self.docs = docs or {}  # rcept_no → bytes 或 [bytes, ...]（依次返回）
        self.rss = rss
        self.corp_zip = corp_zip
        self.requests: list[httpx.Request] = []

    def paths(self, suffix: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith(suffix)]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        p, params = request.url.path, request.url.params
        if p.endswith("/list.json"):
            body = self.lists.get(params["corp_code"], json.loads(fx("list_status013.json")))
            if callable(body):
                body = body(params)
            elif isinstance(body, dict) and all(isinstance(k, int) for k in body):
                body = body[int(params["page_no"])]
            return httpx.Response(200, json=body)
        if p.endswith("/document.xml"):
            body = self.docs.get(params["rcept_no"], fx("doc_error_nofile.xml"))
            if isinstance(body, list):
                body = body.pop(0) if len(body) > 1 else body[0]
            return httpx.Response(200, content=body)
        if p.endswith("/companyRSS.xml"):
            return httpx.Response(200, content=self.rss) if self.rss is not None else httpx.Response(500)
        if p.endswith("/corpCode.xml"):
            return httpx.Response(200, content=self.corp_zip or fx("corpcode_excerpt.zip"))
        return httpx.Response(404)


def write_cache(path: Path, codes: dict[str, str], downloaded_at: datetime) -> Path:
    path.write_text(json.dumps({"downloaded_at": downloaded_at.isoformat(),
                                "codes": {k: {"corp_code": v, "name": k} for k, v in codes.items()}}), encoding="utf-8")
    return path


def make_client(fake: FakeDart, tmp_path: Path, *, now: datetime, codes: dict[str, str] | None = None,
                read_only: bool = False) -> DartClient:
    cache = tmp_path / "dart_corp_codes.json"
    if codes is not None:
        write_cache(cache, codes, now - timedelta(days=1))
    return DartClient(KEY, cache_path=cache, read_only=read_only, client=httpx.AsyncClient(transport=httpx.MockTransport(fake)),
                      now=Clock(now), retry_delay=0)


def p1_list(total_page: int | None = 1) -> dict:
    """SK 海力士近一年目录的第 1 页（100 条）；total_page 默认改成 1（只回这一页），None 保持原样（5 页）。"""
    d = json.loads(fx("list_skhynix_p1.json"))
    if total_page is not None:
        d["total_page"] = total_page
    return d


# ───────── 代码表 ─────────


def test_parse_corp_codes_excerpt():
    codes = parse_corp_codes(fx("corpcode_excerpt.zip"))
    assert codes["000660"] == {"corp_code": "00164779", "name": "SK하이닉스"}
    assert codes["005930"]["corp_code"] == "00126380"
    assert "0068Y0" in codes  # 新式字母数字代码
    assert len(codes) == 5  # 两条非上市（stock_code 是一个空格，名字里有 &amp;）跳过
    assert all(" " not in k and k for k in codes)


async def test_corp_codes_cache_read_and_read_only(tmp_path):
    now = utc(2026, 11, 21, 12)
    fake = FakeDart()
    cache = write_cache(tmp_path / "codes.json", {"000660": HYNIX}, now - timedelta(days=40))  # 过期
    c = DartClient(KEY, cache_path=cache, read_only=True, client=httpx.AsyncClient(transport=httpx.MockTransport(fake)),
                   now=Clock(now))
    assert c.corp_code("000660") == HYNIX  # 过期也照用
    assert c.corp_code("005930") is None  # 预览模式：查不到也不下载
    await asyncio.sleep(0)
    assert not fake.requests and not c.codes.downloading
    assert "1 家" in c.status() and "已过期" in c.status()
    empty = DartClient(KEY, cache_path=tmp_path / "none.json", read_only=True,
                       client=httpx.AsyncClient(transport=httpx.MockTransport(fake)), now=Clock(now))
    assert empty.corp_code("000660") is None and "还没下载" in empty.status()


def test_corp_codes_status_date_in_reader_timezone(tmp_path):
    """试跑发现：芝加哥 11-21 12:23 下载的代码表，状态写成“2026-11-22 下载”（按 KST 取日期又不注明）。
    传读者时区时按读者时区写日期和时刻；不传时注明 KST。"""
    when = utc(2026, 11, 21, 18, 23)  # = 11-21 12:23 CST = 11-22 03:23 KST
    cache = write_cache(tmp_path / "codes.json", {"000660": HYNIX}, when)
    c = DartClient(KEY, cache_path=cache, read_only=True, client=httpx.AsyncClient(transport=httpx.MockTransport(FakeDart())),
                   now=Clock(when + timedelta(hours=1)))
    assert "1 家，2026-11-21 12:23 下载" in c.status(ZoneInfo("America/Chicago"))
    assert "2026-11-22 KST 下载" in c.status()


async def test_corp_codes_background_download_once_and_not_blocking(tmp_path, caplog):
    clock = Clock(utc(2026, 11, 21, 12))
    gate = asyncio.Event()
    calls = []

    async def download() -> bytes:
        calls.append(clock())
        await gate.wait()
        return fx("corpcode_excerpt.zip")

    path = tmp_path / "sub" / "codes.json"
    codes = DartCorpCodes(path, read_only=False, download=download, now=clock)
    with caplog.at_level(logging.WARNING):
        assert codes.lookup("000660") is None  # 立即返回，不等下载
        assert codes.lookup("005930") is None
    for _ in range(5):  # 让后台任务跑到 download()（Python 3.11 的 wait_for 多包一层任务，要多让几次）
        await asyncio.sleep(0)
    assert len(calls) == 1 and codes.downloading  # 只触发一次
    assert "正在后台下载" in codes.status()
    gate.set()
    await codes.wait()
    assert codes.lookup("000660") == HYNIX and codes.lookup("005930") == "00126380"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["codes"]["000660"]["corp_code"] == HYNIX and saved["downloaded_at"].startswith("2026-11-21")
    assert not list(path.parent.glob(".dart_corp_codes.*"))  # 临时文件已换名
    # 新的实例读缓存文件，不再下载
    again = DartCorpCodes(path, read_only=False, download=download, now=clock)
    assert again.lookup("000660") == HYNIX and len(calls) == 1
    # 优先股（末位不是 0）用普通股的 corp_code，不触发下载
    assert again.lookup("005935") == "00126380" and len(calls) == 1
    # 查不到的代码（新上市）：代码表下了不到一天时不重下
    clock.ts += timedelta(hours=1)
    assert again.lookup("999999") is None
    await asyncio.sleep(0)
    assert len(calls) == 1
    # 一天以后重下一次；下完还没有的，之后不再为它下载（原来每 24 小时整份重下一次，审查 client-1）
    clock.ts += timedelta(hours=24)
    assert again.lookup("999999") is None
    await again.wait()
    assert len(calls) == 2
    for _ in range(5):
        clock.ts += timedelta(days=1)
        assert again.lookup("999999") is None
        await asyncio.sleep(0)
    assert len(calls) == 2


async def test_corp_codes_first_download_failures_back_off(tmp_path):
    """还没有可用的代码表时下载失败（休眠、断网、020）：15 分钟、30 分钟、1 小时……再试，不是一停一天（审查 client-2）。"""
    clock = Clock(utc(2026, 11, 21, 12, 0))
    calls = []

    async def download() -> bytes:
        calls.append(clock())
        raise OSError("connection reset")

    codes = DartCorpCodes(tmp_path / "codes.json", read_only=False, download=download, now=clock)
    for _ in range(6 * 10):  # 每 10 分钟查一次，查 10 小时
        codes.lookup("000660")
        await codes.wait()
        clock.ts += timedelta(minutes=10)
    gaps = [(b - a).total_seconds() / 60 for a, b in zip(calls, calls[1:])]
    assert len(calls) >= 5 and gaps[:4] == [20, 30, 60, 120]  # 每 10 分钟查一次：15 分钟的退避在第 20 分钟才轮到
    assert "下载失败" in codes.status()


async def test_corp_codes_failed_download_retries_after_a_day(tmp_path):
    clock = Clock(utc(2026, 11, 21, 12))
    calls = []

    async def broken() -> bytes:
        calls.append(1)
        raise SourceError("[dart] 网络错误")

    codes = DartCorpCodes(tmp_path / "c.json", read_only=False, download=broken, now=clock)
    assert codes.lookup("000660") is None
    await codes.wait()
    assert "上次下载失败" in codes.status() and not (tmp_path / "c.json").exists()
    codes.lookup("000660")
    await codes.wait()
    assert len(calls) == 1
    clock.ts += timedelta(hours=25)
    codes.lookup("000660")
    await codes.wait()
    assert len(calls) == 2


async def test_client_downloads_corp_code_zip_with_key(tmp_path):
    fake = FakeDart()
    c = make_client(fake, tmp_path, now=utc(2026, 11, 21, 12))
    assert c.corp_code("000660") is None
    await c.codes.wait()
    assert c.corp_code("000660") == HYNIX
    (req,) = fake.paths("/corpCode.xml")
    assert req.url.params["crtfc_key"] == KEY


# ───────── list.json 与状态码 ─────────


async def test_list_filings_pages_and_cleans_names(tmp_path):
    p1, p2 = p1_list(None), json.loads(fx("list_skhynix_p2.json"))
    p1["total_page"] = p2["total_page"] = 2
    fake = FakeDart(lists={HYNIX: {1: p1, 2: p2}})
    c = make_client(fake, tmp_path, now=utc(2026, 11, 21, 12))
    got = await c.list_filings(HYNIX, date(2025, 11, 21), date(2026, 11, 28), detail_ty="I003", last_only=True)
    assert len(got) == 200
    reqs = fake.paths("/list.json")
    assert [r.url.params["page_no"] for r in reqs] == ["1", "2"]
    params = reqs[0].url.params
    assert params["page_count"] == "100" and params["bgn_de"] == "20251121" and params["end_de"] == "20261128"
    assert params["pblntf_detail_ty"] == "I003" and params["last_reprt_at"] == "Y" and params["crtfc_key"] == KEY
    first = got[0]
    assert first.report_nm == "[기재정정]타법인주식및출자증권취득결정"  # 尾部一串空格去掉
    assert first.corrected and first.base_name == "타법인주식및출자증권취득결정"
    assert first.url == "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261120800721" and KEY not in first.url
    ir = next(f for f in got if f.rcept_no == "20261014800385")
    assert ir.superseded and not ir.withdrawn  # rm 유정：之后有更正


async def test_list_filings_stops_at_max_pages(tmp_path):
    fake = FakeDart(lists={HYNIX: p1_list(None)})  # total_page = 5，每页都回同一份
    c = make_client(fake, tmp_path, now=utc(2026, 11, 21, 12))
    got = await c.list_filings(HYNIX, date(2025, 11, 21), date(2026, 11, 21), max_pages=3)
    assert len(fake.paths("/list.json")) == 3 and len(got) == 300


def test_filed_date_comes_from_rcept_no():
    row = json.loads(fx("list_afterhours_rcept_dt_mismatch.json"))["list"][0]
    f = DartFiling.from_row(row)
    assert f.rcept_dt == "20261123" and f.filed == date(2026, 11, 20)  # 18:23 提交，受理日记到下一个工作日
    assert DartFiling.from_row(json.loads(fx("list_afterhours_rcept_dt_mismatch.json"))["list"][-1]).report_nm \
        == "[기재정정]주주총회소집결의 (임시주주총회)"


async def test_status_013_is_empty(tmp_path):
    fake = FakeDart()  # 没登记的 corp_code 一律回 013
    c = make_client(fake, tmp_path, now=utc(2026, 11, 21, 12))
    assert await c.list_filings("00000000", date(2026, 11, 1), date(2026, 11, 21)) == []
    assert c.available


async def test_bad_key_disables_client_and_logs_once(tmp_path, caplog):
    fake = FakeDart(lists={HYNIX: json.loads(fx("error_bad_key.json"))})
    c = make_client(fake, tmp_path, now=utc(2026, 11, 21, 12))
    with caplog.at_level(logging.ERROR):
        with pytest.raises(SourceError, match="key 不能用"):
            await c.list_filings(HYNIX, date(2026, 11, 1), date(2026, 11, 21))
        for _ in range(2):
            with pytest.raises(SourceError, match="key 不能用"):
                await c.list_filings(HYNIX, date(2026, 11, 1), date(2026, 11, 21))
        with pytest.raises(SourceError):
            await c.document("20261028800036")
    assert len(fake.requests) == 1  # 停用后不再发请求
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1
    assert KEY not in caplog.text and not c.available
    assert c.corp_code("000660") is None
    await asyncio.sleep(0)
    assert not fake.paths("/corpCode.xml")  # 停用后也不下载代码表


async def test_over_limit_pauses_until_kst_midnight(tmp_path):
    clock = Clock(kst(2026, 11, 23, 14, 0))
    body = {"status": "020", "message": "요청 제한을 초과하였습니다."}
    fake = FakeDart(lists={HYNIX: lambda params: body})
    c = DartClient(KEY, cache_path=None, client=httpx.AsyncClient(transport=httpx.MockTransport(fake)), now=clock,
                   retry_delay=0)
    with pytest.raises(SourceError, match="额度"):
        await c.list_filings(HYNIX, date(2026, 11, 1), date(2026, 11, 21))
    assert next_kst_midnight(clock.ts) == kst(2026, 11, 24)
    clock.ts = kst(2026, 11, 23, 23, 59)
    with pytest.raises(SourceError, match="额度"):
        await c.list_filings(HYNIX, date(2026, 11, 1), date(2026, 11, 21))
    assert len(fake.requests) == 1  # 停着的时候不发请求
    clock.ts = kst(2026, 11, 24, 0, 1)
    body.update(json.loads(fx("list_status013.json")))
    assert await c.list_filings(HYNIX, date(2026, 11, 1), date(2026, 11, 21)) == []
    assert len(fake.requests) == 2 and c.available


async def test_transient_status_retries_once(tmp_path):
    answers = [{"status": "800", "message": "시스템 점검"}, json.loads(fx("list_status013.json"))]
    fake = FakeDart(lists={HYNIX: lambda params: answers.pop(0)})
    c = make_client(fake, tmp_path, now=utc(2026, 11, 21, 12))
    assert await c.list_filings(HYNIX, date(2026, 11, 1), date(2026, 11, 21)) == []
    assert len(fake.requests) == 2
    fake.lists[HYNIX] = lambda params: {"status": "900", "message": "x"}
    with pytest.raises(SourceError, match="900"):
        await c.list_filings(HYNIX, date(2026, 11, 1), date(2026, 11, 21))
    assert len(fake.requests) == 4 and c.available  # 900 不停用
    fake.lists[HYNIX] = lambda params: {"status": "100", "message": "필드의 부적절한 값"}
    with pytest.raises(SourceError, match="100"):
        await c.list_filings(HYNIX, date(2026, 11, 1), date(2026, 11, 21))


async def test_document_caches_only_success(tmp_path):
    fake = FakeDart(docs={"20261028800036": [fx("doc_error_nofile.xml"), fx("doc_20261028800036.zip")]})
    c = make_client(fake, tmp_path, now=utc(2026, 11, 21, 12))
    with pytest.raises(SourceError, match="没有原文"):
        await c.document("20261028800036")
    raw = await c.document("20261028800036")
    assert raw[:2] == b"PK"
    assert await c.document("20261028800036") == raw
    assert len(fake.paths("/document.xml")) == 2  # 失败的不缓存，成功后不再请求
    with pytest.raises(SourceError):
        await c.document("not-a-number")


def test_company_rss_times():
    times = parse_company_rss(fx("companyRSS_skhynix.xml"))
    assert times == {"20261120800721": utc(2026, 11, 20, 7, 3), "20261116001715": utc(2026, 11, 16, 7, 38)}


async def test_company_times_never_raises(tmp_path):
    c = make_client(FakeDart(rss=None), tmp_path, now=utc(2026, 11, 21, 12))  # RSS 回 500
    assert await c.company_times(HYNIX) == {}
    c = make_client(FakeDart(rss=b"<not xml"), tmp_path, now=utc(2026, 11, 21, 12))
    assert await c.company_times(HYNIX) == {}


# ───────── 类型名、黑名单 ─────────


def test_report_label_and_noise():
    assert report_label("연결재무제표기준영업(잠정)실적(공정공시)") == "合并业绩快报"
    assert report_label("영업(잠정)실적(공정공시)") == "业绩快报"
    assert report_label("[기재정정]기업설명회(IR)개최(안내공시)              ") == "IR 说明会预告"
    assert report_label("조회공시요구(풍문또는보도)에대한답변(미확정)") == "交易所问询回复"
    assert report_label("조회공시요구(풍문또는보도)") == "交易所问询"
    assert report_label("주요사항보고서(자기주식취득결정)") == "回购决定"
    assert report_label("임원ㆍ주요주주특정증권등거래계획철회보고서") == "撤回内部人交易计划"
    assert report_label("임원ㆍ주요주주특정증권등거래계획보고서") == "内部人交易计划"
    assert report_label("분기보고서 (2026.09)") == "季报"
    assert report_label("현금ㆍ현물배당결정") == "分红决定"
    assert report_label("영업양수결정(종속회사의주요경영사항)") == ""
    for nm in ["임원ㆍ주요주주특정증권등소유상황보고서", "[기재정정]임원ㆍ주요주주특정증권등소유상황보고서",
               "동일인등출자계열회사와의상품ㆍ용역거래변경", "현금ㆍ현물배당을위한주주명부폐쇄(기준일)결정", "자기주식취득결과보고서",
               "[첨부정정]분기보고서 (2026.09)", "대규모기업집단현황공시[분기별공시(개별회사용)]"]:
        assert is_noise(nm), nm
    for nm in ["연결재무제표기준영업(잠정)실적(공정공시)", "풍문또는보도에대한해명(미확정)", "임원ㆍ주요주주특정증권등거래계획보고서",
               "주식등의대량보유상황보고서(약식)", "영업양수결정(종속회사의주요경영사항)"]:
        assert not is_noise(nm), nm  # 没见过的类型默认保留


def test_noise_filter_on_a_real_page():
    fs = [DartFiling.from_row(r) for r in p1_list()["list"]]
    kept = [f for f in fs if not is_noise(f.report_nm)]
    assert not any("소유상황보고서" in f.report_nm for f in kept)  # D002 全部丢掉
    assert 40 <= len(kept) <= 70 and len(fs) == 100


# ───────── 原文解析 ─────────


def test_read_document_formats():
    fmt, text = doc_text("20261014800385")
    assert fmt == "kind" and "기업설명회" in text  # meta 写 euc-kr，实际 UTF-8
    fmt, text = doc_text("20261013000379")
    assert fmt == "dart4" and "<DOCUMENT" in text
    with pytest.raises(SourceError):
        read_document(fx("doc_error_nofile.xml"))


def test_table_rows_by_cell_text():
    rows = table_rows(doc_text("20261014800385")[1])
    assert ["1. 일시 및 장소", "일시", "2026-10-28", "09:00"] in rows
    assert ["장소", "-"] in rows


def test_parse_ir_original_corrected_and_samsung():
    ir = parse_ir(doc_text("20261014800385")[1])
    assert ir.day == date(2026, 10, 28) and ir.time == time(9, 0) and ir.at == utc(2026, 10, 28, 0, 0)
    assert ir.is_earnings and ir.purpose == "2026년 3분기 경영실적 발표" and ir.conference_call and ir.place == ""
    assert ir.local_time == "2026-10-28 09:00 KST"
    fixed = parse_ir(doc_text("20261028800052")[1])  # 前面是 정정 表，取后面更正后的那张
    assert fixed.day == date(2026, 10, 28) and fixed.time == time(9, 0) and fixed.is_earnings
    sam = parse_ir(doc_text("20261008800028")[1])
    assert sam.day == date(2026, 10, 29) and sam.time == time(10, 0) and sam.at == utc(2026, 10, 29, 1, 0)


def test_parse_ir_non_earnings_and_no_time():
    html = doc_text("20261008800028")[1]
    overseas = (html.replace("2026년 3분기 경영실적 발표", "해외 기관투자자 대상 기업설명회", 1)
                .replace(">10:00<", ">13:00<"))
    overseas = overseas.replace('font-size:10pt;">-</span>', 'font-size:10pt;">싱가포르, 만다린오리엔탈 호텔</span>', 1)
    ir = parse_ir(overseas)
    assert not ir.is_earnings and ir.time == time(13, 0) and ir.place == "싱가포르, 만다린오리엔탈 호텔"
    no_time = parse_ir(html.replace(">10:00<", ">-<"))
    assert no_time.time is None and no_time.at is None and no_time.day == date(2026, 10, 29)
    assert parse_ir("<html><body><table><tr><td>x</td></tr></table></body></html>") is None


def test_parse_preliminary_new_old_and_guidance():
    new = parse_preliminary(doc_text("20261028800036")[1])
    assert new.unit == "백만원" and new.consolidated and (new.year, new.quarter) == (2026, 3)
    assert new.period_start == date(2026, 7, 1) and new.period_end == date(2026, 9, 30)
    assert new.revenue.current_krw == pytest.approx(104_615_483e6)
    assert (new.revenue.qoq_pct, new.revenue.yoy_pct) == (31.9, 327.9)
    assert (new.operating_profit.qoq_pct, new.operating_profit.yoy_pct) == (37.6, 632.1)
    assert new.summary() == ("2026 年三季度（合并）：营收 104.6 万亿韩元（环比 +31.9%，同比 +327.9%）；"
                             "营业利润 83.3 万亿韩元（环比 +37.6%，同比 +632.1%）；净利润 39.8 万亿韩元（环比 -57.7%，同比 +215.7%）")
    old = parse_preliminary(doc_text("20250724800001")[1])  # 旧格式：没有实绩期间表、没有转盈转亏两列
    assert (old.year, old.quarter) == (2025, 2) and old.period_start is None
    assert (old.revenue.qoq_pct, old.revenue.yoy_pct) == (26.0, 35.4)
    assert (old.operating_profit.current_krw, old.operating_profit.yoy_pct) == (pytest.approx(9_212_851e6), 68.5)
    guide = parse_preliminary(doc_text("20261008800004")[1])  # 三星月初指引：조원，只有营收和营业利润
    assert guide.unit == "조원" and guide.revenue.current_krw == pytest.approx(195e12) and guide.net_income.current_krw is None
    assert guide.summary() == ("2026 年三季度（合并）：营收 195.0 万亿韩元（环比 +13.7%，同比 +126.6%）；"
                               "营业利润 107.4 万亿韩元（环比 +20.0%，同比 +782.5%）")
    full = parse_preliminary(doc_text("20261029800087")[1])
    assert full.unit == "억원" and full.revenue.current_krw == pytest.approx(1_952_532e8, rel=1e-3)
    assert parse_preliminary(doc_text("20261014800385")[1]) is None  # 不是业绩快报


def test_format_krw():
    assert format_krw(104_615_483e6) == "104.6 万亿韩元"
    assert format_krw(1_937_379_713_500) == "1.9 万亿韩元"
    assert format_krw(193_700_000_000) == "1,937 亿韩元"
    assert format_krw(5_000_000_000) == "50.0 亿韩元"
    assert format_krw(30_000_000) == "3,000 万韩元"
    assert format_krw(-2e12) == "-2.0 万亿韩元"


def test_parse_trade_plan_purchases_have_no_sales():
    gift = parse_trade_plan(doc_text("20261013000379")[1])  # 属性里裸 "：lxml recover
    assert (gift.person, gift.position, gift.relationship) == ("이재용", "회장", "사실상지배주주")
    assert gift.pct == 0.28 and gift.doc_code == "00633" and gift.first_filed is None
    (row,) = gift.rows
    assert row.method == "수증(+)" and row.sign == 1 and row.shares == 11_158_000 and row.value_krw is None
    assert row.start == row.end == date(2026, 11, 12)
    assert gift.sales == () and gift.sale_shares is None
    buy = parse_trade_plan(doc_text("20260909000516")[1])
    assert buy.rows[0].sign == 1 and buy.rows[0].amount_krw == 1_937_379_713_500 and buy.pct == 0.11
    assert buy.sales == ()


def test_parse_trade_plan_sale_and_correction():
    text = doc_text("20260909000516")[1]
    assert text.count("장외매수(+)") == 1  # 只在计划行里（前 6 个月明细是空的）
    sale_text = text.replace("장외매수(+)", "장외매도(-)").replace('ENG="Acquisition in OTC(+)"', 'ENG="Disposal in OTC(-)"')
    plan = parse_trade_plan(sale_text)
    assert plan.sale_shares == 7_188_793 and plan.sale_value_krw == 1_937_379_713_500
    assert plan.sale_start == plan.sale_end == date(2026, 10, 12) and plan.sale_methods == "장외매도(-)"
    # 金额是 “-” 时用 股数 × 单价
    no_amt = parse_trade_plan(sale_text.replace(">1,937,379,713,500</TE>", ">-</TE>", 1))
    assert no_amt.rows[0].amount_krw is None and no_amt.sale_value_krw == 7_188_793 * 269_500
    # 更正报告：<CORRECTION> 里的最初提交日（韩文日期文本）
    corr = sale_text.replace('<BODY ATOCID="13">', '<BODY ATOCID="13"><CORRECTION><P>1. 정정대상 공시서류 : '
                             '임원ㆍ주요주주특정증권등거래계획보고서</P><P>2. 정정대상 공시서류의 최초제출일 : 2026년 09월 09일</P>'
                             '</CORRECTION>', 1)
    assert corr != sale_text and parse_trade_plan(corr).first_filed == date(2026, 9, 9)
    # 撤回报告（00635）、不是 D005 的原文：None
    assert parse_trade_plan(text.replace('ACODE="00633"', 'ACODE="00635"', 1)) is None
    assert parse_trade_plan('<DOCUMENT><DOCUMENT-NAME ACODE="11332">자기주식취득결정</DOCUMENT-NAME></DOCUMENT>') is None


# ───────── 新闻源 ─────────


def hynix_source(tmp_path, *, now, rss=True, docs=None, lists=None) -> tuple[DartFilings, FakeDart]:
    fake = FakeDart(lists=lists or {HYNIX: p1_list()}, rss=fx("companyRSS_skhynix.xml") if rss else None,
                    docs=docs if docs is not None else {"20261028800036": fx("doc_20261028800036.zip")})
    return DartFilings(make_client(fake, tmp_path, now=now, codes={"000660": HYNIX})), fake


def q(start, end, symbols=("000660.KS",)) -> NewsQuery:
    return NewsQuery(start=start, end=end, symbols=symbols)


async def test_fetch_exact_and_day_precision(tmp_path):
    now = utc(2026, 11, 21, 12)
    src, fake = hynix_source(tmp_path, now=now)
    items = await src.fetch(q(kst(2026, 10, 28), now, symbols=("000660.KS", "MU", "SKHY")))
    (req,) = fake.paths("/list.json")
    assert req.url.params["bgn_de"] == "20261028" and req.url.params["end_de"] == "20261205"  # KST(q.end) 11-21 + 14 天（长假）
    by_no = {it.url.rsplit("=", 1)[1]: it for it in items}
    assert "20261028800048" not in by_no  # 주주명부폐쇄：噪音
    exact = by_no["20261120800721"]
    assert exact.published_at == utc(2026, 11, 20, 7, 3) and exact.time_precision == "exact" and exact.day_tz == ""
    assert exact.title == "000660.KS DART 公告：收购他公司股权·更正（타법인주식및출자증권취득결정）"
    assert (exact.source, exact.provider, exact.kind, exact.lang, exact.symbols) == ("DART", "dart", "filing", "ko", ("000660.KS",))
    day = by_no["20261028800045"]
    assert day.time_precision == "day" and day.day_tz == "Asia/Seoul" and day.published_at == kst(2026, 10, 28, 12)
    assert day.title == "000660.KS DART 公告：分红决定（현금ㆍ현물배당결정）"
    pre = by_no["20261028800036"]
    assert pre.summary.startswith("2026 年三季度（合并）：营收 104.6 万亿韩元")
    assert all(KEY not in it.url and "crtfc" not in it.url for it in items)
    assert [it.published_at for it in items] == sorted((it.published_at for it in items), reverse=True)
    assert not any("소유상황" in it.title for it in items)
    assert len(fake.paths("/document.xml")) == 1  # 只下业绩快报的原文


async def test_fetch_day_precision_clipped_to_window_end(tmp_path):
    end = kst(2026, 11, 20, 11, 0)
    src, _ = hynix_source(tmp_path, now=end, rss=False)  # RSS 取不到
    items = await src.fetch(q(kst(2026, 11, 19), end))
    assert [(it.url[-14:], it.published_at, it.time_precision) for it in items] == [("20261120800721", end, "day")]


async def test_fetch_corrected_withdrawn_titles_and_after_hours(tmp_path):
    row = {"corp_code": HYNIX, "corp_name": "SK하이닉스", "stock_code": "000660", "corp_cls": "Y", "flr_nm": "SK하이닉스"}
    lst = {"status": "000", "total_page": 1, "list": [
        {**row, "report_nm": "임원ㆍ주요주주특정증권등거래계획보고서", "rcept_no": "20261120000700", "rcept_dt": "20261123", "rm": "철"},
        {**row, "report_nm": "영업양수결정(종속회사의주요경영사항)  ", "rcept_no": "20261119800100", "rcept_dt": "20261119", "rm": ""},
    ]}
    now = kst(2026, 11, 21, 9)
    src, _ = hynix_source(tmp_path, now=now, rss=False, lists={HYNIX: lst})
    items = await src.fetch(q(kst(2026, 11, 20), now))
    # 18:00 后提交、受理日记到 11-23 的也查得到（end_de 往后放了 7 天），日期按 rcept_no
    assert [it.title for it in items] == ["000660.KS DART 公告：内部人交易计划（임원ㆍ주요주주특정증권등거래계획보고서）（已撤回）"]
    assert items[0].published_at == kst(2026, 11, 20, 12)
    older = await src.fetch(q(kst(2026, 11, 19), now))
    assert older[-1].title == "000660.KS DART 公告：영업양수결정(종속회사의주요경영사항)"


async def test_fetch_summary_retried_after_failed_download(tmp_path):
    now = utc(2026, 11, 21, 12)
    docs = {"20261028800036": [fx("doc_error_nofile.xml"), fx("doc_20261028800036.zip")]}
    src, fake = hynix_source(tmp_path, now=now, docs=docs)
    window = q(kst(2026, 10, 28), kst(2026, 10, 29))
    first = {it.url[-14:]: it for it in await src.fetch(window)}
    assert first["20261028800036"].summary == ""  # 刚提交、原文还下不到
    second = {it.url[-14:]: it for it in await src.fetch(window)}
    assert second["20261028800036"].summary.startswith("2026 年三季度")
    third = await src.fetch(window)
    assert len(fake.paths("/document.xml")) == 2 and any(it.summary for it in third)


async def test_fetch_skips_unknown_codes_and_raises_when_disabled(tmp_path):
    now = utc(2026, 11, 21, 12)
    src, fake = hynix_source(tmp_path, now=now)
    assert await src.fetch(q(now - timedelta(days=1), now, symbols=("MU", "SKHY"))) == []  # 没有首尔代码：不发请求
    assert await src.fetch(q(now - timedelta(days=1), now, symbols=("005930.KS",))) == []  # 代码表里没有：跳过
    assert not fake.paths("/list.json")
    src.client._disabled = "key 不能用（010 未登记的 key），已停用"
    with pytest.raises(SourceError, match="key 不能用"):
        await src.fetch(q(now - timedelta(days=1), now))


async def test_fetch_single_symbol_failure_does_not_fail_source(tmp_path):
    now = utc(2026, 11, 21, 12)
    lists = {HYNIX: {"status": "100", "message": "필드의 부적절한 값"}, "00126380": p1_list()}
    fake = FakeDart(lists=lists, rss=fx("companyRSS_skhynix.xml"))
    src = DartFilings(make_client(fake, tmp_path, now=now, codes={"000660": HYNIX, "005930": "00126380"}))
    items = await src.fetch(q(kst(2026, 11, 19), now, symbols=("000660.KS", "005930.KS")))
    assert {it.symbols for it in items} == {("005930.KS",)}


async def test_news_hub_relabels_dart_items_to_adr_holding(settings, tmp_path):
    """默认夹具：持仓是 ADR（SKHY）、000660.KS 写在 underlying。NewsHub 把 000660.KS 带进查询，DART 条目归回 SKHY。"""
    now = utc(2026, 11, 21, 12)
    src, fake = hynix_source(tmp_path, now=now)
    got = await NewsHub([src], settings.universe).collect(["SKHY"], kst(2026, 11, 19), now, include_sector=False)
    assert [it.symbols for it in got] == [("SKHY",)]
    assert got[0].title.startswith("000660.KS DART 公告") and got[0].published_at == utc(2026, 11, 20, 7, 3)
    assert fake.paths("/list.json")[0].url.params["corp_code"] == HYNIX


# ───────── “时间仅到日”的显示 ─────────


def day_item(ts=None) -> NewsItem:
    return NewsItem("000660.KS DART 公告：分红决定（현금ㆍ현물배당결정）", "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261120800045",
                    ts or kst(2026, 11, 20, 12), source="DART", provider="dart", symbols=("000660.KS",), kind="filing",
                    lang="ko", time_precision="day", day_tz="Asia/Seoul")


def test_item_time_and_filing_labels(settings):
    tz = settings.tz
    assert item_time(day_item(), tz) == "11-20（时间仅到日，KST）"  # 首尔日期（芝加哥是 11-19 21:00）
    exact = NewsItem("x", "https://e/1", utc(2026, 11, 20, 7, 3), provider="sec_edgar", kind="filing")
    assert item_time(exact, tz) == "11-20 01:03"
    assert filing_label(day_item()) == "DART公告" and filing_label(exact) == "SEC公告"
    assert filing_label(NewsItem("x", "https://e/2", utc(2026, 11, 20), provider="other", kind="filing")) == "公告"


def korea_alert(ts) -> Alert:
    tr = Trigger("rapid", -1, -3.1, window_minutes=15, z=-6.0)
    return Alert(symbol="SKHY", ts=ts, price=96.9, prev_close=100.0, triggers=[tr], window_minutes=15, move_pct=-3.1,
                 benchmark_move_pct=-1.0, beta=1.2, abnormal_move_pct=-1.9, volume_ratio=None, segment="regular")


def test_attribution_prompt_day_precision(settings):
    alert = korea_alert(utc(2026, 11, 20, 15, 0))
    exact = NewsItem("SK hynix 6-K", "https://sec.example/1", utc(2026, 11, 20, 14, 30), source="SEC EDGAR",
                     provider="sec_edgar", symbols=("SKHY",), kind="filing")
    attr = Attributor(settings, NewsHub([], settings.universe), LLMClient(settings.llm, providers={}))
    prompt = attr.build_prompt(alert, [day_item(), exact])
    line = next(ln for ln in prompt.splitlines() if "分红决定" in ln)
    assert line.startswith("#1 [11-20（时间仅到日，KST）] [DART公告]") and "异动前" not in line and "分钟" not in line
    line2 = next(ln for ln in prompt.splitlines() if "6-K" in ln)
    assert "异动前30分钟" in line2 and "[SEC公告]" in line2
    fallback = render_attribution_fallback(alert, [day_item()], settings, "测试")
    line = next(ln for ln in fallback.splitlines() if "分红决定" in ln)
    assert line.startswith("- 11-20（时间仅到日，KST）[") and "异动" not in line


def test_filing_title_helper():
    f = DartFiling.from_row({"rcept_no": "20261028800052", "corp_code": HYNIX, "report_nm": "[기재정정]기업설명회(IR)개최(안내공시)   ",
                             "rm": "유"})
    assert filing_title("SKHY", f) == "SKHY DART 公告：IR 说明会预告·更正（기업설명회(IR)개최(안내공시)）"


def test_subsidiary_matters_are_labelled_as_such():
    """子公司事项不能套母公司的中文名：SK 海力士 20260128800941 是子公司增资（母公司出钱），不是“增发”（审查 news-2）。"""
    assert report_label("유상증자결정(종속회사의주요경영사항)") == "子公司增发"
    assert report_label("[기재정정]유상증자결정(종속회사의주요경영사항)") == "子公司增发"
    assert report_label("중대재해발생(종속회사의주요경영사항)") == "子公司重大安全事故"
    assert report_label("유상증자결정") == "增发"


async def test_day_precision_filing_found_by_a_window_starting_after_noon(tmp_path):
    """RSS 里没有时刻的公告（当天 16:05 提交）、归因窗口 14:00–16:45 KST：照样找得到，时刻放进窗口里（原来放在 12:00、被窗口挡掉，审查 news-1）。"""
    now = kst(2026, 10, 28, 16, 45)
    src, _ = hynix_source(tmp_path, now=now, rss=False)
    items = await src.fetch(q(kst(2026, 10, 28, 14), now))
    got = {it.url.rsplit("=", 1)[1]: it for it in items}
    assert "20261028800045" in got
    it = got["20261028800045"]
    assert it.time_precision == "day" and kst(2026, 10, 28, 14) <= it.published_at <= now
    # 前一天的公告不会因此混进来
    assert all(i.published_at >= kst(2026, 10, 28, 14) for i in items)
