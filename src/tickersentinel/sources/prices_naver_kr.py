"""韩国股票（.KS / .KQ）的实时分钟线与报价：Naver 证券（네이버페이 증권）的匿名接口。非官方接口，默认不启用
（settings.yaml 的 sources.prices.korea: naver 才用；不写 = yfinance，和以前一样）。

为什么要它（2026-11-07 调研）：yfinance 的 000660.KS 标明延迟 20 分钟，而且 Yahoo 记的 KRX 收盘还是旧的 15:00——
1 分钟线每天止于 14:59，缺 15:00–15:19 的连续竞价和 15:20–15:30 的收盘集合竞价（只有一根贴着 15:00、成交量 0、价格 = 官方收盘的假 K 线），
也没有 NXT（넥스트레이드）的盘前（08:00–08:50）、盘后（15:40–20:00）。Naver 的 front-api 分 KRX / NXT 两个市场给 1 分钟 OHLCV，
字段 delayTime = 0（网页 7 秒轮询）；分钟线只保留约 6 个交易日，所以本地分钟线库要靠采集积累（jobs/collect.py）。

接口（GET、JSON、不要登录；参数名查自前端）：
- 分钟线 BARS_URL?chartInfoType=item&reutersCode=000660&timeFrame=minute&exchangeType=KRX|NXT&startDateTime=...&endDateTime=...
  （KST，%Y%m%d%H%M%S）。必须带 /marketInfo：不带的版本忽略 exchangeType。priceInfos 每根：localDateTime（分钟起点，KST）、
  openPrice / highPrice / lowPrice / currentPrice（= 收盘）、accumulatedTradingVolume（名字叫累计，实际是这一分钟的量：
  11-06 逐分钟加总 = 当日 KRX 总量）。
- 报价 QUOTE_URL（逗号分隔多只）：closePriceRaw = KRX 最新价（收盘后是 KRX 盘后最后价，不是官方收盘！）、
  compareToPreviousClosePriceRaw（昨收 = 两者相减）、overMarketPriceInfo = NXT 盘前 / 盘后。
  **marketStatus 不能用来判断正规时段**：KRX 自己的盘后市场开着时它也是 OPEN（2026-12-18 实测 16:01–20:00 KST 一直是，20:00:21 才变 CLOSE），
  所以正规时段按交易日历判断（in_regular），和分钟线的切法一致。

拼接（同一段里只用一个市场，决策 18 的原则：成交量口径要和基线一致）：
- KRX 正规时段 [开盘, 收盘]（exchange_calendars 的 XKRX，不写死时间）只用 KRX 的 K 线；收盘集合竞价那根标在 15:30（= 收盘时刻；
  竞价延长时标在 15:32 这样的时刻，收盘后 AUCTION_SLACK 以内的都算），记到正规时段最后一分钟（15:29）——它 15:30 才出结果，
  和“分钟起点”标签下 15:29 那根 15:30 才定稿是一回事；这样盘中段能看到收盘竞价的跳动（15:20–15:29 本来就没有 K 线，集合竞价中）。
- 正规时段以外（prepost=True 时）只用 NXT 的：盘前 08:00–08:49、盘后 15:40–19:59。KRX 自己的盘后（시간외 종가 15:40–16:00、
  2026-09-14 新开的 16:00–20:00 盘后市场）不用：NXT 盘后成交量是它的两倍多，而且 15:40 就开始。
- 不是 XKRX 交易日的 K 线丢掉。日线不提供：Naver / Daum 的日线 close 是晚上 20:00 盘后最后一笔，不是官方收盘价——日线走 yfinance。
每根 K 线带一列 venue（krx / nxt），分钟线采集按它记来源（naver_krx / naver_nxt）。

礼貌：通用 User-Agent、请求串行且间隔 ≥ MIN_GAP、只请求这段时间需要的那个市场（正规时段只取 KRX，盘前盘后只取 NXT）。
robots.txt 是 Disallow: /，所以默认关闭、docs/zh/configuration.md 写明“非官方接口，可能随时失效，可一键切回 yfinance”。
还没实测：NXT 盘前（08:00–08:50）和 KRX 正规时段报价的状态取值（TODO.md「待核实」）。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pandas as pd

from tickersentinel.market_calendar import MarketCalendar, Session
from tickersentinel.models import Quote
from tickersentinel.sources.base import NoDataError, PriceSource, SourceError
from tickersentinel.sources.http import get_json, make_client
from tickersentinel.sources.prices_yfinance import Bars
from tickersentinel.timeutil import UTC, utcnow

log = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
BARS_URL = "https://m.stock.naver.com/front-api/chart/domesticPriceByTime/marketInfo"
QUOTE_URL = "https://polling.finance.naver.com/api/realtime/domestic/stock/{codes}"
UA = "Mozilla/5.0 (compatible; tickersentinel/0.1)"
MIN_GAP = 0.2  # 两次请求至少隔这么久（网页自己 7 秒轮询一次；我们每分钟每只 1–2 次）
NXT_OPEN = (8, 0)  # NXT 盘前开始（KST）
NXT_CLOSE = (20, 0)  # NXT 盘后结束（KST）
COLS = ["open", "high", "low", "close", "volume"]
# 收盘集合竞价的结果最晚在收盘后这么久以内：平时标在 15:30，收盘竞价触发波动缓和机制（VI）时延长 2 分钟（2026-11-30 两只都标在
# 15:32），再加随机结束最多 30 秒；15:40 起是 KRX 自己的盘后（시간외），所以窗口不超过 10 分钟
AUCTION_SLACK = timedelta(minutes=10)
NAVER_BUDGET = 30.0  # 盯盘路径上一次 Naver 调用（几个代码 × 1–2 个市场）最多等这么久（秒）；平时几秒
SKIP_AFTER_FAILURE = 300.0  # Naver 出错 / 挂住后这么久（秒）直接用兜底
_CODE = re.compile(r"^([0-9A-Z]{6})\.(KS|KQ)$")


def naver_code(symbol: str) -> str | None:
    """000660.KS → 000660；不是首尔（.KS / .KQ）的 6 位代码返回 None。"""
    m = _CODE.match(symbol.strip().upper())
    return m.group(1) if m else None


def is_korean(symbol: str) -> bool:
    return naver_code(symbol) is not None


def _kst(ts: datetime) -> str:
    return ts.astimezone(KST).strftime("%Y%m%d%H%M%S")


def _num(x: Any) -> float | None:
    if x is None:
        return None
    if isinstance(x, (int, float)):
        return float(x)
    try:
        return float(str(x).replace(",", "").strip())
    except ValueError:
        return None


def _empty() -> pd.DataFrame:
    return pd.DataFrame({c: pd.Series(dtype=float) for c in COLS}, index=pd.DatetimeIndex([], tz=UTC))


def parse_minutes(payload: Any, *, what: str = "") -> tuple[pd.DataFrame, dict]:
    """分钟线接口的响应 → (DataFrame[index = 分钟起点 UTC；open/high/low/close/volume], result 里的其他字段)。"""
    if not isinstance(payload, dict) or not payload.get("isSuccess") or not isinstance(payload.get("result"), dict):
        msg = payload.get("message") if isinstance(payload, dict) else str(payload)[:200]
        raise SourceError(f"[naver] 分钟线请求失败（{what}）：{msg or '格式不对'}")
    result = payload["result"]
    rows = result.get("priceInfos") or []
    meta = {k: v for k, v in result.items() if k != "priceInfos"}
    if not rows:
        return _empty(), meta
    try:
        idx = pd.to_datetime([r["localDateTime"] for r in rows], format="%Y%m%d%H%M%S").tz_localize(KST).tz_convert(UTC)
        df = pd.DataFrame({
            "open": [_num(r.get("openPrice")) for r in rows],
            "high": [_num(r.get("highPrice")) for r in rows],
            "low": [_num(r.get("lowPrice")) for r in rows],
            "close": [_num(r.get("currentPrice")) for r in rows],
            "volume": [_num(r.get("accumulatedTradingVolume")) for r in rows],
        }, index=idx, dtype=float)
    except (KeyError, TypeError, ValueError) as exc:
        raise SourceError(f"[naver] 分钟线格式变了（{what}）：{type(exc).__name__}: {exc}") from exc
    df.index.name = None
    df = df.dropna(subset=["close"])
    return df[~df.index.duplicated(keep="last")].sort_index(), meta


def nxt_window(s: Session) -> tuple[datetime, datetime]:
    """这个交易日 NXT 开着的整段（08:00–20:00 KST，正规时段特殊时不短于它）。"""
    d = s.day
    lo = datetime(d.year, d.month, d.day, *NXT_OPEN, tzinfo=KST).astimezone(UTC)
    hi = datetime(d.year, d.month, d.day, *NXT_CLOSE, tzinfo=KST).astimezone(UTC)
    return min(lo, s.open), max(hi, s.close)


def splice(krx: pd.DataFrame | None, nxt: pd.DataFrame | None, sessions: list[Session]) -> pd.DataFrame:
    """KRX 正规时段用 KRX 的，其余（盘前盘后）用 NXT 的，拼成一份；加一列 venue。见文件头“拼接”。"""
    parts: list[pd.DataFrame] = []
    for s in sessions:
        if krx is not None and not krx.empty:
            k = krx[(krx.index >= s.open) & (krx.index < s.close + AUCTION_SLACK)][COLS].copy()
            tail = k[k.index >= s.close]
            if len(tail):  # 收盘集合竞价（延长时晚几分钟）：记到正规时段最后一分钟；万一有几根，并成一根
                last = s.close - timedelta(minutes=1)
                auction = pd.Series({"open": tail["open"].iloc[0], "high": tail["high"].max(), "low": tail["low"].min(),
                                     "close": tail["close"].iloc[-1], "volume": tail["volume"].fillna(0).sum()})[COLS]
                k = k[k.index < s.close]
                if last in k.index:  # 正常不会有（15:20–15:29 是集合竞价）；有就并成一根
                    row = k.loc[last]
                    k.loc[last] = [row["open"], max(row["high"], auction["high"]), min(row["low"], auction["low"]),
                                   auction["close"], (row["volume"] or 0) + (auction["volume"] or 0)]
                else:
                    k.loc[pd.Timestamp(last)] = auction.to_numpy()
                k = k.sort_index()
            k["venue"] = "krx"
            parts.append(k)
        if nxt is not None and not nxt.empty:
            lo, hi = nxt_window(s)
            n = nxt[(nxt.index >= lo) & (nxt.index < hi) & ((nxt.index < s.open) | (nxt.index >= s.close))][COLS].copy()
            n["venue"] = "nxt"
            parts.append(n)
    parts = [p for p in parts if len(p)]
    if not parts:
        out = _empty()
        out["venue"] = pd.Series(dtype=object)
        return out
    out = pd.concat(parts).sort_index()
    return out[~out.index.duplicated(keep="first")]


def auction_close(df: pd.DataFrame | None, close: datetime) -> float | None:
    """KRX 收盘集合竞价的成交价（= 官方收盘）：splice 把它记在收盘前一分钟、venue = krx（15:20–15:29 是集合竞价，
    平时没有别的 K 线）。没有 venue 列（yfinance 的分钟线）或还没出结果时返回 None。"""
    if df is None or df.empty or "venue" not in df.columns:
        return None
    at = pd.Timestamp(close - timedelta(minutes=1))
    if at not in df.index:
        return None
    row = df.loc[at]
    if row["venue"] != "krx" or pd.isna(row["close"]):
        return None
    return float(row["close"])


def _parse_ts(x: Any) -> datetime | None:
    if not x:
        return None
    try:
        ts = datetime.fromisoformat(str(x))
    except ValueError:
        return None
    return ts.astimezone(UTC) if ts.tzinfo else ts.replace(tzinfo=KST).astimezone(UTC)


def _raw(d: dict, key: str) -> float | None:
    return _num(d.get(f"{key}Raw") if d.get(f"{key}Raw") is not None else d.get(key))


def parse_quotes(payload: Any, symbols: dict[str, str], *, regular: bool) -> dict[str, Quote]:
    """报价接口的响应 → {代码: Quote}。symbols：Naver 代码 → 我们的代码（000660 → 000660.KS）。
    regular：取到响应时是不是 KRX 正规时段（NaverKrPriceSource.in_regular）。响应里的 marketStatus 分不出来：KRX 盘后市场开着也是 OPEN。

    price：KRX 正规时段开着用 KRX 最新价；NXT 盘前 / 盘后开着时用 NXT 的价（和分钟线的拼接同一口径）；其余（包括只有 KRX 盘后
    市场开着、这只股票不在 NXT 交易的）记 session="closed"
    （这时 closePriceRaw 是 KRX 盘后最后一笔，不是官方收盘：KoreaPriceSource 会换成 yfinance 日线的官方收盘）。
    prev_close：closePriceRaw − compareToPreviousClosePriceRaw（= 前一交易日 15:30 的官方收盘）；NXT 盘前 / 盘后开着时
    用 overPrice − overMarketPriceInfo.compareToPreviousClosePrice。"""
    if not isinstance(payload, dict) or not isinstance(payload.get("datas"), list):
        raise SourceError(f"[naver] 报价格式不对：{str(payload)[:200]}")
    out: dict[str, Quote] = {}
    for d in payload["datas"]:
        if not isinstance(d, dict):
            continue
        sym = symbols.get(str(d.get("itemCode") or d.get("symbolCode") or ""))
        krx, diff = _raw(d, "closePrice"), _raw(d, "compareToPreviousClosePrice")
        if sym is None or krx is None:
            continue
        prev = krx - diff if diff is not None else None
        ts = _parse_ts(d.get("localTradedAt"))
        over = d.get("overMarketPriceInfo") if isinstance(d.get("overMarketPriceInfo"), dict) else {}
        if regular and str(d.get("marketStatus", "")).upper() == "OPEN":
            out[sym] = Quote(sym, krx, prev, ts=ts, session="regular")
        elif over and str(over.get("overMarketStatus", "")).upper() == "OPEN" and _num(over.get("overPrice")) is not None:
            kind = str(over.get("tradingSessionType", "")).upper()
            price = _num(over.get("overPrice"))
            # NXT 自己的“较昨收”（审查 prices-8）：盘前 08:00–08:50 KRX 还没开，closePrice / compareToPreviousClosePrice 多半
            # 还是昨天的（昨收 − 前天收盘），按它们减出来的是前两个交易日的收盘；overMarketPriceInfo 的涨跌是对着 NXT 的参照价
            # （前一交易日 KRX 官方收盘）算的。盘后两者一致（夹具里都是 −88,000）。缺了退回原来的算法（盘前的实际取值待开盘日核实）
            odiff = _raw(over, "compareToPreviousClosePrice")
            if odiff is not None:
                prev = price - odiff
            out[sym] = Quote(sym, price, prev, ts=_parse_ts(over.get("localTradedAt")) or ts,
                             session="pre" if kind.startswith("PRE") else "post")
        else:
            out[sym] = Quote(sym, krx, prev, ts=ts, session="closed", day=ts.astimezone(KST).date() if ts else None)
    return out


class NaverKrPriceSource(PriceSource):
    """首尔股票的 1 分钟线（KRX 正规时段 + NXT 盘前盘后）和最新价。日线不提供（抛 SourceError，日线走 yfinance）。"""

    name = "naver"

    def __init__(self, timeout: float = 12.0, client: httpx.AsyncClient | None = None,
                 calendar: MarketCalendar | None = None):
        self._client = client or make_client(timeout, headers={"User-Agent": UA})
        self.calendar = calendar or MarketCalendar("XKRX")
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def _get(self, url: str, params: dict | None = None) -> Any:
        async with self._lock:  # 串行、留间隔
            wait = MIN_GAP - (time.monotonic() - self._last)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                return await get_json(self._client, url, params=params, retries=1, source=self.name)
            finally:
                self._last = time.monotonic()

    async def minutes(self, code: str, venue: str, start: datetime, end: datetime) -> tuple[pd.DataFrame, dict]:
        """一个市场（KRX / NXT）[start, end] 的 1 分钟线。"""
        payload = await self._get(BARS_URL, {"chartInfoType": "item", "reutersCode": code, "timeFrame": "minute",
                                             "exchangeType": venue, "startDateTime": _kst(start), "endDateTime": _kst(end)})
        return parse_minutes(payload, what=f"{code} {venue}")

    def sessions(self, start: datetime, end: datetime) -> list[Session]:
        """和 [start, end) 有重叠（按 NXT 的 08:00–20:00 算）的 XKRX 交易日。"""
        d0 = start.astimezone(KST).date() - timedelta(days=1)
        d1 = end.astimezone(KST).date()
        try:
            got = self.calendar.sessions_between(d0, d1)
        except Exception:  # 超出 exchange_calendars 的范围
            return []
        return [s for s in got if nxt_window(s)[0] < end and nxt_window(s)[1] > start]

    def in_regular(self, now: datetime) -> bool:
        """now 在不在 KRX 正规时段。收盘后 AUCTION_SLACK 以内也算：收盘竞价刚出结果（VI 延长时晚两分钟），NXT 盘后 15:40 才开始。"""
        return any(s.open <= now < s.close + AUCTION_SLACK for s in self.sessions(now, now + timedelta(minutes=1)))

    @staticmethod
    def needs(sessions: list[Session], start: datetime, end: datetime, prepost: bool) -> tuple[bool, bool]:
        """[start, end) 要不要取 KRX（和正规时段有重叠）、NXT（prepost 且和盘前或盘后有重叠）。"""
        krx = any(s.open < end and s.close > start for s in sessions)  # 盘后段 start = 收盘：不要 KRX（竞价那根挪到收盘前）
        nxt = False
        if prepost:
            for s in sessions:
                lo, hi = nxt_window(s)
                if (start < s.open and end > lo) or (end > s.close and start < hi):
                    nxt = True
        return krx, nxt

    async def intraday_bars(self, symbols, start, end=None, *, prepost: bool = False):
        end = end or (utcnow() + timedelta(minutes=1))
        sessions = self.sessions(start, end)
        want_krx, want_nxt = self.needs(sessions, start, end, prepost)
        # 请求到收盘那一分钟为止的（end = 收盘 + 1 分钟，等竞价结果）：KRX 多取到收盘 + AUCTION_SLACK，竞价延长时那根才取得到
        # （splice 把它挪到收盘前一分钟，下面按 end 截时照样留下）
        krx_end = max([end, *(s.close + AUCTION_SLACK for s in sessions if s.close < end < s.close + AUCTION_SLACK)])
        out = Bars()
        asked = [s for s in symbols if naver_code(s)]
        if not (want_krx or want_nxt):
            raise NoDataError(f"[naver] 这段时间首尔不开市（{', '.join(asked)}）")
        for sym in asked:
            code = naver_code(sym)
            try:
                krx = (await self.minutes(code, "KRX", start, krx_end))[0] if want_krx else None
                nxt = (await self.minutes(code, "NXT", start, end))[0] if want_nxt else None
            except SourceError as exc:
                out.failed[sym] = str(exc)
                continue
            df = splice(krx, nxt, sessions)
            df = df[(df.index >= start) & (df.index < end)]
            if len(df):
                out[sym] = df
        if not out:
            if out.failed:
                first = next(iter(out.failed.values()))
                raise SourceError(f"[naver] 分钟线取数失败（{len(out.failed)}/{len(asked)} 个代码）：{first[:200]}")
            raise NoDataError(f"[naver] 分钟线没有返回任何数据（{', '.join(asked)}）：休市，或超出 Naver 保留的约 6 个交易日")
        return out

    async def daily_bars(self, symbols, lookback_days):
        raise SourceError("[naver] 不提供日线（Naver 的日线收盘是 20:00 盘后价，不是官方收盘），日线用 yfinance")

    async def latest_quotes(self, symbols) -> dict[str, Quote]:
        codes = {c: s for s in symbols if (c := naver_code(s))}
        if not codes:
            return {}
        payload = await self._get(QUOTE_URL.format(codes=",".join(codes)))
        return parse_quotes(payload, codes, regular=self.in_regular(utcnow()))

    async def aclose(self) -> None:
        await self._client.aclose()


def first_day(df: pd.DataFrame | None) -> date | None:
    """这份分钟线最早一根所在的首尔日期。"""
    if df is None or df.empty:
        return None
    return df.index[0].astimezone(KST).date()


def day_start(d: date) -> datetime:
    """首尔日期 d 的 00:00（UTC）。"""
    return datetime(d.year, d.month, d.day, tzinfo=KST).astimezone(UTC)


async def with_older_history(primary: dict[str, pd.DataFrame], history: PriceSource, start: datetime, *,
                             prepost: bool) -> dict[str, pd.DataFrame]:
    """Naver 只保留约 6 个交易日：起点早于某个代码 Naver 最早那一天时，更早的那几天（按首尔日期整天切开）用 history 补上。
    一个首尔日期里的盘前、盘中、盘后都来自同一个来源，所以每一段仍然只有一个来源。返回 {代码: 补上的更早部分}。"""
    older = {s: day_start(d) for s, df in primary.items() if (d := first_day(df)) is not None and day_start(d) > start}
    if not older:
        return {}
    try:
        extra = await history.intraday_bars(list(older), start, max(older.values()), prepost=prepost)
    except SourceError as exc:
        log.debug("用 %s 补首尔更早的分钟线失败：%s", history.name, exc)
        return {}
    out = {}
    for s, cut in older.items():
        old = extra.get(s)
        if old is not None and not old.empty and len(old := old[old.index < cut]):
            out[s] = old
    return out


class KoreaPriceSource(PriceSource):
    """首尔股票：分钟线 / 报价以 Naver 为主、yfinance 兜底；日线（官方收盘）一律 yfinance。

    - Naver 整体失败、或某个代码一根都没有 → 这个代码这次请求整段改用 yfinance（不逐分钟混用：成交量口径、延迟都不同）；
    - 请求的起点早于 Naver 最早那一天时，更早的那几天用 yfinance 补（with_older_history；回放、基线估计用得上）；
    - 报价：Naver 的“已收盘”报价（closePriceRaw 是 KRX 盘后最后一笔、不是官方收盘）和没取到的，换成 yfinance 的（日线官方收盘）。
    兜底只在状态变化时打警告（每分钟检测，不能每分钟刷屏）。

    熔断（盯盘路径）：Naver 整次请求出错或超过 NAVER_BUDGET 秒没返回（挂住）后，SKIP_AFTER_FAILURE 内直接用兜底，
    不再先等 Naver（每个请求 12 秒超时 + 重试、按代码串行，挂住时一轮检测会拖到一两分钟）。分钟线采集直接用 Naver 源，不经过这里。"""

    def __init__(self, naver: PriceSource, fallback: PriceSource):
        self.naver = naver
        self.fallback = fallback
        self.name = f"{naver.name}（兜底 {fallback.name}）"
        self._degraded = False
        self._skip_until = 0.0  # time.monotonic()：在这之前不试 Naver

    def _skipping(self) -> bool:
        return time.monotonic() < self._skip_until

    def _trip(self) -> None:
        self._skip_until = time.monotonic() + SKIP_AFTER_FAILURE

    def children(self) -> list[PriceSource]:
        return [self.naver, self.fallback]

    def _state(self, ok: bool, why: str = "") -> None:
        if not ok and not self._degraded:
            self._degraded = True
            log.warning("首尔行情 %s 取不到，整段改用 %s：%s", self.naver.name, self.fallback.name, why[:300])
        elif ok and self._degraded:
            self._degraded = False
            log.info("首尔行情 %s 已恢复", self.naver.name)

    async def intraday_bars(self, symbols, start, end=None, *, prepost: bool = False):
        symbols = list(symbols)
        error: Exception | None = None
        skipped = self._skipping()
        if skipped:  # 刚失败过：这几分钟直接用兜底
            got = Bars()
        else:
            try:
                got = await asyncio.wait_for(self.naver.intraday_bars(symbols, start, end, prepost=prepost), NAVER_BUDGET)
            except NoDataError:
                got = Bars()
            except (SourceError, TimeoutError) as exc:
                got = Bars()
                error = exc if isinstance(exc, SourceError) else SourceError(f"[naver] {NAVER_BUDGET:.0f} 秒没有返回")
                self._trip()
        failed = dict(getattr(got, "failed", None) or {})
        out = Bars({s: df for s, df in got.items() if df is not None and not df.empty})
        if not skipped:
            self._state(error is None and not failed, str(error or failed))
        for s, old in (await with_older_history(out, self.fallback, start, prepost=prepost)).items():
            out[s] = pd.concat([old, out[s]]).sort_index()
        missing = [s for s in symbols if s not in out]
        if missing:
            try:
                extra = await self.fallback.intraday_bars(missing, start, end, prepost=prepost)
            except NoDataError:
                extra = {}
            except SourceError as exc:
                if not out:
                    raise SourceError(f"首尔行情 {self.naver.name} 与 {self.fallback.name} 都没取到：{error or ''} {exc}") from exc
                extra = Bars(failed={s: f"{type(exc).__name__}: {exc}" for s in missing})  # 兜底整体失败：缺的都算取数失败
            out.update({s: df for s, df in extra.items() if df is not None and not df.empty})
            out.failed.update(getattr(extra, "failed", None) or {})
        # Naver 报了取数失败（整体失败、熔断中没试的算全部）、兜底又没补上的代码也记进 failed：篮子缺成分、降级判断要看到（审查 detect-1）
        why = f"{type(error).__name__}: {error}" if error is not None else "Naver 熔断中，没有试"
        naver_failed = {s: why for s in symbols} if (error is not None or skipped) else failed
        for s, reason in naver_failed.items():
            if s in symbols and s not in out:
                out.failed.setdefault(s, reason)
        if not out:
            if error is not None:
                raise SourceError(f"首尔行情 {self.naver.name} 失败：{error}")
            raise NoDataError(f"首尔行情没有数据（{', '.join(symbols)}）")
        return out

    async def daily_bars(self, symbols, lookback_days):
        return await self.fallback.daily_bars(symbols, lookback_days)

    async def latest_quotes(self, symbols) -> dict[str, Quote]:
        symbols = list(symbols)
        q: dict[str, Quote] = {}
        if not self._skipping():
            try:
                q = dict(await asyncio.wait_for(self.naver.latest_quotes(symbols), NAVER_BUDGET))
            except (SourceError, TimeoutError) as exc:
                log.info("首尔报价 %s 失败，改用 %s：%s", self.naver.name, self.fallback.name, exc or "超时")
                self._trip()
        redo = [s for s in symbols if s not in q or q[s].session == "closed"]
        if redo:
            try:
                q.update(await self.fallback.latest_quotes(redo))
            except SourceError as exc:
                if not q:
                    raise
                log.info("首尔报价兜底 %s 失败：%s", self.fallback.name, exc)
        return q

    async def aclose(self) -> None:
        await self.naver.aclose()
        await self.fallback.aclose()


__all__ = ["KST", "KoreaPriceSource", "auction_close", "NaverKrPriceSource", "day_start", "first_day", "is_korean", "naver_code",
           "parse_minutes", "parse_quotes", "splice", "with_older_history"]
