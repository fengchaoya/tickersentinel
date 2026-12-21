"""测试公共工具：离线的合成行情、假数据源、测试用配置。所有测试都不需要联网和 API key。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from tickersentinel.config import Secrets, Settings, load_settings
from tickersentinel.market_calendar import MarketCalendar, Session
from tickersentinel.models import NewsItem
from tickersentinel.sources.base import NewsQuery, NewsSource, PriceSource
from tickersentinel.timeutil import UTC

# 测试用的配置：仓库 config/ 的一份冻结副本（持仓 MU / SNDK / SKHY + 存储芯片主题），示例配置改了也不影响测试
TEST_CONFIG = Path(__file__).parent / "fixtures" / "config" / "settings.yaml"
TARGET_DAY = date(2026, 10, 9)  # 回放/检测用的“当天”（周五）
BENCH = "SOXX"


# ───────── 联网拦截：测试“全部离线”不只靠约定 ─────────
# 连接（socket.connect / connect_ex，含 asyncio、httpx、requests、yfinance 底层）和 DNS 解析（getaddrinfo）只放行本机：
# 回环地址、Unix socket（asyncio 的事件循环自己要用）。别的一律抛 NetworkBlocked（是 OSError，代码按“断网”处理），
# 并且这个测试结束时判失败、写明连了哪里——被代码里宽泛的 except 吞掉的联网也逃不掉。漏换数据源的测试会立刻暴露。

class NetworkBlocked(OSError):
    pass


_NET_ATTEMPTS: list[str] = []
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "", None}


def _is_local(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host in _LOCAL_HOSTS:
        return True
    h = str(host)
    return h.startswith("127.") or h.endswith(".localhost") or h == "::ffff:127.0.0.1"


def _install_network_guard() -> None:
    import socket

    if getattr(socket, "_tsen_guarded", False):
        return
    real_connect, real_connect_ex, real_getaddrinfo = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo

    def _check(sock, address) -> None:
        if sock.family == getattr(socket, "AF_UNIX", None):
            return
        host = address[0] if isinstance(address, tuple) and address else address
        if not _is_local(host):
            _NET_ATTEMPTS.append(f"connect {address!r}")
            raise NetworkBlocked(f"测试不许联网：connect {address!r}（换成假数据源 / httpx.MockTransport）")

    def connect(self, address):
        _check(self, address)
        return real_connect(self, address)

    def connect_ex(self, address):
        _check(self, address)
        return real_connect_ex(self, address)

    def getaddrinfo(host, *args, **kwargs):
        if not _is_local(host):
            _NET_ATTEMPTS.append(f"getaddrinfo {host!r}")
            raise NetworkBlocked(f"测试不许联网：解析 {host!r}（换成假数据源 / httpx.MockTransport）")
        return real_getaddrinfo(host, *args, **kwargs)

    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
    socket.getaddrinfo = getaddrinfo
    socket._tsen_guarded = True


_install_network_guard()


# ───────── 测试不读项目根目录的 .env ─────────
# load_settings 默认会 load_dotenv(PROJECT_ROOT / ".env")；worktree 里 tsen sandbox 拷来的 .env 是作者真实的 key。走 cli.main 之类的测试
# 一读就把 key 写进 os.environ，之后的测试按 Secrets() 拿到真 key、去连 Alpaca / Finnhub（2026-11-28 联网拦截抓到）。
# 一律不读；每个测试结束后还原环境变量。
import tickersentinel.config as _config  # noqa: E402

_config.load_dotenv = lambda *a, **k: False


@pytest.fixture(autouse=True)
def _restore_environ():
    import os

    saved = dict(os.environ)
    yield
    if os.environ != saved:
        os.environ.clear()
        os.environ.update(saved)


@pytest.fixture(autouse=True)
def _no_real_app_home(tmp_path_factory, monkeypatch):
    """测试一律不读真实的 ~/Library：开发机上 app 的数据目录真的存在、里面是正式库，正式 LaunchAgent 的 plist 也在。
    没给 user_home 的 paths.app_home_default() / paths.launchd_plist_path() 指到临时目录下的假家目录（tests/test_worktree.py 的
    test_tests_never_see_real_app_home 守着）；显式传了 user_home 的（tests/test_paths.py）照旧。"""
    from tickersentinel import paths

    fake_home = tmp_path_factory.mktemp("fake-user-home")
    real_app_home, real_plist = paths.app_home_default, paths.launchd_plist_path

    def app_home_default(*, platform=None, env=None, user_home=None):
        return real_app_home(platform=platform, env={} if env is None else env,
                             user_home=fake_home if user_home is None else user_home)

    def launchd_plist_path(label=paths.LAUNCHD_LABEL, *, user_home=None):
        return real_plist(label, user_home=fake_home if user_home is None else user_home)

    monkeypatch.setattr(paths, "app_home_default", app_home_default)
    monkeypatch.setattr(paths, "launchd_plist_path", launchd_plist_path)
    yield


@pytest.fixture(autouse=True)
def _no_network():
    """每个测试结束时检查有没有联网尝试（被吞掉的也算）。"""
    start = len(_NET_ATTEMPTS)
    yield
    tried = _NET_ATTEMPTS[start:]
    del _NET_ATTEMPTS[start:]
    if tried:
        pytest.fail("测试尝试联网（已拦下）：" + "；".join(dict.fromkeys(tried)), pytrace=False)


@pytest.fixture(scope="session")
def calendar() -> MarketCalendar:
    return MarketCalendar()


@pytest.fixture
def settings(tmp_path) -> Settings:
    s = load_settings(TEST_CONFIG, load_env=False)
    s.secrets = Secrets()
    s.storage.sqlite_path = str(tmp_path / "test.sqlite3")
    s.storage.bars_path = str(tmp_path / "bars.sqlite3")
    s.notify.provider = "console"
    s.notify.console_log_path = None
    s.events.macro.enabled = False  # 宏观日程的来源会联网；测试全部离线，需要时在测试里单独打开并替换来源
    s.events.sources.sec_lockup = s.events.sources.index_changes = False  # 同上（tests/test_lockup_index.py 里打开）
    s.macro.fed_odds.enabled = False  # 议息概率要联网（纽约联储、Kalshi、美联储日程页）；tests/test_fed_odds.py 里换成假的再打开
    s.briefs.weekly.linkage_check = False  # 联动体检会查 Yahoo 的相似股票（联网）
    return s


def isolate(settings: Settings, symbols, *, peers: bool = False) -> Settings:
    """测试里只留这几个资产：资产清单只保留 symbols；主题的同业清空（peers=False），夜间信号只留 symbols 里的。"""
    u = settings.universe
    u.watchlist = [i for i in u.watchlist if i.symbol in symbols]
    for th in u.themes.values():
        if not peers:
            th.peers = {}
        th.overnight = {k: v for k, v in th.overnight.items() if k in symbols}
    return settings


@dataclass
class SyntheticMarket:
    sessions: list[Session]  # 有分钟数据的交易日（含估计窗口）
    intraday: dict[str, pd.DataFrame]
    daily: dict[str, pd.DataFrame]

    @property
    def target(self) -> Session:
        return self.sessions[-1]


def build_market(
    calendar: MarketCalendar,
    *,
    target: date = TARGET_DAY,
    n_prior: int = 5,
    n_extra_days: int = 0,
    symbols: tuple[str, ...] = ("MU", "SNDK", "SKHY", "WDC"),
    betas: dict[str, float] | None = None,
    shocks: dict[tuple[str, date, int], float] | None = None,
    sigma_m: float = 0.0004,
    sigma_e: float = 0.0004,
    seed: int = 7,
) -> SyntheticMarket:
    """合成一个单因子市场：r_i = β_i·r_m + ε_i（分钟级），日线与分钟线一致。

    shocks[(代码, 日期, 第几分钟)] = 额外的对数收益；对 SOXX 的冲击会按 β 传导到所有股票。
    """
    rng = np.random.default_rng(seed)
    betas = betas or {"MU": 1.3, "SNDK": 1.5, "SKHY": 1.2, "WDC": 1.1}
    shocks = shocks or {}
    sessions = [*calendar.sessions_before(target, n_prior), calendar.session(target)]
    for _ in range(n_extra_days):
        nxt = calendar.next_session(sessions[-1].day + timedelta(days=1))
        sessions.append(nxt)
    all_syms = (BENCH, *symbols)

    # 1) 估计窗口之前 80 个交易日的日线（用于 β）
    hist_days = calendar.sessions_before(sessions[0].day, 80)
    rm_d = rng.normal(0, 0.015, len(hist_days))
    daily_rows: dict[str, list[tuple[pd.Timestamp, float]]] = {s: [] for s in all_syms}
    price = {BENCH: 250.0, "MU": 110.0, "SNDK": 60.0, "SKHY": 150.0, "WDC": 70.0}
    for i, d in enumerate(hist_days):
        for s in all_syms:
            r = rm_d[i] if s == BENCH else betas[s] * rm_d[i] + rng.normal(0, 0.01)
            price[s] *= float(np.exp(r))
            daily_rows[s].append((pd.Timestamp(d.day), price[s]))

    # 2) 分钟线，每天收盘价同时写入日线
    intraday: dict[str, list[pd.DataFrame]] = {s: [] for s in all_syms}
    for sess in sessions:
        n = sess.minutes
        rm = rng.normal(0, sigma_m, n)
        for (sym, day, k), v in shocks.items():
            if sym == BENCH and day == sess.day:
                rm[k] += v
        idx = pd.date_range(sess.open, periods=n, freq="1min")
        for s in all_syms:
            if s == BENCH:
                r = rm.copy()
            else:
                r = betas[s] * rm + rng.normal(0, sigma_e, n)
                for (sym, day, k), v in shocks.items():
                    if sym == s and day == sess.day:
                        r[k] += v
            closes = price[s] * np.exp(np.cumsum(r))
            vol = rng.integers(800, 1200, n).astype(float)
            intraday[s].append(pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes, "volume": vol}, index=idx))
            price[s] = float(closes[-1])
            daily_rows[s].append((pd.Timestamp(sess.day), price[s]))
    daily = {s: pd.DataFrame({"close": [p for _, p in rows]}, index=pd.DatetimeIndex([d for d, _ in rows])) for s, rows in daily_rows.items()}
    return SyntheticMarket(sessions=sessions, intraday={s: pd.concat(v) for s, v in intraday.items()}, daily=daily)


class FakePriceSource(PriceSource):
    name = "fake"

    def __init__(self, market: SyntheticMarket):
        self.market = market

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        out = {}
        for s in symbols:
            df = self.market.intraday.get(s)
            if df is None:
                continue
            mask = df.index >= start
            if end is not None:
                mask &= df.index < end
            out[s] = df[mask]
        return out

    async def daily_bars(self, symbols, lookback_days):
        return {s: self.market.daily[s] for s in symbols if s in self.market.daily}


class FakeNewsSource(NewsSource):
    name = "fake_news"

    def __init__(self, items: list[NewsItem]):
        self.items = items
        self.queries: list[NewsQuery] = []

    async def fetch(self, q: NewsQuery) -> list[NewsItem]:
        self.queries.append(q)
        return [i for i in self.items if q.start <= i.published_at <= q.end]


def at(session: Session, minutes: int) -> datetime:
    return session.open + timedelta(minutes=minutes)


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)
