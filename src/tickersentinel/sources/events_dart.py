"""韩国 DART 里“提前知道”的事件（决策 24）：业绩说明会预告（IR）→ 财报确认时间；内部人交易计划（D005）→ 拟减持。

和 SEC 的两个事件源（events_sec.py）一样：共用一个 DartClient（新闻源也用它），按 corp_code 取最近一段时间的目录
（list.json，`last_reprt_at=Y` 只要最终版：被更正的原件不再出现）→ 逐份下载原文 → 纯函数解析（sources/dart.py）。
只认首尔代码（.KS / .KQ，`naver_code`）。原文解析结果按 rcept_no 缓存在实例里（只缓存下载成功的）。

【IR：기업설명회(IR)개최(안내공시)，pblntf_detail_ty = I003】
- SK 海力士提前约 14 天、三星提前约 21 天申报；表里写“1. 일시 | 2026-10-28 | 09:00”（KST）。
- **只有业绩会才生成事件**（IrNotice.is_earnings）：路演（NDR）、投资者大会、海外会议不要——三星 20261113801115 是新加坡的
  投资者会议（时间是当地时间），한화 000880 业绩会第二天的国内 NDR、两周后的新加坡 / 香港 NDR 的 개최목적 都写着“3분기 실적”。
  同一季度几份都像业绩会时取**会议最早的**那份（业绩会在路演之前），不是 rcept_no 最大的。
- 有时间：at = KST → UTC，day = at 换到美东的日期（10-28 09:00 KST → 美东 10-27 20:00 → day 10-27），和 sec_6k、yfinance 的
  000660.KS 同一天、同一个 key（earnings_key），入库时只会是“确认”，不会推“改期”。没时间：day = KST 日期。
- 更正（[기재정정]）只是改了细节（如 Webcast 地址），key 不变（last_reprt_at=Y 只给更正后的那份）。撤回（rm 含 철）的不要。

【D005：임원ㆍ주요주주특정증권등거래계획보고서（2024-07-24 施行：内部人交易开始 30 天前申报）】
- 只看持仓（scope_from = "holding_listings"：两种持仓写法下都含首尔主上市）。
- 计划行里方式的显示值带 (+) / (-)：**只有含 (-) 行的计划才生成 insider_sale**（全项目把 insider_sale 显示成“拟减持”）；
  全是 (+) 的买入 / 受赠不进日历（它们照样作为公告出现在新闻流里）。只统计 (-) 行：股数、韩元金额、最早开始日、最晚结束日。
- key = insider_sale:<代码>:dart:<最初提交日>:<提交人哈希>：更正报告用 <CORRECTION> 里的最初提交日，和原件对上同一个 key。
- 原件被撤回（rm 含 철）照样生成，标题前加“已撤回：”（库里那条的标题跟着改）；撤回报告本身（거래계획철회보고서）不生成事件。
- 不套 insider_sale_min_usd（法定申报门槛本身就是 6 个月合计 1% 或 50 亿韩元），金额记在 details["market_value_krw"]。
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta

from tickersentinel.models import Event, dedupe_events, earnings_key
from tickersentinel.sources.base import EventSource, SourceError
from tickersentinel.sources.dart import (
    KST, DartClient, DartFiling, IrNotice, TradePlan, format_krw, parse_ir, parse_trade_plan, read_document,
)
from tickersentinel.sources.events_sec import period_cn
from tickersentinel.sources.prices_naver_kr import naver_code
from tickersentinel.timeutil import ET, utcnow

log = logging.getLogger(__name__)

AHEAD = timedelta(days=14)  # list.json 按受理日过滤（18:00 后提交的记到下一营业日，长假可达 8 天）：end_de 往后放


def ir_period(purpose: str) -> str | None:
    """개최목적 → "2026Q3" / "2026H1" / "FY2026"；推不出为 None。"""
    s = (purpose or "").replace(" ", "")
    if m := re.search(r"(\d{4})년?([1-4])분기", s):
        return f"{m[1]}Q{m[2]}"
    if m := re.search(r"(\d{4})년?(상반기|반기)", s):
        return f"{m[1]}H1"
    if m := re.search(r"(\d{4})년?하반기", s):
        return f"{m[1]}H2"
    if m := re.search(r"(\d{4})년?(연간|결산)", s):
        return f"FY{m[1]}"
    return None


def ir_event(symbol: str, name: str, f: DartFiling, ir: IrNotice) -> Event | None:
    """业绩说明会预告 → 确认的财报事件；不是业绩会（개최목적 不含 실적）返回 None。"""
    if not ir.is_earnings:
        return None
    at = ir.at
    day = at.astimezone(ET).date() if at else ir.day
    period = ir_period(ir.purpose)
    p = period_cn(period)
    details = {"period": period, "local_time": ir.local_time, "purpose": ir.purpose, "method": ir.method,
               "place": ir.place, "conference_call": ir.conference_call, "rcept_no": f.rcept_no,
               "filed": f.filed.isoformat(), "url": f.url}
    return Event(kind="earnings", symbol=symbol, day=day, title=f"{name} {p}业绩发布" if p else f"{name} 业绩发布",
                 key=earnings_key(symbol, day), at=at, confirmed=True, source="dart_ir", url=f.url,
                 details={k: v for k, v in details.items() if v not in (None, "")})


def _span(start: date, end: date | None) -> str:
    if end is None or end == start:
        return f"{start:%Y-%m-%d}"
    return f"{start:%Y-%m-%d}–{end:%m-%d}" if start.year == end.year else f"{start:%Y-%m-%d}–{end:%Y-%m-%d}"


def insider_key(symbol: str, first_filed: date, filer: str) -> str:
    """同一份计划（原件 + 更正）同一个 key；key 里要有代码原文（EventHub.canonical 按它换成持仓代码）。"""
    return f"insider_sale:{symbol}:dart:{first_filed:%Y%m%d}:{hashlib.sha1(filer.encode('utf-8')).hexdigest()[:8]}"


def trade_plan_event(symbol: str, name: str, f: DartFiling, plan: TradePlan) -> Event | None:
    """内部人交易计划 → insider_sale（只统计 (-) 行）；没有卖出类的行返回 None。"""
    if not plan.sales:
        return None
    first = plan.first_filed or f.filed
    start = plan.sale_start or f.filed
    end = plan.sale_end
    person = plan.person or f.flr_nm or "内部人"
    rel = "、".join(x for x in (plan.position, plan.relationship) if x)
    value = plan.sale_value_krw
    head = f"{person}（{plan.position or plan.relationship}）" if (plan.position or plan.relationship) else person
    amount = f"{plan.sale_shares:,} 股" if plan.sale_shares is not None else "股数未知"
    if value is not None:
        amount += f"（约 {format_krw(value)}）"
    title = f"{name} 内部人拟减持：{head}{amount}，{_span(start, end)}"
    if f.withdrawn:
        title = "已撤回：" + title
    details = {
        "person": person, "relationship": rel, "shares": plan.sale_shares, "market_value_krw": value,
        "pct_outstanding": plan.pct, "approx_sale_date": start.isoformat(), "plan_end": end.isoformat() if end else None,
        "method": plan.sale_methods, "market_sale": plan.market_sale, "form": "D005", "filed": f.filed.isoformat(),
        "first_filed": first.isoformat() if first != f.filed else None, "rcept_no": f.rcept_no, "url": f.url,
        "withdrawn": f.withdrawn,
    }
    return Event(kind="insider_sale", symbol=symbol, day=start, title=title, key=insider_key(symbol, first, f.flr_nm),
                 confirmed=True, source="dart_insider", url=f.url,
                 details={k: v for k, v in details.items() if v is not None})


class _DartEventSource(EventSource):
    """公共流程：首尔代码 → corp_code → list.json（按类型、只要最终版）→ 子类逐份下载解析。
    单个代码失败只记日志；全部代码的目录都取失败、或客户端被停用（额度用完 / key 不能用）才抛 SourceError。"""

    detail_ty = ""
    lookback_days = 45

    def __init__(self, client: DartClient, names: dict[str, str], *, now: Callable[[], datetime] = utcnow,
                 close_client: bool = False):
        self.client = client
        self.names = names  # EventHub.update_scope 原地更新的那个 dict
        self._now = now
        self.close_client = close_client  # 共享客户端由 App 关
        self._parsed: dict[str, object] = {}  # rcept_no → 解析结果（None = 不生成事件）；只缓存下载成功的

    async def aclose(self) -> None:
        if self.close_client:
            await self.client.aclose()

    def _name(self, sym: str) -> str:
        return self.names.get(sym) or self.names.get(sym.upper()) or sym

    async def collect(self, symbols: list[str], start: date, end: date) -> list[Event]:
        asked = [(s, code) for s in dict.fromkeys(symbols) if (code := naver_code(s))]
        if not asked:
            return []
        self.client.raise_if_unavailable()
        today = self._now().astimezone(KST).date()
        found: list[Event] = []
        attempted = failed = 0
        last_error: SourceError | None = None
        for sym, stock in asked:
            corp = self.client.corp_code(stock)
            if corp is None:  # 代码表还没有（后台下载中）：这次跳过
                continue
            attempted += 1
            try:
                filings = await self.client.list_filings(corp, today - timedelta(days=self.lookback_days), today + AHEAD,
                                                         detail_ty=self.detail_ty, last_only=True)
            except SourceError as exc:
                if not self.client.available:
                    raise
                failed += 1
                last_error = exc
                log.warning("%s：获取 %s 的公告目录失败：%s", self.name, sym, exc)
                continue
            # 旧的在前：同一 key（原件 + 更正、同季度两份）以 rcept_no 最大的为准
            for f in sorted(filings, key=lambda x: x.rcept_no):
                try:
                    ev = await self._event(sym, f)
                except SourceError as exc:
                    if not self.client.available:
                        raise
                    log.warning("%s：读取 %s 的 %s 失败，下次再试：%s", self.name, sym, f.rcept_no, exc)
                    continue
                if ev is not None and self._in_window(ev, start, end):
                    found.append(ev)
        if attempted and failed == attempted and last_error is not None:
            raise SourceError(f"[{self.name}] 所有代码的公告目录都获取失败：{last_error}", status=last_error.status)
        # 同一事件（同一 key；财报还要日期相距不远，同一日历季度的两次财报各留一条）按 _prefer 取一条
        return sorted(dedupe_events(found, self._prefer), key=lambda e: (e.day, e.symbol, e.key))

    @staticmethod
    def _in_window(ev: Event, start: date, end: date) -> bool:
        return start <= ev.day <= end

    @staticmethod
    def _prefer(new: Event, old: Event | None) -> bool:
        """同一 key 已有一条时要不要换成这条（按 rcept_no 从旧到新遍历）：默认新的为准。"""
        return True

    async def _parse(self, f: DartFiling, parser):
        """下载原文并解析，按 rcept_no 缓存（下载失败抛 SourceError、不缓存；解析出错当作 None 缓存）。"""
        if f.rcept_no not in self._parsed:
            raw = await self.client.document(f.rcept_no)
            try:
                self._parsed[f.rcept_no] = parser(raw)
            except Exception as exc:  # noqa: BLE001 - 格式认不出：不生成事件，不影响其他公告
                log.warning("%s：%s 解析失败：%s", self.name, f.rcept_no, exc)
                self._parsed[f.rcept_no] = None
        return self._parsed[f.rcept_no]

    async def _event(self, sym: str, f: DartFiling) -> Event | None:
        raise NotImplementedError


def _ir_from_zip(raw: bytes) -> IrNotice | None:
    fmt, text = read_document(raw)
    return parse_ir(text) if fmt == "kind" else None


def _plan_from_zip(raw: bytes) -> TradePlan | None:
    fmt, text = read_document(raw)
    return parse_trade_plan(text) if fmt == "dart4" else None


class DartIREvents(_DartEventSource):
    """业绩说明会预告（기업설명회(IR)개최(안내공시)）→ Event(kind="earnings", confirmed=True, at=KST 时间)。
    看全部首尔代码（持仓、主上市、主题同业，如三星）。"""

    name = "dart_ir"
    detail_ty = "I003"
    lookback_days = 45

    @staticmethod
    def _prefer(new: Event, old: Event | None) -> bool:
        """同一季度几份：会议早的为准（业绩会在 NDR 之前；更正已由 last_reprt_at=Y 换成最终版）。一样早时新的为准。"""
        if old is None:
            return True
        when = lambda e: e.at or datetime.combine(e.day, datetime.min.time(), tzinfo=KST)  # noqa: E731
        return when(new) <= when(old)

    async def _event(self, sym: str, f: DartFiling) -> Event | None:
        # 撤回的不要；被更正过的原件（rm 含 정）也不要：以更正版为准（“会议早的为准”不能挑中没改过时间的原件）
        if "기업설명회" not in f.base_name or f.withdrawn or f.superseded:
            return None
        ir = await self._parse(f, _ir_from_zip)
        return ir_event(sym, self._name(sym), f, ir) if ir is not None else None


class DartInsiderEvents(_DartEventSource):
    """内部人交易计划（D005）里的卖出 → Event(kind="insider_sale", confirmed=True)。只看持仓。"""

    name = "dart_insider"
    detail_ty = "D005"
    lookback_days = 120  # 交易开始日至少在提交后 30 天；计划期最长 6 个月
    scope_from = "holding_listings"

    @staticmethod
    def _in_window(ev: Event, start: date, end: date) -> bool:
        """计划期和窗口有重叠就收：已经开始执行、还没到截止日的计划被撤回或更正时，库里那条也要跟着改（审查 events-6）。"""
        try:
            last = date.fromisoformat(ev.details.get("plan_end") or "") if ev.details.get("plan_end") else ev.day
        except ValueError:
            last = ev.day
        return ev.day <= end and last >= start

    async def _event(self, sym: str, f: DartFiling) -> Event | None:
        if "거래계획" not in f.base_name or "철회" in f.base_name:  # 撤回报告本身不生成事件（原件的 rm 会带 철）
            return None
        plan = await self._parse(f, _plan_from_zip)
        return trade_plan_event(sym, self._name(sym), f, plan) if plan is not None else None
