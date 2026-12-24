"""结构化体检（tsen check）与给设置界面用的候选值探针。

两类函数：
- `run_checks(app, groups=None) -> list[Check]`：对一个已经组装好的 App（tsen check 用 `App(settings, dry_run=True)`）逐项检查，
  内容和原来 `tsen check` 打印的逐项对应。每组一个 `check_<组>(app)`；每一项单独兜错、单独限时：一项出错只让这一项变成 bad，
  不影响同组其他项。CLI 只负责渲染（cli.py 的 `_render_checks`），网页 / 向导复用同一批结果。
- `probe_*`：设置界面“测试连接”用。**不读正在运行的对象**：按传入的参数临时建数据源 / 供应商，用完就关；
  错误信息里出现的密钥一律换成 ***（`scrub`）。

Check.status：ok（正常）/ warn（提醒，不算失败）/ bad（失败，tsen check 据此退 1）/ skip（没配置、不适用）。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import shutil
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import httpx

from tickersentinel import paths
from tickersentinel.config import PROJECT_ROOT

if TYPE_CHECKING:  # pragma: no cover
    from tickersentinel.app import App

log = logging.getLogger(__name__)

Status = Literal["ok", "warn", "bad", "skip"]
GROUPS: tuple[str, ...] = ("basics", "secrets", "prices", "news", "events", "fed", "llm", "notify")

# 每一项的总时限（秒）。各数据源自己有请求超时，这里是外面再包一层：请求挂住不返回时，这一项判失败，不让整个体检停摆。
ITEM_TIMEOUT = 120.0
EVENTS_TIMEOUT = 300.0  # 事件日历要真的刷新一次（多个来源、宏观日程），慢
LLM_TIMEOUT = 420.0  # LM Studio 可能要先加载模型（lms load 最多 300 秒）再回答
FEISHU_TIMEOUT = 30.0
PROBE_TIMEOUT = 30.0  # Finnhub / Alpaca / DART / LM Studio 列模型
LMSTUDIO_DEFAULT_URL = "http://127.0.0.1:1234/v1"
MIN_SECRET_LEN = 6  # 比这还短的值不当密钥替换（免得把常见短词换成 ***）


@dataclass
class Check:
    id: str  # 稳定的标识，如 prices.daily.MU、llm.local、notify.channel
    group: str  # GROUPS 之一
    status: Status
    title: str
    detail: str = ""
    hint: str = ""  # 怎么办 / 补充说明

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


# ───────── 公共工具 ─────────


def scrub(text: str, secrets: Iterable[str | None]) -> str:
    """把 text 里出现的密钥值换成 ***（长的先换，免得一个密钥是另一个的前缀时漏掉一截）。"""
    if not text:
        return text
    for value in sorted({s for s in secrets if s and len(s) >= MIN_SECRET_LEN}, key=len, reverse=True):
        text = text.replace(value, "***")
    return text


def _scrubbed(check: Check, secrets: Iterable[str | None]) -> Check:
    vals = list(secrets)
    check.title, check.detail, check.hint = scrub(check.title, vals), scrub(check.detail, vals), scrub(check.hint, vals)
    return check


def _err(exc: BaseException) -> str:
    if isinstance(exc, asyncio.TimeoutError):
        return "超时"
    return f"{type(exc).__name__}: {exc}"


async def _item(group: str, cid: str, title: str, fn: Callable[[], Awaitable[list[Check]]], *,
                timeout: float = ITEM_TIMEOUT, hint: str = "") -> list[Check]:
    """跑一项：出错或超时只把这一项记成 bad（detail 是异常），不往外抛。"""
    try:
        return await asyncio.wait_for(fn(), timeout)
    except asyncio.TimeoutError:
        return [Check(cid, group, "bad", title, f"超时（{timeout:.0f} 秒）", hint)]
    except Exception as exc:  # noqa: BLE001 - 体检：任何错误都只算这一项失败
        log.debug("体检 %s 出错", cid, exc_info=True)
        return [Check(cid, group, "bad", title, _err(exc), hint)]


def _app_secrets(app: Any) -> list[str]:
    """这个 App 用到的全部密钥值（清洗错误信息用）：Secrets 里标成密钥的字段（secrets_store.ENV_KEYS 的 secret；
    不在表里的按密钥算，*_CHAT_ID 除外）+ 大模型档案实际用的密钥。FEISHU_CHAT_ID、联系邮箱这类不是密钥的值不清洗
    （“推送 feishu：…发往 oc_xxx”要照原样显示）。"""
    from tickersentinel.llm.client import provider_key
    from tickersentinel.secrets_store import ENV_KEYS

    secret_flag = {k.name: k.secret for k in ENV_KEYS}
    s = app.settings
    vals = []
    for name in type(s.secrets).model_fields:
        env = name.upper()
        if secret_flag.get(env, not env.endswith("_CHAT_ID")):
            vals.append(s.secrets.get(name))
    for pcfg in s.llm.providers.values():
        vals.append(provider_key(pcfg))
    return [v for v in vals if v]


# ───────── 体检 ─────────


async def run_checks(app: App, groups: Iterable[str] | None = None, *,
                     on_group: Callable[[str, list[Check]], Any] | None = None) -> list[Check]:
    """按 GROUPS 的顺序跑指定的几组（None = 全部）；组函数本身意外出错时这一组只留一条 bad。
    on_group(group, rows)：每跑完一组就回调一次（rows 已清洗；可以是协程函数），tsen check 随出随打，不用等全部跑完。"""
    wanted = list(GROUPS) if groups is None else list(dict.fromkeys(groups))
    unknown = [g for g in wanted if g not in GROUPS]
    if unknown:
        raise ValueError(f"未知的体检分组：{', '.join(unknown)}（可选：{', '.join(GROUPS)}）")
    secrets = _app_secrets(app)
    out: list[Check] = []
    for group in GROUPS:
        if group not in wanted:
            continue
        fn = CHECKS[group]
        try:
            rows = await fn(app)
        except Exception as exc:  # noqa: BLE001 - 一组崩了不影响其他组
            log.warning("体检分组 %s 出错", group, exc_info=True)
            rows = [Check(f"{group}.error", group, "bad", f"体检分组 {group}", _err(exc))]
        rows = [_scrubbed(c, secrets) for c in rows]
        out += rows
        if on_group is not None:
            got = on_group(group, rows)
            if inspect.isawaitable(got):
                await got
    return out


async def check_basics(app: App) -> list[Check]:
    """数据目录、监控范围、行情源与推送渠道（说明性的 ok），交易日历快到期的提醒（warn）。"""
    from tickersentinel.timeutil import utcnow

    s = app.settings
    u = s.universe
    out = [Check("basics.home", "basics", "ok", "数据目录",
                 f"{PROJECT_ROOT}" + ("（源码检出）" if PROJECT_ROOT == paths.source_checkout() else ""))]
    # 主题自己的基准（basket → 整个主题的篮子）；不取第一只持仓的 benchmark_for：它可能是不含它自己的留一法篮子
    themes = "；".join(f"{th.name}（基准 {u.label((th.basket_code if th.basket else th.benchmark.strip()) or '—')}"
                      + (f"，同业 {', '.join(th.peers)}" if th.peers else "") + "）" for th in u.active_themes)
    out.append(Check("basics.scope", "basics", "ok", "时区",
                     f"{s.timezone}｜标的：{', '.join(u.symbols)}｜主题：{themes}（tsen scope 看完整范围）"))
    pc = s.sources.prices
    has_alpaca = _has_alpaca(s)
    extras = []
    if pc.fallback != "none" and pc.fallback != pc.provider:
        extras.append(f"兜底 {pc.fallback}" + ("" if pc.fallback != "alpaca" or has_alpaca else "（缺 key，未启用）"))
    if pc.official_closes:
        extras.append("日线收盘价用 Alpaca SIP" + ("" if has_alpaca else "（缺 key，未启用）"))
    if pc.korea == "naver":
        extras.append("首尔股票分钟线 Naver（兜底 yfinance）")
    out.append(Check("basics.sources", "basics", "ok", "行情源",
                     f"{pc.provider}" + (f"（{'，'.join(extras)}）" if extras else "") + f"｜推送渠道：{s.notify.provider}"))

    async def calendar() -> list[Check]:
        warns = app.monitor.calendar_warnings(app.calendar.exchange_date(utcnow()))
        return [Check(f"basics.calendar.{i}", "basics", "warn", w) for i, w in enumerate(warns)]

    out += await _item("basics", "basics.calendar", "交易日历", calendar)
    return out


async def check_secrets(app: App) -> list[Check]:
    """.env 里每个密钥填了没有（只看有没有，不验证、不回显）。"""
    return [Check(f"secrets.{name}", "secrets", "ok" if present else "skip", name.upper())
            for name, present in app.settings.secrets.present().items()]


def _has_alpaca(s: Any) -> bool:
    return bool(s.secrets.get("alpaca_api_key_id") and s.secrets.get("alpaca_api_secret_key"))


async def check_prices(app: App) -> list[Check]:
    """日线、分钟线、Alpaca 兜底、夜盘、首尔 Naver。"""
    from tickersentinel.timeutil import fmt_local, utcnow

    s = app.settings
    u = s.universe
    pc = s.sources.prices
    now = utcnow()
    out: list[Check] = []
    # 所有会用到的代码都查一遍：监控标的、基准、同业、海外参照（主上市、汇率）
    benches = [m for b in u.benchmarks for m in (u.basket_members(b) or [b])]
    probe = list(dict.fromkeys([*u.symbols, *benches, *u.peers, *u.foreign_refs]))

    async def daily() -> list[Check]:
        res = []
        got = await app.prices.daily_bars(probe, lookback_days=5)
        dfail = getattr(got, "failed", None) or {}  # 组合行情源一路出错时，另一路照样返回（审查 prices-4）
        for sym in probe:
            df = got.get(sym)
            if df is None or df.empty:
                res.append(Check(f"prices.daily.{sym}", "prices", "bad", f"日线 {sym}",
                                 f"取数失败（{dfail[sym][:150]}）" if sym in dfail else "无数据"))
            else:
                res.append(Check(f"prices.daily.{sym}", "prices", "ok", f"日线 {sym}",
                                 f"最新收盘 {df['close'].iloc[-1]:,.2f}（{df.index[-1]:%Y-%m-%d}）"))
        return res

    out += await _item("prices", "prices.daily", "日线", daily)

    async def intraday() -> list[Check]:
        res = []
        bars = await app.prices.intraday_bars(u.intraday_symbols, start=now - timedelta(days=4))
        ifail = getattr(bars, "failed", None) or {}
        for sym in u.intraday_symbols:
            n = len(bars.get(sym, []))
            res.append(Check(f"prices.intraday.{sym}", "prices", "ok" if n else "bad", f"分钟线 {sym}",
                             f"最近 4 天 {n} 根" + (f"（取数失败：{ifail[sym][:150]}）" if not n and sym in ifail else "")))
        return res

    out += await _item("prices", "prices.intraday", "分钟线", intraday)

    if _has_alpaca(s) and pc.provider != "alpaca" and (pc.fallback == "alpaca" or pc.official_closes):
        # 平时走主源，兜底坏了不会被发现：单独探测一次
        from tickersentinel.sources.prices_alpaca import AlpacaPriceSource

        syms = u.intraday_symbols
        for feed, what in (("iex", "实时兜底"), ("sip", "历史兜底 / 官方收盘")):
            title = f"Alpaca {feed.upper()}（{what}）"

            async def alpaca(feed: str = feed, title: str = title) -> list[Check]:
                src = AlpacaPriceSource(s.secrets.get("alpaca_api_key_id"), s.secrets.get("alpaca_api_secret_key"),
                                        feed=feed, timeout=s.sources.http_timeout_seconds)
                try:
                    got = await src.intraday_bars(syms, start=now - timedelta(days=4))
                finally:
                    await src.aclose()
                return [Check(f"prices.alpaca.{feed}", "prices", "ok" if got else "warn", title,
                              "最近 4 天 " + "、".join(f"{x} {len(got.get(x, []))} 根" for x in syms))]

            out += await _item("prices", f"prices.alpaca.{feed}", title, alpaca)

    night_syms = [x for x in u.symbols if s.hours_for(x) == "24x5"]
    if night_syms:  # 夜盘（hours: 24x5）：Hyperliquid 的股票合约，最近 4 天的夜盘 K 线
        if s.sources.night.provider == "none":
            out.append(Check("prices.night", "prices", "warn", "夜盘行情",
                             "sources.night.provider 是 none，24x5 的资产只盯到美东 20:00"))
        else:
            async def night() -> list[Check]:
                res = []
                got = await app.prices.overnight_bars(night_syms, start=now - timedelta(days=4))
                for sym in night_syms:
                    df = got.get(sym)
                    n = 0 if df is None else len(df)
                    last = f"，最新 {df['close'].iloc[-1]:,.2f}（{fmt_local(df.index[-1], s.tz, '%m-%d %H:%M')}）" if n else ""
                    res.append(Check(f"prices.night.{sym}", "prices", "ok" if n else "bad", f"夜盘 {sym}",
                                     f"最近 4 天 {n} 根{last}",
                                     "" if n else "Hyperliquid 上可能没有这只的合约：sources.night.aliases 可以指定合约名"))
                return res

            out += await _item("prices", "prices.night", "夜盘行情（Hyperliquid）", night)

    from tickersentinel.sources import korea_source
    from tickersentinel.sources.prices_naver_kr import is_korean

    kr_syms = [i.symbol for i in u.monitored if is_korean(i.symbol)]
    naver = korea_source(app.prices)
    if kr_syms and naver is not None:  # 首尔股票走 Naver（sources.prices.korea: naver）：直接探测，最近 4 天的 KRX + NXT
        async def korea() -> list[Check]:
            res = []
            got = await naver.intraday_bars(kr_syms, start=now - timedelta(days=4), prepost=True)
            for sym in kr_syms:
                df = got.get(sym)
                n = 0 if df is None else len(df)
                venues = "、".join(f"{v} {c}" for v, c in df["venue"].value_counts().items()) if n else ""
                last = f"，最新 {df['close'].iloc[-1]:,.0f}（{fmt_local(df.index[-1], s.tz, '%m-%d %H:%M')}）" if n else ""
                res.append(Check(f"prices.naver.{sym}", "prices", "ok" if n else "bad", f"首尔分钟线（Naver）{sym}",
                                 f"最近 4 天 {n} 根（{venues}）{last}"))
            return res

        out += await _item("prices", "prices.naver", "首尔分钟线（Naver）", korea, hint="取不到时整段退回 yfinance")
    elif kr_syms and any(s.hours_for(x) == "extended" for x in kr_syms):
        out.append(Check("prices.korea_extended", "prices", "warn", "首尔盘前盘后",
                         "hours: extended 的资产要 sources.prices.korea: naver 才有数据（yfinance 没有 NXT）"))
    return out


async def check_news(app: App) -> list[Check]:
    """逐个新闻源取最近 48 小时；DART 的代码表状态与开关提示。"""
    from tickersentinel.sources import DART_DISABLED_HINT, dart_symbols
    from tickersentinel.timeutil import utcnow

    s = app.settings
    u = s.universe
    now = utcnow()
    out: list[Check] = []
    q = app.news.build_query(u.symbols, now - timedelta(hours=48), now)
    for src in app.news.sources:
        title = f"新闻源 {src.name}"

        async def one(src: Any = src, title: str = title) -> list[Check]:
            items = app.news.relabel(await src.fetch(q), u.symbols)  # 代查的 ADR（SKHY）归回持仓（000660.KS），和实盘一样
            latest = max(items, key=lambda x: x.published_at).title[:50] if items else "—"
            by_sym = "、".join(f"{sym} {sum(sym in i.symbols for i in items)}" for sym in u.symbols)
            return [Check(f"news.{src.name}", "news", "ok" if items else "warn", title,
                          f"48 小时内 {len(items)} 条（{by_sym}）｜最新：{latest}")]

        out += await _item("news", f"news.{src.name}", title, one)
    if not app.news.sources:
        out.append(Check("news.none", "news", "warn", "没有启用任何新闻源"))

    kr = dart_symbols(s)
    if not s.sources.filings.dart.enabled:  # 填了 key 却关着（旧版示例的占位）：提示
        if kr and s.secrets.get("opendart_api_key"):
            out.append(Check("news.dart", "news", "warn", "DART", DART_DISABLED_HINT))
    elif app.dart is not None:  # 韩国 DART：代码表缓存的状态
        out.append(Check("news.dart", "news", "ok" if app.dart.codes.count and app.dart.available else "warn", "DART",
                         f"{app.dart.status(s.tz)}｜首尔代码：{', '.join(kr) or '无'}"))
    elif kr:  # 开着却没 key（仿 BLS）
        out.append(Check("news.dart", "news", "warn", "DART",
                         f"未配置 OPENDART_API_KEY，{', '.join(kr)} 的公告、业绩说明会、内部人交易计划没有收集",
                         "opendart.fss.or.kr 免费申请，见 docs/zh/configuration.md「密钥」"))
    return out


async def check_events(app: App) -> list[Check]:
    """真的刷新一次事件日历（联网、慢），逐来源报条数；BLS 联系邮箱；列出未来 14 天的前 8 条。"""
    from tickersentinel.timeutil import utcnow

    s = app.settings
    if not app.events.sources:
        return [Check("events.none", "events", "warn", "事件日历", "没有启用任何来源")]

    async def refresh() -> list[Check]:
        res = await app.events.refresh()
        out = []
        sparse = {x.name for x in app.events.sources if getattr(x, "sparse", False)}
        for name in [x.name for x in app.events.sources]:
            if name in res.errors:
                out.append(Check(f"events.{name}", "events", "bad", f"事件来源 {name}", str(res.errors[name])))
            else:
                n = res.per_source.get(name, 0)
                out.append(Check(f"events.{name}", "events", "ok" if n or name in sparse else "warn", f"事件来源 {name}", f"{n} 条"))
        mcfg = s.events.macro
        if (mcfg.enabled and set(mcfg.us_data) & {"cpi", "ppi", "jobs", "jolts", "eci"}
                and not s.secrets.get("bls_user_agent")):
            out.append(Check("events.bls", "events", "warn", "事件来源 bls",
                             "未配置 BLS_USER_AGENT，CPI / PPI / 非农 / JOLTS 的发布日程没有收集",
                             "BLS 要求请求头带联系邮箱，见 docs/zh/configuration.md「密钥」"))
        today = utcnow().astimezone(s.tz).date()
        nxt = app.digest.window(today, 14)
        if nxt:
            from tickersentinel.events.digest import event_line

            out.append(Check("events.upcoming", "events", "ok", "未来 14 天",
                             "\n".join(event_line(e, s.tz) for e in nxt[:8])))
        return out

    return await _item("events", "events.refresh", "事件日历", refresh, timeout=EVENTS_TIMEOUT)


async def check_fed(app: App) -> list[Check]:
    """议息概率：纽约联储、ZQ 期货、Kalshi 各自是否取得到（macro.fed_odds 关着时没有这一组）。"""
    if app.fed is None:
        return []
    s = app.settings

    async def snap() -> list[Check]:
        fsnap = await app.fed.snapshot(use_cache=False)
        parts = [f"目标区间 {fsnap.range_label() or '—'}",
                 f"期货 {len(fsnap.meetings)} 次会议（{fsnap.source or '—'}）",
                 f"Kalshi {len(fsnap.kalshi)} 次" if s.macro.fed_odds.kalshi else "Kalshi 关闭"]
        out = [Check("fed.odds", "fed", "warn" if fsnap.errors else "ok", "议息概率", "｜".join(parts)
                     + (f"；取不到：{'；'.join(f'{k} {v}' for k, v in fsnap.errors.items())}" if fsnap.errors else ""))]
        if (line := fsnap.compact_line()) is not None:
            out.append(Check("fed.line", "fed", "ok", "下一次会议", line))
        return out

    return await _item("fed", "fed.odds", "议息概率", snap)


async def check_llm(app: App) -> list[Check]:
    """每个任务的路由；被用到的每个供应商：缺密钥 warn，否则真调一次 health()。"""
    s = app.settings
    tasks = s.llm.tasks.model_dump()
    out = [Check("llm.routes", "llm", "ok", "大模型路由", "｜".join(f"{t} {app.llm.describe(t)}" for t in tasks))]
    used = list(dict.fromkeys(n for names in tasks.values() for n in names))
    hint = "用到它的任务会换下一个供应商或降级"
    for name in used:
        provider = app.llm.providers.get(name)
        if provider is None:
            continue
        if not provider.configured:
            out.append(Check(f"llm.{name}", "llm", "warn", f"大模型 {name}",
                             f"缺少密钥 {s.llm.providers[name].api_key_env}，用到它的任务会跳过"))
            continue

        async def health(name: str = name, provider: Any = provider) -> list[Check]:
            # 经 LLMClient.health：体检期间设置页换了档案，旧对象等体检结束才关（嵌入模式下 app 是正在运行的那个）
            return [Check(f"llm.{name}", "llm", "ok", f"大模型 {name}（{provider.kind}）", await app.llm.health(provider))]

        out += await _item("llm", f"llm.{name}", f"大模型 {name}", health, timeout=LLM_TIMEOUT, hint=hint)
    return out


async def check_notify(app: App) -> list[Check]:
    """推送渠道（飞书时取机器人名）、飞书日历 / 多维表格同步的开关与密钥。"""
    s = app.settings
    out: list[Check] = []
    provider = s.notify.provider
    if provider == "feishu":
        async def feishu() -> list[Check]:
            from tickersentinel.notify import _build_remote

            notifier = _build_remote(s, "feishu")  # 不走退回终端的逻辑：缺密钥要在这里报出来
            name = await notifier.bot_name()  # type: ignore[attr-defined]
            if name is None:
                return [Check("notify.channel", "notify", "bad", "推送 feishu", "拿不到机器人信息",
                              "检查 App ID / Secret，以及是否开通了机器人能力并发布版本")]
            return [Check("notify.channel", "notify", "ok", "推送 feishu",
                          f"机器人「{name or '（未返回名称）'}」，发往 {notifier.chat_id}",  # type: ignore[attr-defined]
                          "用 tsen feishu test 发一条测试消息")]

        out += await _item_plain("notify.channel", "推送 feishu", feishu)
    elif provider != "console":
        async def other() -> list[Check]:
            from tickersentinel.notify import _build_remote

            _build_remote(s, provider)
            return [Check("notify.channel", "notify", "warn", f"推送 {provider}",
                          "密钥已配置，但该渠道尚未实现（推送会失败，请改用 feishu 或 console）")]

        out += await _item_plain("notify.channel", f"推送 {provider}", other)
    else:
        out.append(Check("notify.channel", "notify", "ok", "推送",
                         f"console（打印到终端，并写入 {s.notify.console_log_path}）"))
    fs = s.notify.feishu_sync
    if fs.calendar or fs.bitable:
        on = "、".join(n for n, flag in (("日历", fs.calendar), ("多维表格", fs.bitable)) if flag)
        if s.secrets.get("feishu_app_id") and s.secrets.get("feishu_app_secret"):
            out.append(Check("notify.feishu_sync", "notify", "ok", "飞书同步", f"已打开（{on}）",
                             "权限与资源用 tsen feishu sync 检查"))
        else:
            out.append(Check("notify.feishu_sync", "notify", "bad", "飞书同步",
                             f"打开了（{on}），但 .env 缺 FEISHU_APP_ID / FEISHU_APP_SECRET，运行时不会同步"))
    else:
        out.append(Check("notify.feishu_sync", "notify", "ok", "飞书同步", "关闭（notify.feishu_sync）"))
    return out


async def _item_plain(cid: str, title: str, fn: Callable[[], Awaitable[list[Check]]]) -> list[Check]:
    """推送渠道这一项：出错时 detail 只写异常文本（缺密钥的 ValueError 本身就是给人看的说明）。"""
    try:
        return await asyncio.wait_for(fn(), FEISHU_TIMEOUT)
    except asyncio.TimeoutError:
        return [Check(cid, "notify", "bad", title, f"超时（{FEISHU_TIMEOUT:.0f} 秒）")]
    except Exception as exc:  # noqa: BLE001
        return [Check(cid, "notify", "bad", title, str(exc) or type(exc).__name__)]


CHECKS: dict[str, Callable[[Any], Awaitable[list[Check]]]] = {
    "basics": check_basics, "secrets": check_secrets, "prices": check_prices, "news": check_news,
    "events": check_events, "fed": check_fed, "llm": check_llm, "notify": check_notify,
}


# ───────── 候选值探针（设置界面的“测试连接”）─────────


async def probe_lmstudio(base_url: str = LMSTUDIO_DEFAULT_URL, *, lms_path: str | None = None,
                         client: httpx.AsyncClient | None = None, timeout: float = 5.0) -> dict[str, Any]:
    """LM Studio 装了没有、服务开着没有、有哪些模型。**不加载模型、不启动服务**（只读两个 GET）。

    返回 {"installed": bool, "running": bool, "models": [{"id","type","state","loaded_context_length",
    "max_context_length","quantization","arch"}...], "error": str | None}。
    先读 LM Studio 自己的 `GET {root}/api/v0/models`（有加载状态、上下文长度），只列 type 为 llm / vlm 的；
    读不到（旧版本没有这个接口）退回 OpenAI 兼容的 `/v1/models`（只有 id，其余字段为 None，名字里带 embed 的不列）。
    installed：lms_path（默认 ~/.lmstudio/bin/lms）存在；没给 lms_path 时 PATH 里有 lms 也算。"""
    from tickersentinel.config import LMStudioCfg
    from tickersentinel.llm.lmstudio import api_root

    if lms_path:
        installed = Path(os.path.expanduser(lms_path)).exists()
    else:
        installed = Path(os.path.expanduser(LMStudioCfg().lms_path)).exists() or shutil.which("lms") is not None
    root = api_root(base_url)
    own = client is None
    client = client or httpx.AsyncClient(timeout=timeout)
    running, models, error = False, [], None
    try:
        try:
            resp = await client.get(f"{root}/api/v0/models")
            running = True
            if resp.status_code == 200:
                for row in resp.json().get("data") or []:
                    if isinstance(row, dict) and row.get("type") in ("llm", "vlm"):
                        models.append({k: row.get(k) for k in ("id", "type", "state", "loaded_context_length",
                                                               "max_context_length", "quantization", "arch")})
                return {"installed": installed, "running": True, "models": models, "error": None}
            error = f"/api/v0/models HTTP {resp.status_code}"
        except httpx.HTTPError as exc:
            error = f"连不上 {root}（{type(exc).__name__}）"
        except ValueError:
            running, error = True, "/api/v0/models 返回的不是 JSON"
        try:  # 退回 OpenAI 兼容接口
            resp = await client.get(f"{root}/v1/models")
            running = True
            if resp.status_code == 200:
                for row in resp.json().get("data") or []:
                    mid = row.get("id") if isinstance(row, dict) else None
                    if mid and "embed" not in str(mid).lower():
                        models.append({"id": mid, "type": None, "state": None, "loaded_context_length": None,
                                       "max_context_length": None, "quantization": None, "arch": None})
                error = None
            else:
                error = f"/v1/models HTTP {resp.status_code}"
        except httpx.HTTPError:
            pass  # 两个接口都连不上：沿用第一次的错误（服务没开）
        except ValueError:
            running, error = True, "/v1/models 返回的不是 JSON"
    finally:
        if own:
            await client.aclose()
    return {"installed": installed, "running": running, "models": models, "error": error}


async def probe_llm(provider_cfg: dict[str, Any], api_key: str | None, *, name: str = "probe",
                    timeout: float = LLM_TIMEOUT) -> Check:
    """按一份候选的供应商档案（settings.yaml 里 llm.providers.<名> 的那种 dict）临时建一个供应商，调一次 health()。

    注意：这**会真的调用一次模型**（云端按次计费，很少的 token）；本机 LM Studio 档案带 lmstudio 段、auto_start 开着时，
    health() 会先启动服务、加载模型（可能要几分钟、占内存）。api_key 为 None 时按档案的 api_key_env 读当前进程的环境变量
    （.env 已读进来的那份）。用完就关，不影响正在运行的 LLMClient。"""
    from pydantic import ValidationError

    from tickersentinel.config import LLMProviderCfg
    from tickersentinel.llm import client as llm_client

    cid, title = f"llm.probe.{name}", f"大模型 {name}"
    try:
        cfg = LLMProviderCfg.model_validate(provider_cfg)
    except ValidationError as exc:
        msg = "；".join(f"{'.'.join(str(x) for x in e['loc']) or '档案'}：{e['msg']}" for e in exc.errors())
        return _scrubbed(Check(cid, "llm", "bad", title, f"档案不对：{msg}"), [api_key])
    env: dict[str, str] | None = None
    if api_key:
        key_env = cfg.api_key_env or ("ANTHROPIC_API_KEY" if cfg.kind == "anthropic" else None)
        if key_env is None:
            return Check(cid, "llm", "bad", title, "这个档案没有 api_key_env，填了密钥也用不上")
        env = {key_env: api_key}
    # 实际用到的密钥：api_key 为 None 时是从进程环境读的那一个（“测试已保存的密钥”），服务端在报错里回显它也要清洗
    used = [api_key, llm_client.provider_key(cfg, env)]
    provider = None
    try:
        provider = llm_client.build_provider(name, cfg, env)
        if not provider.configured:
            return Check(cid, "llm", "warn", title, f"缺少密钥 {cfg.api_key_env}")
        detail = await asyncio.wait_for(provider.health(), timeout)
        return _scrubbed(Check(cid, "llm", "ok", f"{title}（{provider.kind}）", detail), used)
    except asyncio.TimeoutError:
        return Check(cid, "llm", "bad", title, f"超时（{timeout:.0f} 秒）")
    except Exception as exc:  # noqa: BLE001
        return _scrubbed(Check(cid, "llm", "bad", title, _err(exc)), used)
    finally:
        if provider is not None:
            try:
                await provider.aclose()
            except Exception:  # pragma: no cover
                log.debug("关闭探针的大模型客户端出错", exc_info=True)


async def probe_feishu(app_id: str | None, app_secret: str | None, domain: str = "feishu", *,
                       timeout: float = FEISHU_TIMEOUT, client: httpx.AsyncClient | None = None) -> Check:
    """用候选的 App ID / Secret 取机器人信息（确认凭证对、机器人能力已开通并发布）。不建长连接、不发消息。
    走 `notify.feishu.fetch_bot_identity`（全程异步、每次现取 token；SDK 的同步取 token 会卡住事件循环，
    它按 app_id 的进程级 token 缓存还会让填错的 secret 测试通过）。"""
    cid, title = "notify.probe.feishu", "飞书机器人"
    if not app_id or not app_secret:
        return Check(cid, "notify", "bad", title, "缺 FEISHU_APP_ID 或 FEISHU_APP_SECRET")
    secrets = [app_secret, app_id]
    try:
        from tickersentinel.notify.feishu import fetch_bot_identity

        identity = await asyncio.wait_for(
            fetch_bot_identity(app_id, app_secret, domain, client=client, timeout=timeout), timeout)
    except asyncio.TimeoutError:
        return Check(cid, "notify", "bad", title, f"超时（{timeout:.0f} 秒）")
    except Exception as exc:  # noqa: BLE001 - 凭证错（FeishuAuthError）、网络错
        return _scrubbed(Check(cid, "notify", "bad", title, _err(exc)), secrets)
    if identity is None:
        return Check(cid, "notify", "bad", title, "拿不到机器人信息",
                     "检查 App ID / Secret，以及是否开通了机器人能力并发布版本")
    return _scrubbed(Check(cid, "notify", "ok", title, f"机器人「{identity.get('name') or '（未返回名称）'}」"), secrets)


async def probe_finnhub(key: str | None, *, symbol: str = "AAPL", client: httpx.AsyncClient | None = None) -> Check:
    """用候选的 Finnhub key 取一次公司新闻（最近 3 天；symbol 只是探测用的代码，任何美股都行）。"""
    from tickersentinel.sources.base import NewsQuery
    from tickersentinel.sources.news_finnhub import FinnhubSource
    from tickersentinel.timeutil import utcnow

    cid, title = "news.probe.finnhub", "Finnhub"
    if not key:
        return Check(cid, "news", "bad", title, "没有填 FINNHUB_API_KEY")
    src = FinnhubSource(key, timeout=PROBE_TIMEOUT, client=client)
    now = utcnow()
    try:
        items = await asyncio.wait_for(src.fetch(NewsQuery(start=now - timedelta(days=3), end=now, symbols=(symbol,))),
                                       PROBE_TIMEOUT)
        return Check(cid, "news", "ok", title, f"key 可用：{symbol} 最近 3 天 {len(items)} 条新闻")
    except Exception as exc:  # noqa: BLE001
        return _scrubbed(Check(cid, "news", "bad", title, _err(exc), _status_hint(exc)), [key])
    finally:
        if client is None:
            await src.aclose()


async def probe_alpaca(key_id: str | None, secret: str | None, *, symbol: str = "SPY",
                       client: httpx.AsyncClient | None = None) -> Check:
    """用候选的 Alpaca key 取一次 IEX 分钟线（最近 4 天；symbol 只是探测用的代码）。"""
    from tickersentinel.sources.prices_alpaca import AlpacaPriceSource
    from tickersentinel.timeutil import utcnow

    cid, title = "prices.probe.alpaca", "Alpaca"
    if not key_id or not secret:
        return Check(cid, "prices", "bad", title, "缺 ALPACA_API_KEY_ID 或 ALPACA_API_SECRET_KEY")
    src = AlpacaPriceSource(key_id, secret, feed="iex", timeout=PROBE_TIMEOUT, client=client)
    try:
        got = await asyncio.wait_for(src.intraday_bars([symbol], start=utcnow() - timedelta(days=4)), PROBE_TIMEOUT)
        n = len(got.get(symbol, []))
        return Check(cid, "prices", "ok" if n else "warn", title,
                     f"key 可用：IEX {symbol} 最近 4 天 {n} 根" + ("" if n else "（没有数据：长假或接口异常）"))
    except Exception as exc:  # noqa: BLE001
        return _scrubbed(Check(cid, "prices", "bad", title, _err(exc), _status_hint(exc)), [key_id, secret])
    finally:
        if client is None:
            await src.aclose()


async def probe_dart(key: str | None, *, client: httpx.AsyncClient | None = None) -> Check:
    """用候选的 OpenDART key 查一次当天的公告目录（不指定公司；不下载代码表）。"""
    from tickersentinel.sources.dart import LIST_URL, DartClient, KST
    from tickersentinel.timeutil import utcnow

    cid, title = "news.probe.dart", "OpenDART"
    if not key:
        return Check(cid, "news", "bad", title, "没有填 OPENDART_API_KEY")
    dc = DartClient(key, cache_path=None, read_only=True, timeout=PROBE_TIMEOUT, client=client, retry_delay=0.0)
    day = f"{utcnow().astimezone(KST):%Y%m%d}"
    try:
        data = await asyncio.wait_for(
            dc._api_json(LIST_URL, {"bgn_de": day, "end_de": day, "page_count": 1}, "list.json"), PROBE_TIMEOUT)
        n = 0
        if data is not None:
            try:
                n = int(data.get("total_count") or 0)
            except (TypeError, ValueError):
                n = 0
        return Check(cid, "news", "ok", title, f"key 可用：今天（首尔）全市场 {n} 份公告")
    except Exception as exc:  # noqa: BLE001
        return _scrubbed(Check(cid, "news", "bad", title, _err(exc)), [key])
    finally:
        if client is None:
            await dc.aclose()
        else:
            await dc.codes.aclose()


def _status_hint(exc: BaseException) -> str:
    status = getattr(exc, "status", None)
    if status is None and (m := re.search(r"HTTP (\d{3})", str(exc))):  # 包了一层的 SourceError（Finnhub 全部代码失败）没带状态码
        status = int(m.group(1))
    if status in (401, 403):
        return "key 无效或没有权限：核对一遍再试"
    if status == 429:
        return "请求太频繁（限流），稍后再试"
    return ""
