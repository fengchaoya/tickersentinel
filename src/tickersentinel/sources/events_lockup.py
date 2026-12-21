"""解禁日程：刚上市的持仓，从 SEC 招股书（424B4）里读锁定期分批到期的时间和股数。全部是规则解析，不调用大模型。

流程：submissions JSON → 认出上市招股书（8-A12B 登记前后提交的那份 424B4）→ 下载一次、解析、按 accession 落盘缓存
→ 每次刷新时把“招股书日期后第 N 天”“财报后第 N 个交易日”换算成日期。

【招股书的写法 —— 2026-12-19 用 13 家 2023–2026 年上市公司的原文核对】
- 一半左右（7/13）在 “Shares Eligible for Future Sale” 里有一张表，第一列 “Earliest Date Available for Sale in the Public Market”，
  最后一列是股数；表可以跨页（下一张 <table>，表头重复或干脆没有）。第一列的写法：
    “48th day after the date of this prospectus (January 5, 2027)”、“August 19, 2026”                       → 固定日期
    “The second full trading day … following the public release of … for the fiscal year ending December 31, 2026
     (… the “FY26 Earnings Release Date”)”、“13th day after the FY26 Earnings Release Date”                  → 跟着那一期财报
    “… our release of earnings for the first quarter following the most recent period for which financial statements are included” → 上市后第 N 份季报
    “The earlier of (x) … and (y) … the 180th day …”、“The later of …”                                       → 两个日期取早 / 取晚
    “If the closing price … at least 30% greater …”、“provided that the closing price …”                     → 带股价条件（有条件）
- 另一半没有表，只在正文写 “180 days after the date of this prospectus”：只记一个到期日，标“预计”。
- 两样都找不到的不猜日期，只提醒一次、附招股书链接。

【财报日】已经发布的用 8-K 第 2.02 项（经营业绩）的 reportDate，以后的用事件日历里这家公司的财报（EventHub 在这个来源之前先把
财报入库，见 EventSource.after_earnings）；财报日没确认时解禁日也标“预计”，财报改期时跟着重算（key 不变，报“改期”）。
财报日还不知道的批次不出日期，列在“解禁安排”那条的说明里。财报当天算不算“第一个交易日”：盘前发布的算，盘后或不知道时段的从下一个交易日起算。
"""

from __future__ import annotations

import asyncio
import bisect
import html
import json
import logging
import os
import re
import tempfile
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import date, timedelta
from pathlib import Path

from tickersentinel.config import is_us_symbol
from tickersentinel.market_calendar import MarketCalendar
from tickersentinel.models import Event
from tickersentinel.sources.base import EventSource, SourceError
from tickersentinel.sources.filings_sec_edgar import ARCHIVE_URL, SUBMISSIONS_URL, SecEdgarFilings
from tickersentinel.timeutil import ET, utcnow

log = logging.getLogger(__name__)

PARSER_VERSION = 1  # 解析规则改了就加一：缓存里旧版本的结果重新下载解析
LOOKBACK_DAYS = 550  # 只看最近这么多天内上市的（见过最晚的一批在上市后约 14 个月）
LISTING_GAP = (-3, 30)  # 424B4 的提交日相对 8-A12B（交易所上市登记）的天数范围
RELEASE_WINDOW_DAYS = 92  # 截至某季度末的财报最晚多少天后发布；再往后就是下一季的了
MIN_PROSPECTUS_CHARS = 200_000  # 真的招股书有几 MB；比这短、又什么都认不出来的当成维护页，不缓存
SAME_REPORT_DAYS = 60  # 业绩预告 / 估错的日子和正式财报最多隔这么久；两次季报至少隔 80 天左右
PAGE_BREAK_CHARS = 60
MAX_TEXT_SHOWN = 300

_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"], 1)}
_DATE = r"(?:January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, 20\d\d"
_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8}
_ORD = rf"(?:{'|'.join(_ORDINALS)}|\d{{1,3}} ?(?:st|nd|rd|th))"


@dataclass(frozen=True)
class Batch:
    """表里的一行：什么时候、多少股。日期由 resolve() 换算。

    kind：date 固定日期；days 招股书日期后第 n 天；listing 上市后第 n 个交易日；release 某一期财报后第 n 天 / 个交易日。"""

    kind: str
    n: int = 0
    day: str | None = None  # kind = date（ISO）
    sessions: bool = False  # kind = release：n 是交易日（True）还是自然日
    period_end: str | None = None  # kind = release：哪一期财报（截至日，ISO）
    nth: int | None = None  # kind = release：上市后第几份季报（招股书只说“第一个季度”时）
    limit_op: str | None = None  # "earlier" / "later"：和招股书日期后第 limit_days 天取早 / 取晚
    limit_days: int | None = None
    after_close: bool = False  # 收盘后才解除
    limit_after_close: bool = False
    maybe_earlier: bool = False  # “取早”的另一头换算不了：到期日只是最晚的日子
    conditional: bool = False  # 带股价条件
    shares: float | None = None
    remaining: bool = False  # “其余全部股份”
    text: str = ""  # 第一列原文

    @property
    def signature(self) -> str:
        """同一份招股书里认这一批用的稳定 ID（不含股数和顺序：解析规则改进后 key 不变）。"""
        anchor = {"date": self.day or "", "days": f"p{self.n}", "listing": f"t{self.n}"}.get(self.kind)
        if anchor is None:
            anchor = f"{self.period_end or f'r{self.nth}'}+{self.n}{'t' if self.sessions else 'd'}"
        return anchor + ("-if" if self.conditional else "")


@dataclass
class Prospectus:
    dated: str | None  # 招股书日期（ISO）
    batches: list[Batch] = field(default_factory=list)
    fallback_days: int | None = None  # 没有表时：正文里的“N 天”
    fallback_early: bool = False  # 正文写的是“取早”（可能提前）
    unparsed: list[str] = field(default_factory=list)  # 表里认不出日期的行（原文）


@dataclass(frozen=True)
class Release:
    """一次财报发布。premarket：盘前发布（当天就算第一个交易日）。"""

    day: date
    confirmed: bool = True
    premarket: bool = False


# ───────────────────────── 解析招股书 ─────────────────────────

def clean(fragment: str) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", fragment)).replace("\xa0", " ").replace("’", "'")
    return re.sub(r"\s+", " ", text).strip()


def parse_day(text: str) -> date | None:
    m = re.search(r"([A-Z][a-z]+) (\d{1,2}), (20\d\d)", text)
    if not m or m.group(1).lower() not in _MONTHS:
        return None
    try:
        return date(int(m.group(3)), _MONTHS[m.group(1).lower()], int(m.group(2)))
    except ValueError:
        return None


def _ordinal(text: str) -> int:
    return _ORDINALS.get(text.lower()) or int(re.match(r"\d+", text).group())  # type: ignore[union-attr]


_TERM = re.compile(rf"(?i:end(?:ed|ing)) ({_DATE})[^“”]{{0,140}}[“\"]([A-Z][\w ]{{0,40}}Earnings Release Date)[”\"]")
_TERM_USE = r"(?:the )?[“\"]?(?P<term>[A-Z][\w ]{0,40}Earnings Release Date)"
_PUBLISHED = r"(?:the |our )?(?:[\w-]+ ){0,3}(?:release|announcement|announce)\b"
_SESSIONS = re.compile(rf"(?i)(?P<n>{_ORD}) (?:full )?trading day\b(?: on (?:the )?[\w ]{{2,40}}?)? ?(?:immediately )?(?:following|after) "
                       rf"(?P<rest>.*)", re.S)
_DAYS_AFTER_TERM = re.compile(rf"(?P<n>\d{{1,3}}) ?(?:st|nd|rd|th)? days? (?:after|following) {_TERM_USE}")
_PROSPECTUS_DAYS = re.compile(r"(?i)(\d{1,3}) ?(?:st|nd|rd|th)? days? (?:after|following|from) the date of (?:this|the|the final) prospectus")
_FIXED = re.compile(rf"(?<!ended )(?<!ending )({_DATE})")
_RELATIVE_QUARTER = re.compile(r"(?i)(first|second|third|fourth) (?:fiscal )?quarter following the most recent period")
_PRICE_CONDITION = re.compile(r"(?i)\b(?:if|provided,? (?:however,? )?that|so long as)\b.{0,160}?\bprice\b")


def _release(rest: str, n: int, sessions: bool, terms: dict[str, date]) -> dict | None:
    """“…following …”后面说的是哪一期财报；认不出返回 None。"""
    if m := re.match(_TERM_USE, rest):
        end = terms.get(m.group("term"))
    elif re.match(rf"(?i){_PUBLISHED}|we (?:publicly )?(?:announce|release)", rest):
        if m := _RELATIVE_QUARTER.search(rest):
            return {"kind": "release", "n": n, "sessions": sessions, "nth": _ORDINALS[m.group(1).lower()]}
        m = re.search(rf"(?i)end(?:ed|ing) (?i:{_DATE})", rest)
        end = parse_day(m.group()) if m else None
    else:
        return None
    return {"kind": "release", "n": n, "sessions": sessions, "period_end": end.isoformat()} if end else None


def parse_when(text: str, terms: dict[str, date]) -> dict | None:
    """第一列（什么时候可以卖）→ Batch 的日期字段；认不出返回 None。"""
    conditional = bool(_PRICE_CONDITION.search(text))
    # “……之后第二个交易日；前提是收盘价……”：条件里也会提到交易日和财报，只看前半句
    body = re.split(r"(?i);? provided,? (?:however,? )?that", text)[0]
    extra: dict = {"conditional": conditional}
    op = re.search(r"(?i)\bthe (earlier|later)\b", body)
    if op and (lim := _PROSPECTUS_DAYS.search(body)):
        extra |= {"limit_op": op.group(1).lower(), "limit_days": int(lim.group(1)),
                  "limit_after_close": bool(re.search(r"(?i)after the close of (?:the )?trading(?: day)? on the $", body[:lim.start()]))}
        # 去掉这半句，剩下的是另一头
        body = body[:lim.start()] + body[lim.end():]
    extra["after_close"] = bool(re.search(rf"(?i)(?:after )?the close of (?:the )?trading(?: day)? on the {_ORD} (?:full )?trading day", body))
    out: dict | None = None
    if m := _SESSIONS.search(body):
        n, rest = _ordinal(m.group("n")), m.group("rest")
        out = _release(rest, n, True, terms)
        if out is None and re.match(r"(?i)the (?:date of this prospectus|effectiveness of the registration statement)", rest):
            fixed = _FIXED.search(rest)
            out = ({"kind": "date", "day": parse_day(fixed.group()).isoformat()} if fixed  # type: ignore[union-attr]
                   else {"kind": "listing", "n": n})
    if out is None and (m := _DAYS_AFTER_TERM.search(body)) and (end := terms.get(m.group("term"))):
        out = {"kind": "release", "n": int(m.group("n")), "sessions": False, "period_end": end.isoformat()}
    if out is None and "limit_op" in extra:
        if extra["limit_op"] == "later":
            return None  # 只知道“不早于”的那一头，另一头认不出：日期定不下来
        return {"kind": "days", "n": extra["limit_days"], "maybe_earlier": True, "conditional": conditional,
                "after_close": extra["limit_after_close"]}
    if out is None and not re.search(r"(?i)\btrading day\b", body):
        if m := _FIXED.search(body):
            if d := parse_day(m.group()):
                out = {"kind": "date", "day": d.isoformat()}
        elif m := _PROSPECTUS_DAYS.search(body):
            out = {"kind": "days", "n": int(m.group(1))}
    if op and "limit_op" not in extra:
        return None  # “取早 / 取晚”只认出一头：不猜
    return {**out, **extra} if out else None


_SHARES = re.compile(r"(?i)(\d[\d,]*(?:\.\d+)?) ?(million|billion)?(?: additional)? (?:shares|ADSs|ordinary shares|common shares)")


def parse_shares(cells: list[str], header: list[str]) -> tuple[float | None, bool]:
    """股数单元格 → (股数, 是不是“其余全部”)。有合计列用合计，否则各类别相加；一格里分情况写了几个数的取最大。"""
    def one(text: str) -> float | None:
        nums = [float(a.replace(",", "")) * {"million": 1e6, "billion": 1e9}.get(u.lower(), 1.0) for a, u in _SHARES.findall(text)]
        if not nums:
            return None
        if re.search(r"\(i\).*\band \(ii\)", text) and not re.search(r"(?i)\bif\b", text) and not _SHARES.search(text.split("(i)")[0]):
            return sum(nums)  # 前面没有总数（“1500 万股，其中 (i) …”）： “(i) … 和 (ii) …”是并列的两部分；“如果……”才是二选一
        return max(nums) if re.search(r"(?i)\bif (?:the|such)\b|\(ii\)", text) else nums[0]

    remaining = any(re.match(r"(?i)all (?:of the )?remaining", c) for c in cells)
    if len(cells) > 1 and header and re.search(r"(?i)\btotal\b", header[-1]):
        cells = cells[-1:]
    values = [v for c in cells if (v := one(c)) is not None]
    return (sum(values) if values else None), remaining


def _rows(table: str) -> list[list[str]]:
    out = []
    for tr in re.findall(r"(?is)<tr\b.*?</tr>", table):
        cells = [c for td in re.findall(r"(?is)<t[dh]\b.*?</t[dh]>", tr) if (c := clean(td))]
        if cells:
            out.append(cells)
    return out


def _is_header(row: list[str]) -> bool:
    return len(row) > 1 and bool(re.match(r"(?i)earliest date .*\b(?:sale|sold|resale)\b", row[0]))


def release_tables(doc: str) -> tuple[list[str], list[list[str]]]:
    """找“Earliest Date Available for Sale”那张表，连同跨页的后续部分：返回 (表头, 各行)。没有返回 ([], [])。"""
    m0 = re.search(r"(?i)earliest(?:\s|&nbsp;|&#160;|<[^>]{0,400}>)+date(?:\s|&nbsp;|&#160;|<[^>]{0,400}>)+available", doc)
    if m0 is None:
        return [], []
    starts = [m.start() for m in re.finditer(r"(?i)<table\b", doc)]
    ends = [m.end() for m in re.finditer(r"(?i)</table>", doc)]
    header: list[str] = []
    rows: list[list[str]] = []
    i = max(0, bisect.bisect_right(starts, m0.start()) - 1)
    prev_end: int | None = None
    while i < len(starts):
        k = bisect.bisect_right(ends, starts[i])
        if k >= len(ends):
            break
        if prev_end is not None:
            # 跨页时两张表之间只有页码和“Table of Contents”（排版可能拆成“Table o f Contents”）；有正文的就不是后续页了
            if len(clean(doc[prev_end:starts[i]])) > PAGE_BREAK_CHARS:
                break
        part = _rows(doc[starts[i]:ends[k]])
        if prev_end is None:
            if not part or not _is_header(part[0]):
                return [], []
            header = part[0]
        elif not part or not (_is_header(part[0]) or re.search(r"(?i)\bshares\b", part[0][-1])):
            break
        rows += [r for r in part if not _is_header(r)]
        prev_end = ends[k]
        i += 1
    return header, rows


def prospectus_date(text: str, filed: date | None) -> date | None:
    """封面上的招股书日期；找不到时返回 None。和提交日差得太远的（引用的别的文件）不算。"""
    for m in re.finditer(rf"(?i)(?:prospectus dated|date of this prospectus is|prospectus is dated),? (?i:{_DATE})", text):
        d = parse_day(m.group())
        if d and (filed is None or timedelta(0) <= filed - d <= timedelta(days=7)):
            return d
    if filed is not None:  # 有的封面只印一个日期：离提交日最近的那个（早 0–4 天）
        near = [d for m in re.finditer(_DATE, text[:30_000]) if (d := parse_day(m.group())) and timedelta(0) <= filed - d <= timedelta(days=4)]
        if near:
            return min(near)
    return None


def _fallback(text: str) -> tuple[int | None, bool]:
    """没有表：正文里锁定期写的是多少天（出现最多的那个），以及是不是“取早”。"""
    hits: Counter[int] = Counter()
    early = False
    for m in _PROSPECTUS_DAYS.finditer(text):
        around = text[max(0, m.start() - 600): m.end() + 250]
        if not re.search(r"(?i)lock-?up|market standoff", around) or re.search(r"(?i)rule (?:144|701)", text[max(0, m.start() - 160): m.end() + 60]):
            continue
        n = int(m.group(1))
        if 25 <= n <= 400:
            hits[n] += 1
            early = early or bool(re.search(r"(?i)\bearli(?:er|est)\b", text[max(0, m.start() - 350): m.start()]))
    if not hits:
        return None, False
    top = max(hits.values())
    return max(n for n, c in hits.items() if c == top), early


def parse_prospectus(doc: str, filed: date | None = None) -> Prospectus:
    doc = re.sub(r"(?is)<(script|style|ix:header)\b.*?</\1>", " ", doc)
    text = clean(doc)
    dated = prospectus_date(text, filed)
    out = Prospectus(dated=dated.isoformat() if dated else None)
    header, rows = release_tables(doc)
    terms: dict[str, date] = {}
    for m in _TERM.finditer(text):
        if d := parse_day(m.group(1)):
            terms.setdefault(m.group(2), d)
    for row in rows:
        if len(row) < 2:
            continue
        when = parse_when(row[0], terms)
        if when is None:
            out.unparsed.append(row[0][:MAX_TEXT_SHOWN])
            continue
        shares, remaining = parse_shares(row[1:], header)
        out.batches.append(Batch(**when, shares=shares, remaining=remaining, text=row[0][:MAX_TEXT_SHOWN]))
    if not out.batches:
        out.fallback_days, out.fallback_early = _fallback(text)
    return out


# ───────────────────────── 日期换算 ─────────────────────────

def _roll(cal: MarketCalendar, day: date) -> date:
    """非交易日顺延到下一个交易日；交易日历排不到那么远时只避开周末。"""
    try:
        return cal.next_session(day).day
    except Exception:
        return day + timedelta(days={5: 2, 6: 1}.get(day.weekday(), 0))


def add_sessions(cal: MarketCalendar, day: date, n: int) -> date:
    """day 之后（不含当天）的第 n 个交易日。"""
    for _ in range(n):
        day = _roll(cal, day + timedelta(days=1))
    return day


def resolve(b: Batch, dated: date, release: Release | None, cal: MarketCalendar) -> tuple[date, str, bool] | None:
    """一批解禁 → (日期, 时段, 是否确定)；财报日还不知道、又没有“最晚”的日子时返回 None。"""
    if b.kind == "date":
        return _roll(cal, date.fromisoformat(b.day or "")), "盘后" if b.after_close else "开盘", not b.conditional
    if b.kind == "days":
        return (_roll(cal, dated + timedelta(days=b.n)), "盘后" if b.after_close else "开盘", not (b.conditional or b.maybe_earlier))
    if b.kind == "listing":
        return add_sessions(cal, dated, b.n), "开盘", not b.conditional
    limit = _roll(cal, dated + timedelta(days=b.limit_days)) if b.limit_days else None
    if release is None:
        if b.limit_op == "earlier" and limit is not None:
            return limit, "盘后" if b.limit_after_close else "开盘", False
        return None
    if b.sessions:
        day = add_sessions(cal, release.day, b.n - 1 if release.premarket else b.n)
    else:
        day = _roll(cal, release.day + timedelta(days=b.n))
    hint = "盘后" if b.after_close else "开盘"
    if limit is not None and ((b.limit_op == "earlier" and limit < day) or (b.limit_op == "later" and limit > day)):
        # 财报再怎么改期也不影响“取晚”的下限；“取早”时财报可能提前，没确认就仍是预计
        return limit, "盘后" if b.limit_after_close else "开盘", release.confirmed and not b.conditional
    return day, hint, release.confirmed and not b.conditional


# ───────────────────────── submissions JSON ─────────────────────────

@dataclass(frozen=True)
class Row:
    form: str
    accession: str
    filed: date
    report: date | None
    doc: str
    items: str


def submission_rows(data: dict) -> list[Row]:
    rec = (data.get("filings") or {}).get("recent") or {}
    cols = [rec.get(k) or [] for k in ("form", "accessionNumber", "filingDate", "reportDate", "primaryDocument", "items")]
    out = []
    for form, acc, filed, report, doc, items in zip(*cols):
        try:
            out.append(Row(str(form), str(acc), date.fromisoformat(filed), date.fromisoformat(report) if report else None,
                           str(doc or ""), str(items or "")))
        except (TypeError, ValueError):
            continue
    return out


def listing_prospectus(rows: list[Row], today: date) -> Row | None:
    """最近 LOOKBACK_DAYS 天内上市用的招股书：提交日在 8-A12B（交易所上市登记）前后的 424B4 / 424B1。
    上市之后增发的 424B4、老公司的招股书旁边没有 8-A12B，不算。"""
    cutoff = today - timedelta(days=LOOKBACK_DAYS)
    listed = [r.filed for r in rows if r.form.startswith("8-A12B") and r.filed >= cutoff - timedelta(days=LISTING_GAP[1])]
    found = [r for r in rows if r.form in ("424B4", "424B1") and r.filed >= cutoff and r.doc.lower().endswith((".htm", ".html"))
             and any(LISTING_GAP[0] <= (r.filed - d).days <= LISTING_GAP[1] for d in listed)]
    return min(found, key=lambda r: r.filed) if found else None


class Releases:
    """一家公司的财报日：已经发布的取 8-K 第 2.02 项，以后的取事件日历里的财报。"""

    def __init__(self, rows: list[Row], earnings: list[Event], dated: date, today: date):
        self.dated, self.today = dated, today
        self.actual = sorted({r.report or r.filed for r in rows
                              if r.form.startswith("8-K") and "2.02" in r.items and (r.report or r.filed) > dated})
        # 季报 / 年报的截至日 → 提交日：一个季度里有几份 2.02（预告、重述）时，挨着正式报告的那份才是财报
        self.periodic = {r.report: r.filed for r in reversed(rows)
                         if r.form in ("10-Q", "10-K", "20-F") and r.report and r.filed > dated}
        self.foreign = (any(r.form in ("20-F", "6-K") for r in rows) and not any(r.form in ("10-Q", "10-K") for r in rows))
        self.earnings = sorted((e for e in earnings if e.day > dated), key=lambda e: e.day)

    def _event_release(self, e: Event) -> Release:
        pre = e.time_hint == "盘前" or (e.at is not None and (t := e.at.astimezone(ET)).hour * 60 + t.minute < 570)
        return Release(e.day, e.confirmed, pre)  # 估计的日子过了、8-K 还没来：多半是估计错了，仍算预计

    def _expected(self, events: list[Event]) -> Release | None:
        """还没发布时用日历里的哪一条：已经过去、一直没确认的估计让位给它后面不远的那条（估计错了，来源改报了新日子）。"""
        if not events:
            return None
        first = events[0]
        if not first.confirmed and first.day < self.today:
            first = next((e for e in events if (e.confirmed or e.day >= self.today) and (e.day - first.day).days <= SAME_REPORT_DAYS), first)
        return self._event_release(first)

    def _actual(self, day: date, sure: bool = True) -> Release:
        same = next((e for e in self.earnings if e.day == day), None)  # 差一天的不算：日历可能记的是次日早上的电话会
        return Release(day, sure, self._event_release(same).premarket if same else False)

    def _near(self, days: list[date], confirmed: bool) -> list[date]:
        """这些 8-K 里，日历当天或前后一天也有财报的。"""
        return [d for d in days if any(abs((e.day - d).days) <= 1 and (e.confirmed or not confirmed) for e in self.earnings)]

    def _pick(self, days: list[date], events: list[Event], filed: date | None) -> Release | None:
        """一期财报的发布日。days：这段时间里带第 2.02 项的 8-K，可能是正式财报，也可能是业绩预告、增发时重新提交的旧数字
        （招股书写明预告不算）；events：日历里的财报；filed：10-Q / 10-K 的提交日。两边对得上、或者定期报告已经提交才算确定，
        其余都标预计——错标成已确认的日期，之后的估计改不回来（Storage.upsert_event）。"""
        if not days:
            return self._expected(events)
        sure, maybe = self._near(days, True), self._near(days, False)
        if filed:
            return self._actual(min(sure or maybe or days, key=lambda d: abs((filed - d).days)))
        if sure:
            return self._actual(sure[-1])
        later = [e for e in events if timedelta(days=1) < e.day - days[-1] <= timedelta(days=SAME_REPORT_DAYS)]
        if ahead := next((e for e in later if e.confirmed), None):
            return self._event_release(ahead)
        if maybe:
            return self._actual(maybe[-1])
        return self._expected(later) or self._actual(days[-1], sure=False)

    def for_period(self, end: date) -> Release | None:
        last = end + timedelta(days=RELEASE_WINDOW_DAYS)
        return self._pick([d for d in self.actual if end < d <= last], [e for e in self.earnings if end < e.day <= last],
                          self.periodic.get(end))

    def nth(self, n: int) -> Release | None:
        """上市后第 n 份季报 / 年报对应的那次财报；还没提交的只认“下一次”。"""
        if self.foreign:  # 只交 6-K 和 20-F 的外国公司：数不出第几份季报，只有上市后三个多月内的那次能算第一份
            first = [e for e in self.earnings if (e.day - self.dated).days <= RELEASE_WINDOW_DAYS + 20]
            return self._expected(first) if n == 1 else None
        periods = sorted(self.periodic)
        if n <= len(periods):
            return self.for_period(periods[n - 1])
        if n > len(periods) + 1:
            return None
        after = max([self.dated, *self.periodic.values()])
        if periods and (prev := self.for_period(periods[-1])):  # 日历把上一次记晚了一天、增发时重新提交的旧数字，都不是下一次
            after = max(after, prev.day + timedelta(days=30))
        return self._pick([d for d in self.actual if d > after], [e for e in self.earnings if e.day > after], None)

    def of(self, b: Batch) -> Release | None:
        if b.kind != "release":
            return None
        return self.for_period(date.fromisoformat(b.period_end)) if b.period_end else self.nth(b.nth or 0)

    def expired(self, b: Batch) -> bool:
        """财报日一直没查到、但按最晚的情形也早就过去了的批次（后来才加进持仓的老股票）：不再列成“等财报日”。"""
        end = date.fromisoformat(b.period_end) if b.period_end else self.dated + timedelta(days=RELEASE_WINDOW_DAYS * (b.nth or 1))
        return end + timedelta(days=RELEASE_WINDOW_DAYS + b.n * (2 if b.sessions else 1) + 7) < self.today


# ───────────────────────── 文案 ─────────────────────────

def shares_cn(n: float) -> str:
    for unit, label in ((1e8, "亿股"), (1e4, "万股")):
        if n >= unit:
            return f"{f'{n / unit:.2f}'.rstrip('0').rstrip('.')} {label}"
    return f"{n:,.0f} 股"


def amount_cn(b: Batch) -> str:
    if b.remaining and b.shares is None:
        return "其余全部锁定股份"
    return f"最多约 {shares_cn(b.shares)}" if b.shares else "股数见招股书"


def rule_cn(b: Batch) -> str:
    """这批的日期是怎么定的（中文一句）。"""
    if b.kind == "date":
        text = "招股书写明的日期"
    elif b.kind == "days":
        text = f"招股书日期后第 {b.n} 天" + ("（可能提前）" if b.maybe_earlier else "")
    elif b.kind == "listing":
        text = f"上市后第 {b.n} 个交易日"
    else:
        which = f"截至 {b.period_end} 的财报" if b.period_end else f"上市后第 {b.nth} 份季报"
        text = f"{which}发布后第 {b.n} {'个交易日' if b.sessions else '天'}"
        if b.limit_days:
            text += f"，与招股书日期后第 {b.limit_days} 天取{'早' if b.limit_op == 'earlier' else '晚'}"
    return text + ("；要满足招股书里的股价条件" if b.conditional else "")


# ───────────────────────── 事件来源 ─────────────────────────

class LockupEvents(EventSource):
    """持仓的解禁日程 → Event(kind="lockup_expiry")，每批一条；另有一条“解禁安排”（kind="custom"，日期是第一次读到招股书那天），
    让当晚的汇总报一次全貌，没解析出来的也靠它提醒。"""

    name = "sec_424b"
    scope_from = "filing_symbols"  # 只看持仓（含持仓的美国 ADR）
    after_earnings = True  # 等这一轮的财报入库之后再收集
    sparse = True

    def __init__(self, sec: SecEdgarFilings, names: dict[str, str], *, cache_path: Path | None = None, read_only: bool = False,
                 calendar: MarketCalendar | None = None, today: Callable[[], date] | None = None):
        self.sec = sec
        self.names = names
        self.path = cache_path
        self.read_only = read_only
        self.calendar = calendar or MarketCalendar()
        self._today = today or (lambda: utcnow().astimezone(ET).date())
        self._cache: dict[str, dict] | None = None  # accession → {version, found, prospectus}

    async def aclose(self) -> None:
        """SEC 客户端是共用的，由 NewsHub 关闭。"""

    async def collect(self, symbols: list[str], start: date, end: date) -> list[Event]:
        symbols = [s for s in symbols if is_us_symbol(s)]
        if not symbols:
            return []
        cik_map = await self.sec._cik_map(symbols)
        out: list[Event] = []
        errors: list[SourceError] = []
        tried = 0
        for sym in symbols:
            if (cik := cik_map.get(sym.upper())) is None:
                log.info("sec_424b：找不到 %s 的 CIK，跳过", sym)
                continue
            tried += 1
            try:
                out += await self._symbol(sym, cik)
            except SourceError as exc:
                errors.append(exc)
                log.warning("sec_424b：读取 %s 的招股书失败：%s", sym, exc)
        if errors and len(errors) == tried:
            raise SourceError(f"[{self.name}] 全部代码都失败：{errors[-1]}", status=errors[-1].status)
        # “解禁安排”的日期是第一次读到那天，一周后就在窗口之外：照样更新（过去的事件静默更新，不会再提醒）
        return sorted((e for e in out if e.kind == "custom" or start <= e.day <= end), key=lambda e: (e.day, e.symbol, e.key))

    async def _symbol(self, sym: str, cik: int) -> list[Event]:
        rows = submission_rows(await self.sec._get_json(SUBMISSIONS_URL.format(cik=cik)))
        today = self._today()
        filing = listing_prospectus(rows, today)
        if filing is None:
            return []
        url = ARCHIVE_URL.format(cik=cik, acc=filing.accession.replace("-", ""), doc=filing.doc)
        found, p = await self._prospectus(sym, filing, url)
        return self.events(sym, p, rows, filing, url, found)

    async def _prospectus(self, sym: str, filing: Row, url: str) -> tuple[date, Prospectus]:
        cache = self._load()
        hit = cache.get(filing.accession)
        if hit and hit.get("version") == PARSER_VERSION:
            try:
                raw = hit["prospectus"]
                return date.fromisoformat(hit["found"]), Prospectus(**{**raw, "batches": [Batch(**b) for b in raw["batches"]]})
            except (KeyError, TypeError, ValueError):
                log.warning("sec_424b：%s 的缓存读不了，重新下载", sym)
        resp = await self.sec._get(url)  # 招股书常有 3–15 MB
        p = await asyncio.to_thread(parse_prospectus, resp.text, filing.filed)  # 正则要跑一两秒：不占着 tsen run 的事件循环
        if p.dated is None and not p.batches and p.fallback_days is None and len(resp.text) < MIN_PROSPECTUS_CHARS:
            raise SourceError(f"[{self.name}] {sym} 的招股书读到的不是招股书（维护页？），下次再试：{url}")
        found = date.fromisoformat(hit["found"]) if hit and hit.get("found") else self._today()
        log.info("sec_424b：%s 的招股书（%s 提交）解析出 %d 批解禁，%d 行认不出", sym, filing.filed, len(p.batches), len(p.unparsed))
        cache[filing.accession] = {"version": PARSER_VERSION, "symbol": sym, "found": found.isoformat(), "prospectus": asdict(p)}
        self._save()
        return found, p

    def events(self, sym: str, p: Prospectus, rows: list[Row], filing: Row, url: str, found: date) -> list[Event]:
        name = self.names.get(sym) or sym
        dated = date.fromisoformat(p.dated) if p.dated else filing.filed - timedelta(days=1)
        base = f"lockup_expiry:{sym}:{filing.accession}"
        common = {"accession": filing.accession, "prospectus_date": dated.isoformat()}
        if not p.batches:
            if p.fallback_days is None:
                return [Event(kind="custom", symbol=sym, day=found, title=f"{name} 解禁安排：招股书里没有解析出来，请打开原文核对",
                              key=f"{base}:plan", source=self.name, url=url, details=common)]
            day = _roll(self.calendar, dated + timedelta(days=p.fallback_days))
            note = "招股书没有列出分批时间，只写了锁定期长度" + ("，并且可能提前解除（例如财报发布后）" if p.fallback_early else "")
            if p.unparsed:
                note = "招股书有分批解禁的表，但一行日期都没认出来；这里只按正文里的锁定期长度推算"
            out = [Event(kind="lockup_expiry", symbol=sym, day=day, title=f"{name} 锁定期到期（{p.fallback_days} 天）",
                         key=f"{base}:p{p.fallback_days}", source=self.name, url=url,
                         details={**common, "rule": f"招股书日期后第 {p.fallback_days} 天", "note": note})]
            if p.unparsed and found <= dated + timedelta(days=365):
                out.append(self._plan(sym, f"共 {len(p.unparsed)} 批，{len(p.unparsed)} 批没解析出日期", p, [], base, url, found, common))
            return out
        releases = Releases(rows, self.earnings.get(sym, []), dated, self._today())
        out: list[Event] = []
        plan: list[str] = []
        pending = 0
        current = False  # 第一次读到时还有没到的批次；老股票的解禁早就走完了，不再发“解禁安排”
        used: Counter[str] = Counter()
        for b in p.batches:
            release = releases.of(b)
            when = resolve(b, dated, release, self.calendar)
            amount, rule = amount_cn(b), rule_cn(b)
            used[b.signature] += 1
            if when is None:
                if not releases.expired(b):
                    pending += 1
                    plan.append(f"{rule}：{amount}")
                continue
            day, hint, sure = when
            current = current or day >= found
            # 有条件的批次日期是准的、放不放要看股价：只标“有条件”，财报日没定的才标“预计”
            firm = sure or resolve(replace(b, conditional=False), dated, release, self.calendar)[2]  # type: ignore[index]
            plan.append(f"{day.isoformat()}{'' if firm else '（预计）'}：{amount}" + ("（有条件）" if b.conditional else ""))
            n = used[b.signature]
            out.append(Event(
                kind="lockup_expiry", symbol=sym, day=day, title=f"{name} 解禁{'（有条件）' if b.conditional else ''}：{amount}",
                key=f"{base}:{b.signature}" + (f"#{n}" if n > 1 else ""), time_hint=hint, confirmed=sure, source=self.name, url=url,
                details={**common, "shares": b.shares, "rule": rule, "conditional": b.conditional, "original": b.text}))
        if not (current or pending or (p.unparsed and found <= dated + timedelta(days=365))):
            return out
        bits = [f"共 {len(p.batches) + len(p.unparsed)} 批"]
        if pending:
            bits.append(f"{pending} 批要等财报日确定")
        if p.unparsed:
            bits.append(f"{len(p.unparsed)} 批没解析出日期")
        out.append(self._plan(sym, "，".join(bits), p, plan, base, url, found, common))
        return out

    def _plan(self, sym: str, summary: str, p: Prospectus, plan: list[str], base: str, url: str, found: date, common: dict) -> Event:
        return Event(kind="custom", symbol=sym, day=found, title=f"{self.names.get(sym) or sym} 解禁安排：{summary}", key=f"{base}:plan",
                     confirmed=True, source=self.name, url=url,
                     details={**common, "schedule": plan + [f"没解析出日期：{t}" for t in p.unparsed]})

    # 缓存文件：招股书不会再变，解析一次就够
    def _load(self) -> dict[str, dict]:
        if self._cache is None:
            self._cache = {}
            if self.path is not None and self.path.exists():
                try:
                    data = json.loads(self.path.read_text(encoding="utf-8"))
                    self._cache = {str(k): v for k, v in data.items() if isinstance(v, dict)}
                except (OSError, ValueError, AttributeError) as exc:
                    log.warning("招股书解析缓存读不了（%s），当作没有：%s", self.path, exc)
        return self._cache

    def _save(self) -> None:
        if self.path is None or self.read_only:
            return
        tmp = ""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".sec_lockups.", suffix=".tmp", dir=self.path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._cache, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError as exc:  # 写不了只是下次重新下载
            log.warning("招股书解析缓存写不了（%s）：%s", self.path, exc)
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)
