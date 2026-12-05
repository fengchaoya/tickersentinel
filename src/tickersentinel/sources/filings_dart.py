"""韩国 DART 公告（新闻流，决策 24）：首尔代码（.KS / .KQ）的公告目录，和 SEC 一样按需取（简报、归因、对话调用 fetch），不轮询、不单独推送。

- 代码 → corp_code 查 DartClient 的代码表缓存（查不到这次跳过，后台下载）；
- list.json 按 rcept_dt（法定受理日）过滤，18:00 后提交的记到下一个工作日：检索的 end_de 放到 KST(q.end) + 7 天，
  否则周五晚上的公告到下周一前完全查不到（实测 앱튼 20261120000633：11-20 18:23 提交，rcept_dt = 11-23）；
- 噪音类型（D002 持股变动、集团内部交易……）丢掉（dart.is_noise）；
- 时间：公司 RSS 里有这个 rcept_no → 精确的提交时刻；没有（RSS 只含最近约一周，或 RSS 取失败）→ 只知道提交日：
  published_at = 那天 KST 12:00（不晚于 q.end），time_precision = "day"（显示时只写日期，见 agents/render.item_time）；
- 业绩快报（잠정실적）下载原文写一句中文摘要（营收、营业利润、净利润及环比 / 同比）；下载或解析失败留空，下次再试。
"""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta

from tickersentinel.models import NewsItem
from tickersentinel.sources.base import NewsQuery, NewsSource, SourceError
from tickersentinel.sources.dart import (
    KST, DartClient, DartFiling, is_noise, parse_preliminary, read_document, report_label,
)
from tickersentinel.sources.prices_naver_kr import naver_code
from tickersentinel.timeutil import UTC

log = logging.getLogger(__name__)

# list.json 按受理日（rcept_dt）过滤，18:00 后提交的记到下一个营业日：end_de 往后放这么多天（接口接受未来日期，多放没有代价）。
# 7 天不够：2025-10-02 之后的下一个营业日是 10-10（开天节 + 中秋 + 补休 + 韩文日，审查 news-3）
END_SLACK = timedelta(days=14)


def filing_title(symbol: str, f: DartFiling) -> str:
    """“000660.KS DART 公告：合并业绩快报（연결재무제표기준영업(잠정)실적(공정공시)）”；更正加“·更正”，撤回加“（已撤回）”。"""
    label = report_label(f.report_nm)
    fix = "·更正" if f.corrected else ""
    head = f"{label}{fix}（{f.base_name}）" if label else f"{f.base_name}{fix}"
    return f"{symbol} DART 公告：{head}" + ("（已撤回）" if f.withdrawn else "")


def is_preliminary(f: DartFiling) -> bool:
    name = f.base_name.replace(" ", "")
    return "잠정" in name and "실적" in name


class DartFilings(NewsSource):
    name = "dart"

    def __init__(self, client: DartClient, *, close_client: bool = False):
        self.client = client
        self.close_client = close_client  # 共享客户端由工厂 / App 关

    async def aclose(self) -> None:
        if self.close_client:
            await self.client.aclose()

    async def fetch(self, q: NewsQuery) -> list[NewsItem]:
        asked = [(s, code) for s in q.symbols if (code := naver_code(s))]
        if not asked:
            return []
        self.client.raise_if_unavailable()
        items: list[NewsItem] = []
        seen: set[str] = set()
        for sym, stock in asked:
            corp = self.client.corp_code(stock)
            if corp is None:
                continue
            try:
                got = await self._fetch_one(sym, corp, q)
            except SourceError as exc:
                if not self.client.available:  # 额度用完 / key 不能用：整个来源失败（NewsHub 记进 last_errors）
                    raise
                log.warning("DART 公告获取失败（%s）：%s", sym, exc)
                continue
            for it in got:
                if it.url not in seen:
                    seen.add(it.url)
                    items.append(it)
        return sorted(items, key=lambda i: i.published_at, reverse=True)

    async def _fetch_one(self, sym: str, corp: str, q: NewsQuery) -> list[NewsItem]:
        last_day = q.end.astimezone(KST).date()
        filings = await self.client.list_filings(corp, q.start.astimezone(KST).date(), last_day + END_SLACK)
        # 提交日在 q.end 那天（KST）之后的，一定晚于 q.end
        filings = [f for f in filings if not is_noise(f.report_nm) and f.filed <= last_day]
        if not filings:
            return []
        times = await self.client.company_times(corp)
        out = []
        for f in filings:
            ts = times.get(f.rcept_no)
            precision = "exact"
            if ts is None:
                # 只知道是哪天（KST）提交的：当天和窗口有重叠就收，时刻放在重叠的那一段里（尽量取中午）。原来只是“中午、
                # 不晚于 q.end”：窗口从中午以后开始时（16:30 KST 的 NXT 盘后异动、归因窗口 14:00 起），当天盘后的公告被漏掉（审查 news-1）
                day0 = datetime.combine(f.filed, time(0, 0), tzinfo=KST).astimezone(UTC)
                day1 = day0 + timedelta(days=1) - timedelta(seconds=1)
                if day1 < q.start or day0 > q.end:
                    continue
                noon = datetime.combine(f.filed, time(12, 0), tzinfo=KST).astimezone(UTC)
                ts = min(max(noon, q.start), q.end)
                precision = "day"
            if not q.start <= ts <= q.end:
                continue
            summary = await self._summary(f) if is_preliminary(f) else ""
            out.append(NewsItem(
                title=filing_title(sym, f), url=f.url, published_at=ts, source="DART", provider="dart",
                symbols=(sym,), summary=summary, lang="ko", kind="filing", time_precision=precision,
                day_tz="Asia/Seoul" if precision == "day" else "",
            ))
        return out

    async def _summary(self, f: DartFiling) -> str:
        """业绩快报的一句中文摘要；原文还下不到（提交后约 15 分钟）或格式认不出时为空串（原文只缓存成功的，下次再试）。"""
        try:
            fmt, text = read_document(await self.client.document(f.rcept_no))
            pre = parse_preliminary(text) if fmt == "kind" else None
        except SourceError as exc:
            log.info("DART 业绩快报原文暂时取不到（%s）：%s", f.rcept_no, exc)
            return ""
        except Exception as exc:  # noqa: BLE001 - 解析出错不影响公告条目本身
            log.warning("DART 业绩快报解析失败（%s）：%s", f.rcept_no, exc)
            return ""
        return pre.summary() if pre else ""
