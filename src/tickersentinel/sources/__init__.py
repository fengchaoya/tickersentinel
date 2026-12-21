"""数据源工厂：根据 settings.yaml 与 .env 组装数据源。缺 key 的源会被跳过并给出提示。"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from tickersentinel.config import Settings
from tickersentinel.sources.base import EventSource, NewsQuery, NewsSource, OptionsSource, PriceSource, SourceError

if TYPE_CHECKING:
    from tickersentinel.sources.dart import DartClient
    from tickersentinel.sources.filings_sec_edgar import SecEdgarFilings

log = logging.getLogger(__name__)

__all__ = [
    "EventSource", "NewsQuery", "NewsSource", "OptionsSource", "PriceSource", "SourceError",
    "build_price_source", "build_news_sources", "build_event_sources", "build_sec", "build_dart", "dart_symbols",
    "korea_source",
]

DART_CORP_CODES_FILE = "dart_corp_codes.json"  # 代码表缓存：放在正式库所在的 data 目录
SEC_LOCKUPS_FILE = "sec_lockups.json"  # 招股书解禁表的解析结果，同一个目录
_dart_key_warned = False


def korea_source(prices: PriceSource) -> PriceSource | None:
    """组合行情源里的 Naver 首尔源（sources.prices.korea: naver 时才有）；分钟线采集用它直接取，见 jobs/collect.py。"""
    from tickersentinel.sources.prices_alpaca import leaves
    from tickersentinel.sources.prices_naver_kr import NaverKrPriceSource

    return next((x for x in leaves(prices) if isinstance(x, NaverKrPriceSource)), None)


def build_price_source(settings: Settings) -> PriceSource:
    """美股：主源（provider）+ 兜底（fallback）+ 官方收盘价（official_closes）；海外代码（.KS / .T / 汇率）固定走 yfinance。
    取舍和实测见 sources/prices_routing.py。美股夜盘（sources.night）另走 Hyperliquid，见 sources/prices_overnight.py。"""
    from tickersentinel.sources.prices_alpaca import AlpacaPriceSource, RoutedPriceSource
    from tickersentinel.sources.prices_routing import FallbackPriceSource, OfficialCloseSource
    from tickersentinel.sources.prices_yfinance import YFinancePriceSource

    yf = YFinancePriceSource()
    cfg = settings.sources.prices
    timeout = settings.sources.http_timeout_seconds
    key_id, secret = settings.secrets.get("alpaca_api_key_id"), settings.secrets.get("alpaca_api_secret_key")
    has_alpaca = bool(key_id and secret)

    def alpaca(feed: str) -> PriceSource:
        return AlpacaPriceSource(key_id, secret, feed=feed, timeout=timeout)

    if cfg.provider == "alpaca":
        primary: PriceSource = alpaca(cfg.alpaca_feed)  # 缺 key 时这里直接报错，提示去填
    else:
        primary = yf
    sip = alpaca("sip") if has_alpaca and (cfg.official_closes or cfg.fallback == "alpaca") else None
    us = primary
    if cfg.fallback == "alpaca" and cfg.provider != "alpaca":
        if has_alpaca:
            us = FallbackPriceSource(primary, alpaca(cfg.alpaca_feed), history=sip)
        else:
            log.info("没有 Alpaca key：行情不设兜底（sources.prices.fallback）")
    elif cfg.fallback == "yfinance" and cfg.provider != "yfinance":
        us = FallbackPriceSource(primary, yf)
    if cfg.official_closes and sip is not None:
        us = OfficialCloseSource(us, sip)
    foreign: PriceSource = yf
    if cfg.korea == "naver":  # 首尔股票的分钟线、报价走 Naver（取不到整段退回 yfinance），日线仍是 yfinance
        from tickersentinel.sources.prices_naver_kr import KoreaPriceSource, NaverKrPriceSource, is_korean
        from tickersentinel.sources.prices_routing import SplitPriceSource

        foreign = SplitPriceSource(is_korean, KoreaPriceSource(NaverKrPriceSource(timeout=timeout), yf), yf)
    routed = RoutedPriceSource(us=us, foreign=foreign)
    night = settings.sources.night
    if night.provider == "hyperliquid":  # 美股夜盘（hours: 24x5 的资产才会去取）
        from tickersentinel.sources.prices_overnight import HyperliquidPriceSource, OvernightPriceSource

        return OvernightPriceSource(routed, HyperliquidPriceSource(dex=night.dex, aliases=night.aliases, timeout=timeout))
    return routed


def build_sec(settings: Settings) -> "SecEdgarFilings | None":
    """SEC 客户端只建一个，新闻（公告）和事件（Form 144、6-K）共用，保证限速是全局的。"""
    from tickersentinel.sources.filings_sec_edgar import SecEdgarFilings

    cfg = settings.sources.filings.sec_edgar
    if not cfg.enabled:
        return None
    # 联系邮箱属于个人信息：优先读 .env 里的 SEC_EDGAR_USER_AGENT，不必写进受 git 管理的 settings.yaml
    user_agent = (os.getenv("SEC_EDGAR_USER_AGENT") or "").strip() or cfg.user_agent
    return SecEdgarFilings(user_agent, cfg.forms, settings.sources.http_timeout_seconds)


def dart_symbols(settings: Settings) -> list[str]:
    """监控范围里会走 DART 的首尔代码（.KS / .KQ）：持仓、主上市、主题同业、events.related。"""
    from tickersentinel.sources.prices_naver_kr import is_korean

    u = settings.universe
    return [s for s in dict.fromkeys([*u.symbols, *u.event_symbols, *settings.events.related]) if is_korean(s)]


def dart_cache_path(settings: Settings) -> Path:
    return settings.resolve_path(settings.storage.sqlite_path).parent / DART_CORP_CODES_FILE


DART_DISABLED_HINT = ("sources.filings.dart.enabled 是 false：填了 OPENDART_API_KEY 也不会收集 DART 公告、业绩说明会、内部人交易计划"
                      "（旧版示例配置里那一行是“TODO 尚未实现”的占位，改成 true）")


def build_dart(settings: Settings, *, read_only: bool) -> "DartClient | None":
    """DART 客户端只建一个，新闻（公告）和事件（业绩说明会、内部人交易计划）共用：额度、代码表缓存、原文缓存都只要一份。
    没开或没有 OPENDART_API_KEY 时返回 None（开着却没 key、且监控范围里有首尔代码时警告一次）。
    read_only（预览模式）：代码表只读缓存、从不下载。"""
    global _dart_key_warned
    key = settings.secrets.get("opendart_api_key")
    if not settings.sources.filings.dart.enabled:
        # 旧版示例里 dart.enabled: false 是“尚未实现”的占位，复制出来的 config.local 升级后还是 false（审查 safety-1）
        if key and not _dart_key_warned and dart_symbols(settings):
            _dart_key_warned = True
            log.warning("%s", DART_DISABLED_HINT)
        return None
    if not key:
        if not _dart_key_warned and dart_symbols(settings):
            _dart_key_warned = True
            log.warning("未配置 OPENDART_API_KEY：跳过韩国 DART 公告（首尔代码的公告、业绩说明会、内部人交易计划）")
        return None
    from tickersentinel.sources.dart import DartClient

    return DartClient(key, cache_path=dart_cache_path(settings), read_only=read_only,
                      timeout=settings.sources.http_timeout_seconds)


def build_news_sources(settings: Settings, sec: "SecEdgarFilings | None" = None,
                       dart: "DartClient | None" = None) -> list[NewsSource]:
    from tickersentinel.sources.news_finnhub import FinnhubSource
    from tickersentinel.sources.news_google_rss import GoogleNewsRSS

    timeout = settings.sources.http_timeout_seconds
    news = settings.sources.news
    out: list[NewsSource] = []

    if news.finnhub.enabled:
        key = settings.secrets.get("finnhub_api_key")
        if key:
            out.append(FinnhubSource(key, timeout))
        else:
            log.warning("未配置 FINNHUB_API_KEY：跳过 Finnhub 新闻")
    if news.google_news_rss.enabled:
        out.append(GoogleNewsRSS(news.google_news_rss.editions, timeout))
    if sec is not None:
        out.append(sec)
    if dart is not None:
        from tickersentinel.sources.filings_dart import DartFilings

        out.append(DartFilings(dart))  # 共享客户端由 App 关
    return out


def build_event_sources(settings: Settings, sec: "SecEdgarFilings | None" = None,
                        dart: "DartClient | None" = None, *, read_only: bool = False) -> list[EventSource]:
    """事件来源（财报日、内部人拟减持、宏观日程……）。缺 key 或未启用的来源跳过。read_only（预览模式）：不写缓存文件。"""
    from tickersentinel.sources.events_earnings import JPXEarningsCalendar, YFinanceEarnings
    from tickersentinel.sources.events_sec import Earnings6KEvents, Form144Events
    from tickersentinel.sources.news_finnhub import FinnhubSource

    ev = settings.events
    if not ev.enabled:
        return []
    names = settings.universe.event_names(ev.related)
    timeout = settings.sources.http_timeout_seconds
    out: list[EventSource] = []
    if ev.sources.yfinance:
        out.append(YFinanceEarnings(names))
    if ev.sources.jpx:
        out.append(JPXEarningsCalendar(names, timeout))
    if sec is not None and ev.sources.sec_6k:
        out.append(Earnings6KEvents(sec, names))
    if sec is not None and ev.sources.sec_144:
        form144 = Form144Events(sec, names, min_value_usd=ev.insider_sale_min_usd)
        form144.rescope(settings.universe)  # 内部人减持只关心持仓（含持仓的美国 ADR），不看相关公司
        out.append(form144)
    if dart is not None and (ev.sources.dart_ir or ev.sources.dart_insider):
        from tickersentinel.sources.events_dart import DartIREvents, DartInsiderEvents

        if ev.sources.dart_ir:
            out.append(DartIREvents(dart, names))
        if ev.sources.dart_insider:
            insider = DartInsiderEvents(dart, names)
            insider.rescope(settings.universe)  # 只看持仓（两种持仓写法下都含首尔主上市）
            out.append(insider)
    if sec is not None and ev.sources.sec_lockup:
        from tickersentinel.sources.events_lockup import LockupEvents

        lockup = LockupEvents(sec, names, cache_path=dart_cache_path(settings).with_name(SEC_LOCKUPS_FILE), read_only=read_only)
        lockup.rescope(settings.universe)
        out.append(lockup)
    if ev.sources.index_changes:
        from tickersentinel.sources.events_index import IndexNewsEvents, SPDJIEvents

        index_sources: list[EventSource] = [SPDJIEvents(names, timeout)]
        if settings.sources.news.google_news_rss.enabled:
            index_sources.append(IndexNewsEvents(names, {}, timeout))
        for src in index_sources:
            src.rescope(settings.universe)
        out += index_sources
    key = settings.secrets.get("finnhub_api_key")
    if key:
        out.append(FinnhubSource(key, timeout, names=names))
    if ev.macro.enabled:  # 宏观日程：美联储、美国经济数据、国债拍卖、日本央行、韩国出口、期权到期与休市
        from tickersentinel.sources.events_macro import build_macro_event_sources

        out += build_macro_event_sources(settings)
    return out
