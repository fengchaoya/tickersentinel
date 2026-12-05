"""按代码分几路取行情时，部分失败的统一语义（审查 prices-4，REVIEW 六-5 的 merge_legs）。

RoutedPriceSource（美股 / 海外）和 SplitPriceSource（首尔 / 其余）都用它：
- 一路 NoDataError（休市、还没成交）：那几个代码就是没有数据，另一路照样返回；
- 一路取数失败（SourceError）：另一路取到的照样返回；分钟线和日线把那一路的代码记进结果的 failed（Bars：篮子缺成分、
  基线降级、缓存都看得到；日线的 failed 只有这一层记，内层的 OfficialCloseSource 不带），报价只记一条日志；
- 每一路都没有结果：有一路是取数失败就抛 SourceError，全都只是没有数据抛 NoDataError（取数失败和休市分开，决策 21）；
  只有一路有代码时，那一路的异常原样传出。
各路串行取（yfinance 的下载共用模块级的状态，两路都是 yfinance 时并发不安全）。
"""

from __future__ import annotations

import logging

from tickersentinel.sources.base import NoDataError, PriceSource, SourceError
from tickersentinel.sources.prices_yfinance import Bars

log = logging.getLogger(__name__)


async def merge_legs(legs: list[tuple[PriceSource, list[str]]], method: str, *args, **kw) -> dict:
    """legs：[(数据源, 这一路的代码)]，没有代码的路跳过。method 是 PriceSource 的方法名（intraday_bars / daily_bars /
    latest_quotes）；分钟线、日线返回 Bars（合并各路的 failed），报价返回 dict。"""
    legs = [(src, list(syms)) for src, syms in legs if syms]
    intraday = method == "intraday_bars"
    tracked = intraday or method == "daily_bars"  # 结果带 failed
    out: dict = Bars() if tracked else {}
    if not legs:
        return out
    errors: list[tuple[PriceSource, list[str], SourceError]] = []
    nodata: list[NoDataError] = []
    got_any = False
    for src, syms in legs:
        try:
            part = await getattr(src, method)(syms, *args, **kw)
        except NoDataError as exc:
            nodata.append(exc)
            continue
        except SourceError as exc:
            errors.append((src, syms, exc))
            continue
        got_any = True
        out.update(part)
        if tracked:
            out.failed.update(getattr(part, "failed", None) or {})
    if not got_any:
        if len(legs) == 1:
            raise errors[0][2] if errors else nodata[0]
        if errors:
            why = "；".join(f"{src.name} {exc}" for src, _, exc in errors)
            raise SourceError(f"行情各路都没有取到（{method}）：{why}") from errors[0][2]
        raise NoDataError(f"没有返回任何数据（{', '.join(s for _, syms in legs for s in syms)}）：{nodata[0]}")
    for src, syms, exc in errors:
        if tracked:
            for s in syms:
                out.failed.setdefault(s, f"{type(exc).__name__}: {exc}")
        if intraday:  # 分钟线每分钟都取：失败的代码在 failed 里，由监控 / 调用方去说
            log.info("%s 的分钟线取数失败（%s），只用另一路的：%s", src.name, "、".join(syms), exc)
        else:
            log.warning("%s 的 %s 取数失败（%s），只用另一路的：%s", src.name, method, "、".join(syms), exc)
    if tracked:
        out.failed = {s: why for s, why in out.failed.items() if s not in out or out[s] is None or out[s].empty}
    return out


__all__ = ["merge_legs"]
