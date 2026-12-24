"""开盘前的周末简报（决策 27）：定时点（每段美股休市结束前、夏令时、长假、单独一天的节假日）、调度器排任务、
内容（周末合约折算、σ、没有周末行情的、议息概率、新闻窗口与已读）、没有大模型的降级排版、命令行 --at、网页的种类。全部离线。"""

import argparse
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from tickersentinel.agents.brief import BriefBuilder
from tickersentinel.barstore import PERP_SOURCE, BarStore
from tickersentinel.cli import _brief_at
from tickersentinel.config import LLMTasks
from tickersentinel.jobs.scheduler import Planner, next_weekend_brief, schedule_kinds, weekend_window
from tickersentinel.llm.base import ChatProvider, LLMResult
from tickersentinel.llm.client import LLMClient
from tickersentinel.models import NewsItem
from tickersentinel.news.hub import NewsHub
from tickersentinel.storage import Storage
from tickersentinel.timeutil import ET, UTC
from tickersentinel.web import briefs_data as bd

from conftest import FakeNewsSource, FakePriceSource, build_market


def et(*a) -> datetime:
    return datetime(*a, tzinfo=ET)


# ───────── 定时点 ─────────


def test_normal_weekend_is_sunday_1730_et(settings, calendar):
    c, at = next_weekend_brief(settings, calendar, et(2026, 12, 16, 12))
    assert c.days == (date(2026, 12, 19), date(2026, 12, 20))
    assert at == et(2026, 12, 20, 17, 30)  # 夜盘 20:00 重开前 150 分钟


def test_christmas_long_weekend_fires_on_its_last_day(settings, calendar):
    c, at = next_weekend_brief(settings, calendar, et(2026, 12, 21, 9))
    assert c.days == (date(2026, 12, 25), date(2026, 12, 26), date(2026, 12, 27))
    assert at == et(2026, 12, 27, 17, 30)


def test_mlk_monday_fires_on_monday(settings, calendar):
    _, at = next_weekend_brief(settings, calendar, et(2027, 1, 12, 9))
    assert at == et(2027, 1, 18, 17, 30)  # 周六到周一休市：周一傍晚


def test_lone_weekday_holiday_is_skipped_unless_min_days_is_one(settings, calendar):
    _, at = next_weekend_brief(settings, calendar, et(2026, 11, 23, 9))
    assert at == et(2026, 11, 29, 17, 30)  # 感恩节（周四）单独一天：不发，下一份是周末的
    settings.briefs.weekend.min_days = 1
    _, at = next_weekend_brief(settings, calendar, et(2026, 11, 23, 9))
    assert at == et(2026, 11, 26, 17, 30)


@pytest.mark.parametrize(("now", "due_utc"), [
    (et(2026, 3, 4, 12), datetime(2026, 3, 8, 21, 30, tzinfo=UTC)),  # 当天切到夏令时：EDT 17:30
    (et(2026, 10, 28, 12), datetime(2026, 11, 1, 22, 30, tzinfo=UTC)),  # 当天切回冬令时：EST 17:30
])
def test_dst_switch_days_keep_1730_et(settings, calendar, now, due_utc):
    _, at = next_weekend_brief(settings, calendar, now)
    assert at == due_utc and at.astimezone(ET).hour == 17 and at.astimezone(ET).minute == 30


def test_minutes_before_reopen_and_disabled(settings, calendar):
    settings.briefs.weekend.minutes_before_reopen = 60
    assert next_weekend_brief(settings, calendar, et(2026, 12, 16))[1] == et(2026, 12, 20, 19)
    settings.briefs.weekend.enabled = False
    assert next_weekend_brief(settings, calendar, et(2026, 12, 16)) is None
    assert weekend_window(settings, calendar, et(2026, 12, 20, 18)) is None


def test_past_due_and_skip_current(settings, calendar):
    # 定时点已过（还没重开）：不在调度器里排，留给看门狗；下一份是圣诞
    assert next_weekend_brief(settings, calendar, et(2026, 12, 20, 18))[1] == et(2026, 12, 27, 17, 30)
    # 这一段发过了（设置里改晚）：跳过这一段
    assert next_weekend_brief(settings, calendar, et(2026, 12, 20, 10), skip_current=True)[1] == et(2026, 12, 27, 17, 30)
    assert next_weekend_brief(settings, calendar, et(2026, 12, 20, 10))[1] == et(2026, 12, 20, 17, 30)


def test_weekend_window_for_the_watchdog(settings, calendar):
    assert weekend_window(settings, calendar, et(2026, 12, 20, 18)) == (et(2026, 12, 20, 17, 30), et(2026, 12, 20, 20))
    assert weekend_window(settings, calendar, et(2026, 12, 18, 15)) is None  # 周五盘中
    assert weekend_window(settings, calendar, et(2026, 11, 26, 12)) is None  # 单独一天的节假日


def test_settings_prefix_maps_to_weekend():
    assert schedule_kinds(["briefs.weekend.minutes_before_reopen"]) == {"weekend"}


# ───────── 调度器 ─────────


class _App:
    def __init__(self, settings, calendar):
        self.settings, self.calendar = settings, calendar
        self.sent = []

    async def run_brief(self, kind, **kw):
        self.sent.append(kind)


async def test_planner_installs_and_reinstalls_after_running(settings, calendar, monkeypatch):
    import tickersentinel.jobs.scheduler as sched_mod

    settings.timezone = "Asia/Shanghai"  # 用户时区不影响定时点：美东 17:30 = 上海周一 06:30
    app = _App(settings, calendar)
    sched = AsyncIOScheduler(timezone=settings.tz)
    planner = Planner(app, sched)
    lines = planner._install_weekend(now=et(2026, 12, 16, 12))
    sched.start(paused=True)
    try:
        assert sched.get_job("brief:weekend").trigger.run_date == et(2026, 12, 20, 17, 30)
        assert "周末简报：12-21 周一 06:30" in lines[0]
        monkeypatch.setattr(sched_mod, "utcnow", lambda: et(2026, 12, 20, 17, 30))
        await planner._weekend_job()
        assert app.sent == ["weekend"]
        assert sched.get_job("brief:weekend").trigger.run_date == et(2026, 12, 27, 17, 30)  # 发完排下一段
        settings.briefs.weekend.enabled = False
        planner.reschedule(["briefs.weekend.enabled"], now=et(2026, 12, 21))
        assert sched.get_job("brief:weekend") is None
    finally:
        sched.shutdown(wait=False)


# ───────── 内容 ─────────

SUN = et(2026, 10, 11, 17, 30)  # build_market 的目标日 10-09（周五）之后的周日


def flat(start: datetime, end: datetime, px: float) -> pd.DataFrame:
    idx = pd.date_range(start.astimezone(UTC), end.astimezone(UTC), freq="1min", inclusive="left")
    return pd.DataFrame({"open": px, "high": px, "low": px, "close": px, "volume": 1.0}, index=idx)


def seeded_store() -> BarStore:
    store = BarStore(":memory:")
    for i in range(1, 30):  # 休市前每天一根收盘（σ 用分钟线库里标的自己的成交，按交易所当地日期切）
        d = et(2026, 10, 9, 15, 59) - timedelta(days=i)
        store.upsert("MU", flat(d, d + timedelta(minutes=1), 100.0 * (1.02 if i % 2 else 0.98)), "yfinance")
    store.upsert("MU", flat(et(2026, 10, 9, 12), et(2026, 10, 9, 20), 100.0), "yfinance")
    store.upsert("xyz:MU", flat(et(2026, 10, 9, 19), et(2026, 10, 10, 0), 50.0), PERP_SOURCE)
    store.upsert("xyz:MU", flat(et(2026, 10, 10, 0), et(2026, 10, 11, 16), 51.0), PERP_SOURCE)
    store.upsert("ES=F", flat(et(2026, 10, 9, 12), et(2026, 10, 9, 17), 6000.0), "yfinance")
    store.upsert("xyz:SP500", flat(et(2026, 10, 9, 16), et(2026, 10, 10, 0), 200.0), PERP_SOURCE)
    store.upsert("xyz:SP500", flat(et(2026, 10, 10, 0), et(2026, 10, 11, 16), 199.0), PERP_SOURCE)
    store.upsert("BTC-USD", flat(et(2026, 10, 9, 12), et(2026, 10, 9, 16), 60000.0), "yfinance")
    store.upsert("BTC-USD", flat(et(2026, 10, 9, 16), et(2026, 10, 11, 17), 61200.0), "yfinance")
    return store


def weekend_news() -> list[NewsItem]:
    return [
        NewsItem("Friday afternoon story", "https://n.example/fri", et(2026, 10, 9, 14), source="Reuters", symbols=("MU",)),
        NewsItem("Saturday export-control headline", "https://n.example/sat", et(2026, 10, 10, 10), source="Bloomberg",
                 symbols=("MU",)),
    ]


class FakeProvider(ChatProvider):
    kind = "fake"

    def __init__(self, text):
        super().__init__("fake", "fake-model")
        self.text, self.calls = text, []

    async def complete(self, **kw):
        self.calls.append(kw)
        return LLMResult(text=self.text, model=self.model)


class FakeFed:
    async def snapshot(self, now=None):
        return SimpleNamespace(lines=lambda tz, k=3: ["- 2026-10-28 议息：Kalshi 不变 90% · 降息 25bp 10%"])


def builder(settings, calendar, *, llm=None, fed=None, storage=None):
    m = build_market(calendar)
    hub = NewsHub([FakeNewsSource(weekend_news())], settings.universe)
    return BriefBuilder(settings, calendar, FakePriceSource(m), hub, None, storage or Storage(":memory:"),
                        llm or LLMClient(settings.llm, providers={}), bars=seeded_store(), fed=fed)


async def test_weekend_snapshot_lines(settings, calendar):
    b = builder(settings, calendar)
    lines = await b._weekend_snapshot(SUN)
    text = "\n".join(lines)
    assert lines[0].startswith("- 这段休市：10-10 周六 至 10-11 周日")
    assert "不是标的本身的成交" in text
    mu = next(x for x in lines if x.startswith("- MU："))
    assert "合约折算 +2.00%（≈ $102.00，" in mu and "倍日常波动" in mu and "较周五 19:00 的 $100.00" in mu
    spx = next(x for x in lines if x.startswith("- 标普500"))
    assert "（ES=F，合约 SP500）：合约折算 -0.50%（≈ 5,970.00）" in spx and "较周五 16:00 的 6,000.00" in spx
    btc = next(x for x in lines if x.startswith("- 比特币"))
    assert "本身 7×24 交易，不是合约" in btc and "+2.00%" in btc and "较周五 15:00" in btc
    gap = next(x for x in lines if x.startswith("- 周末没有行情："))
    assert "美债10年" in gap and "VIX" in gap and "（没有周末合约）" in gap
    assert "SNDK" in gap and "SKHY" in gap and "（合约没有数据）" in gap  # 有合约、库里没数据


async def test_weekend_snapshot_after_reopen_shows_the_actual_gap(settings, calendar):
    b = builder(settings, calendar)
    # 周日 20:00 起的夜盘（存在 MU 下的 hyperliquid）不算“实际跳空”——它就是同一个合约；实际跳空是周一 04:00 的盘前正股
    b.bars.upsert("MU", flat(et(2026, 10, 11, 20), et(2026, 10, 11, 21), 101.0), "hyperliquid")
    b.bars.upsert("MU", flat(et(2026, 10, 12, 4), et(2026, 10, 12, 5), 101.0), "yfinance")
    lines = await b._weekend_snapshot(et(2026, 10, 12, 9))  # 周一平日手动运行：讲最近一段休市
    mu = next(x for x in lines if x.startswith("- MU："))
    assert "已重开，开盘实际 +1.00%（周一 03:00）" in mu  # 读者在芝加哥：美东 04:00 = 03:00
    assert "到周一 04:00 实际 +1.00%" in mu


async def test_fallback_without_llm(settings, calendar):
    storage = Storage(":memory:")
    b = builder(settings, calendar, fed=FakeFed(), storage=storage)
    storage.mark_seen([weekend_news()[1]])  # 周六的周报标过已读：周末简报照样要
    res = await b.build("weekend", now=SUN)
    body = res.message.body
    assert res.message.title == "🧭 周末简报 · 10-11 周日" and not res.used_llm
    assert body.startswith("**周末行情（合约折算）**") and "**议息概率**" in body and "Kalshi 不变 90%" in body
    assert "Saturday export-control headline" in body and "Friday afternoon story" not in body  # 新闻从休市前的收盘起
    assert "10-10 09:00" in body  # 跨几天的新闻带日期
    assert "盘中异动" not in body
    assert b.window_start("weekend", SUN) == et(2026, 10, 9, 16)


async def test_weekend_prompt_with_llm(settings, calendar):
    cfg = settings.llm.model_copy(update={"tasks": LLMTasks(brief=["fake"], attribution=["fake"], events=["fake"])})
    llm = LLMClient(cfg, providers={"fake": FakeProvider("周末合约折算小幅上涨。\n**MU**\n- 出口管制消息 [1]")})
    b = builder(settings, calendar, llm=llm, fed=FakeFed())
    res = await b.build("weekend", now=SUN)
    assert res.used_llm and "[Bloomberg](https://n.example/sat)" in res.message.body
    prompt = llm.providers["fake"].calls[0]["prompt"]
    assert prompt.startswith("这是【周末简报】") and "不要写成“股价涨了 x%”" in prompt
    assert "【周末行情（合约折算）】" in prompt and "- MU：合约折算 +2.00%" in prompt
    assert "【议息概率】" in prompt and "【盘中异动记录】" not in prompt


async def test_without_bar_store_or_fed(settings, calendar):
    b = builder(settings, calendar)
    b.bars, b.fed = None, None
    lines = await b._weekend_snapshot(SUN)
    assert lines[-1] == "- 没有分钟线库，取不到周末合约"
    assert await b._fed_lines(SUN) == []


async def test_fed_failure_is_one_line(settings, calendar):
    class Broken:
        async def snapshot(self, now=None):
            raise RuntimeError("down")

    b = builder(settings, calendar, fed=Broken())
    assert await b._fed_lines(SUN) == ["- 议息概率取不到：RuntimeError"]


# ───────── 命令行、设置、网页 ─────────


def test_cli_at_is_preview_only_and_weekend_only(settings):
    ns = argparse.Namespace(at="2026-12-20 16:30", send=False, kind="weekend")
    assert _brief_at(ns, settings) == et(2026, 12, 20, 17, 30)  # 本地（芝加哥）16:30 = 美东 17:30
    assert _brief_at(argparse.Namespace(at=None, send=True, kind="weekend"), settings) is None
    for bad in (argparse.Namespace(at="2026-12-20 16:30", send=True, kind="weekend"),
                argparse.Namespace(at="2026-12-20 16:30", send=False, kind="premarket"),
                argparse.Namespace(at="12-20", send=False, kind="weekend")):
        with pytest.raises(SystemExit):
            _brief_at(bad, settings)


def test_settings_defaults_and_schema(settings):
    from tickersentinel import settings_schema as ss
    from tickersentinel.config import Briefs

    w = Briefs().weekend
    assert (w.enabled, w.minutes_before_reopen, w.min_days) == (True, 150, 2)
    assert settings.briefs.weekend.minutes_before_reopen == 150
    keys = {f.key: f for f in ss.FIELDS}
    for k in ("briefs.weekend.enabled", "briefs.weekend.minutes_before_reopen", "briefs.weekend.min_days"):
        assert keys[k].group == "schedule" and keys[k].apply == "hot"


def test_web_archive_knows_the_weekend_kind():
    assert bd.KIND_NAMES["weekend"] == "周末" and bd.FULL_NAMES["weekend"] == "周末简报"
    assert bd.kind_of_title("🧭 周末简报 · 12-20 周日") == "weekend"
    assert bd.kind_of_title("📅 周报 · 12-19 周六") == "weekly"


def test_job_label():
    from tickersentinel.app import job_label

    assert job_label("brief:weekend") == "周末简报"


async def test_seoul_times_are_written_in_seoul_time(settings, calendar):
    """首尔的锚点按首尔时间、带市场名写（“首尔周五 15:00”），不写成读者时区的“周五 00:00”。"""
    from zoneinfo import ZoneInfo

    kst = ZoneInfo("Asia/Seoul")
    b = builder(settings, calendar)
    b.bars.upsert("^KS11", flat(datetime(2026, 10, 9, 9, tzinfo=kst), datetime(2026, 10, 9, 15, tzinfo=kst), 2600.0), "yfinance")
    b.bars.upsert("xyz:KR200", flat(et(2026, 10, 8, 20), et(2026, 10, 11, 16), 400.0), PERP_SOURCE)
    lines = await b._weekend_snapshot(SUN)
    ks = next(x for x in lines if "（^KS11，合约 KR200）" in x)
    assert "较首尔周五 15:00 的 2,600.00" in ks


def test_minutes_before_reopen_leaves_room_for_the_watchdog():
    """看门狗过了定时点 10 分钟才补发、截止是重开：离重开不到 30 分钟的定时点补不上，不让设。"""
    from pydantic import ValidationError

    from tickersentinel.config import WeekendBrief

    with pytest.raises(ValidationError):
        WeekendBrief(minutes_before_reopen=5)
    assert WeekendBrief(minutes_before_reopen=30).minutes_before_reopen == 30
