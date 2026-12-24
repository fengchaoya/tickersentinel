"""本地分钟线库（决策 21）：tsen run 每隔两分钟把宏观变量、持仓、基准、同业、夜间信号的分钟线存下来（jobs/collect.py），
网页的宏观页、总览的小走势线、异动详情的走势图都读这里——不用每次去 Yahoo 现取，也不受“1 分钟线只保留约 30 天”的限制。

单独一个库文件（storage.bars_path，默认 data/bars.sqlite3），不放主库：tsen ask / tsen web --preview 会把主库整份复制进内存，
分钟线一年几百 MB，放进去会拖慢它们。WAL：tsen run 写、单独运行的 tsen web 同时读。

表：
- bars：1 分钟线，(symbol, ts) 主键，ts = K 线开始时刻的 UTC 秒。同一分钟再写一次就覆盖（Yahoo 会修正最近几根，当前这一根也还没走完）。
- bars_5m：设了 bars.keep_minute_days 时，超过它的 1 分钟线压成 5 分钟线（compact），长期保留（默认不压）；读取时两张表自动拼起来。
- 夜盘（Hyperliquid）的来源：hyperliquid = 1 分钟线；hyperliquid_5m = 1 分钟线已经取不到时 5 分钟线摊到每分钟（前 4 分钟记开盘价、
  最后一分钟记收盘价、量平均分，不前视；只能当 5 分钟精度用），它只覆盖同一来源的行。没有成交的占位 K 线不入库。
- 美股休市（周末、节假日）时 Hyperliquid 合约的行情（决策 27，weekend.py）：存在合约自己的代码下（xyz:SP500、xyz:MU），来源 hyperliquid_perp
  （摊开的 5 分钟线 hyperliquid_perp_5m，规则同夜盘的 hyperliquid_5m）；只采休市前一天 00:00 到最后一天 22:00（美东）。原来的代码一根都不变。
- bars_1h：这些合约的 1 小时线（全部时段，不只周末；Hyperliquid 的 1 小时线保留约 208 天，1 分钟线只有约 3.5 天），
  ts = 小时的开始，来源 hyperliquid。只给研究导出（tsen export hourly），网页、简报不读。
- maintenance：一次性的库维护做过哪些（_maintain）。
- treasury_curve：财政部每日收益率曲线（2Y / 5Y / 10Y / 30Y），画日线用。
- volume_repairs：美股哪些交易日已经用 Alpaca SIP 整天替换过（jobs/sip_repair.py）。Yahoo 的盘前盘后分钟线没有成交量（全是 0），
  盘中也会有一些分钟成交量是 0、事后没修正（2026-11-25 MU 盘中 390 分钟有 186 分钟是 0）；SIP 有 04:00–20:00 完整的全市场成交量，
  价格和 Yahoo 逐分钟一致（差中位 0、最大约 6 个基点），只是不含开盘集合竞价（Yahoo 记在 09:30 那根里）。替换过的行来源记 alpaca_sip，
  upsert 不让别的来源覆盖它们（采集器每轮会往前 40 分钟重取 Yahoo）。
- night_bars：美股夜盘的**正股**成交（jobs/night_sip.py），和 bars 里的夜盘（Hyperliquid 合约，实时检测、网页走势图用）分开存、互不覆盖：
  20:00–21:00 是 Blue Ocean ATS（source = alpaca_boats），21:00–04:00 是 2026-12-06 起交易所夜盘的 SIP（alpaca_sip；21:00–21:06 这几分钟
  用逐笔重建、去掉 FINRA 场外报告的补报批次，alpaca_sip_lit）。trades = 笔数。只给研究导出（tsen export night），网页、回放不读。
  不压成 5 分钟线（一晚一个代码最多 480 行）。night_repairs 记哪些（代码, 交易日）的夜盘已经取过（夜盘属于它后面那个交易日）。
- splits：查到过的拆股（apply_split，累计换算了多少行）。Yahoo 拆股后会把历史分钟线、日线全部换成新价格，库里早先存下的还是旧价格
  （2026-11-07：SOXX 11-05 一拆三，宏观页 1 个月窗口算出 −76%，实际 −29%）；采集器定期查拆股、按 Yahoo 的日收盘逐根把旧价格换算掉。
  split_factor 给入库时记下的旧价格（alerts.prev_close）换算用。
"""

from __future__ import annotations

import logging
import math
import sqlite3
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable

import pandas as pd

from tickersentinel.timeutil import ET as _ET
from tickersentinel.timeutil import UTC

log = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
    symbol TEXT NOT NULL,
    ts INTEGER NOT NULL,
    open REAL, high REAL, low REAL, close REAL NOT NULL, volume REAL,
    source TEXT,
    PRIMARY KEY (symbol, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS bars_5m (
    symbol TEXT NOT NULL,
    ts INTEGER NOT NULL,
    open REAL, high REAL, low REAL, close REAL NOT NULL, volume REAL,
    source TEXT,
    PRIMARY KEY (symbol, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS splits (
    symbol TEXT NOT NULL,
    day TEXT NOT NULL,
    ratio REAL NOT NULL,
    rows INTEGER NOT NULL,
    applied_at TEXT NOT NULL,
    PRIMARY KEY (symbol, day)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS volume_repairs (
    symbol TEXT NOT NULL,
    day TEXT NOT NULL,
    rows INTEGER NOT NULL,
    volume REAL,
    repaired_at TEXT NOT NULL,
    PRIMARY KEY (symbol, day)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS maintenance (
    name TEXT PRIMARY KEY,
    detail TEXT,
    done_at TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS night_bars (
    symbol TEXT NOT NULL,
    ts INTEGER NOT NULL,
    open REAL, high REAL, low REAL, close REAL NOT NULL, volume REAL, trades INTEGER,
    source TEXT NOT NULL,
    PRIMARY KEY (symbol, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS night_repairs (
    symbol TEXT NOT NULL,
    day TEXT NOT NULL,
    rows INTEGER NOT NULL,
    sip_rows INTEGER NOT NULL,
    boats_rows INTEGER NOT NULL,
    volume REAL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (symbol, day)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS bars_1h (
    symbol TEXT NOT NULL,
    ts INTEGER NOT NULL,
    open REAL, high REAL, low REAL, close REAL NOT NULL, volume REAL,
    source TEXT,
    PRIMARY KEY (symbol, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS treasury_curve (
    day TEXT NOT NULL,
    tenor TEXT NOT NULL,
    yield REAL NOT NULL,
    PRIMARY KEY (day, tenor)
) WITHOUT ROWID;
"""

COLUMNS = ("open", "high", "low", "close", "volume")
NIGHT_COLUMNS = ("open", "high", "low", "close", "volume", "trades", "source")
PROTECTED_SOURCES = ("alpaca_sip",)  # 修补过的行：只有同一来源能覆盖（upsert）
NIGHT_SOURCE = "hyperliquid"  # 美股夜盘（Hyperliquid 的股票合约）的 1 分钟线
NIGHT_COARSE_SOURCE = "hyperliquid_5m"  # 1 分钟线已经取不到时，5 分钟线摊到每分钟（prices_overnight.to_frame）
NIGHT_SOURCES = (NIGHT_SOURCE, NIGHT_COARSE_SOURCE)
# 美股休市时 Hyperliquid 合约的行情（决策 27，weekend.py）：存在合约自己的代码下（xyz:SP500），和夜盘的 hyperliquid（存在原代码下）分开
PERP_SOURCE = "hyperliquid_perp"
PERP_COARSE_SOURCE = "hyperliquid_perp_5m"
PERP_SOURCES = (PERP_SOURCE, PERP_COARSE_SOURCE)
# 粗的行（摊开的 5 分钟线）只能覆盖同一来源的行：补历史时不能把当时采下来的真 1 分钟线换成摊开的（2026-12-23）
COARSE_SOURCES = (NIGHT_COARSE_SOURCE, PERP_COARSE_SOURCE)
FIVE_MIN = 300
MIN_SPLIT_LOG = 0.1  # |ln(比例)| 小于这个（约 0.9–1.1 之间）的“拆股”不换算：和相邻两根的正常波动分不开


@dataclass
class Coverage:
    symbol: str
    first: datetime | None
    last: datetime | None
    rows: int  # 1 分钟线 + 5 分钟线的行数
    rows_5m: int = 0


def _ts(t: datetime) -> int:
    if t.tzinfo is None:
        raise ValueError("时间要带时区")
    return int(t.timestamp())


def _dt(ts: int | None) -> datetime | None:
    return None if ts is None else datetime.fromtimestamp(int(ts), tz=UTC)


def _num(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


REF_DAYS = 5  # 拆股换算：K 线和前后多少天以内的日收盘比
RUN_GAP = 3600  # 秒：同一来源相邻两根隔得更久就分成两段（美股盘后 → 第二天盘前、首尔 NXT 盘后 → 盘前都隔了几个小时）
RUN_SPAN = 4 * 3600  # 一段最长 4 小时：段内的正常波动小，和拆股比例分得开


def _old_scale(rows, refs: list[tuple[date, float]], lr: float) -> list[tuple[str, int]]:
    """rows = [(表, ts, close, 来源)]，refs = 新价格口径的日收盘 [(日期, 价)]（升序）。返回还是旧价格的 (表, ts)。

    先按来源和时间切成一段段（同一来源、相邻不超过 RUN_GAP、一段不超过 RUN_SPAN），每段用中位数和前后最近的两个日收盘比
    （“原值”和“÷ 比例”哪个近就是哪种）——一根一根比时，波动大的那天（开盘 −13%、收盘拉回）离日收盘远的那一截会判错，
    小比例（5:4）尤其容易（第二轮审查发现）。段内再看有没有哪一根跟这段的中位数差了一个比例（换口径的那一刻落在段内）。"""
    if not rows:
        return []
    import numpy as np

    rows = sorted(rows, key=lambda r: (str(r[3] or ""), r[1]))
    ts = np.array([r[1] for r in rows], dtype=np.int64)
    close = np.array([r[2] if r[2] is not None else np.nan for r in rows], dtype=float)
    with np.errstate(invalid="ignore", divide="ignore"):
        lc = np.log(close)
    src = [str(r[3] or "") for r in rows]
    epoch = date(1970, 1, 1)
    days = np.array([(d - epoch).days for d, _ in refs], dtype=np.int64)
    lv = np.log(np.array([v for _, v in refs], dtype=float))

    def judge(v: float, t: int) -> bool | None:
        """中位数 v（对数）在 t 时刻是不是旧价格；附近没有日收盘：None（不动）。"""
        day = t // 86400
        i = int(np.searchsorted(days, day, side="right")) - 1
        best_new = best_old = np.inf
        for k in (i - 1, i, i + 1):  # 前一天的收盘也比：盘前那一截对的是它（审查 S-2：5:4 拆股前一天财报高开 13%）
            if 0 <= k < len(days) and abs(day - days[k]) <= REF_DAYS:
                best_new = min(best_new, abs(v - lv[k]))
                best_old = min(best_old, abs(v - lr - lv[k]))
        if not np.isfinite(best_new):
            return None
        return bool(best_old < best_new)

    out: list[tuple[str, int]] = []
    start = 0
    n = len(rows)
    for k in range(1, n + 1):
        if k < n and src[k] == src[start] and ts[k] - ts[k - 1] <= RUN_GAP and ts[k] - ts[start] <= RUN_SPAN:
            continue
        seg = np.arange(start, k)
        ok = seg[np.isfinite(lc[seg])]
        if len(ok):
            m = float(np.median(lc[ok]))
            is_old = judge(m, int(np.median(ts[ok])))
            if is_old is not None:
                # 段内换口径的那几根：跟这段的中位数差了一个比例（旧段里的新价格低 lr，新段里的旧价格高 lr）
                other = m - lr if is_old else m + lr
                flip = np.abs(lc[ok] - other) < np.abs(lc[ok] - m)
                for j, f in zip(ok, flip):
                    if is_old != bool(f):
                        out.append((rows[j][0], int(rows[j][1])))
        start = k
    return out


_UPSERT = (
    "INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(symbol, ts) DO UPDATE SET "
    "open = excluded.open, high = excluded.high, low = excluded.low, close = excluded.close, volume = excluded.volume, "
    "source = excluded.source WHERE (bars.source IS NULL OR bars.source NOT IN ("
    + ",".join(f"'{s}'" for s in PROTECTED_SOURCES) + ") OR excluded.source IS bars.source) "
    "AND (excluded.source IS NULL OR excluded.source NOT IN ("
    + ",".join(f"'{s}'" for s in COARSE_SOURCES) + ") OR excluded.source IS bars.source)"
)


def _rows(symbol: str, df: pd.DataFrame | None, source: str | None) -> list[tuple]:
    """分钟线 → 数据库的行（ts 取整到分钟；收盘为空的跳过）。"""
    if df is None or df.empty or "close" not in df.columns:
        return []
    idx = pd.DatetimeIndex(df.index)
    if idx.tz is None:
        raise ValueError("分钟线的时间索引要带时区")
    # 不用 asi8 // 1e9：pandas 3 的时间戳默认是微秒，单位随来源而变
    secs = ((idx.tz_convert(UTC) - pd.Timestamp(0, tz=UTC)) // pd.Timedelta(seconds=1)).tolist()
    cols = {c: (df[c].tolist() if c in df.columns else [None] * len(df)) for c in COLUMNS}
    rows = []
    for i, ts in enumerate(secs):
        close = _num(cols["close"][i])
        if close is None:
            continue
        rows.append((symbol, int(ts) // 60 * 60, _num(cols["open"][i]), _num(cols["high"][i]), _num(cols["low"][i]),
                     close, _num(cols["volume"][i]), source))
    return rows


class BarStore:
    def __init__(self, path: str | Path, *, readonly: bool = False):
        """path=":memory:" 用于测试；readonly=True 只读打开（预览：看得到正式库的数据，写入会报错）。"""
        self.path = str(path)
        self.readonly = readonly
        self._lock = threading.Lock()
        if readonly:
            self.conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)
        else:
            if self.path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(self.path, check_same_thread=False)
            if self.path != ":memory:":
                self.conn.execute("PRAGMA journal_mode=WAL")
                self.conn.execute("PRAGMA busy_timeout=10000")  # tsen run 和 tsen bars --backfill 同时写时等一等，不直接报 locked
            self.conn.executescript(_SCHEMA)
            self.conn.commit()
            try:
                self._maintain()
            except sqlite3.Error:  # 维护失败（例如别的进程正写着、等锁超时）不影响打开库：下次打开再做
                self.conn.rollback()
                log.exception("分钟线库：一次性维护失败（下次打开再试）")

    def _maintain(self) -> None:
        """一次性的库维护（maintenance 表记下做过的，不重复）。2026-12-23：
        - hl_placeholders：删掉 Hyperliquid 没有成交的占位 K 线（量 0、开高低收相等）。以前入库的这种行会被回放、导出当成真实成交，
          LITE 夜里近一半是它；现在取数时已经丢掉（prices_overnight.to_frame），库里的也清掉，回放和实盘才一致。没有信息损失（没成交 = 没有 K 线）。
        - hl_coarse：以前补历史时 5 分钟线摊开的行也记成 hyperliquid，看着像 1 分钟线；按摊开的样子（find_coarse_runs）找出来改记 hyperliquid_5m。
        两件都可以重做（删过的没了、改过的不再是 hyperliquid）：两个进程同时第一次打开时各做一遍也没关系。"""
        done = {r[0] for r in self.conn.execute("SELECT name FROM maintenance")}
        stamp = datetime.now(UTC).isoformat()
        if "hl_placeholders" not in done:
            with self._lock:
                n = self.conn.execute(
                    "DELETE FROM bars WHERE source = ? AND COALESCE(volume, 0) <= 0 AND open = high AND high = low AND low = close",
                    (NIGHT_SOURCE,)).rowcount
                self.conn.execute("INSERT OR REPLACE INTO maintenance VALUES ('hl_placeholders', ?, ?)", (f"{n} rows deleted", stamp))
                self.conn.commit()
            if n:
                log.info("分钟线库：删掉 %d 根 Hyperliquid 没有成交的占位 K 线", n)
        if "hl_coarse" not in done:
            with self._lock:
                rows = self.conn.execute(
                    "SELECT symbol, ts, open, high, low, close, volume FROM bars WHERE source = ? ORDER BY symbol, ts",
                    (NIGHT_SOURCE,)).fetchall()
            keys = find_coarse_runs(rows)
            with self._lock:
                self.conn.executemany("UPDATE bars SET source = ? WHERE symbol = ? AND ts = ? AND source = ?",
                                      [(NIGHT_COARSE_SOURCE, sym, ts, NIGHT_SOURCE) for sym, ts in keys])
                self.conn.execute("INSERT OR REPLACE INTO maintenance VALUES ('hl_coarse', ?, ?)", (f"{len(keys)} rows relabelled", stamp))
                self.conn.commit()
            if keys:
                log.info("分钟线库：%d 根 5 分钟线摊开的夜盘 K 线改记成 %s", len(keys), NIGHT_COARSE_SOURCE)

    def _warn_unmaintained(self) -> None:
        """只读打开不做 _maintain：新版本还没写过的库（例如项目文件夹里的旧备份）里还有占位 K 线、没改标记的摊开行，提醒一下。"""
        try:
            has = self.conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'maintenance'").fetchone()
            done = {r[0] for r in self.conn.execute("SELECT name FROM maintenance")} if has else set()
        except sqlite3.Error:
            return
        if not {"hl_placeholders", "hl_coarse"} <= done:
            log.warning("分钟线库 %s 还没经过新版本的一次性维护（夜盘的占位 K 线、摊开的 5 分钟线）：只读打开不做，"
                        "先用 tsen run 或 tsen bars 打开一次", self.path)

    @classmethod
    def open_readonly(cls, path: str | Path) -> "BarStore":
        """预览 / dry_run：库存在就只读打开，不存在（还没跑过 tsen run）就给一个空的内存库。"""
        if Path(path).exists():
            try:
                store = cls(path, readonly=True)
                store._warn_unmaintained()
                return store
            except sqlite3.Error as exc:
                log.warning("分钟线库只读打开失败，改用空库：%s", exc)
        return cls(":memory:")

    def close(self) -> None:
        self.conn.close()

    # ───────── 写 ─────────

    def upsert(self, symbol: str, df: pd.DataFrame | None, source: str | None = None) -> int:
        """写入一个代码的分钟线（索引带时区；列 open / high / low / close / volume，缺的列记空）。返回交给数据库的行数。
        同一分钟已有的行照常覆盖，例外：修补过的（PROTECTED_SOURCES）只有同一来源能覆盖；粗的（COARSE_SOURCES，摊开的 5 分钟线）
        只覆盖同一来源的行。"""
        rows = _rows(symbol, df, source)
        if not rows:
            return 0
        with self._lock:
            self.conn.executemany(_UPSERT, rows)
            self.conn.commit()
        return len(rows)

    def replace_window(self, symbol: str, start: datetime, end: datetime, df: pd.DataFrame, source: str,
                       *, keep_sources: Iterable[str] = NIGHT_SOURCES) -> int:
        """[start, end) 里这个代码的 K 线整段换成 df（来源记 source），keep_sources 的行（夜盘）不动。一个事务里完成。
        返回写入的行数；df 是空的什么都不做（返回 0）。"""
        rows = _rows(symbol, df, source)
        if not rows:
            return 0
        keep = list(keep_sources)
        cond = f" AND (source IS NULL OR source NOT IN ({','.join('?' * len(keep))}))" if keep else ""
        with self._lock:
            try:
                self.conn.execute(f"DELETE FROM bars WHERE symbol = ? AND ts >= ? AND ts < ?{cond}",
                                  (symbol, _ts(start), _ts(end), *keep))
                self.conn.executemany("INSERT OR REPLACE INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
        return len(rows)

    def filled_buckets(self, symbol: str, start: datetime, end: datetime, *, seconds: int = FIVE_MIN) -> set[int]:
        """[start, end) 里这个代码已经有 K 线（任何来源）的时间格（每 seconds 秒一格，返回格子开始的 UTC 秒）。"""
        with self._lock:
            rows = self.conn.execute("SELECT DISTINCT ts / ? * ? FROM bars WHERE symbol = ? AND ts >= ? AND ts < ?",
                                     (seconds, seconds, symbol, _ts(start), _ts(end))).fetchall()
        return {int(r[0]) for r in rows}

    def mark_repaired(self, symbol: str, day: date, rows: int, volume: float | None, at: datetime) -> None:
        with self._lock:
            self.conn.execute("INSERT OR REPLACE INTO volume_repairs VALUES (?, ?, ?, ?, ?)",
                              (symbol, day.isoformat(), rows, volume, at.astimezone(UTC).isoformat()))
            self.conn.commit()

    def repaired(self, since: date) -> set[tuple[str, date]]:
        """since 以后已经修补过（含 SIP 没有数据、记了 0 行）的 (代码, 交易日)。"""
        with self._lock:
            rows = self.conn.execute("SELECT symbol, day FROM volume_repairs WHERE day >= ?", (since.isoformat(),)).fetchall()
        return {(r[0], date.fromisoformat(r[1])) for r in rows}

    # ───────── 夜盘正股（night_bars，jobs/night_sip.py）─────────

    def _has_night(self) -> bool:
        """只读打开的旧库（新版本还没写过）没有 night_bars / night_repairs：读的时候当空表。"""
        with self._lock:
            return self.conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'night_repairs'").fetchone() is not None

    def replace_night(self, symbol: str, start: datetime, end: datetime, df: pd.DataFrame) -> int:
        """[start, end) 里这个代码的夜盘正股 K 线整段换成 df（列 open / high / low / close / volume / trades / source，
        索引是带时区的 K 线起点）。一个事务里完成；df 是空的也会清掉这一段（返回 0）。"""
        rows = []
        if df is not None and not df.empty:
            idx = pd.DatetimeIndex(df.index)
            if idx.tz is None:
                raise ValueError("分钟线的时间索引要带时区")
            secs = ((idx.tz_convert(UTC) - pd.Timestamp(0, tz=UTC)) // pd.Timedelta(seconds=1)).tolist()
            cols = {c: (df[c].tolist() if c in df.columns else [None] * len(df)) for c in NIGHT_COLUMNS}
            for i, ts in enumerate(secs):
                close = _num(cols["close"][i])
                if close is None or not cols["source"][i]:
                    continue
                n = _num(cols["trades"][i])
                rows.append((symbol, int(ts) // 60 * 60, _num(cols["open"][i]), _num(cols["high"][i]), _num(cols["low"][i]),
                             close, _num(cols["volume"][i]), None if n is None else int(n), str(cols["source"][i])))
        with self._lock:
            try:
                self.conn.execute("DELETE FROM night_bars WHERE symbol = ? AND ts >= ? AND ts < ?", (symbol, _ts(start), _ts(end)))
                self.conn.executemany("INSERT OR REPLACE INTO night_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
        return len(rows)

    def mark_night(self, symbol: str, day: date, rows: int, sip_rows: int, boats_rows: int, volume: float | None,
                   at: datetime) -> None:
        with self._lock:
            self.conn.execute("INSERT OR REPLACE INTO night_repairs VALUES (?, ?, ?, ?, ?, ?, ?)",
                              (symbol, day.isoformat(), rows, sip_rows, boats_rows, volume, at.astimezone(UTC).isoformat()))
            self.conn.commit()

    def nights_done(self, since: date) -> set[tuple[str, date]]:
        """since 以后已经取过夜盘正股（含没有数据、记了 0 行）的 (代码, 交易日)。"""
        with self._lock:
            rows = self.conn.execute("SELECT symbol, day FROM night_repairs WHERE day >= ?", (since.isoformat(),)).fetchall()
        return {(r[0], date.fromisoformat(r[1])) for r in rows}

    def night_series(self, symbols: Iterable[str], start: datetime, end: datetime | None = None) -> dict[str, pd.DataFrame]:
        """夜盘正股 K 线：{代码: DataFrame(open, high, low, close, volume, trades, source)}，索引是 K 线起点（UTC）。没有的代码不出现。"""
        hi = _ts(end) if end is not None else 2**62
        out = {}
        if not self._has_night():
            return out
        with self._lock:
            for sym in dict.fromkeys(symbols):
                rows = self.conn.execute(
                    "SELECT ts, open, high, low, close, volume, trades, source FROM night_bars "
                    "WHERE symbol = ? AND ts >= ? AND ts < ? ORDER BY ts", (sym, _ts(start), hi)).fetchall()
                if rows:
                    df = pd.DataFrame(rows, columns=["ts", *NIGHT_COLUMNS])
                    df.index = pd.to_datetime(df.pop("ts"), unit="s", utc=True)
                    df.index.name = None
                    out[sym] = df
        return out

    def night_log(self, symbols: Iterable[str] | None = None, since: date | None = None) -> pd.DataFrame:
        """night_repairs 原样：symbol, day, rows, sip_rows, boats_rows, volume, fetched_at（取过的每一晚，含 0 行的）。"""
        cols = ["symbol", "day", "rows", "sip_rows", "boats_rows", "volume", "fetched_at"]
        if not self._has_night():
            return pd.DataFrame(columns=cols)
        q, args = f"SELECT {', '.join(cols)} FROM night_repairs WHERE day >= ?", [(since or date.min).isoformat()]
        if symbols is not None:
            syms = list(dict.fromkeys(symbols))
            q += f" AND symbol IN ({','.join('?' * len(syms))})"
            args += syms
        with self._lock:
            rows = self.conn.execute(q + " ORDER BY symbol, day", args).fetchall()
        return pd.DataFrame(rows, columns=cols)

    def night_symbols(self) -> list[str]:
        if not self._has_night():
            return []
        with self._lock:
            return [r[0] for r in self.conn.execute("SELECT DISTINCT symbol FROM night_repairs ORDER BY symbol")]

    def night_coverage(self) -> dict[str, tuple[int, int]]:
        """{代码: (取过的夜数, 其中有数据的夜数)}，tsen bars 显示用。"""
        if not self._has_night():
            return {}
        with self._lock:
            rows = self.conn.execute("SELECT symbol, count(*), sum(rows > 0) FROM night_repairs GROUP BY symbol").fetchall()
        return {r[0]: (int(r[1]), int(r[2] or 0)) for r in rows}

    # ───────── 1 小时线（合约，决策 27）─────────

    def _has_table(self, name: str) -> bool:
        """只读打开的旧库可能还没有这张表（新表由 tsen run 打开时建）。"""
        with self._lock:
            return self.conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None

    def upsert_hourly(self, symbol: str, df: pd.DataFrame | None, source: str = "hyperliquid") -> int:
        """写入一个代码的 1 小时线（索引 = 小时的开始，带时区）；同一小时再写就覆盖（最近一根还没走完）。"""
        rows = [(r[0], int(r[1]) // 3600 * 3600, *r[2:]) for r in _rows(symbol, df, source)]
        if not rows:
            return 0
        with self._lock:
            self.conn.executemany("INSERT OR REPLACE INTO bars_1h VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
            self.conn.commit()
        return len(rows)

    def hourly(self, symbols: Iterable[str], start: datetime, end: datetime | None = None, *,
               with_source: bool = False) -> dict[str, pd.DataFrame]:
        """[start, end) 的 1 小时线：{代码: DataFrame(open, high, low, close, volume[, source])}，索引是小时的开始（UTC）。"""
        out: dict[str, pd.DataFrame] = {}
        if not self._has_table("bars_1h"):
            return out
        hi = _ts(end) if end is not None else 2**62
        cols = "ts, open, high, low, close, volume" + (", source" if with_source else "")
        for sym in dict.fromkeys(symbols):
            with self._lock:
                rows = self.conn.execute(f"SELECT {cols} FROM bars_1h WHERE symbol = ? AND ts >= ? AND ts < ? ORDER BY ts",
                                         (sym, _ts(start), hi)).fetchall()
            if rows:
                df = pd.DataFrame(rows, columns=["ts", *COLUMNS, *(["source"] if with_source else [])])
                df.index = pd.to_datetime(df.pop("ts"), unit="s", utc=True)
                df.index.name = None
                df[list(COLUMNS)] = df[list(COLUMNS)].astype(float)
                out[sym] = df
        return out

    def last_hourly(self, symbol: str) -> datetime | None:
        if not self._has_table("bars_1h"):
            return None
        with self._lock:
            row = self.conn.execute("SELECT max(ts) FROM bars_1h WHERE symbol = ?", (symbol,)).fetchone()
        return _dt(row[0]) if row else None

    def hourly_symbols(self) -> list[str]:
        if not self._has_table("bars_1h"):
            return []
        with self._lock:
            return [r[0] for r in self.conn.execute("SELECT DISTINCT symbol FROM bars_1h ORDER BY symbol")]

    def compact(self, before: datetime) -> int:
        """把 before 之前的 1 分钟线压成 5 分钟线（开 = 第一根、高低 = 极值、收 = 最后一根、量 = 合计），删掉原来的。返回压掉的行数。"""
        cut = _ts(before) // FIVE_MIN * FIVE_MIN  # 对齐到 5 分钟，不把一个 5 分钟桶劈成两半
        total = 0
        with self._lock:
            symbols = [r[0] for r in self.conn.execute("SELECT DISTINCT symbol FROM bars WHERE ts < ?", (cut,))]
            for sym in symbols:
                rows = self.conn.execute(
                    "SELECT ts, open, high, low, close, volume, source FROM bars WHERE symbol = ? AND ts < ? ORDER BY ts",
                    (sym, cut)).fetchall()
                df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume", "source"])
                df["bucket"] = df["ts"] // FIVE_MIN * FIVE_MIN
                g = df.groupby("bucket", sort=True)
                agg = pd.DataFrame({
                    "open": g["open"].first(), "high": g["high"].max(), "low": g["low"].min(),
                    "close": g["close"].last(), "volume": g["volume"].sum(min_count=1), "source": g["source"].last(),
                })
                out = [(sym, int(b), _num(r.open), _num(r.high), _num(r.low), float(r.close), _num(r.volume), r.source)
                       for b, r in agg.iterrows()]
                self.conn.executemany("INSERT OR REPLACE INTO bars_5m VALUES (?, ?, ?, ?, ?, ?, ?, ?)", out)
                self.conn.execute("DELETE FROM bars WHERE symbol = ? AND ts < ?", (sym, cut))
                total += len(rows)
            self.conn.commit()
        return total

    def split_applied(self, symbol: str, day: date) -> bool:
        with self._lock:
            return self.conn.execute("SELECT 1 FROM splits WHERE symbol = ? AND day = ?",
                                     (symbol, day.isoformat())).fetchone() is not None

    def apply_split(self, symbol: str, day: date, ratio: float, closes, *, now: datetime | None = None) -> int:
        """day（除权日）一拆 ratio（3.0 = 一股拆三；合股小于 1）：把库里还按旧价格记的 K 线换算成新价格（价 ÷ ratio，量 × ratio）。
        closes：Yahoo 换算过拆股的日收盘 {日期: 价}（全是新价格口径，hist 从库里最早一根起）。返回这次换算的行数。

        不按时刻一刀切，也不一根接一根往前推：按来源和时间切成几小时一段，每段的中位数和前后最近的两个日收盘比（REF_DAYS 天以内），
        “原值”和“÷ ratio”哪个近就是哪种（_old_scale）。参照是每天独立的，中间有财报跳空、周末、库里的空档也不会一错到底（审查发现：
        一根接一根往前推时，两根之间跳得比 √ratio 还多，再往前就全判反了）；除权日盘前已经是新价的不会再除（SOXX 11-05 美东 04:00 起就是新价，
        Yahoo 记的拆股时刻却是 09:30）；拆股以后才补的历史（Yahoo 给的已经换算过）也不会再除。所以可以反复调用：
        近期的拆股采集器每次查都重扫一遍（RESCAN_DAYS），补数据时混进来的旧价格（夜盘的成交历史不会换算）也能换掉。
        splits 表记下换算过哪些拆股（累计行数）；|ln 比例| < MIN_SPLIT_LOG 的只记不换（和一天里的正常波动分不开）。"""
        if ratio <= 0 or not math.isfinite(ratio):
            return 0
        lr = math.log(ratio)
        stamp = (now or datetime.now(UTC)).isoformat()
        refs = sorted((d if isinstance(d, date) else pd.Timestamp(d).date(), float(v))
                      for d, v in dict(closes or {}).items() if v is not None and math.isfinite(float(v)) and float(v) > 0)
        cutoff = _ts(datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(days=1))
        with self._lock:
            row = self.conn.execute("SELECT rows FROM splits WHERE symbol = ? AND day = ?", (symbol, day.isoformat())).fetchone()
            done = int(row[0]) if row else 0
            n = 0
            if abs(lr) >= MIN_SPLIT_LOG:
                if not refs:
                    return 0  # 没有日收盘可比：判断不了，不记，下次再试
                rows = self.conn.execute(
                    "SELECT 'bars', ts, close, source FROM bars WHERE symbol = ? AND ts < ? "
                    "UNION ALL SELECT 'bars_5m', ts, close, source FROM bars_5m WHERE symbol = ? AND ts < ? "
                    "UNION ALL SELECT 'night_bars', ts, close, 'night:' || source FROM night_bars WHERE symbol = ? AND ts < ?",
                    (symbol, cutoff, symbol, cutoff, symbol, cutoff)).fetchall()
                fix = _old_scale(rows, refs, lr)  # 夜盘正股的来源加了前缀：和 bars 里同名来源的行分开切段
                for table in ("bars", "bars_5m", "night_bars"):
                    keys = [(ratio, ratio, ratio, ratio, ratio, symbol, ts) for tb, ts in fix if tb == table]
                    if keys:
                        self.conn.executemany(
                            f"UPDATE {table} SET open = open / ?, high = high / ?, low = low / ?, close = close / ?, "
                            "volume = volume * ? WHERE symbol = ? AND ts = ?", keys)
                n = len(fix)
            self.conn.execute("INSERT OR REPLACE INTO splits VALUES (?, ?, ?, ?, ?)",
                              (symbol, day.isoformat(), ratio, done + n, stamp))
            self.conn.commit()
        if n:
            log.info("分钟线库：%s %s 一拆 %g，%d 根拆股前的 K 线换算成了新价格", symbol, day, ratio, n)
        return n

    def split_factor(self, symbol: str, after: datetime) -> float:
        """除权日（当天 00:00 UTC）在 after 以后的拆股合起来的比例。入库时记下的价格（alerts.prev_close）是不是旧口径，
        要看当时的数据，光看时刻定不准（美股除权日前一晚的夜盘、首尔除权日的 NXT 盘前都卡在边界上）：调用方传一个提前一点的 after，
        再按实际的 K 线挑“原价”还是“÷ 比例”（alerts_chart）。"""
        with self._lock:
            rows = self.conn.execute("SELECT day, ratio FROM splits WHERE symbol = ?", (symbol,)).fetchall()
        f = 1.0
        for d, r in rows:
            dd = date.fromisoformat(d)
            if datetime(dd.year, dd.month, dd.day, tzinfo=UTC) > after and r and r > 0 and abs(math.log(r)) >= MIN_SPLIT_LOG:
                f *= r
        return f

    def first_ts(self) -> datetime | None:
        """整个库最早的一根（查拆股从这里查起）。"""
        with self._lock:
            row = self.conn.execute("SELECT min(t) FROM (SELECT min(ts) t FROM bars UNION ALL SELECT min(ts) FROM bars_5m)").fetchone()
        return _dt(row[0]) if row else None

    def upsert_curve(self, rows: Iterable[tuple[date, dict[str, float]]]) -> int:
        data = [(d.isoformat(), tenor, float(v)) for d, ylds in rows for tenor, v in ylds.items() if _num(v) is not None]
        if not data:
            return 0
        with self._lock:
            self.conn.executemany("INSERT OR REPLACE INTO treasury_curve VALUES (?, ?, ?)", data)
            self.conn.commit()
        return len(data)

    # ───────── 读 ─────────

    def series(self, symbols: Iterable[str], start: datetime, end: datetime | None = None, *,
               sources: Iterable[str] | None = None, exclude: Iterable[str] | None = None,
               with_source: bool = False) -> dict[str, pd.DataFrame]:
        """[start, end] 内的 K 线，格式同 PriceSource.intraday_bars（UTC 索引，列 open / high / low / close / volume）。
        早于压缩边界的部分是 5 分钟线，两张表拼在一起；没有数据的代码不出现在结果里。
        sources / exclude：只要 / 不要这些来源的 K 线（例如夜盘的 hyperliquid 和白天的分开取，jobs/export.py 的 StoredPriceSource）。
        with_source：多一列 source（数据接口导出用）。"""
        lo = _ts(start)
        hi = _ts(end) if end is not None else 2**62
        cond, extra = "", []
        if sources is not None:
            src = list(sources)
            cond += f" AND source IN ({','.join('?' * len(src))})" if src else " AND 0"
            extra += src
        if exclude:
            ex = list(exclude)
            cond += f" AND (source IS NULL OR source NOT IN ({','.join('?' * len(ex))}))"
            extra += ex
        out: dict[str, pd.DataFrame] = {}
        for sym in dict.fromkeys(symbols):
            # 锁只包住查询：建 DataFrame 放在锁外，长窗口、多代码时别的线程（采集、事件循环里的 last_ts）不用一直等
            with self._lock:
                cols = "ts, open, high, low, close, volume" + (", source" if with_source else "")
                rows = self.conn.execute(
                    f"SELECT {cols} FROM bars_5m WHERE symbol = ? AND ts BETWEEN ? AND ?{cond} "
                    f"UNION ALL SELECT {cols} FROM bars WHERE symbol = ? AND ts BETWEEN ? AND ?{cond} "
                    "ORDER BY ts", (sym, lo, hi, *extra, sym, lo, hi, *extra)).fetchall()
            if rows:
                df = pd.DataFrame(rows, columns=["ts", *COLUMNS, *(["source"] if with_source else [])])
                df.index = pd.to_datetime(df.pop("ts"), unit="s", utc=True)
                df.index.name = None
                df = df[~df.index.duplicated(keep="last")]  # 1 分钟线排在后面，重叠时以它为准
                df[list(COLUMNS)] = df[list(COLUMNS)].astype(float)
                out[sym] = df
        return out

    def active_slots(self, symbols: Iterable[str], start: datetime, end: datetime, *, seconds: int = 300) -> list[datetime]:
        """[start, end] 里这几个代码合起来有 K 线的时间格（每 seconds 秒一格，返回格子的开始，升序）。宏观页按交易时间往回数窗口用：
        只走 (symbol, ts) 主键，不读价格列。"""
        syms = list(dict.fromkeys(symbols))
        if not syms:
            return []
        marks = ",".join("?" * len(syms))
        lo, hi = _ts(start), _ts(end)
        with self._lock:
            rows = self.conn.execute(
                f"SELECT DISTINCT ts / ? FROM bars WHERE symbol IN ({marks}) AND ts BETWEEN ? AND ? UNION "
                f"SELECT DISTINCT ts / ? FROM bars_5m WHERE symbol IN ({marks}) AND ts BETWEEN ? AND ? ORDER BY 1",
                (seconds, *syms, lo, hi, seconds, *syms, lo, hi)).fetchall()
        return [_dt(r[0] * seconds) for r in rows]

    def last_ts(self, symbol: str, *, source: str | None = None) -> datetime | None:
        """库里这个代码最后一根 K 线的时刻（1 分钟线、5 分钟线都算）。source 只看这个来源的（夜盘游标重启后从库里最后一根
        hyperliquid 接上，jobs/collect._night_start）：从最新往回找到第一根就停，不扫全表。"""
        with self._lock:
            if source is None:
                row = self.conn.execute(
                    "SELECT max(t) FROM (SELECT max(ts) AS t FROM bars WHERE symbol = ? UNION ALL "
                    "SELECT max(ts) FROM bars_5m WHERE symbol = ?)", (symbol, symbol)).fetchone()
                return _dt(row[0]) if row else None
            found = [r[0] for table in ("bars", "bars_5m") if (r := self.conn.execute(
                f"SELECT ts FROM {table} WHERE symbol = ? AND source = ? ORDER BY ts DESC LIMIT 1",
                (symbol, source)).fetchone())]
        return _dt(max(found)) if found else None

    def covers(self, symbol: str, start: datetime, end: datetime, *, slack: timedelta = timedelta(minutes=15)) -> bool:
        """库里这个代码的数据是否盖住了 [start, end]（两头各留 slack：开头可能刚好不在交易、最后几分钟还没采到）。"""
        cov = self.coverage(symbol, count=False)
        return (cov.first is not None and cov.last is not None
                and cov.first <= start + slack and cov.last >= end - slack)

    def coverage(self, symbol: str, *, count: bool = True) -> Coverage:
        with self._lock:
            first = last = None
            n = n5 = 0
            for table in ("bars", "bars_5m"):
                a, b = self.conn.execute(f"SELECT min(ts), max(ts) FROM {table} WHERE symbol = ?", (symbol,)).fetchone()
                if a is not None:
                    first = a if first is None else min(first, a)
                    last = b if last is None else max(last, b)
                if count:
                    c = self.conn.execute(f"SELECT count(*) FROM {table} WHERE symbol = ?", (symbol,)).fetchone()[0]
                    n += c
                    if table == "bars_5m":
                        n5 = c
        return Coverage(symbol, _dt(first), _dt(last), n, n5)

    def symbols(self) -> list[str]:
        with self._lock:
            rows = self.conn.execute("SELECT symbol FROM (SELECT DISTINCT symbol FROM bars UNION "
                                     "SELECT DISTINCT symbol FROM bars_5m) ORDER BY symbol").fetchall()
        return [r[0] for r in rows]

    def curve(self, since: date) -> pd.DataFrame:
        """财政部收益率曲线：行 = 日期，列 = 期限（2Y / 5Y / 10Y / 30Y），单位 %。"""
        with self._lock:
            rows = self.conn.execute("SELECT day, tenor, yield FROM treasury_curve WHERE day >= ? ORDER BY day",
                                     (since.isoformat(),)).fetchall()
        if not rows:
            return pd.DataFrame()
        df = pd.DataFrame(rows, columns=["day", "tenor", "yield"]).pivot(index="day", columns="tenor", values="yield")
        df.index = pd.to_datetime(df.index).date
        return df.sort_index()


COARSE_MIN_RUN = 6  # 连续这么多个 5 分钟桶都是摊开的样子才算（30 分钟）：真实的 1 分钟线碰巧像一两个桶不会被误改


def find_coarse_runs(rows: list[tuple]) -> list[tuple[str, int]]:
    """rows：(symbol, ts, open, high, low, close, volume)，按 symbol、ts 排好。找出“5 分钟线摊到每分钟”的行（返回 (symbol, ts)）。
    摊开的样子（prices_overnight.to_frame）：对齐的 5 分钟桶里正好 5 根、每根开高低收相等、前 4 根同价（开盘价）、5 根成交量相同且大于 0。
    按夜（美东 20:00 以后算第二天）找连续 COARSE_MIN_RUN 个以上这样的桶（中间缺的桶——那 5 分钟没成交——不打断连续）。
    2026-12-23 用正式库的副本核过：命中的都是整晚或一晚开头的一段（库刚建时补的 10-14～10-28、ANT 加进来时补的 12-03～12-16），没有零星的。"""
    out: list[tuple[str, int]] = []
    buckets: dict[tuple[str, int], list[tuple]] = {}
    for r in rows:
        buckets.setdefault((r[0], int(r[1]) // FIVE_MIN * FIVE_MIN), []).append(r)

    def spread(b0: int, rs: list[tuple]) -> bool:
        if len(rs) != 5 or [int(r[1]) - b0 for r in rs] != [0, 60, 120, 180, 240]:
            return False
        if any(r[2] is None or not (r[2] == r[3] == r[4] == r[5]) for r in rs):
            return False
        vols = {r[6] for r in rs}
        return len({r[5] for r in rs[:4]}) == 1 and len(vols) == 1 and (rs[0][6] or 0) > 0

    def night(ts: int) -> date:
        return (datetime.fromtimestamp(ts, UTC).astimezone(_ET) + timedelta(hours=4)).date()

    run: list[tuple[str, int]] = []
    last: tuple[str, date] | None = None

    def flush() -> None:
        if len(run) >= COARSE_MIN_RUN:
            for sym, b0 in run:
                out.extend((sym, int(r[1])) for r in buckets[(sym, b0)])
        run.clear()

    for (sym, b0), rs in buckets.items():
        key = (sym, night(b0))
        if key != last:
            flush()
            last = key
        if spread(b0, rs):
            run.append((sym, b0))
        else:
            flush()
    flush()
    return out
