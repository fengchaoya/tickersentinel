"""数据导出（tsen export）：给外部研究项目（量化回测、事件研究、模型训练）的只读数据接口。

tsen 只管采集、检测、推送；研究在单独的项目里做（例如 tickersentinel-research），通过这里导出的文件拿数据，
不 import 本包——两边的依赖版本互不牵制。文件格式、列的含义见 docs/data-interface.md（改列要同步改文档和 SCHEMA_VERSION）。

七种数据：
- events：用本地分钟线库重跑检测（和实盘同一套规则、无前视，tests/test_export.py 核对过和直接回放一致），
  每次“会推送的异动”一行，只有当时就知道的特征，不含之后的走势（那是研究项目的事）。默认顺带导出这些事件用到的
  分钟线（bars）和日收盘（daily）。
- bars：分钟线库里的 K 线（1 分钟；设了 bars.keep_minute_days 时，超过它的是 5 分钟），白天、夜盘（hyperliquid）和美股休市时的合约
  （xyz:SP500 这类代码，hyperliquid_perp，决策 27）用 session 列分开（day / night / perp）。
- hourly：这些合约的 1 小时线（bars_1h，全部时段、约 208 天起），研究周末合约和周一跳空用。
- night：美股夜盘的正股成交（night_bars：Alpaca SIP 21:00–04:00、Blue Ocean 20:00–21:00，jobs/night_sip.py），和 bars 里
  Hyperliquid 的夜盘合约分开；附每一晚取没取过、各来源几根（manifest 的 nights）。
- daily：日收盘（实盘行情源：Yahoo + Alpaca 官方收盘），附这一天在该交易所的收盘时刻（close_utc），研究项目不用交易日历。
- alerts / messages：主库里实盘推过的异动（含当时的归因、事后标注 label / notes）和全部推送记录。

只读：分钟线库、主库都用 SQLite 的只读模式打开，不写、不推送、不同步飞书；tsen run 开着也可以导出。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Callable

import pandas as pd

from tickersentinel import __version__, paths
from tickersentinel.barstore import NIGHT_SOURCES, PERP_SOURCES, BarStore  # 夜盘合约、休市时合约的来源（含摊开的 5 分钟线）
from tickersentinel.config import Settings, exchange_of, is_pseudo, is_us_symbol
from tickersentinel.detect.clock import Segment
from tickersentinel.jobs.replay import ReplayResult, run_replay
from tickersentinel.market_calendar import MarketCalendar
from tickersentinel.models import Alert
from tickersentinel.sources.base import PriceSource
from tickersentinel.storage import Storage
from tickersentinel.timeutil import ET, UTC, utcnow

SCHEMA_VERSION = 2  # 2：bars 的 session 多了 perp（美股休市时的合约），新增 hourly（2026-12-23）
WARMUP_SESSIONS = 6  # 库里最早的几天只用来估基线（σ 要前 5 个同类段），不出事件
# 主库能导出的：导出名 → (表, 按哪一列过滤 --since)
MAIN_TABLES = {"alerts": ("alerts", "created_at"), "messages": ("messages", "sent_at"), "briefs": ("briefs", "created_at"),
               "attributions": ("attribution_runs", "created_at")}


# ───────────────────────── 分钟线库当行情源 ─────────────────────────

class StoredPriceSource(PriceSource):
    """把本地分钟线库（barstore.py）包成行情源，让回放（jobs/replay.py）跑库里的全部历史（现取的 Yahoo 1 分钟线只有约 30 天）。

    分钟线：白天的（yfinance / naver_krx / naver_nxt）和夜盘的（hyperliquid）分开给，和实盘一样由 fetch_bars 按 group.night 并起来；
    日线：库里没有，交给 daily（实盘的行情源）。伪代码（篮子）不查：回放会用成分自己算。"""

    name = "store"

    def __init__(self, store: BarStore, daily: PriceSource):
        self.store = store
        self.daily = daily

    async def intraday_bars(self, symbols, start, end=None, *, prepost: bool = False):
        # prepost=False 时库里的盘前盘后 K 线也照给：回放按段（session_frame）切，用不到的时段不会被看到
        syms = [s for s in symbols if not is_pseudo(s)]
        return await asyncio.to_thread(self.store.series, syms, start, end, exclude=(*NIGHT_SOURCES, *PERP_SOURCES))

    async def overnight_bars(self, symbols, start, end=None):
        syms = [s for s in symbols if not is_pseudo(s)]
        return await asyncio.to_thread(self.store.series, syms, start, end, sources=NIGHT_SOURCES)

    async def daily_bars(self, symbols, lookback_days):
        return await self.daily.daily_bars([s for s in symbols if not is_pseudo(s)], lookback_days)

    async def aclose(self) -> None:
        await self.daily.aclose()


# ───────────────────────── 事件 ─────────────────────────

def auto_days(store: BarStore, calendar: MarketCalendar, now: datetime) -> int:
    """库里的数据够回放多少个交易日（扣掉开头估基线用的几天）。"""
    first = store.first_ts()
    if first is None:
        return 0
    n = len(calendar.sessions_between(first.astimezone(calendar.tz).date(), now.astimezone(calendar.tz).date()))
    return max(0, n - WARMUP_SESSIONS)


def _iso(t: datetime | None) -> str | None:
    return None if t is None else t.astimezone(UTC).isoformat()


def event_features(seg: Segment, a: Alert, settings: Settings) -> dict:
    """一次异动在检测那一刻就知道的特征（一行）。列的含义见 docs/data-interface.md。"""
    u = settings.universe
    tr = a.headline
    sector_share = None
    if a.beta is not None and a.benchmark_move_pct is not None and a.move_pct:
        sector_share = abs(a.beta * a.benchmark_move_pct) / abs(a.move_pct)
    return {
        "symbol": a.symbol, "name": u.display(a.symbol),
        "symbol_members": ";".join(u.basket_members(a.symbol)) if is_pseudo(a.symbol) else a.symbol,
        "session_day": seg.day.isoformat(), "segment": a.segment, "segment_key": seg.key,
        "segment_open_utc": _iso(seg.open), "segment_close_utc": _iso(seg.close),
        "ts_utc": _iso(a.ts), "rule": tr.rule, "direction": tr.direction,
        "window_minutes": tr.window_minutes, "move_pts": tr.move_pct, "z": tr.z, "level_pct": tr.level_pct,
        "anchor_pct": tr.anchor_pct, "anchor_kind": tr.anchor_kind, "anchor_utc": _iso(tr.anchor_ts), "move_minutes": tr.minutes,
        "triggers": "|".join(f"{t.rule}:{t.direction:+d}:{t.move_pct:.3f}" for t in a.triggers),
        "day_change_pct": a.day_change_pct, "price": a.price, "prev_close": a.prev_close,
        "benchmark": a.benchmark,
        "benchmark_members": (";".join(u.basket_members(a.benchmark)) if a.benchmark and is_pseudo(a.benchmark)
                              else (a.benchmark or "")),
        "beta": a.beta, "benchmark_move_pct": a.benchmark_move_pct, "abnormal_move_pct": a.abnormal_move_pct,
        "sector_share": sector_share, "volume_ratio": a.volume_ratio, "escalation": a.is_escalation,
        "min_into_segment": (a.ts - seg.open).total_seconds() / 60, "min_to_close": (seg.close - a.ts).total_seconds() / 60,
    }


async def replay_events(settings: Settings, store: BarStore, daily: PriceSource, *, days: int | None = None,
                        symbols: list[str] | None = None, now: datetime | None = None,
                        progress: Callable[[int, int], None] | None = None) -> tuple[ReplayResult, pd.DataFrame, int]:
    """在分钟线库上重跑检测 → (回放结果, 事件表, 回放了几个交易日)。days 不给时用库里能覆盖的全部。"""
    now = now or utcnow()
    cal = MarketCalendar()
    days = days if days is not None else auto_days(store, cal, now)
    if days <= 0:
        return ReplayResult(sessions=[]), pd.DataFrame(), 0
    rep = await run_replay(settings, cal, StoredPriceSource(store, daily), days, symbols, now=now, progress=progress)
    df = pd.DataFrame([event_features(seg, a, settings) for seg, a in rep.alerts])
    if not df.empty:  # rep.alerts 按时间排好了
        df["nth_today"] = df.groupby(["symbol", "session_day"]).cumcount() + 1
    return rep, df, days


def event_symbols(events: pd.DataFrame) -> list[str]:
    """事件表用到的真实代码（事件本身、篮子成分、基准与其成分），去重保序。研究项目要它们的分钟线和日收盘。"""
    out: list[str] = []
    for col in ("symbol_members", "benchmark_members"):
        if col not in events:
            continue
        for v in events[col].dropna():
            for s in str(v).split(";"):
                if s and s not in out:
                    out.append(s)
    return out


# ───────────────────────── 分钟线、日收盘 ─────────────────────────

def bars_frame(store: BarStore, symbols: list[str], start: datetime, end: datetime | None = None) -> pd.DataFrame:
    """长表：symbol, ts_utc（K 线起点）, open, high, low, close, volume, session（day / night / perp）, source（数据来源）。"""
    parts = []
    for session, kw in (("day", {"exclude": (*NIGHT_SOURCES, *PERP_SOURCES)}), ("night", {"sources": NIGHT_SOURCES}),
                        ("perp", {"sources": PERP_SOURCES})):
        for sym, df in store.series([s for s in symbols if not is_pseudo(s)], start, end, with_source=True, **kw).items():
            if df.empty:
                continue
            x = df.reset_index(names="ts_utc")
            x.insert(0, "symbol", sym)
            x.insert(len(x.columns) - 1, "session", session)  # session 在 source 前面
            parts.append(x)
    if not parts:
        return pd.DataFrame(columns=["symbol", "ts_utc", "open", "high", "low", "close", "volume", "session", "source"])
    out = pd.concat(parts, ignore_index=True).sort_values(["symbol", "ts_utc"], kind="stable")
    out["ts_utc"] = out["ts_utc"].map(lambda t: t.isoformat())
    return out.reset_index(drop=True)


HOURLY_COLUMNS = ["symbol", "ts_utc", "open", "high", "low", "close", "volume", "source"]


def hourly_frame(store: BarStore, symbols: list[str], start: datetime, end: datetime | None = None) -> pd.DataFrame:
    """合约 1 小时线的长表（HOURLY_COLUMNS）：ts_utc = 小时的开始；没有成交的小时没有行。"""
    parts = []
    for sym, df in store.hourly(symbols, start, end, with_source=True).items():
        x = df.reset_index(names="ts_utc")
        x.insert(0, "symbol", sym)
        parts.append(x)
    if not parts:
        return pd.DataFrame(columns=HOURLY_COLUMNS)
    out = pd.concat(parts, ignore_index=True)[HOURLY_COLUMNS].sort_values(["symbol", "ts_utc"], kind="stable")
    out["ts_utc"] = out["ts_utc"].map(lambda t: t.isoformat())
    return out.reset_index(drop=True)


NIGHT_COLUMNS = ["symbol", "session_day", "ts_utc", "open", "high", "low", "close", "volume", "trades", "source"]


def night_frame(store: BarStore, symbols: list[str], start: datetime, end: datetime | None = None) -> pd.DataFrame:
    """夜盘正股的长表（NIGHT_COLUMNS）。session_day = 这一晚属于的交易日（美东 20:00 以后算第二天）。"""
    parts = []
    for sym, df in store.night_series(symbols, start, end).items():
        x = df.reset_index(names="ts_utc")
        x.insert(0, "symbol", sym)
        x.insert(1, "session_day", [(t.tz_convert(ET) + pd.Timedelta(hours=4)).date().isoformat() for t in x["ts_utc"]])
        parts.append(x)
    if not parts:
        return pd.DataFrame(columns=NIGHT_COLUMNS)
    out = pd.concat(parts, ignore_index=True)[NIGHT_COLUMNS].sort_values(["symbol", "ts_utc"], kind="stable")
    out["ts_utc"] = out["ts_utc"].map(lambda t: t.isoformat())
    out["trades"] = out["trades"].astype("Int64")
    return out.reset_index(drop=True)


def night_nights(store: BarStore, symbols: list[str], since: date | None) -> list[dict]:
    """manifest 的 nights：取过的每一晚（含一根都没有的），研究项目据此分清“没成交”和“没取过”。"""
    log = store.night_log(symbols, since)
    return [{"symbol": r.symbol, "session_day": r.day, "rows": int(r.rows), "sip_rows": int(r.sip_rows),
             "boats_rows": int(r.boats_rows)} for r in log.itertuples()]


def exchange_for(symbol: str) -> str | None:
    """日收盘按哪个交易所的交易日历：美股（含 ADR / ETF）XNYS、海外股票按后缀；期货、加密货币、汇率、篮子没有。"""
    if is_pseudo(symbol) or symbol.upper().endswith("=X"):
        return None
    if is_us_symbol(symbol):
        return "XNYS"
    return exchange_of(symbol)


@lru_cache(maxsize=None)
def _calendar(exchange: str) -> MarketCalendar:
    return MarketCalendar(exchange)


def session_close_utc(exchange: str | None, day: date) -> str | None:
    if exchange is None:
        return None
    try:
        s = _calendar(exchange).session(day)
    except Exception:  # 超出交易日历收录的范围：不给
        return None
    return None if s is None else _iso(s.close)


async def daily_frame(prices: PriceSource, symbols: list[str], lookback_days: int) -> pd.DataFrame:
    """长表：symbol, day, close, volume, exchange, close_utc（那天该交易所的收盘时刻；不是交易日或没有交易日历时为空）。"""
    real = [s for s in symbols if not is_pseudo(s)]
    data = await prices.daily_bars(real, lookback_days) if real else {}
    rows = []
    for sym, df in data.items():
        if df is None or df.empty:
            continue
        exch = exchange_for(sym)
        df = df[df["close"].notna()]
        vol = df["volume"] if "volume" in df.columns else pd.Series(float("nan"), index=df.index)
        idx = pd.DatetimeIndex(df.index)
        days = (idx.tz_localize(None) if idx.tz is not None else idx).normalize()  # 交易日日期（当地）
        for d, v, q in zip(days, df["close"].to_numpy(), vol.to_numpy()):
            rows.append({"symbol": sym, "day": d.date().isoformat(), "close": float(v),
                         "volume": None if pd.isna(q) else float(q), "exchange": exch,
                         "close_utc": session_close_utc(exch, d.date())})
    out = pd.DataFrame(rows, columns=["symbol", "day", "close", "volume", "exchange", "close_utc"])
    return out.drop_duplicates(["symbol", "day"], keep="last").reset_index(drop=True)


# ───────────────────────── 主库（实盘推过的） ─────────────────────────

def main_table(db_path: Path, kind: str, since: datetime | None = None) -> pd.DataFrame:
    """主库的 alerts / messages / briefs / attributions（attribution_runs 表）整表（只读打开）。since：按 MAIN_TABLES 里那一列过滤。
    库不存在、旧库还没有这张表（attribution_runs 2026-12-23 才有，tsen run 打开过一次才建）时返回带列名的空表：
    写出的 CSV 有表头，研究项目 pd.read_csv 读得进来（没有列的空表写出来只有一个换行，读的时候报 EmptyDataError）。"""
    if kind not in MAIN_TABLES:
        raise ValueError(f"只能导出 {', '.join(MAIN_TABLES)}")
    table, col = MAIN_TABLES[kind]
    if not db_path.exists():
        return _empty_main_table(table)
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is None:
            return _empty_main_table(table)
        sql, params = f"SELECT * FROM {table}", ()
        if since is not None:
            sql, params = sql + f" WHERE {col} >= ?", (_iso(since),)
        return pd.read_sql_query(sql + " ORDER BY id", conn, params=params)
    finally:
        conn.close()


def _empty_main_table(table: str) -> pd.DataFrame:
    """按现在的表结构（storage._SCHEMA）给一张只有列名的空表。"""
    st = Storage(":memory:")
    try:
        return pd.DataFrame(columns=[r[1] for r in st.conn.execute(f"PRAGMA table_info({table})")])
    finally:
        st.close()


# ───────────────────────── 写文件 ─────────────────────────

def _git_commit() -> str | None:
    """代码所在源码检出的 git 提交；不是源码检出（macOS app、uv tool install：只有包版本，记在 tsen_version）时为 None。"""
    root = paths.source_checkout()
    if root is None:
        return None
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=root, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (out.stdout.strip() or None) if out.returncode == 0 else None


def write_table(df: pd.DataFrame, path: Path, kind: str, settings: Settings, params: dict,
                extra: dict | None = None) -> Path:
    """写 CSV（.csv.gz 自动压缩）和旁边的 <文件名>.manifest.json（格式版本、导出时刻、代码版本、参数、行数）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path, index=False)
    manifest = {
        "schema_version": SCHEMA_VERSION, "kind": kind, "rows": len(df), "columns": list(df.columns),
        "created_utc": _iso(utcnow()), "tsen_version": __version__, "tsen_commit": _git_commit(),
        "timezone_note": "所有 *_utc 列是 ISO 8601 的 UTC 时刻；day / session_day 是当地交易日",
        "params": params,
    }
    manifest.update(extra or {})
    if kind == "events":
        manifest["rules"] = {s: settings.rules_for(s).model_dump(mode="json")
                             for s in sorted(set(df["symbol"])) if not df.empty}
    path.with_name(path.name.split(".")[0] + ".manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    return path


def bars_start(events: pd.DataFrame) -> datetime:
    return datetime.fromisoformat(events["ts_utc"].min()) - timedelta(days=1)
