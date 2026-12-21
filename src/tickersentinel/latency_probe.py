"""行情延迟探针（tsen probe）：同时盯几路行情一段时间，量“成交发生 → 我们拿到”隔了多久。开发 / 核实用，不进常驻运行。

为什么要它：异动检测现在每分钟轮询 Yahoo 的 1 分钟线。正式库里“K 线起点 → 检出”多在 30–60 秒（2026-12-06 统计），
但这里面混着轮询间隔，量不出 Yahoo 报价本身晚多少；要判断能不能做买卖信号、值不值得换推流，得在开盘时直接对照成交时间戳。

各路（leg）和延迟的算法（lag = 收到时刻 − 成交 / K 线时刻，秒）：
- yahoo_rest：tsen 现在的取数方式（Yahoo chart 接口的 1 分钟线），每 --every 秒取一次。
  延迟按元数据的 regularMarketTime（最后一笔正规时段成交，秒级）算——只在美股盘中有意义（盘前盘后它停在收盘），
  所以只在盘中段记。
- yahoo_bar：同一次请求里最后一根 K 线的起点。lag < 60 表示正在形成的那一分钟已经能看到；盘前盘后也照记。
- yahoo_ws：Yahoo 的推流（wss://streamer.finance.yahoo.com，协议和解码用 yfinance.live），按消息里的 time。
- alpaca_rest：Alpaca 免费账户的 IEX 最新成交（/v2/stocks/trades/latest），成交时间戳到纳秒。
- alpaca_ws：Alpaca IEX 推流的逐笔成交。免费账户同时只能开一条推流连接（tsen run 不用推流，不冲突）。
- naver_quote（首尔代码）：报价接口的 localTradedAt；顺带记 marketStatus / overMarketStatus 的原始取值（NXT 盘前、KRX 正规时段的待核实，TODO.md）。
- naver_bar（首尔代码）：Naver 分钟线每根 K 线最后一次变化在这一分钟结束后多久（“定稿”要多久），以及第一次出现的时刻。
  取哪个市场跟着报价的时段走（parse_quotes）：正规时段 KRX、盘前盘后 NXT，和 tsen run 一致。

时钟：延迟按本机时钟算，开始时用 sntp 查一次和 time.apple.com 的偏差（macOS 自带；查不到就只提示）。偏差有几百毫秒时，
秒级以下的结论不可信。

输出：每条样本一行写进 CSV（data/latency_probe/<开始时刻>.csv），结束时打印汇总并另存一份 .txt。
"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import re
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable

from tickersentinel.market_calendar import MarketCalendar
from tickersentinel.timeutil import ET, UTC, utcnow

log = logging.getLogger(__name__)

YAHOO_WS_URL = "wss://streamer.finance.yahoo.com/?version=2"
ALPACA_WS_URL = "wss://stream.data.alpaca.markets/v2/iex"
ALPACA_LATEST_URL = "https://data.alpaca.markets/v2/stocks/trades/latest"
YAHOO_HEARTBEAT = 15.0  # Yahoo 推流要隔一阵重发一次订阅，否则不再推（yfinance.live 也是 15 秒）
RECONNECT_DELAY = 3.0
REST_TIMEOUT = 20.0  # 一轮轮询里单路最多等这么久
NAVER_BAR_WINDOW = timedelta(minutes=6)  # 每轮取最近几分钟的 Naver K 线，看它们还变不变
PRE_OPEN, POST_CLOSE = time(4, 0), time(20, 0)  # 美股盘前开始、盘后结束（美东），和 detect/clock.py 一致
LEGS = ("yahoo_rest", "yahoo_bar", "yahoo_ws", "alpaca_rest", "alpaca_ws", "naver_quote", "naver_bar")


@dataclass
class Sample:
    recv: datetime  # 收到的时刻（UTC）
    leg: str
    symbol: str
    event: datetime | None  # 成交 / K 线起点（UTC）
    price: float | None = None
    segment: str = ""
    note: str = ""

    @property
    def lag(self) -> float | None:
        return None if self.event is None else (self.recv - self.event).total_seconds()

    def row(self) -> list[Any]:
        lag = self.lag
        return [_iso(self.recv), self.leg, self.symbol, _iso(self.event) if self.event else "",
                "" if lag is None else f"{lag:.3f}", "" if self.price is None else f"{self.price:g}", self.segment, self.note]


CSV_HEADER = ["recv_utc", "leg", "symbol", "event_utc", "lag_s", "price", "segment", "note"]


def _iso(ts: datetime) -> str:
    return ts.astimezone(UTC).isoformat(timespec="milliseconds")


# ───────────────────────── 解析（纯函数，离线测试） ─────────────────────────

_FRAC = re.compile(r"\.(\d+)")


def parse_rfc3339(s: str) -> datetime:
    """Alpaca 的时间戳（RFC 3339，小数秒最多 9 位、Z 结尾）→ UTC datetime（截到微秒）。"""
    s = s.strip().replace("Z", "+00:00")
    s = _FRAC.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), s, count=1)
    ts = datetime.fromisoformat(s)
    return ts.astimezone(UTC) if ts.tzinfo else ts.replace(tzinfo=UTC)


def epoch_to_utc(x: Any) -> datetime | None:
    """秒 / 毫秒 / 微秒的 Unix 时间（数字或字符串，按量级判断）→ UTC datetime。
    yfinance 1.7 的 history_metadata 已经把 regularMarketTime 换成带时区的 pandas Timestamp（datetime 的子类），也认。"""
    try:
        v = x.timestamp() if isinstance(x, datetime) else float(x)
    except (TypeError, ValueError):  # ValueError 也包括 pandas 的 NaT
        return None
    if not v > 0:  # NaN 也不算
        return None
    if v > 1e14:
        v /= 1e6
    elif v > 1e11:
        v /= 1e3
    return datetime.fromtimestamp(v, UTC)


def parse_yahoo_ws(msg: dict) -> tuple[str, datetime, float | None, str] | None:
    """yfinance.live 解码后的一条推流（PricingData 转成的 dict）→ (代码, 成交时刻, 价, 时段编号)。缺字段返回 None。"""
    sym, ts = msg.get("id"), epoch_to_utc(msg.get("time"))
    if not sym or ts is None:
        return None
    price = msg.get("price")
    return str(sym), ts, (float(price) if price is not None else None), str(msg.get("market_hours", ""))


def parse_alpaca_latest(payload: Any) -> dict[str, tuple[datetime, float | None]]:
    """/v2/stocks/trades/latest 的响应 → {代码: (成交时刻, 价)}。"""
    out: dict[str, tuple[datetime, float | None]] = {}
    trades = payload.get("trades") if isinstance(payload, dict) else None
    for sym, t in (trades or {}).items():
        if isinstance(t, dict) and t.get("t"):
            out[sym] = (parse_rfc3339(t["t"]), float(t["p"]) if t.get("p") is not None else None)
    return out


def parse_alpaca_stream(payload: Any) -> tuple[list[tuple[str, datetime, float | None]], list[dict]]:
    """Alpaca 推流的一帧（JSON 数组）→ (成交 [(代码, 时刻, 价)], 控制消息 [success / error / subscription])。"""
    trades, control = [], []
    for m in payload if isinstance(payload, list) else [payload]:
        if not isinstance(m, dict):
            continue
        if m.get("T") == "t" and m.get("S") and m.get("t"):
            trades.append((m["S"], parse_rfc3339(m["t"]), float(m["p"]) if m.get("p") is not None else None))
        elif m.get("T") in ("success", "error", "subscription"):
            control.append(m)
    return trades, control


def us_segment(t: datetime, cal: MarketCalendar) -> str:
    """t 落在美股哪一段：pre / regular / post（按 XNYS 日历，含提前收盘），其余 off（夜盘、周末、节假日）。"""
    et = t.astimezone(ET)
    s = cal.session(et.date())
    if s is None:
        return "off"
    if s.open <= t < s.close:
        return "regular"
    if datetime.combine(et.date(), PRE_OPEN, tzinfo=ET) <= t < s.open:
        return "pre"
    if s.close <= t < datetime.combine(et.date(), POST_CLOSE, tzinfo=ET):
        return "post"
    return "off"


def naver_status(raw: dict) -> tuple[str, str]:
    """Naver 报价里一只股票的 (marketStatus, overMarketStatus/tradingSessionType) 原始取值。"""
    over = raw.get("overMarketPriceInfo") if isinstance(raw.get("overMarketPriceInfo"), dict) else {}
    return str(raw.get("marketStatus", "")), f"{over.get('overMarketStatus', '')}/{over.get('tradingSessionType', '')}"


@dataclass
class BarTracker:
    """跟踪每根 K 线在多次轮询里的变化：第一次出现的时刻、最后一次变化的时刻（定稿）、最后一次看到的时刻。"""

    seen: dict[tuple[str, datetime], dict] = field(default_factory=dict)

    def update(self, symbol: str, bars: list[tuple[datetime, float, float | None]], recv: datetime) -> None:
        """bars：[(K 线起点 UTC, 收盘, 成交量)]，一次轮询取到的最近几根。"""
        for start, close, vol in bars:
            st = self.seen.setdefault((symbol, start), {"first": recv, "changed": recv, "value": (close, vol)})
            if (close, vol) != st["value"]:
                st["value"], st["changed"] = (close, vol), recv
            st["last"] = recv

    def stats(self) -> dict[str, list[float]]:
        """first_s：第一次看到时距 K 线起点几秒（< 60 = 正在形成就能看到）；
        final_s：最后一次变化距这一分钟结束几秒，只算之后又看到过、确实没再变的 K 线（负数 = 这一分钟没走完就不再变了）。"""
        first = [(st["first"] - start).total_seconds() for (_, start), st in self.seen.items()]
        final = [(st["changed"] - start - timedelta(minutes=1)).total_seconds()
                 for (_, start), st in self.seen.items() if st["last"] > st["changed"]]
        return {"first_s": first, "final_s": final}


def _q(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    if not xs:
        return float("nan")
    k = (len(xs) - 1) * p
    lo = int(k)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def fmt_secs(v: float) -> str:
    """延迟的显示：10 分钟以内按秒（两位小数），再长按分钟 / 小时（休市时的“延迟”是距最后一笔成交多久）。"""
    if abs(v) < 600:
        return f"{v:.2f}"
    if abs(v) < 6 * 3600:
        return f"{v / 60:.1f}m"
    return f"{v / 3600:.1f}h"


def summarize(samples: list[Sample], errors: dict[str, list[str]] | None = None,
              tracker: BarTracker | None = None, statuses: dict[str, int] | None = None,
              clock_note: str = "", connections: dict[str, list[str]] | None = None) -> str:
    """汇总成一张表：每一路 × 时段的样本数、延迟的中位数 / p90 / 最大（秒）。"""
    groups: dict[tuple[str, str], list[float]] = defaultdict(list)
    syms: dict[tuple[str, str], set[str]] = defaultdict(set)
    for s in samples:
        if s.lag is None:
            continue
        key = (s.leg, s.segment or "-")
        groups[key].append(s.lag)
        syms[key].add(s.symbol)
    lines = []
    if clock_note:
        lines.append(clock_note)
    lines.append(f"{'路':<12}{'时段':<9}{'代码数':>6}{'样本':>8}{'最小':>9}{'中位':>9}{'p90':>9}{'最大':>9}"
                 "  （秒；m = 分钟、h = 小时）")
    order = {leg: i for i, leg in enumerate(LEGS)}
    for (leg, seg), lags in sorted(groups.items(), key=lambda kv: (order.get(kv[0][0], 99), kv[0][1])):
        stats = (min(lags), statistics.median(lags), _q(lags, 0.9), max(lags))
        lines.append(f"{leg:<12}{seg:<9}{len(syms[(leg, seg)]):>6}{len(lags):>8}" + "".join(f"{fmt_secs(v):>9}" for v in stats))
    if not groups:
        lines.append("（没有样本）")
    if tracker is not None and tracker.seen:
        st = tracker.stats()
        f, z = st["first_s"], st["final_s"]
        lines.append(f"naver_bar：{len(tracker.seen)} 根 K 线；第一次看到距起点 中位 {statistics.median(f):.1f} 秒"
                     f"（{sum(x < 60 for x in f)} 根在这一分钟还没走完时就出现）"
                     + (f"；最后一次变化距这一分钟结束 中位 {statistics.median(z):.1f} 秒、p90 {_q(z, 0.9):.1f}、最大 {max(z):.1f}"
                        if z else "；还没有看到定稿的 K 线"))
    if statuses:
        lines.append("naver 报价状态（marketStatus | overMarketStatus/tradingSessionType → 次数）："
                     + "；".join(f"{k} → {v}" for k, v in sorted(statuses.items())))
    for leg, events in (connections or {}).items():
        if events:
            lines.append(f"{leg} 连接：" + "；".join(f"{e} × {n}" for e, n in _counts(events)))
    for leg, errs in (errors or {}).items():
        if errs:
            lines.append(f"{leg} 出错 {len(errs)} 次，最后一次：{errs[-1]}")
    return "\n".join(lines)


def _counts(xs: list[str]) -> list[tuple[str, int]]:
    out: dict[str, int] = {}
    for x in xs:
        out[x] = out.get(x, 0) + 1
    return list(out.items())


# ───────────────────────── 运行 ─────────────────────────

async def clock_offset(timeout: float = 6.0) -> tuple[float | None, str]:
    """用 macOS 自带的 sntp 查本机时钟和 time.apple.com 的偏差 → (偏差秒数, 说明)。偏差为正 = 本机慢了，
    收到时刻要加上它。查不到返回 (None, 提示)。"""
    try:
        proc = await asyncio.create_subprocess_exec("sntp", "-t", "3", "time.apple.com",
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except (OSError, asyncio.TimeoutError):
        return None, "本机时钟偏差：没查到（没有 sntp 或超时），延迟按本机时钟算"
    m = re.search(r"([+-]?\d+\.\d+)\s+\+/-\s+(\d+\.\d+)", out.decode(errors="replace"))
    if not m:
        return None, "本机时钟偏差：sntp 输出看不懂，延迟按本机时钟算"
    off = float(m.group(1))
    err = float(m.group(2))
    warn = "；误差较大，秒级以下的结论不可信" if err > 0.2 else ""
    return off, f"本机时钟偏差：{off * 1000:+.0f} ms ± {err * 1000:.0f} ms（对 time.apple.com，收到时刻已按它校正{warn}）"


class LatencyProbe:
    def __init__(self, symbols: list[str], *, every: float, out_dir: Path, alpaca: tuple[str, str] | None,
                 ws: bool = True, naver: bool = True, now: Callable[[], datetime] = utcnow):
        from tickersentinel.config import is_us_symbol
        from tickersentinel.sources.prices_naver_kr import naver_code

        self.symbols = symbols
        self.us = [s for s in symbols if is_us_symbol(s)]
        self.kr = {c: s for s in symbols if (c := naver_code(s))} if naver else {}
        self.every, self.alpaca, self.ws = every, alpaca, ws
        self._clock, self.offset = now, timedelta(0)
        self.cal = MarketCalendar("XNYS")
        self.samples: list[Sample] = []
        self.errors: dict[str, list[str]] = defaultdict(list)
        self.tracker = BarTracker()
        self.statuses: dict[str, int] = defaultdict(int)
        self.connections: dict[str, list[str]] = defaultdict(list)  # 推流：连上 / 认证 / 订阅成功的记录
        self.started = now()
        out_dir.mkdir(parents=True, exist_ok=True)
        self.csv_path = out_dir / f"{self.started.strftime('%Y%m%dT%H%M%SZ')}.csv"
        self._fh = self.csv_path.open("w", newline="", encoding="utf-8")
        self._w = csv.writer(self._fh)
        self._w.writerow(CSV_HEADER)

    def now(self) -> datetime:
        return self._clock() + self.offset

    def add(self, s: Sample) -> None:
        self.samples.append(s)
        self._w.writerow(s.row())

    def error(self, leg: str, exc: BaseException) -> None:
        msg = f"{type(exc).__name__}: {exc}"[:300]
        self.errors[leg].append(msg)
        log.warning("%s：%s", leg, msg)

    def seg(self, symbol: str, t: datetime) -> str:
        return us_segment(t, self.cal) if symbol not in self.kr.values() else "kr"

    # ── 轮询 ──

    def _yahoo_rest_one(self, sym: str) -> None:
        import yfinance as yf

        t = yf.Ticker(sym)
        df = t.history(period="1d", interval="1m", prepost=True, auto_adjust=False)
        recv = self.now()
        meta = t.history_metadata or {}
        seg = self.seg(sym, recv)
        if df is not None and not df.empty:
            start = df.index[-1].to_pydatetime().astimezone(UTC)
            self.add(Sample(recv, "yahoo_bar", sym, start, float(df["Close"].iloc[-1]), seg))
        trade = epoch_to_utc(meta.get("regularMarketTime"))
        if trade is not None and seg in ("regular", "kr"):
            price = meta.get("regularMarketPrice")
            self.add(Sample(recv, "yahoo_rest", sym, trade, float(price) if price is not None else None, seg))

    async def poll_yahoo(self) -> None:
        async def one(sym: str) -> None:
            try:
                await asyncio.wait_for(asyncio.to_thread(self._yahoo_rest_one, sym), REST_TIMEOUT)
            except Exception as exc:  # 探针：任何一路出错都只记下来，不停
                self.error("yahoo_rest", exc)
        await asyncio.gather(*(one(s) for s in self.symbols))

    async def poll_alpaca(self, client) -> None:
        if not self.alpaca or not self.us:
            return
        try:
            r = await client.get(ALPACA_LATEST_URL, params={"symbols": ",".join(self.us), "feed": "iex"},
                                 headers={"APCA-API-KEY-ID": self.alpaca[0], "APCA-API-SECRET-KEY": self.alpaca[1]})
            recv = self.now()
            r.raise_for_status()
            for sym, (ts, price) in parse_alpaca_latest(r.json()).items():
                self.add(Sample(recv, "alpaca_rest", sym, ts, price, self.seg(sym, recv)))
        except Exception as exc:
            self.error("alpaca_rest", exc)

    async def poll_naver(self, naver) -> None:
        if not self.kr:
            return
        from tickersentinel.sources.prices_naver_kr import QUOTE_URL, parse_quotes

        try:
            payload = await naver._get(QUOTE_URL.format(codes=",".join(self.kr)))
            recv = self.now()
            raws = {str(d.get("itemCode") or d.get("symbolCode") or ""): d for d in payload.get("datas") or []
                    if isinstance(d, dict)}
            quotes = parse_quotes(payload, self.kr, regular=naver.in_regular(recv))
        except Exception as exc:
            self.error("naver_quote", exc)
            return
        for code, sym in self.kr.items():
            raw = raws.get(code, {})
            status = naver_status(raw)
            self.statuses[" | ".join(status)] += 1
            q = quotes.get(sym)
            if q is not None:
                self.add(Sample(recv, "naver_quote", sym, q.ts, q.price, q.session or "", note=" | ".join(status)))
            venue = {"regular": "KRX", "pre": "NXT", "post": "NXT"}.get((q.session or "") if q is not None else "")
            if venue is None:
                continue
            try:
                df, _ = await naver.minutes(code, venue, recv - NAVER_BAR_WINDOW, recv)
                got = self.now()
            except Exception as exc:
                self.error("naver_bar", exc)
                continue
            bars = [(ts.to_pydatetime(), float(r.close), None if r.volume != r.volume else float(r.volume))
                    for ts, r in df.iterrows()]
            self.tracker.update(sym, bars, got)
            if bars:
                self.add(Sample(got, "naver_bar", sym, bars[-1][0], bars[-1][1], venue.lower()))

    async def poll_loop(self, deadline: datetime) -> None:
        import httpx

        from tickersentinel.sources.prices_naver_kr import NaverKrPriceSource

        naver = NaverKrPriceSource() if self.kr else None
        async with httpx.AsyncClient(timeout=REST_TIMEOUT, follow_redirects=False) as client:
            try:
                while self.now() < deadline:
                    t0 = asyncio.get_running_loop().time()
                    await asyncio.gather(self.poll_yahoo(), self.poll_alpaca(client), self.poll_naver(naver))
                    self._fh.flush()
                    left = (deadline - self.now()).total_seconds()
                    await asyncio.sleep(max(0.0, min(self.every - (asyncio.get_running_loop().time() - t0), left)))
            finally:
                if naver is not None:
                    await naver.aclose()

    # ── 推流 ──

    async def yahoo_ws(self, deadline: datetime) -> None:
        from websockets.asyncio.client import connect
        from yfinance.live import BaseWebSocket

        decoder = BaseWebSocket(verbose=False)
        sub = json.dumps({"subscribe": self.symbols})
        while self.now() < deadline:
            try:
                async with connect(YAHOO_WS_URL, open_timeout=15) as ws:
                    await ws.send(sub)
                    self.connections["yahoo_ws"].append("已连接并订阅")
                    next_beat = self.now() + timedelta(seconds=YAHOO_HEARTBEAT)
                    while self.now() < deadline:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=min(YAHOO_HEARTBEAT, max(0.1, (deadline - self.now()).total_seconds())))
                        except asyncio.TimeoutError:
                            raw = None
                        recv = self.now()
                        if raw is not None:
                            msg = decoder._decode_message(json.loads(raw).get("message", ""))
                            if (p := parse_yahoo_ws(msg)) is not None:
                                sym, ts, price, mh = p
                                self.add(Sample(recv, "yahoo_ws", sym, ts, price, self.seg(sym, recv), note=f"market_hours={mh}"))
                        if recv >= next_beat:
                            await ws.send(sub)
                            next_beat = recv + timedelta(seconds=YAHOO_HEARTBEAT)
            except Exception as exc:  # 断线重连
                self.error("yahoo_ws", exc)
                await asyncio.sleep(RECONNECT_DELAY)

    async def alpaca_ws(self, deadline: datetime) -> None:
        if not self.alpaca or not self.us:
            return
        from websockets.asyncio.client import connect

        while self.now() < deadline:
            try:
                async with connect(ALPACA_WS_URL, open_timeout=15) as ws:
                    await ws.send(json.dumps({"action": "auth", "key": self.alpaca[0], "secret": self.alpaca[1]}))
                    await ws.send(json.dumps({"action": "subscribe", "trades": self.us}))
                    while self.now() < deadline:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=max(0.1, min(30.0, (deadline - self.now()).total_seconds())))
                        except asyncio.TimeoutError:
                            continue
                        recv = self.now()
                        trades, control = parse_alpaca_stream(json.loads(raw))
                        for m in control:
                            if m.get("T") == "success":
                                self.connections["alpaca_ws"].append(str(m.get("msg")))
                            elif m.get("T") == "subscription":
                                self.connections["alpaca_ws"].append(f"已订阅 {len(m.get('trades') or [])} 只的成交")
                            if m.get("T") == "error":
                                raise RuntimeError(f"Alpaca 推流报错 {m.get('code')}: {m.get('msg')}")
                        for sym, ts, price in trades:
                            self.add(Sample(recv, "alpaca_ws", sym, ts, price, self.seg(sym, recv)))
            except Exception as exc:  # 断线重连（406 连接数超限、401 认证失败也会一直重试到结束，汇总里能看到）
                self.error("alpaca_ws", exc)
                await asyncio.sleep(RECONNECT_DELAY * 3)

    async def run(self, minutes: float) -> str:
        off, clock = await clock_offset()
        if off is not None:
            self.offset = timedelta(seconds=off)
        deadline = self.now() + timedelta(minutes=minutes)
        tasks = [self.poll_loop(deadline)]
        if self.ws:
            tasks += [self.yahoo_ws(deadline), self.alpaca_ws(deadline)]
        try:
            await asyncio.gather(*tasks)
        finally:
            self._fh.close()
        report = summarize(self.samples, self.errors, self.tracker, self.statuses, clock_note=clock,
                           connections=self.connections)
        self.csv_path.with_suffix(".txt").write_text(report + "\n", encoding="utf-8")
        return report
