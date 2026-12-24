"""组装所有模块，并提供常驻运行入口。"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import signal
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from tickersentinel.agents.attribution import Attributor
from tickersentinel.agents.brief import BriefBuilder, BriefKind
from tickersentinel.agents.chat import ChatAgent, IncomingMessage
from tickersentinel.barstore import BarStore
from tickersentinel.config import Settings
from tickersentinel.events.digest import EventDigest
from tickersentinel.events.hub import EventHub
from tickersentinel.jobs.collect import BarCollector
from tickersentinel.jobs.monitor import IntradayMonitor
from tickersentinel.jobs.night_sip import night_sources
from tickersentinel.jobs.sip_repair import sip_source
from tickersentinel.llm.client import LLMClient, provider_key_env
from tickersentinel.market_calendar import MarketCalendar
from tickersentinel.models import Message
from tickersentinel.news.hub import NewsHub
from tickersentinel.notify import build_notifier
from tickersentinel.notify.recording import RecordingNotifier
from tickersentinel.scope.chat import ScopeChat
from tickersentinel.secrets_store import CUSTOM_KEY_RE, EnvFile, apply_to_process, default_env_path
from tickersentinel.settings_schema import hot_keys, restart_keys
from tickersentinel.sources.fed_odds import FedOddsSource
from tickersentinel.sources.macro import MacroSource
from tickersentinel.sources import (
    build_dart, build_event_sources, build_news_sources, build_price_source, build_sec, korea_source,
)
from tickersentinel.storage import Storage
from tickersentinel.timeutil import fmt_local, parse_hhmm, utcnow

log = logging.getLogger(__name__)

DIGEST_SKIPPED_KEY = "events:digest_skipped"
BRIEF_DONE_KEY = "brief_done:{kind}"  # 改定时简报的时间之前今天已经发过：值是本地日期（brief_sent_today 认它）
CATCH_UP_GRACE = timedelta(minutes=10)  # 过了定时点这么久还没发，才算“错过”（给正常的定时任务留时间）
CATCH_UP_ATTEMPTS = 3  # 同一份简报当天最多补发几次（生成失败时不至于每 15 分钟报一次错）
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DRAIN_TIMEOUT = 60.0  # 退出时最多等后台归因这么多秒（launchd 默认 20 秒后 SIGKILL，再按一次 Ctrl+C 也能直接退出）


def install_stop_signals(loop: asyncio.AbstractEventLoop, callback) -> list[int]:
    """SIGINT / SIGTERM → callback（优雅退出）。返回装上了的信号（Windows 上装不了）。"""
    out = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, callback)
            out.append(sig)
        except (NotImplementedError, RuntimeError):  # Windows
            pass
    return out


def release_stop_signals(loop: asyncio.AbstractEventLoop, sigs: list[int]) -> None:
    """卸掉 install_stop_signals 装的处理：之后 SIGINT 恢复成抛 KeyboardInterrupt、SIGTERM 恢复成直接结束进程。"""
    for sig in sigs:
        try:
            loop.remove_signal_handler(sig)
        except (NotImplementedError, RuntimeError, ValueError):  # pragma: no cover
            pass


JOB_LABELS = {"brief:premarket": "盘前简报", "brief:close": "收盘简报", "brief:weekly": "周报", "brief:weekend": "周末简报",
              "events:refresh": "刷新事件日历", "events:digest": "事件汇总"}


def job_label(job_id: str) -> str | None:
    """调度任务的中文名（网页的“接下来”）；内部任务（日程规划、看门狗、每分钟检测）不列。"""
    return next((v for k, v in JOB_LABELS.items() if job_id == k or job_id.startswith(k + ":")), None)


RESTART_SHOW = 8  # 提醒里最多列几项改动


def changed_settings(old: dict, new: dict, prefix: str = "") -> list[str]:
    """两份配置（model_dump 出来的 dict）哪些项不一样，按“节.项”列出（逐层比到最底下的值；列表整个比）。"""
    out: list[str] = []
    for key in sorted(set(old) | set(new), key=str):
        a, b = old.get(key), new.get(key)
        path = f"{prefix}{key}"
        if isinstance(a, dict) and isinstance(b, dict):
            out += changed_settings(a, b, path + ".")
        elif a != b:
            out.append(path)
    return out


def restart_notice(changed: list[str]) -> str:
    """“settings.yaml 改了 bars.extra_symbols，要重启 tsen run 才生效”。"""
    shown = "、".join(changed[:RESTART_SHOW]) + (f" 等 {len(changed)} 项" if len(changed) > RESTART_SHOW else "")
    return f"settings.yaml 改了 {shown}，要重启 tsen run 才生效（监控范围以外的改动不会热更新）"


@dataclass
class SettingsApplied:
    """一次设置改动的结果：applied = 已经在运行中生效的点路径；restart = 要重启 tsen run 才生效的（也记进 App.pending_restart）。"""

    applied: list[str] = field(default_factory=list)
    restart: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, list[str]]:
        return {"applied": list(self.applied), "restart": list(self.restart)}


LLM_BLOCKS = ("llm.providers", "llm.tasks")  # 整块换、再 LLMClient.reconfigure 的两块


def set_in_place(target: BaseModel, source: BaseModel, path: str) -> str:
    """把 source 上点路径 path 的值原地写到 target 的同一处（逐级 getattr 到父对象再 setattr）。
    很多模块构造时存了子对象（self.cfg = settings.attribution 之类），换掉整个子对象它们看不到，原地改叶子才看得到。
    路径中途遇到不是 pydantic 模型的值（字典、列表）时，整个换掉那一层。返回实际写的那一层路径。
    Settings 没开 validate_assignment，新值来自整套校验过的新配置，直接赋值。"""
    parts = path.split(".")
    obj_t: Any = target
    obj_s: Any = source
    for i, name in enumerate(parts[:-1]):
        nt, ns = getattr(obj_t, name), getattr(obj_s, name)
        if not (isinstance(nt, BaseModel) and isinstance(ns, BaseModel)):
            setattr(obj_t, name, ns)
            return ".".join(parts[: i + 1])
        obj_t, obj_s = nt, ns
    setattr(obj_t, parts[-1], getattr(obj_s, parts[-1]))
    return path


def _is_process_env_key(name: str, llm_keys: set[str]) -> bool:
    """.env 里改了哪些键要写进运行中的进程（os.environ / settings.secrets）：Secrets 的字段、大模型档案的密钥。
    TICKERSENTINEL_* 和其他不认识的键（代理、路径……）不碰，只记“要重启”。"""
    from tickersentinel.config import Secrets

    if name.startswith("TICKERSENTINEL_"):
        return False
    return name.lower() in Secrets.model_fields or name in llm_keys or bool(CUSTOM_KEY_RE.match(name))


@dataclass
class Incident:
    """一次推送过“出错”提醒、还没恢复的故障（盘中检测、分钟线采集、配置读不通、飞书同步）。
    恢复后推一条“已恢复”挂在那条提醒下面（reply_to），读者不用再去查是不是还坏着。只在内存里：重启就清空。"""

    since: datetime  # 从什么时候开始失败的（第一次失败的时刻；拿不准时是提醒的时刻）
    message_id: str | None  # 那条“出错”提醒的平台消息 ID（console 渠道、发送失败时为 None）
    what: str  # 恢复消息里的说法，例如“盘中检测”


class App:
    TICK_FAILURE_ALERT = 5  # 盘中检测连续失败多少次后推送一条错误提醒

    def __init__(self, settings: Settings, *, dry_run: bool = False, copy_db: bool = False,
                 env_path: Path | None = None):
        """dry_run=True：只打印到终端、使用内存数据库，不影响正式运行的状态（已读新闻、冷却记录等）。
        copy_db=True（只在 dry_run 时有效）：内存数据库从正式库复制一份，能读到历史异动、事件日历（tsen ask 预览用），
        写入仍只在内存里。env_path：盯着的 .env（默认数据目录下的；测试传临时文件）。"""
        self.settings = settings
        self.dry_run = dry_run
        path = settings.resolve_path(settings.storage.sqlite_path)
        if not dry_run:
            self.storage = Storage(path)
        else:
            self.storage = Storage.in_memory_copy(path) if copy_db else Storage(":memory:")
        self.calendar = MarketCalendar("XNYS")
        self.prices = build_price_source(settings)
        sec = build_sec(settings)  # 新闻（公告）与事件（Form 144、6-K）共用一个 SEC 客户端，限速全局有效
        # 韩国 DART 同样一个客户端：新闻（公告）与事件（业绩说明会、内部人交易计划）共用额度和缓存；预览模式不下载代码表
        self.dart = build_dart(settings, read_only=dry_run)
        self.news = NewsHub(build_news_sources(settings, sec, self.dart), settings.universe)
        self.events = EventHub(settings, build_event_sources(settings, sec, self.dart, read_only=dry_run), self.storage)
        self.llm = LLMClient(settings.llm)
        self.digest = EventDigest(settings, self.events, self.storage, self.llm)
        # 每条推送都记进 messages 表（网页的消息流从这里读），发送失败照样抛出、补发逻辑不变
        self.notifier = RecordingNotifier(build_notifier(settings, force_console=dry_run, log=not dry_run), self.storage)
        self.attributor = Attributor(settings, self.news, self.llm, events=self.events)
        # 分钟线库（决策 21）：预览 / dry_run 只读打开正式库（还没有就是空的内存库），不采集
        bars_path = settings.resolve_path(settings.storage.bars_path)
        self.bars = BarStore.open_readonly(bars_path) if dry_run else BarStore(bars_path)
        # 议息概率（macro.fed_odds）：ZQ 期货读分钟线库（采集在跑时），会议日期读事件表；挂在宏观快照上
        self.fed = (FedOddsSource(settings, storage=self.storage, bars=self.bars)
                    if settings.macro.enabled and settings.macro.fed_odds.enabled else None)
        self.macro = MacroSource(settings, self.calendar, fed=self.fed) if settings.macro.enabled else None
        # 周末简报读分钟线库里的周末合约（决策 27）和议息概率
        self.briefs = BriefBuilder(settings, self.calendar, self.prices, self.news, self.events, self.storage, self.llm,
                                   bars=self.bars, fed=self.fed)
        self.collector = (BarCollector(settings, self.calendar, self.bars, night=self.prices, macro=self.macro,
                                       korea=korea_source(self.prices), sip=sip_source(settings),
                                       night_sip=night_sources(settings))
                          if settings.bars.enabled and not dry_run else None)
        self.monitor = IntradayMonitor(settings, self.calendar, self.prices, self.storage, self.notifier, self.attributor,
                                       macro=self.macro)
        # /scope：在飞书里调监控范围（确认后写入配置并立即生效）；预览（dry_run）只看不写
        self.scope = ScopeChat(settings, self.storage, self.prices, self.llm, on_change=self.apply_scope, readonly=dry_run)
        self.chat = ChatAgent(settings, self.llm, self.storage, prices=self.prices, news=self.news,
                              events=self.events, calendar=self.calendar, macro=self.macro, scope=self.scope)
        self._scope_sig = self.scope_signature()  # 配置文件的修改时间：tsen scope / 手工改了文件，一分钟内自动读到
        # 设置的热应用（App.apply_settings）：要重启才生效的 settings.yaml 改动（每次按“磁盘 vs 运行中”重算，改回去就消失）
        self._restart_settings: list[str] = []
        # .env：一分钟内读到改动；和启动时不一样的键（除了大模型档案的密钥，那些热应用）记成 env:<KEY> 要重启
        self.env_path = Path(env_path) if env_path is not None else default_env_path()
        self._env_sig = self.env_signature()
        self._env_values = self._read_env() or {}
        self._env_boot = dict(self._env_values)
        self._env_bad_sig: tuple | None = None  # 读不通的那个版本已经记过日志（每个版本只记一次）
        self._env_changed: set[str] = set()
        self.planner = None  # run_forever 里设上：定时任务的设置改了由它重排
        self._bg: set[asyncio.Task] = set()
        self._tick_failures = 0
        self._tick_fail_since: datetime | None = None  # 这一段连续检测失败从什么时候开始
        self._incidents: dict[str, Incident] = {}  # 推送过“出错”、还没恢复的故障（key：monitor / bars / config / feishu:<部分>）
        self._collect_alerted = False  # 这一段连续采集失败已经提醒过
        self._collect_alert_ok: datetime | None = None  # 提醒时采集最后一次成功的时刻（之后又成功过就重新计）
        self._briefs_running: set[str] = set()
        # 正在生成时定时点被改过的简报：这一份发出去后记成“今天已发”（BRIEF_DONE_KEY），按新时间排的那一次不再发第二份；
        # 这一份失败了就不记，新时间照常补上
        self._briefs_moved: set[str] = set()
        self._digest_running = False  # 事件汇总正在生成：定时任务和看门狗不会同时各推一份
        self.feishu = self._build_feishu_sync()  # 飞书日历 / 多维表格同步；未开启时为 None
        self.started_at = utcnow()
        self.last_tick_at: datetime | None = None
        self.last_tick_ok: bool | None = None
        self.scheduler = None  # run_forever 里设上：网页的“接下来的任务”从这里读
        self.web = None  # 网页（web/server.WebHandle）；没启动时是原因字符串

    async def __aenter__(self) -> "App":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    # ───────── 被调度的任务 ─────────

    def brief_sent_today(self, kind: str, now: datetime | None = None) -> bool:
        """今天这种简报发过没有：只认今天定时点之后生成的那份。早上手动 tsen brief premarket --send 的那份不算，
        否则它会把当天的定时简报和补发都挡掉。今天不排这种简报时（周报不在今天）按日期判断。"""
        now = now or utcnow()
        tz = self.settings.tz
        if self.storage.kv_get(BRIEF_DONE_KEY.format(kind=kind)) == now.astimezone(tz).date().isoformat():
            return True  # 今天按改之前的时间已经发过（之后在设置里改到了更晚的时间：不再发第二份）
        last = self.storage.last_brief_at((kind,))
        if last is None:
            return False
        due = next((d for k, d, _ in self.brief_windows(now) if k == kind), None)
        if due is not None:
            return last >= due
        return last.astimezone(tz).date() == now.astimezone(tz).date()

    async def run_brief(self, kind: BriefKind, *, force: bool = False, now: datetime | None = None) -> None:
        """定时任务和看门狗都会调用：同一种简报每天最多发一份、不会同时生成两份。
        force=True（命令行 tsen brief --send）时照发。"""
        now = now or utcnow()
        if not force and (kind in self._briefs_running or self.brief_sent_today(kind, now)):
            log.info("%s 简报今天已经发过（或正在生成），跳过", kind)
            return
        self._briefs_running.add(kind)
        try:
            res = await self.briefs.build(kind, now=now)
            mid = await self.notifier.send(res.message)
            self.storage.mark_seen(res.items, context=kind)
            self.storage.record_brief(kind, res.message.title, res.message.body, mid, at=now)
            if not force and kind in self._briefs_moved:
                self.storage.kv_set(BRIEF_DONE_KEY.format(kind=kind), now.astimezone(self.settings.tz).date().isoformat())
        except Exception as exc:
            log.exception("生成或发送 %s 简报失败", kind)
            await self._notify_error(f"{kind} 简报失败：{type(exc).__name__}: {exc}")
        finally:
            self._briefs_running.discard(kind)
            self._briefs_moved.discard(kind)

    async def catch_up(self, now: datetime | None = None) -> None:
        """看门狗（每 15 分钟）：补上因为休眠、重启、生成失败而错过的事件刷新、事件汇总和简报。"""
        now = now or utcnow()
        await self.catch_up_events(now)
        await self.catch_up_briefs(now)
        await self.sync_feishu_alerts(now)  # 收盘后完成的归因、之前失败的写入在这里补上；顺便拉回标注

    def brief_windows(self, now: datetime) -> list[tuple[str, datetime, datetime]]:
        """今天每种简报的（定时点，补发截止时间）：盘前简报只在开盘前补，收盘简报收盘后 6 小时内，周报当天 12 小时内，
        周末简报在 now 所在的那段休市里、美股夜盘重开之前（jobs/scheduler.weekend_window）。"""
        from tickersentinel.jobs.scheduler import weekend_window

        b, tz = self.settings.briefs, self.settings.tz
        local = now.astimezone(tz)
        today = local.date()
        session = self.calendar.session(today)
        out: list[tuple[str, datetime, datetime]] = []
        if b.premarket.enabled and (session is not None or not b.premarket.trading_days_only):
            due = datetime.combine(today, time(*parse_hhmm(b.premarket.time)), tzinfo=tz)
            out.append(("premarket", due, session.open if session else due + timedelta(hours=4)))
        if b.close.enabled and session is not None:
            due = session.close + timedelta(minutes=b.close.minutes_after_close)
            out.append(("close", due, due + timedelta(hours=6)))
        if b.weekly.enabled and _WEEKDAYS[local.weekday()] == b.weekly.day_of_week:
            due = datetime.combine(today, time(*parse_hhmm(b.weekly.time)), tzinfo=tz)
            out.append(("weekly", due, due + timedelta(hours=12)))
        if (wk := weekend_window(self.settings, self.calendar, now)) is not None:
            out.append(("weekend", *wk))
        return out

    async def catch_up_briefs(self, now: datetime | None = None) -> None:
        now = now or utcnow()
        today = now.astimezone(self.settings.tz).date().isoformat()
        for kind, due, deadline in self.brief_windows(now):
            if not (due + CATCH_UP_GRACE <= now < deadline):
                continue
            if kind in self._briefs_running or self.brief_sent_today(kind, now):
                continue
            key = f"brief_attempts:{kind}:{today}"
            attempts = int(self.storage.kv_get(key) or 0)
            if attempts >= CATCH_UP_ATTEMPTS:
                continue
            self.storage.kv_set(key, str(attempts + 1))
            log.info("补发错过的 %s 简报（原定 %s）", kind, due.astimezone(self.settings.tz).strftime("%H:%M"))
            await self.run_brief(kind, now=now)  # type: ignore[arg-type]

    async def refresh_events(self, now: datetime | None = None) -> None:
        try:
            res = await self.events.refresh(now)
            if res.errors:
                log.warning("部分事件来源失败：%s", res.errors)
            await self.sync_feishu_calendar(now)
        except Exception as exc:
            log.exception("刷新事件日历失败")
            await self._notify_error(f"事件日历刷新失败：{type(exc).__name__}: {exc}")

    async def send_event_digest(self, now: datetime | None = None) -> None:
        """每晚的事件汇总：先刷新一次日历，再看明天有没有事件、有没有新增 / 改期，有才推送。
        定时任务和看门狗都会调用（Mac 在 20:00 之后醒来时两个同一刻到期）：正在生成时另一个直接跳过。"""
        if self._digest_running:
            log.info("事件汇总正在生成，跳过")
            return
        if self._digest_done_today(now or utcnow()):
            # 生成中途在设置页把时间改晚：新排的 cron 今天又会触发一次（改的时候这份还没发出、不算“今天已发”）
            log.info("今天的事件汇总已经发过（或检查过、无须推送），跳过")
            return
        self._digest_running = True
        try:
            await self.events.refresh(now)
            await self.sync_feishu_calendar(now)
            msg = await self.digest.build(now)
            if msg is None:
                log.info("事件日历没有新内容，今晚不推送")
                # 记下“今天已经检查过、无须推送”，看门狗就不会反复补跑
                self.storage.kv_set(DIGEST_SKIPPED_KEY, (now or utcnow()).astimezone(self.settings.tz).date().isoformat())
                return
            await self.notifier.send(msg)
            self.digest.mark_sent()
        except Exception as exc:
            log.exception("事件汇总失败")
            await self._notify_error(f"事件汇总失败：{type(exc).__name__}: {exc}")
        finally:
            self._digest_running = False

    async def catch_up_events(self, now: datetime | None = None) -> None:
        """看门狗（每 15 分钟）：日历超过 12 小时没刷新就刷新；过了汇总时间 4 小时内、今天还没汇总过就补发。
        Mac 休眠时定时任务会整体顺延，错过 1 小时宽限就被跳过，靠这里补上。"""
        ev, tz = self.settings.events, self.settings.tz
        now = now or utcnow()
        last = self.events.last_refresh()
        if last is None or now - last > timedelta(hours=12):
            await self.refresh_events(now)
        if not ev.digest.enabled:
            return
        local = now.astimezone(tz)
        h, m = parse_hhmm(ev.digest.time)
        due = datetime.combine(local.date(), time(h, m), tzinfo=tz)
        handled = self._digest_done_today(now)
        # 过了定时点 CATCH_UP_GRACE 才算错过（之前交给定时任务）；一直失败时当天最多补 CATCH_UP_ATTEMPTS 次，和简报一样
        if not (due + CATCH_UP_GRACE <= local < due + timedelta(hours=4)) or handled or self._digest_running:
            return
        key = f"digest_attempts:{local.date().isoformat()}"
        attempts = int(self.storage.kv_get(key) or 0)
        if attempts >= CATCH_UP_ATTEMPTS:
            return
        self.storage.kv_set(key, str(attempts + 1))
        log.info("补发错过的事件汇总（原定 %s）", ev.digest.time)
        await self.send_event_digest(now)

    # ───────── 监控范围热更新（飞书 /scope 确认后立即生效；命令行 / 手工改了配置文件，一分钟内读到） ─────────

    def scope_signature(self) -> tuple:
        cfg, assets, themes = self.settings.paths
        files = [cfg, assets, *(sorted(themes.glob("*.yaml")) if themes.is_dir() else [])]
        out = []
        for f in files:
            try:
                st = f.stat()
                out.append((str(f), st.st_mtime_ns, st.st_size))
            except OSError:
                continue
        return tuple(out)

    def _scope_sig_keeping_settings(self) -> tuple:
        """现在的签名，但 settings.yaml 那一项沿用上次处理过的：apply_scope 只换了 universe，settings.yaml 在那之前被改过、
        还没处理的话（同一分钟里手改了文件、又确认了 /scope 或 /tune），下一次 maybe_reload_scope 照样读到、交给 apply_settings。"""
        cfg = str(self.settings.paths[0])
        kept = [e for e in (self._scope_sig or ()) if e[0] == cfg]
        return tuple(kept + [e for e in self.scope_signature() if e[0] != cfg])

    async def apply_scope(self, new: Settings, *, refresh_events: bool = True) -> list[str]:
        """换成新的监控范围（只换 universe：assets.yaml 与 config/themes/ 的内容；settings.yaml 里其他设置的改动走 apply_settings）。
        返回范围的变化，给读者看。"""
        from tickersentinel.scope.edit import describe_change_effects

        # 只换 universe：阈值变化按“现在的 monitor.price + 新的 assets / 主题”算，和实际生效的一致
        effects = describe_change_effects(self.settings, self.settings.model_copy(update={"universe": new.universe}))
        related = self.settings.events.related

        def event_scope(u) -> tuple:  # 事件日历收集什么、标题里的公司名、只看持仓的来源看哪些代码、事件归到哪只持仓
            return (tuple(u.event_symbols), tuple(sorted(u.filing_symbols)), tuple(sorted(u.holding_listings)),
                    tuple(sorted(u.underlying_map.items())), tuple(sorted(u.event_names(related).items())))

        events_changed = event_scope(self.settings.universe) != event_scope(new.universe)
        self.settings.universe = new.universe
        self.news.universe = new.universe
        self.monitor.reload()
        self.events.update_scope()
        if self.collector is not None:
            self.collector.reload()  # 新加的代码下一轮开始采，并自动补历史
        if self.macro is not None:
            self.macro._cache = None  # 板块指标跟着主题变
        self._scope_sig = self._scope_sig_keeping_settings()
        log.info("监控范围已更新：%s", "；".join(effects) or "没有变化")
        # 新加的公司马上收集一次事件（后台进行）。只调了阈值（网页 /tune、tsen scope tune）时收集范围没变，不刷新：
        # 刷新要把每个事件来源都请求一遍、再同步飞书日历；单独运行的 tsen web 写了配置，tsen run 一分钟内热更新又会做一遍
        # 单独运行的 tsen web 重读配置时不刷新事件日历：交给正在跑的 tsen run 热更新时去做，免得两个进程各请求一遍所有事件来源、
        # 同时写 events 表、出错各推一次（第五轮复查 web-1）
        if not self.dry_run and events_changed and refresh_events:
            task = asyncio.create_task(self.refresh_events())
            self._bg.add(task)
            task.add_done_callback(self._bg.discard)
        return effects

    def job_timeout(self, job: str) -> float:
        """常驻任务一轮最多跑多久（秒）。这些任务 max_instances=1：一轮里某个请求挂住不返回，之后就再也不会跑了，
        而且没有任何提示——所以超时就放弃这一轮（记为失败），下一轮照常开始。各数据源自己都有超时，这里只是兜底，给得很宽。"""
        if job == "monitor":
            return float(max(240, 4 * self.settings.monitor.interval_seconds))
        return float(max(600, 5 * self.settings.bars.collect_seconds))  # bars（看门狗的超时在 jobs/scheduler.py）

    async def collect_bars(self) -> int:
        """分钟线库补一轮（每 bars.collect_seconds 秒，jobs/collect.py）。失败记日志和心跳；
        连续失败 bars.alert_after_failures 轮推一条提醒（每段连续失败只推一次）。"""
        if self.collector is None:
            return 0
        rows = 0
        limit = self.job_timeout("bars")
        try:
            rows = await asyncio.wait_for(self.collector.collect(), limit)
        except Exception as exc:  # 含超时：采集出错不能拖垮常驻进程
            self.collector.status.failures += 1
            why = str(exc) or f"超过 {limit / 60:.0f} 分钟还没完成，放弃了这一轮"
            self.collector.status.last_error = f"{type(exc).__name__}: {why}"
            log.error("分钟线采集失败：%s", self.collector.status.last_error, exc_info=not isinstance(exc, TimeoutError))
        await self._alert_collect_failures()
        return rows

    async def _alert_collect_failures(self) -> None:
        st, n = self.collector.status, self.settings.bars.alert_after_failures
        # 提醒之后成功过一轮（包括网页上点“现在补抓”，那一轮不经过这里）：下一段连续失败再提醒
        if self._collect_alerted and st.last_ok != self._collect_alert_ok:
            self._collect_alerted = False
            await self._notify_recovered("bars", "缺的这一段会在下一轮自动补上。")
        if n and st.failures >= n and not self._collect_alerted:
            self._collect_alerted = True
            self._collect_alert_ok = st.last_ok
            mins = round(st.failures * self.settings.bars.collect_seconds / 60)
            since = utcnow() - timedelta(seconds=st.failures * self.settings.bars.collect_seconds)
            await self._notify_incident(
                "bars", "分钟线采集", since,
                f"分钟线采集已连续失败 {st.failures} 轮（约 {mins} 分钟）：{st.last_error or '原因见日志'}\n"
                "网页的宏观页、走势图会缺这一段，恢复后自动补上。盘中检测自己取数，"
                "但用的是同一批数据源（例如夜盘的 Hyperliquid）：它要是也受了影响，会另外提醒“盘中检测已连续失败”。")

    async def maybe_reload_scope(self, *, notify: bool = True) -> None:
        """配置文件变了就重新读。读不通（正在编辑、写错了）只提醒一次，继续按原来的范围运行，改好后自动读到。
        监控范围（assets.yaml、themes/）变了走 apply_scope；settings.yaml 的其他改动交给 apply_settings：能热应用的立即生效，
        其余记进 pending_restart（心跳、/api/status 的 restart_required）、记一行日志，不再当“出错”推送。
        .env 也在这里盯着（reload_env）。notify=False：只记日志、不推送（单独运行的 tsen web 用：推送由正在运行的 tsen run 自己发，不重复）。"""
        try:
            self.reload_env()
        except Exception:  # .env 读不通不能耽误配置热更新和检测
            log.exception("读取 .env 的改动失败")
        sig = self.scope_signature()
        if sig == self._scope_sig:
            return
        self._scope_sig = sig
        from tickersentinel.config import load_settings

        try:
            new = load_settings(self.settings.paths[0], load_env=False)
        except Exception as exc:
            log.warning("配置文件读不通，还按原来的范围运行：%s", exc)
            if not notify:
                return
            await self._notify_incident(
                "config", "配置文件", utcnow(),
                f"配置文件读不通，还按原来的监控范围运行；改好后会自动重新读取：{type(exc).__name__}: {exc}")
            return
        if notify:
            await self._notify_recovered("config", "已按改好的配置运行。")
        new.secrets = self.settings.secrets
        new.apply_overrides(self.settings)  # 运行时的覆盖（worktree 沙盒的推送渠道……）不算 settings.yaml 的改动
        applied = self.apply_settings(new, source="file")
        if self.settings.universe.model_dump() == new.universe.model_dump():  # 只改了 settings.yaml：不重载范围
            return
        effects = await self.apply_scope(new, refresh_events=notify)
        if notify and effects:
            extra = [f"（{restart_notice(applied.restart)}）"] if applied.restart else []
            body = "\n".join([*(f"- {x}" for x in effects), *extra])
            try:
                await self.notifier.send(Message(title="🔧 监控范围已更新", body=body, kind="info"))
            except Exception:
                log.exception("监控范围更新的提醒没发出去")

    # ───────── 设置的热应用（设置页、手改 settings.yaml、.env） ─────────

    @property
    def pending_restart(self) -> list[str]:
        """要重启 tsen run 才生效的改动：settings.yaml 的点路径（运行中的值和磁盘上的不一样的），加 .env 里和启动时不一样的
        env:<KEY>（大模型档案的密钥热应用，不算）。有序、去重；进程重启后自然清空。"""
        llm_keys = self._llm_env_keys()
        env = [f"env:{k}" for k in sorted(self._env_changed) if k not in llm_keys]
        return list(dict.fromkeys([*self._restart_settings, *env]))

    def apply_settings(self, new: Settings, *, source: str = "ui") -> SettingsApplied:
        """把新读到的配置里能热应用的改动用到运行中的进程（source：ui = 设置页写的；file = 别处改了文件）。
        - 比较运行中的设置和 new（都套了运行时覆盖；universe 不比，监控范围走 apply_scope），按 settings_schema.apply_mode 分；
        - hot：原地改共享的 Settings 的叶子；llm.providers / llm.tasks 整块换后 LLMClient.reconfigure；定时任务交给 Planner.reschedule；
        - restart：记进 pending_restart（每次按“运行中 vs 磁盘”重算：改回原值就不再要重启）。
        new 要带上运行时覆盖（new.apply_overrides(self.settings)），否则覆盖过的项会被当成改动。"""
        from tickersentinel.jobs.scheduler import schedule_kinds

        changed = changed_settings(self.settings.model_dump(exclude={"universe", "secrets"}),
                                   new.model_dump(exclude={"universe", "secrets"}))
        hot, restart = hot_keys(changed), restart_keys(changed)
        kinds = schedule_kinds(hot)
        done = self._done_today(kinds)  # 按改之前的设置判断：今天已经发过的，改到更晚也不再发第二份
        llm_blocks = False
        for key in hot:
            if key.startswith(LLM_BLOCKS):
                llm_blocks = True
                continue
            set_in_place(self.settings, new, key)
        if llm_blocks:
            # 两块一起换：new.llm 是整套校验过的（任务链只引用存在的档案）。LLMClient.cfg 就是 settings.llm 这个对象
            self.settings.llm.providers = new.llm.providers
            self.settings.llm.tasks = new.llm.tasks
            self._sync_llm_env()
            self.llm.reconfigure(self.settings.llm)
        if "chat.enabled" in hot:  # 飞书收到提问先回的那句：对话关了就不回（构造推送渠道时定的）
            inner = getattr(self.notifier, "inner", self.notifier)
            if hasattr(inner, "ack"):
                inner.ack = self.settings.chat.ack if self.settings.chat.enabled else ""
        if kinds:
            # 改的时候正在生成的那份：发出去后再记“今天已发”（run_brief），新时间那一次不发第二份
            self._briefs_moved |= (kinds & self._briefs_running) - done
            today = utcnow().astimezone(self.settings.tz).date().isoformat()
            for kind in done - {"digest"}:
                self.storage.kv_set(BRIEF_DONE_KEY.format(kind=kind), today)
            if self.planner is not None:
                self.planner.reschedule(hot, done_today=done)
        self._restart_settings = restart
        origin = "设置页" if source == "ui" else "settings.yaml"
        if hot:
            log.info("%s 的改动已生效：%s", origin, "、".join(hot))
        if restart:
            log.info("%s", restart_notice(restart))
        if self.scheduler is not None:  # 正在常驻运行：心跳里的 restart_required 马上更新（外壳、网页读它）
            self.write_heartbeat()
        return SettingsApplied(applied=hot, restart=restart)

    async def after_settings_write(self, new: Settings) -> SettingsApplied:
        """设置界面在这个进程里写完 settings.yaml 之后调用（new = SettingsEditor.commit 返回的、按磁盘重新加载的配置）：
        热应用，并把配置文件的签名记成写后的，下一分钟的 maybe_reload_scope 不再处理一遍。
        监控范围同时被别处改了（new.universe 和运行中的不一样）时不动签名，交给 maybe_reload_scope 照常处理范围。"""
        new.secrets = self.settings.secrets
        new.apply_overrides(self.settings)
        sig = self.scope_signature()
        res = self.apply_settings(new, source="ui")
        if self.settings.universe.model_dump() == new.universe.model_dump():
            self._scope_sig = sig
        return res

    def _done_today(self, kinds: set[str]) -> set[str]:
        """这几种定时任务今天（按改之前的设置）是不是已经做过了。"""
        out: set[str] = set()
        now = utcnow()
        for kind in kinds & {"premarket", "close", "weekly", "weekend"}:
            if self.brief_sent_today(kind, now):
                out.add(kind)
        if "digest" in kinds and self._digest_done_today(now):
            out.add("digest")
        return out

    def _digest_done_today(self, now: datetime) -> bool:
        """今天的事件汇总发过了，或者检查过、没有内容（DIGEST_SKIPPED_KEY）。"""
        today = now.astimezone(self.settings.tz).date().isoformat()
        return self.digest.sent_today(now) or self.storage.kv_get(DIGEST_SKIPPED_KEY) == today

    def _sync_llm_env(self) -> None:
        """换了大模型档案之后：新档案读的密钥（手写的、不以 _API_KEY 结尾的名字，如 DEEPSEEK_TOKEN）先出现在 .env 时，
        reload_env 按当时的档案判断不进进程；这里按新档案补进 os.environ（.env 里有、进程里没有，或者和启动时不一样的），
        否则这个档案一直“缺密钥”、也不报要重启（2026-12-13 复查）。"""
        fill = {k: v for k in self._llm_env_keys()
                if (v := self._env_values.get(k)) and (k not in os.environ or k in self._env_changed)
                and os.environ.get(k) != v}
        if fill:
            apply_to_process(fill, self.settings)

    def _llm_env_keys(self) -> set[str]:
        """大模型档案读密钥的环境变量名（.env 里这些键变了热应用：LLMClient.reconfigure）。"""
        return {k for p in self.settings.llm.providers.values() if (k := provider_key_env(p))}

    def env_signature(self) -> tuple | None:
        try:
            st = self.env_path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _read_env(self) -> dict[str, str] | None:
        """.env 的全部键值；文件不在、读不通（非 UTF-8、权限……）为 None——和“文件里真的没有键”（{}）分开。"""
        if not self.env_path.exists():
            return None
        try:
            return EnvFile(self.env_path).values()
        except Exception:
            log.warning("读不了 %s", self.env_path, exc_info=True)
            return None

    def reload_env(self) -> list[str]:
        """.env 变了（设置页写的、手改的）：变了的密钥写进 os.environ 和 settings.secrets（apply_to_process）；
        大模型档案用的密钥 → LLMClient.reconfigure（热应用）；其余和启动时不一样的键记成 env:<KEY> 要重启
        （数据源、推送渠道构造时就拿了密钥）。返回这次变了的键名。"""
        sig = self.env_signature()
        if sig == self._env_sig:
            return []
        now = self._read_env()
        if now is None:
            # 一时读不通（编辑器存了非 UTF-8、权限、保存时文件暂时不在）：不当成“所有键都删了”，进程里的密钥一个都不动；
            # 签名也不更新，修好后（哪怕 mtime 没变，例如只改了权限）下一分钟重新读。每个版本只记一次日志
            if sig != self._env_bad_sig:
                self._env_bad_sig = sig
                log.warning("%s 读不通或不在，先按原来的密钥运行；改好后自动重新读取", self.env_path)
            return []
        self._env_sig, self._env_bad_sig = sig, None
        old, self._env_values = self._env_values, now
        changed = sorted(k for k in set(old) | set(now) if old.get(k, "") != now.get(k, ""))
        boot = self._env_boot
        self._env_changed = {k for k in set(boot) | set(now) if boot.get(k, "") != now.get(k, "")}
        if not changed:
            return []
        llm_keys = self._llm_env_keys()
        to_process = {k: (now.get(k) or None) for k in changed if _is_process_env_key(k, llm_keys)}
        if to_process:
            apply_to_process(to_process, self.settings)
        hot = [k for k in changed if k in llm_keys]
        if hot:
            self.llm.reconfigure(self.settings.llm)
        restart = [k for k in changed if k not in llm_keys]
        log.info(".env 改了 %s%s", "、".join(changed),
                 f"；要重启 tsen run 才生效：{'、'.join(restart)}" if restart else "（已生效）")
        if self.scheduler is not None:
            self.write_heartbeat()
        return changed

    async def monitor_tick(self) -> None:
        try:
            await self.maybe_reload_scope()
        except Exception:  # 热更新出错不能耽误检测
            log.exception("检查配置文件变化失败")
        limit = self.job_timeout("monitor")
        try:
            await asyncio.wait_for(self.monitor.tick(), limit)
            failures, self._tick_failures, self._tick_fail_since = self._tick_failures, 0, None
            self.last_tick_ok = True
            if failures:
                await self._notify_recovered("monitor", f"之前连续失败 {failures} 次。")
        except Exception as exc:  # 含超时（某个请求挂住：放弃这一轮，下一分钟照常检测）
            self._tick_failures += 1
            if self._tick_fail_since is None:
                self._tick_fail_since = utcnow()
            self.last_tick_ok = False
            why = str(exc) or f"超过 {limit / 60:.0f} 分钟还没完成，放弃了这一轮"
            log.error("盘中检测失败（连续第 %d 次）：%s: %s", self._tick_failures, type(exc).__name__, why,
                      exc_info=not isinstance(exc, TimeoutError))
            if self._tick_failures == self.TICK_FAILURE_ALERT:
                await self._notify_incident(
                    "monitor", "盘中检测", self._tick_fail_since or utcnow(),
                    f"盘中检测已连续失败 {self._tick_failures} 次：{type(exc).__name__}: {why}\n"
                    "恢复后会在这条下面跟一条“已恢复”。")
        finally:  # 一组出错时别的组照样推送了：新异动、刚完成的归因照样写进飞书多维表格（后台进行，内容没变不写）
            self.last_tick_at = utcnow()
            self.write_heartbeat()
            self.spawn_feishu_alerts()

    async def heartbeat_tick(self) -> None:
        """不开盘中监控（monitor.enabled: false）时代替 monitor_tick 的那两件事：读到配置文件的改动、写心跳。"""
        try:
            await asyncio.wait_for(self.maybe_reload_scope(), self.job_timeout("monitor"))
        except Exception:  # 含超时：热更新出错不能让心跳停掉
            log.exception("检查配置文件变化失败")
        finally:
            self.write_heartbeat()

    # ───────── 网页（web/）：心跳、上下文 ─────────

    def write_heartbeat(self) -> None:
        """每次检测后写一次运行状态，网页（同进程或单独运行的 tsen web）据此显示“运行中 / 上次检测 …”。"""
        if self.dry_run:
            return
        jobs = []
        if self.scheduler is not None:
            try:
                for job in self.scheduler.get_jobs():
                    name = job_label(job.id)
                    if job.next_run_time is not None and name:
                        jobs.append({"name": name, "at": job.next_run_time.isoformat()})
            except Exception:  # pragma: no cover - 调度器已关闭等
                jobs = []
        jobs.sort(key=lambda j: j["at"])
        hb = {
            "at": utcnow().isoformat(), "pid": os.getpid(), "started_at": self.started_at.isoformat(),
            "last_tick_at": self.last_tick_at.isoformat() if self.last_tick_at else None,
            "last_tick_ok": self.last_tick_ok, "tick_failures": self._tick_failures,
            "channel": getattr(self.notifier, "name", self.settings.notify.provider),
            "price_source": getattr(self.prices, "name", ""),
            "llm": {t: self.llm.describe(t) for t in ("brief", "attribution", "chat")},
            "events_refreshed_at": (lr.isoformat() if (lr := self.events.last_refresh()) else None),
            "web_url": getattr(self.web, "url", None), "next_jobs": jobs[:6],
            "bars": self.collector.status_json() if self.collector is not None else None,
            # 当前段的基线是降级估计的组（段开始时日线 / 夜盘 / 某些代码取不到，jobs/monitor 会过几分钟重估）
            "degraded": self.monitor.degraded_status() if getattr(self, "monitor", None) is not None else {},
            # 设置改了、要重启 tsen run 才生效的项（settings.yaml 的点路径、env:<KEY>）：外壳、网页据此提示“需要重启”
            "restart_required": self.pending_restart,
        }
        try:
            self.storage.kv_set("runtime:heartbeat", json.dumps(hb, ensure_ascii=False))
        except Exception:  # pragma: no cover - 写心跳失败不能耽误检测
            log.debug("写心跳失败", exc_info=True)

    def web_context(self, mode: str = "embedded"):
        from tickersentinel.web.context import WebContext
        from tickersentinel.worktree import feishu_block_reason

        return WebContext(settings=self.settings, storage=self.storage, calendar=self.calendar, prices=self.prices,
                          events=self.events, macro=self.macro, bars=self.bars, collector=self.collector,
                          chat=self.chat, fed=self.fed, mode=mode,  # type: ignore[arg-type]
                          # 网页写了监控范围（持仓页加 / 删持仓、灵敏度页、撤销）之后热更新。单独运行的 tsen web 不刷新事件日历：
                          # 交给正在跑的 tsen run 一分钟内热更新时去做（同 maybe_reload_scope(notify=False)，第五轮复查 web-1）
                          apply_scope=functools.partial(self.apply_scope, refresh_events=mode == "embedded"),
                          app=self, env_path=self.env_path,
                          feishu_blocked=feishu_block_reason(),  # worktree 沙盒里网页上的飞书绑定 / 测试默认不连真实飞书
                          # 灵敏度页用之前先核对配置文件有没有被别处改过（单独运行时没有检测任务替它做；推送留给 tsen run）
                          refresh_scope=functools.partial(self.maybe_reload_scope, notify=mode == "embedded"))

    # ───────── 飞书日历 / 多维表格同步（notify.feishu_sync，默认关闭；失败只记日志，首次失败推送一条提醒） ─────────

    def _build_feishu_sync(self):
        cfg = self.settings.notify.feishu_sync
        if self.dry_run or not (cfg.calendar or cfg.bitable):  # 预览用的内存数据库没有映射，同步会重复建日程
            return None
        try:
            from tickersentinel.feishu import FeishuSync

            return FeishuSync.from_settings(self.settings, self.storage, on_error=self._notify_error,
                                            on_incident=self._feishu_incident)
        except Exception as exc:  # 缺密钥、没装 SDK：都是意料之中的配置问题，不打 traceback
            log.warning("飞书同步没有生效，本次运行不同步飞书日历 / 多维表格：%s: %s", type(exc).__name__, exc)
            return None

    async def sync_feishu_calendar(self, now: datetime | None = None) -> None:
        """事件日历刷新之后调用：把 events 表同步到飞书日历。"""
        if self.feishu is not None and self.settings.notify.feishu_sync.calendar:
            await self.feishu.run_calendar(now)

    def spawn_feishu_alerts(self) -> None:
        """盘中每次检测之后调用：在后台把最近 3 天的异动（新插入、归因 / 补发后更新）写进多维表格。"""
        if self.feishu is not None and self.settings.notify.feishu_sync.bitable:
            try:
                self.feishu.spawn_alerts(since=utcnow() - timedelta(days=3))
            except Exception:  # pragma: no cover - 不能让同步拖垮盘中检测
                log.exception("启动飞书多维表格同步失败")

    async def sync_feishu_alerts(self, now: datetime | None = None) -> None:
        """看门狗（每 15 分钟）：全部异动对一遍账，并每小时把你在飞书里填的 label / notes 拉回 alerts 表。"""
        if self.feishu is not None and self.settings.notify.feishu_sync.bitable:
            await self.feishu.run_alerts(now=now, pull_labels=True)

    async def _notify_error(self, text: str) -> str | None:
        """推一条“出错”提醒，返回平台消息 ID（console 渠道、发送失败时为 None）。"""
        try:
            return await self.notifier.send(Message(title="⚠️ tickersentinel 出错", body=text, kind="error"))
        except Exception:
            log.exception("连错误提醒都发不出去")
            return None

    async def _notify_incident(self, key: str, what: str, since: datetime, text: str) -> None:
        """推“出错”提醒并记下这次故障；同一个故障还没恢复时再提醒（例如配置又改错了一次）沿用第一次的起点和消息。"""
        mid = await self._notify_error(text)
        if key not in self._incidents:
            self._incidents[key] = Incident(since=since, message_id=mid if isinstance(mid, str) else None, what=what)

    async def _notify_recovered(self, key: str, detail: str = "") -> None:
        """这个故障推过“出错”提醒的话，推一条“已恢复”挂在那条下面；没提醒过（失败次数没到提醒的门槛）什么都不发。"""
        inc = self._incidents.pop(key, None)
        if inc is None:
            return
        now = utcnow()
        tz = self.settings.tz
        mins = max(1, round((now - inc.since).total_seconds() / 60))
        span = f"{fmt_local(inc.since, tz, '%H:%M')}–{fmt_local(now, tz, '%H:%M')}"
        body = f"{inc.what}恢复正常：中断约 {mins} 分钟（{span}）。" + (f"{detail}" if detail else "")
        try:
            await self.notifier.send(Message(title="✅ tickersentinel 已恢复", body=body, kind="info",
                                             reply_to=inc.message_id))
        except Exception:
            log.exception("“已恢复”的提醒没发出去")

    async def _feishu_incident(self, part: str, what: str, ok: bool, text: str = "") -> None:
        """飞书同步（日历 / 多维表格）的故障与恢复：FeishuSync 在“第一次提醒失败”和“提醒过之后又成功了”时调用。"""
        key = f"feishu:{part}"
        if ok:
            await self._notify_recovered(key)
        else:
            await self._notify_incident(key, what, utcnow(), text)

    async def _on_message(self, msg: IncomingMessage) -> str | None:
        return await self.chat.handle(msg)

    # ───────── 常驻运行 ─────────

    async def run_forever(self) -> None:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler

        from tickersentinel.jobs.scheduler import Planner

        bind_owner = getattr(self.notifier, "bind_owner_store", None)
        if bind_owner is not None:  # 飞书：群聊里按库里记下的 open_id 认主人，单聊里第一次收到消息时记下主人
            bind_owner(self.storage)
        try:
            await self.notifier.start(self._on_message)
        except Exception:  # 收不到消息不影响推送：记日志，继续运行
            log.exception("推送渠道的消息接收（长连接）启动失败，只能推送、不能回复")
        sched = AsyncIOScheduler(timezone=self.settings.tz)
        planner = Planner(self, sched)
        planned = planner.install()
        sched.start()
        self.scheduler = sched
        self.planner = planner  # 设置页改了定时任务：apply_settings 交给它重排
        await self.start_web()
        self.write_heartbeat()

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        handled = install_stop_signals(loop, stop.set)
        try:
            await self.notifier.send(Message(title="✅ tickersentinel 已启动", body=self._startup_text(planned), kind="info"))
        except Exception:  # 启动时网络抖动不能让整个进程退出
            log.exception("启动消息发送失败")
        log.info("已启动，按 Ctrl+C 退出")
        try:
            await stop.wait()
        finally:
            # 退出过程中再按 Ctrl+C（或再发 SIGTERM）就直接退出：原来一直装着 stop.set，第二次 Ctrl+C 也只是再 set 一次
            release_stop_signals(loop, handled)
            sched.shutdown(wait=False)
            if not isinstance(self.web, (str, type(None))):
                await self.web.stop()
            await self.drain_attribution()

    async def drain_attribution(self, timeout: float = DRAIN_TIMEOUT) -> int:
        """退出前等还没写完的归因（本地模型一次最多 300 秒、还可能换几个供应商），最多 timeout 秒，超时的取消。
        返回取消了几条。原来无限期地等，终端没有任何提示地卡住一到几分钟。"""
        tasks = self.monitor._tasks
        if not tasks:
            return 0
        msg = f"等 {len(tasks)} 条归因写完再退出（最多 {timeout:.0f} 秒；再按一次 Ctrl+C 直接退出）……"
        log.info(msg)
        try:
            # shield：超时时 wait_for 取消的是外层，归因任务由下面统一取消、计数（取消 gather 会连带取消并移除它们）
            await asyncio.wait_for(asyncio.shield(self.monitor.drain()), timeout)
            return 0
        except TimeoutError:
            left = [t for t in tasks if not t.done()]
            for t in left:
                t.cancel()
            await asyncio.gather(*left, return_exceptions=True)
            log.warning("%d 条归因没写完就退出了（快讯已经推送；归因不再补）", len(left))
            return len(left)

    async def start_web(self) -> None:
        """网页随 tsen run 启动；端口被占用、没装依赖都只记下原因（启动消息里写明），不影响监控和推送。"""
        try:
            from tickersentinel.web.server import start_embedded

            self.web = await start_embedded(self.web_context("embedded"))
        except Exception as exc:  # pragma: no cover - 意外：网页起不来不能拖垮常驻运行
            log.exception("网页启动失败")
            self.web = f"没有启动：{type(exc).__name__}: {exc}"

    def _startup_text(self, planned: list[str]) -> str:
        from datetime import timedelta

        from tickersentinel.timeutil import fmt_local, utcnow, weekday_cn

        now, tz = utcnow(), self.settings.tz
        lines = ["今日日程：", *(f"- {p}" for p in planned)] if planned else ["今天没有剩余任务。"]
        nxt = self.calendar.next_session(self.calendar.exchange_date(now))
        if nxt.open <= now:
            nxt = self.calendar.next_session(nxt.day + timedelta(days=1))
        lines.append(f"下一个交易日：{fmt_local(nxt.open, tz, '%m-%d')} {weekday_cn(nxt.open, tz)}，"
                     f"{fmt_local(nxt.open, tz, '%H:%M')} 开盘")
        channel = getattr(self.notifier, "name", self.settings.notify.provider)
        if channel != self.settings.notify.provider and not self.dry_run:  # 缺密钥时退回了终端打印（预览本来就只打印）
            channel += f"（配置的 {self.settings.notify.provider} 不可用，见日志）"
        lines.append(f"推送渠道：{channel}｜行情源：{self.prices.name}｜"
                     f"大模型：简报 {self.llm.describe('brief')}｜归因 {self.llm.describe('attribution')}｜"
                     f"对话 {self.llm.describe('chat')}")
        lines.append(self._feishu_sync_status())
        lines += [f"⚠️ {w}" for w in self.monitor.calendar_warnings(self.calendar.exchange_date(now))]
        if self.web is not None:
            lines.append(f"网页：{self.web}" if isinstance(self.web, str) else f"网页：{self.web.url}")
        return "\n".join(lines)

    def _feishu_sync_status(self) -> str:
        """启动消息里的一行：飞书同步开了没有、是否真的在运行（打开了但缺密钥 / 没装 SDK 时说明没生效）。"""
        cfg = self.settings.notify.feishu_sync
        wanted = [n for n, flag in (("日历", cfg.calendar), ("多维表格", cfg.bitable)) if flag]
        if not wanted:
            return "飞书同步：关闭"
        if self.feishu is None:
            return f"飞书同步：已打开（{'、'.join(wanted)}），但没有生效（缺密钥或没装 lark-oapi，见日志）"
        return f"飞书同步：{'、'.join(wanted)}"

    async def aclose(self) -> None:
        for t in list(self._bg):  # 热更新后启动的后台事件刷新：先停掉，不然会碰到已关闭的数据库，推一条误报
            t.cancel()
        if self._bg:
            await asyncio.gather(*list(self._bg), return_exceptions=True)
        if self.collector is not None:  # 后台补历史：先停掉，不然会写进已关闭的分钟线库
            await self.collector.aclose()
        if self.feishu is not None:  # 不再开始新的同步，等正在跑的同步写完映射再关数据库（超时的取消）
            self.feishu.closing = True
            await self.feishu.drain()
        closers = [self.notifier.stop, self.prices.aclose, self.events.aclose, self.news.aclose, self.llm.aclose]
        if self.fed is not None:
            closers.append(self.fed.aclose)
        if self.dart is not None:  # 新闻源、事件源都不关共享的 DART 客户端（也取消代码表的后台下载）
            closers.append(self.dart.aclose)
        for closer in closers:
            try:
                await closer()
            except Exception:  # pragma: no cover
                log.debug("关闭资源出错", exc_info=True)
        self.storage.close()
        self.bars.close()
