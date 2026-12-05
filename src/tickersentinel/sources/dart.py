"""韩国 OpenDART（金融监督院电子公告，决策 24）：共享客户端 + 纯解析函数。新闻源（sources/filings_dart.py）和事件源共用一个
`DartClient` 实例（和 SEC 一样由工厂构造一次）：额度按 key 每天 20,000 次计，代码表缓存、原文缓存也只要一份。

接口（都要 crtfc_key；HTTP 一律 200，成败看 JSON / XML 里的 status）：
- 公告目录  https://opendart.fss.or.kr/api/list.json?corp_code=&bgn_de=&end_de=&page_no=&page_count=100
  **按 rcept_dt（法定受理日）过滤**：18:00 后提交的记到下一个工作日，所以检索的 end_de 要往后放（见 filings_dart.py）。
  rcept_no 14 位 = 提交日（KST）+ 2 位渠道（00 直接向 DART 申报 = dart4 XML；80 / 90 交易所 KIND = HTML）+ 序号。
- 公告原文  https://opendart.fss.or.kr/api/document.xml?rcept_no=   zip；出错时返回 XML（<status>013</status>…），不是 zip
- 代码表    https://opendart.fss.or.kr/api/corpCode.xml               3.6 MB zip，实测下载 ~220 秒 → 缓存成文件、后台下载
- 公司 RSS  https://dart.fss.or.kr/api/companyRSS.xml?crpCd=<corp_code>   不要 key、不占额度；pubDate（GMT）是真实提交时刻，
  只含最近约一周；也含“这家公司是提交人”的别家公告（以 list.json 为准，RSS 只按 rcept_no 补时间）。
  API 里没有别处有时分（list.json 只有日期）。

给调用方（新闻源、事件源）的用法：

    client = DartClient(api_key, cache_path=Path("data/dart_corp_codes.json"), read_only=dry_run)
    corp = client.corp_code("000660")          # 查缓存；没有时后台下载代码表、这次返回 None（该代码这次跳过）
    filings = await client.list_filings(corp, bgn, end, detail_ty="I003", last_only=True)   # list[DartFiling]
    times = await client.company_times(corp)   # {rcept_no: 提交时刻 UTC}；失败返回 {}，从不抛
    raw = await client.document(f.rcept_no)    # zip bytes；只缓存成功的结果
    fmt, text = read_document(raw)             # ("kind", HTML) / ("dart4", XML 文本)
    parse_ir(text) / parse_preliminary(text) / parse_trade_plan(text)
    client.available / client.unavailable_reason()   # 020 额度用完（停到 KST 次日 0 点）、key 无效（整个客户端停用）
    client.status()                             # tsen check 用：代码表的状态

状态码：000 正常；013 没有数据（返回空，不是错误）；020 超出每日额度 → 抛 SourceError 并停到 KST 次日 0 点（期间不发请求）；
010 / 011 / 012 / 901（key 问题）→ 抛 SourceError，log.error 只报一次，之后整个客户端停用；800 / 900 → 重试一次后抛；其他都抛。

密钥只出现在请求参数里：错误信息里的 URL 过 http._redact（含 crtfc_key），NewsItem / Event 的链接用不带 key 的
viewer 地址（`viewer_url`）。原文里的个人信息（IFR_ID2 生日、IFR_ADR2 住址、RSP_MAN* 经办人）不读、不存。
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import tempfile
import zipfile
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

import httpx

from tickersentinel.sources.base import SourceError
from tickersentinel.sources.http import _redact, make_client, request
from tickersentinel.timeutil import UTC, utcnow

log = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
API_BASE = "https://opendart.fss.or.kr/api"
LIST_URL = f"{API_BASE}/list.json"
DOCUMENT_URL = f"{API_BASE}/document.xml"
CORP_CODE_URL = f"{API_BASE}/corpCode.xml"
RSS_URL = "https://dart.fss.or.kr/api/companyRSS.xml"
VIEWER_URL = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"

PAGE_COUNT = 100  # list.json 一页最多 100 条（默认 10）
CORP_CODES_MAX_AGE = timedelta(days=30)  # 代码表超过这么久就在后台重下（官方：변경은 익영업일 오전 반영）
CORP_CODES_RETRY = timedelta(hours=24)  # 已有可用的代码表时，两次下载尝试至少隔这么久（下载一次 ~220 秒）
CORP_CODES_BACKOFF = timedelta(minutes=15)  # 还没有可用的代码表时，下载失败后 15 分钟、30 分钟、1 小时……再试（最长 24 小时）
CORP_CODES_TIMEOUT = 900.0  # 秒
DOC_CACHE_SIZE = 300  # 进程内最多缓存多少份原文（小公告 2–7 KB）
RETRY_DELAY = 2.0  # 800 / 900 之后等多久重试一次（秒）

STATUS_OK = "000"
STATUS_NO_DATA = "013"
STATUS_OVER_LIMIT = "020"
KEY_ERRORS = {"010": "未登记的 key", "011": "key 已停用", "012": "不允许的 IP", "901": "key 的个人信息保存期已过"}
TRANSIENT = {"800", "900"}  # 系统维护 / 未定义的错误


def viewer_url(rcept_no: str) -> str:
    """公告的网页链接（不带 key，可以入库、交给模型、推送）。"""
    return VIEWER_URL.format(rcept_no=rcept_no)


def next_kst_midnight(now: datetime) -> datetime:
    d = now.astimezone(KST).date() + timedelta(days=1)
    return datetime.combine(d, time(0, 0), tzinfo=KST).astimezone(UTC)


def norm_space(s: str) -> str:
    """空白规整（交易所公告的 report_nm 尾部补了一串空格，中间也会有）。"""
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip()


# ───────── 公告目录 ─────────


_PREFIX_RE = re.compile(r"^(\[[^\]]*\]\s*)+")


@dataclass(frozen=True)
class DartFiling:
    """list.json 的一行。rcept_dt 是法定受理日（18:00 后提交记到下一个工作日），真实提交日看 filed（rcept_no 前 8 位）。"""

    rcept_no: str
    corp_code: str
    corp_name: str
    stock_code: str
    report_nm: str
    flr_nm: str  # 提交人（公司自己、高管个人、交易所……）
    rcept_dt: str
    rm: str  # 备注：유 KOSPI 交易所、코 KOSDAQ、공 公平委、정 之后有更正、철 已撤回、연 含合并……

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> DartFiling:
        return cls(
            rcept_no=str(row.get("rcept_no") or "").strip(),
            corp_code=str(row.get("corp_code") or "").strip(),
            corp_name=norm_space(str(row.get("corp_name") or "")),
            stock_code=str(row.get("stock_code") or "").strip(),
            report_nm=norm_space(str(row.get("report_nm") or "")),
            flr_nm=norm_space(str(row.get("flr_nm") or "")),
            rcept_dt=str(row.get("rcept_dt") or "").strip(),
            rm=str(row.get("rm") or "").strip(),
        )

    @property
    def filed(self) -> date:
        """真实提交日（KST）：rcept_no 前 8 位。"""
        return datetime.strptime(self.rcept_no[:8], "%Y%m%d").date()

    @property
    def corrected(self) -> bool:
        """这份本身是更正报告。"""
        return self.report_nm.startswith("[기재정정]")

    @property
    def superseded(self) -> bool:
        """这份之后有更正（DART 事后在原件的 rm 里补“정”）。"""
        return "정" in self.rm

    @property
    def withdrawn(self) -> bool:
        """这份已被撤回（rm 含“철”）。"""
        return "철" in self.rm

    @property
    def base_name(self) -> str:
        """去掉 [기재정정] / [발행조건확정] 这类前缀的报告名。"""
        return _PREFIX_RE.sub("", self.report_nm).strip()

    @property
    def url(self) -> str:
        return viewer_url(self.rcept_no)


# 常见公告类型 → 中文名。按“去掉前缀、去掉空白后的报告名包含全部关键词”匹配，先匹配到的为准（具体的排在前面）
_LABELS: list[tuple[tuple[str, ...], str]] = [
    (("연결재무제표기준", "잠정", "실적"), "合并业绩快报"),
    (("잠정", "실적"), "业绩快报"),
    (("기업설명회",), "IR 说明会预告"),
    (("조회공시요구", "답변"), "交易所问询回复"),
    (("조회공시요구",), "交易所问询"),
    (("풍문또는보도에대한해명",), "传闻澄清"),
    (("자기주식취득결정",), "回购决定"),
    (("자기주식처분결정",), "处置库存股"),
    (("주식소각결정",), "注销股份"),
    (("배당결정",), "分红决定"),
    (("신규시설투자",), "新增设施投资"),
    (("타법인주식및출자증권취득결정",), "收购他公司股权"),
    (("타법인주식및출자증권처분결정",), "出售他公司股权"),
    (("주식등의대량보유상황보고서",), "5% 大量持股报告"),
    (("거래계획철회보고서",), "撤回内部人交易计划"),
    (("거래계획보고서",), "内部人交易计划"),
    (("분기보고서",), "季报"),
    (("반기보고서",), "半年报"),
    (("사업보고서",), "年报"),
    (("유상증자결정",), "增发"),
    (("전환사채권발행결정",), "发行可转债"),
    (("단일판매ㆍ공급계약체결",), "签订供货合同"),
    (("파생상품거래손실발생",), "衍生品交易亏损"),
    (("장래사업ㆍ경영계획",), "未来经营计划"),
    (("증권예탁증권(DR)발행결정",), "发行存托凭证"),
    (("중대재해발생",), "重大安全事故"),
    (("기업가치제고계획",), "企业价值提升计划"),
    (("수시공시의무관련사항",), "公平披露事项"),
    (("최대주주변경",), "最大股东变更"),
    (("합병",), "合并"),
    (("분할",), "分拆"),
]

# 新闻流里丢掉的类型（黑名单：没见过的类型默认保留）。按样本估算 SK 海力士一年 443 → ~100 条
_NOISE_PREFIXES = ("[첨부정정]", "[첨부추가]")
_NOISE: tuple[str, ...] = (
    "임원ㆍ주요주주특정증권등소유상황보고서",  # D002：高管 / 大股东持股变动（一季度一大批，8-21 一天 9 份）
    "동일인등출자계열회사와의",  # 集团内部交易（公平委）
    "대규모기업집단현황공시",
    "특수관계인",
    "대규모내부거래",
    "비상장회사중요사항",
    "최대주주등소유주식변동신고서",
    "주주명부폐쇄",
    "의결권대리행사권유",
    "결과보고서",  # 自己株取得 / 处分的结果报告
    "지급수단별",
    "주식매수선택권",
    "사외이사",
    "주주총회소집공고",
    "증권발행실적보고서",
    "투자설명서",
    "일괄신고추가서류",
)


def _compact(name: str) -> str:
    return re.sub(r"\s+", "", name).replace("·", "ㆍ").replace("・", "ㆍ")


def report_label(report_nm: str) -> str:
    """常见公告类型的中文名；不认识的返回空串。"""
    name = _compact(_PREFIX_RE.sub("", norm_space(report_nm)))
    for keys, label in _LABELS:
        if all(k in name for k in keys):
            # “유상증자결정(종속회사의주요경영사항)”是子公司增资（母公司出钱），不是母公司增发；中文名在前，模型会先读它（审查 news-2）
            return "子公司" + label if ("종속회사" in name or "자회사" in name) else label
    return ""


def is_noise(report_nm: str) -> bool:
    """盯盘用不上的公告（D002 持股变动、集团内部交易、股东名册、结果报告……）。未知类型返回 False。"""
    nm = norm_space(report_nm)
    if nm.startswith(_NOISE_PREFIXES):
        return True
    name = _compact(_PREFIX_RE.sub("", nm))
    return any(k in name for k in _NOISE)


# ───────── 代码表（stock_code → corp_code） ─────────


def parse_corp_codes(zip_bytes: bytes) -> dict[str, dict[str, str]]:
    """corpCode.xml 的 zip → {stock_code: {"corp_code", "name"}}，只留有 stock_code 的（非上市的 stock_code 是一个空格）。
    解压后 30 MB、12 万条，用 iterparse 边读边丢。"""
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise SourceError(f"[dart] 代码表不是 zip：{zip_bytes[:120]!r}") from exc
    members = [n for n in zf.namelist() if n.lower().endswith(".xml")]
    if not members:
        raise SourceError(f"[dart] 代码表 zip 里没有 XML：{zf.namelist()}")
    out: dict[str, dict[str, str]] = {}
    with zf.open(members[0]) as f:
        root = None
        try:
            for event, elem in ET.iterparse(f, events=("start", "end")):
                if event == "start":
                    if root is None:
                        root = elem
                    continue
                if elem.tag != "list":
                    continue
                stock = (elem.findtext("stock_code") or "").strip()
                corp = (elem.findtext("corp_code") or "").strip()
                if stock and corp:
                    out[stock] = {"corp_code": corp, "name": norm_space(elem.findtext("corp_name") or "")}
                elem.clear()
                if root is not None:
                    root.clear()
        except ET.ParseError as exc:
            raise SourceError(f"[dart] 代码表 XML 解析失败：{exc}") from exc
    return out


class DartCorpCodes:
    """stock_code → corp_code 的缓存文件（`{"downloaded_at": ISO, "codes": {"000660": {"corp_code", "name"}}}`）。

    缓存不存在或超过 30 天时，在后台（asyncio 任务，超时 900 秒）下载一次代码表；这一次查询照常返回（查不到就是 None，
    该代码这次跳过），不等下载。还没有可用的代码表时下载失败按 15 分钟起翻倍退避（Mac 休眠、断网、020 额度用完都会失败，
    不能一停就是一天）；已有代码表时最多每 24 小时尝试一次。代码表里没有的代码（新上市）也会触发一次下载，下完还没有的
    记进 _missing，30 天刷新以前不再为它下载（优先股先换成普通股的代码，见 _resolve）。read_only（预览模式）从不下载，只读缓存。
    """

    def __init__(self, path: Path | None, *, read_only: bool, download: Callable[[], Awaitable[bytes]],
                 now: Callable[[], datetime] = utcnow, timeout: float = CORP_CODES_TIMEOUT):
        self.path = Path(path) if path else None
        self.read_only = read_only
        self._download = download
        self._now = now
        self.timeout = timeout
        self._codes: dict[str, dict[str, str]] | None = None
        self.downloaded_at: datetime | None = None
        self._next_attempt: datetime | None = None  # 这之前不再尝试下载（失败退避 / 刚开始的那一次）
        self._failures = 0
        self._asked: set[str] = set()  # 查过的代码（下载以后算出哪些仍然没有）
        self._missing: set[str] = set()  # 最近一次下载以后仍然查不到的代码：不再为它们下载
        self._task: asyncio.Task | None = None
        self._warned: set[str] = set()
        self.last_error: str | None = None
        self.can_download: Callable[[], bool] = lambda: True  # DartClient 停用时不再下载

    # 读写缓存文件
    def _load(self) -> dict[str, dict[str, str]]:
        if self._codes is not None:
            return self._codes
        self._codes = {}
        if self.path is None or not self.path.exists():
            return self._codes
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self._codes = {str(k): v for k, v in (data.get("codes") or {}).items() if isinstance(v, dict) and v.get("corp_code")}
            ts = data.get("downloaded_at")
            self.downloaded_at = datetime.fromisoformat(ts) if ts else None
            if self.downloaded_at is not None and self.downloaded_at.tzinfo is None:
                self.downloaded_at = self.downloaded_at.replace(tzinfo=UTC)
        except (OSError, ValueError, AttributeError) as exc:
            log.warning("DART 代码表缓存读不了（%s），当作没有：%s", self.path, exc)
            self._codes, self.downloaded_at = {}, None
        return self._codes

    def _save(self) -> None:
        if self.path is None:
            return
        payload = {"downloaded_at": self.downloaded_at.isoformat() if self.downloaded_at else None, "codes": self._codes or {}}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".dart_corp_codes.", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # 查询
    @staticmethod
    def _resolve(codes: dict[str, dict[str, str]], stock_code: str) -> dict[str, str] | None:
        """代码表只收普通股：优先股（005935 = 三星电子优先股，末位不是 0）用同一家公司普通股（005930）的 corp_code。"""
        entry = codes.get(stock_code)
        if entry is None and len(stock_code) == 6 and stock_code[-1] != "0":
            entry = codes.get(stock_code[:-1] + "0")
        return entry

    def lookup(self, stock_code: str) -> str | None:
        codes = self._load()
        entry = self._resolve(codes, stock_code)
        self._asked.add(stock_code)
        now = self._now()
        stale = self.downloaded_at is None or now - self.downloaded_at > CORP_CODES_MAX_AGE
        if stale or not codes:
            self._maybe_download()
        elif entry is None and stock_code not in self._missing and now - self.downloaded_at > CORP_CODES_RETRY:
            self._maybe_download()  # 新上市的代码：代码表下了一天以上就重下一次
        if entry is not None:
            return entry["corp_code"]
        if stock_code not in self._warned:
            self._warned.add(stock_code)
            why = ("预览模式不下载代码表" if self.read_only else "代码表正在后台下载" if self.downloading
                   else "代码表里没有这个代码" if codes else "代码表还没下载")
            log.warning("DART：找不到 %s 的 corp_code（%s），这次跳过", stock_code, why)
        return None

    def name(self, stock_code: str) -> str | None:
        entry = self._load().get(stock_code)
        return entry.get("name") if entry else None

    @property
    def count(self) -> int:
        """缓存里有多少家上市公司（tsen check 用）。"""
        return len(self._load())

    @property
    def downloading(self) -> bool:
        return self._task is not None and not self._task.done()

    def _maybe_download(self) -> None:
        if self.read_only or self.downloading or not self.can_download():
            return
        now = self._now()
        if self._next_attempt is not None and now < self._next_attempt:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # 不在事件循环里（同步调用）：等下一次异步调用再下
            return
        self._next_attempt = now + CORP_CODES_RETRY  # 结束时按结果改写
        log.info("DART：后台下载代码表（约 3.6 MB，实测要几分钟）")
        self._task = loop.create_task(self._refresh())

    async def _refresh(self) -> None:
        try:
            data = await asyncio.wait_for(self._download(), self.timeout)
            codes = await asyncio.to_thread(parse_corp_codes, data)  # 解压后 30 MB、实测 ~0.4 秒：不占着 tsen run 的事件循环
            if not codes:
                raise SourceError("[dart] 代码表里没有任何上市公司")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 后台任务：记下来，过一会儿再试
            self.last_error = f"{type(exc).__name__}: {exc}"
            if self._codes:  # 旧代码表还能用：一天以后再试
                wait = CORP_CODES_RETRY
            else:  # 还没有可用的代码表：DART 整个用不了，退避着重试
                self._failures += 1
                wait = min(CORP_CODES_BACKOFF * 2 ** (self._failures - 1), CORP_CODES_RETRY)
            self._next_attempt = self._now() + wait
            log.warning("DART 代码表下载失败（%d 分钟后再试）：%s", int(wait.total_seconds() // 60), self.last_error)
            return
        self._codes, self.downloaded_at, self.last_error = codes, self._now(), None
        self._failures, self._next_attempt = 0, None
        self._missing = {c for c in self._asked if self._resolve(codes, c) is None}
        self._warned.clear()
        try:
            self._save()
        except OSError as exc:
            log.warning("DART 代码表写不进缓存文件 %s：%s（这次运行照常用）", self.path, exc)
        log.info("DART 代码表已更新：%d 家上市公司", len(codes))

    async def wait(self) -> None:
        """等后台下载结束（测试、tsen check 用）。"""
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)

    async def aclose(self) -> None:
        if self.downloading:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def status(self, tz: ZoneInfo | None = None) -> str:
        """tz：下载日期按哪个时区显示（tsen check 传读者时区；不传时按 KST 并注明）。"""
        codes = self._load()
        if not codes:
            base = "还没下载"
        else:
            if self.downloaded_at is None:
                when = "日期未知"
            else:  # 芝加哥中午下载的，在 KST 已是第二天：不注明时区时读者会以为日期错了
                when = f"{self.downloaded_at.astimezone(tz):%Y-%m-%d %H:%M}" if tz else f"{self.downloaded_at.astimezone(KST):%Y-%m-%d} KST"
            base = f"{len(codes)} 家，{when} 下载"
            if self.downloaded_at is not None and self._now() - self.downloaded_at > CORP_CODES_MAX_AGE:
                base += "（已过期，会在后台重下）"
        if self.downloading:
            base += "；正在后台下载"
        elif self.last_error:
            base += f"；上次下载失败：{self.last_error[:120]}"
        if self.read_only and not codes:
            base += "（预览模式不下载；tsen run 会在需要时下载）"
        return base


# ───────── 客户端 ─────────


class DartClient:
    """OpenDART 的共享客户端（新闻源、事件源共用）。用法见文件开头。"""

    def __init__(self, api_key: str, *, cache_path: Path | None = None, read_only: bool = False, timeout: float = 12.0,
                 client: httpx.AsyncClient | None = None, now: Callable[[], datetime] = utcnow,
                 download_timeout: float = CORP_CODES_TIMEOUT, retry_delay: float = RETRY_DELAY):
        if not api_key:
            raise ValueError("DART 需要 OPENDART_API_KEY")
        self._key = api_key
        self._client = client or make_client(timeout)
        self._now = now
        self._retry_delay = retry_delay
        self._download_timeout = download_timeout
        self._paused_until: datetime | None = None  # 020：额度用完，停到这个时刻
        self._disabled: str | None = None  # key 问题：整个客户端停用
        self._docs: OrderedDict[str, bytes] = OrderedDict()
        self.codes = DartCorpCodes(cache_path, read_only=read_only, download=self._download_corp_codes, now=now,
                                   timeout=download_timeout)
        self.codes.can_download = lambda: self.available

    @property
    def read_only(self) -> bool:
        return self.codes.read_only

    # 停用 / 暂停
    @property
    def available(self) -> bool:
        return self.unavailable_reason() is None

    def unavailable_reason(self) -> str | None:
        if self._disabled:
            return self._disabled
        if self._paused_until is not None:
            if self._now() < self._paused_until:
                return f"超出每日调用额度，停到 {self._paused_until.astimezone(KST):%m-%d %H:%M} KST"
            self._paused_until = None
        return None

    def raise_if_unavailable(self) -> None:
        why = self.unavailable_reason()
        if why:
            raise SourceError(f"[dart] {why}")

    def _fail(self, status: str, message: str, what: str) -> None:
        """status 不是 000 / 013：记下停用 / 暂停，抛 SourceError。"""
        message = norm_space(message)[:120]
        if status == STATUS_OVER_LIMIT:
            self._paused_until = next_kst_midnight(self._now())
            log.warning("DART 超出每日调用额度（%s），停到 KST 次日 0 点", message)
            raise SourceError(f"[dart] {what}：超出每日调用额度（020 {message}）")
        if status in KEY_ERRORS:
            if not self._disabled:
                log.error("DART 的 key 不能用（%s %s：%s），本次运行停用 DART；请检查 .env 的 OPENDART_API_KEY",
                          status, KEY_ERRORS[status], message)
            self._disabled = f"key 不能用（{status} {KEY_ERRORS[status]}），已停用"
            raise SourceError(f"[dart] {what}：{self._disabled}")
        raise SourceError(f"[dart] {what}：status {status} {message}")

    # 请求
    async def _request(self, url: str, params: dict[str, Any], what: str) -> httpx.Response:
        self.raise_if_unavailable()
        return await request(self._client, url, params={**params, "crtfc_key": self._key}, source="dart")

    async def _api_json(self, url: str, params: dict[str, Any], what: str) -> dict[str, Any] | None:
        """JSON 接口：000 → dict；013 → None；其他按状态码处理（800 / 900 重试一次）。"""
        for attempt in range(2):
            resp = await self._request(url, params, what)
            try:
                data = resp.json()
            except ValueError as exc:
                raise SourceError(f"[dart] {what} 返回的不是 JSON：{resp.text[:200]!r}") from exc
            if not isinstance(data, dict):
                raise SourceError(f"[dart] {what} 的 JSON 结构不符合预期：{str(data)[:200]!r}")
            status = str(data.get("status") or "")
            if status == STATUS_OK:
                return data
            if status == STATUS_NO_DATA:
                return None
            if status in TRANSIENT and attempt == 0:
                log.info("DART %s 返回 %s（%s），%.0f 秒后重试", what, status, data.get("message"), self._retry_delay)
                await asyncio.sleep(self._retry_delay)
                continue
            self._fail(status, str(data.get("message") or ""), what)
        raise AssertionError("unreachable")  # pragma: no cover

    async def list_filings(self, corp_code: str, bgn: date, end: date, *, detail_ty: str | None = None,
                           last_only: bool = False, max_pages: int = 3) -> list[DartFiling]:
        """公告目录（按 rcept_dt 在 [bgn, end] 内；接口接受未来日期）。默认按受理时刻倒序。没有数据返回 []。"""
        params: dict[str, Any] = {"corp_code": corp_code, "bgn_de": f"{bgn:%Y%m%d}", "end_de": f"{end:%Y%m%d}",
                                  "page_count": PAGE_COUNT}
        if detail_ty:
            params["pblntf_detail_ty"] = detail_ty
        if last_only:
            params["last_reprt_at"] = "Y"
        out: list[DartFiling] = []
        page = 1
        while True:
            data = await self._api_json(LIST_URL, {**params, "page_no": page}, "list.json")
            if data is None:
                break
            out += [DartFiling.from_row(r) for r in data.get("list") or [] if isinstance(r, dict) and r.get("rcept_no")]
            try:
                total = int(data.get("total_page") or 1)
            except (TypeError, ValueError):
                total = 1
            if page >= total:
                break
            if page >= max_pages:
                log.info("DART list.json %s：共 %d 页，只取前 %d 页", corp_code, total, max_pages)
                break
            page += 1
        return out

    async def company_times(self, corp_code: str) -> dict[str, datetime]:
        """公司 RSS 里各公告的真实提交时刻（UTC）。只含最近约一周；取不到返回 {}（不抛）。"""
        try:
            resp = await request(self._client, RSS_URL, params={"crpCd": corp_code}, retries=1, source="dart_rss")
            return parse_company_rss(resp.content)
        except Exception as exc:  # noqa: BLE001 - RSS 只用来补时刻，失败就退回“时间仅到日”
            log.info("DART 公司 RSS 取不到（%s），这次的公告时间只到日：%s", corp_code, exc)
            return {}

    async def document(self, rcept_no: str) -> bytes:
        """公告原文（zip）。只缓存成功的结果（提交后约 15 分钟才能下载，早了会是 013 / 014）。只下小公告。"""
        if not re.fullmatch(r"\d{14}", rcept_no or ""):
            raise SourceError(f"[dart] 不是有效的 rcept_no：{rcept_no!r}")
        if rcept_no in self._docs:
            self._docs.move_to_end(rcept_no)
            return self._docs[rcept_no]
        what = f"document.xml {rcept_no}"
        for attempt in range(2):
            resp = await self._request(DOCUMENT_URL, {"rcept_no": rcept_no}, what)
            content = resp.content
            if content[:2] == b"PK":
                self._docs[rcept_no] = content
                while len(self._docs) > DOC_CACHE_SIZE:
                    self._docs.popitem(last=False)
                return content
            status, message = _xml_status(content)
            if status in TRANSIENT and attempt == 0:
                await asyncio.sleep(self._retry_delay)
                continue
            if status == STATUS_OVER_LIMIT or status in KEY_ERRORS:
                self._fail(status, message, what)
            raise SourceError(f"[dart] {what}：没有原文（status {status or '?'} {norm_space(message)[:120]}）")
        raise AssertionError("unreachable")  # pragma: no cover

    async def _download_corp_codes(self) -> bytes:
        """下载代码表 zip（单次请求，长超时，不重试：失败了由 DartCorpCodes 退避重试）。"""
        self.raise_if_unavailable()
        try:
            resp = await self._client.get(CORP_CODE_URL, params={"crtfc_key": self._key}, timeout=self._download_timeout)
        except httpx.HTTPError as exc:
            raise SourceError(f"[dart] 代码表下载失败：{type(exc).__name__}: {_redact(str(exc))}") from exc
        if resp.status_code >= 400:
            raise SourceError(f"[dart] 代码表下载失败：HTTP {resp.status_code}", status=resp.status_code)
        content = resp.content
        if content[:2] != b"PK":
            status, message = _xml_status(content)
            if not status:
                try:
                    data = json.loads(content.decode("utf-8", "replace"))
                    status, message = str(data.get("status") or ""), str(data.get("message") or "")
                except (ValueError, AttributeError):
                    pass
            self._fail(status or "?", message or content[:120].decode("utf-8", "replace"), "corpCode.xml")
        return content

    # 代码表
    def corp_code(self, stock_code: str) -> str | None:
        """6 位 stock_code（000660）→ 8 位 corp_code；查不到返回 None（并在后台下载代码表，见 DartCorpCodes）。"""
        return self.codes.lookup(stock_code)

    def status(self, tz: ZoneInfo | None = None) -> str:
        why = self.unavailable_reason()
        return f"代码表 {self.codes.status(tz)}" + (f"；{why}" if why else "")

    async def aclose(self) -> None:
        await self.codes.aclose()
        await self._client.aclose()


def _xml_status(content: bytes) -> tuple[str, str]:
    """document.xml / corpCode.xml 出错时返回的 XML：<result><status>013</status><message>…</message></result>。"""
    text = content[:2000].decode("utf-8", "replace")
    st = re.search(r"<status>\s*(\w+)\s*</status>", text)
    msg = re.search(r"<message>(.*?)</message>", text, re.S)
    return (st.group(1) if st else ""), (msg.group(1) if msg else "")


def parse_company_rss(content: bytes) -> dict[str, datetime]:
    """companyRSS.xml → {rcept_no: 提交时刻（UTC）}。"""
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise SourceError(f"[dart] 公司 RSS 解析失败：{exc}") from exc
    out: dict[str, datetime] = {}
    for item in root.iter("item"):
        link = (item.findtext("link") or item.findtext("guid") or "").strip()
        m = re.search(r"rcpNo=(\d{14})", link)
        pub = (item.findtext("pubDate") or "").strip()
        if not m or not pub:
            continue
        try:
            ts = parsedate_to_datetime(pub)
        except (TypeError, ValueError):
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        out[m.group(1)] = ts.astimezone(UTC)
    return out


# ───────── 公告原文 ─────────


def read_document(zip_bytes: bytes) -> tuple[str, str]:
    """document.xml 的 zip → (格式, 文本)。格式 "kind"：交易所 KIND 申报（rcept_no 第 9–10 位 80 / 90），其实是 HTML，
    meta 写 euc-kr、实际是 UTF-8（一律按 UTF-8 解码）；"dart4"：直接向 DART 申报的 dart4.xsd XML（不保证是合法 XML）。"""
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise SourceError(f"[dart] 原文不是 zip：{zip_bytes[:120]!r}") from exc
    names = zf.namelist()
    if not names:
        raise SourceError("[dart] 原文 zip 是空的")
    main = next((n for n in names if "_" not in Path(n).stem), names[0])  # 附件是 <rcept_no>_<n>.xml
    text = zf.read(main).decode("utf-8", errors="replace").lstrip("﻿")
    head = text[:500].lower()
    fmt = "kind" if "<html" in head and "<document" not in head else "dart4"
    return fmt, text


def table_rows(html: str) -> list[list[str]]:
    """KIND HTML 的每个 <tr> → 单元格文字（<br> 当空格，空白规整）。按单元格文字找行，别靠表格 id 编号（不稳定）。"""
    from lxml import html as lxml_html

    src = re.sub(r"(?i)<br\s*/?>", " ", html)
    src = re.sub(r"^\s*<\?xml[^>]*\?>", "", src)
    if not src.strip():
        return []
    try:
        doc = lxml_html.fromstring(src)
    except (ValueError, TypeError) as exc:  # lxml 对空文档、带编码声明的 str 会报 ValueError
        raise SourceError(f"[dart] HTML 解析失败：{exc}") from exc
    rows = []
    for tr in doc.iter("tr"):
        cells = [norm_space(c.text_content()) for c in tr if isinstance(c.tag, str) and c.tag.lower() in ("td", "th")]
        if cells:
            rows.append(cells)
    return rows


_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_HHMM_RE = re.compile(r"(\d{1,2}):(\d{2})")


def _iso_date(s: str) -> date | None:
    m = _DATE_RE.search(s or "")
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


# 不是业绩会的 IR：路演、投资者大会、海外会议（개최목적 里的写法，比较前已去空格、转大写）
_NOT_EARNINGS = ("NDR", "NON-DEAL", "ROADSHOW", "로드쇼", "컨퍼런스", "콘퍼런스", "CONFERENCE", "포럼", "FORUM", "CORPDAY",
                 "CORPORATEDAY", "해외", "투자자미팅", "1:1미팅", "1:1", "SMALLGROUP")
# 장소 里出现这些就是海外会议
_OVERSEAS = ("해외", "싱가포르", "홍콩", "미국", "뉴욕", "보스턴", "샌프란시스코", "로스앤젤레스", "런던", "영국", "유럽", "프랑크푸르트",
             "파리", "일본", "도쿄", "중국", "상하이", "상해", "베이징", "대만", "타이베이", "호주", "시드니", "두바이", "캐나다", "토론토",
             "Singapore", "Hong Kong", "New York", "London", "Tokyo")


@dataclass(frozen=True)
class IrNotice:
    """기업설명회(IR)개최(안내공시)：哪天几点、目的、方式、地点。时间是 KST（海外地点的会议时间是当地时间，不能当 KST）。"""

    day: date
    time: time | None
    purpose: str  # 3. 개최목적
    method: str  # 4. 개최방법
    place: str  # 장소（"-" → ""）

    @property
    def overseas(self) -> bool:
        """会议在海外（时间是当地时间，不能当 KST）。"""
        return any(k in self.place for k in _OVERSEAS)

    @property
    def is_earnings(self) -> bool:
        """业绩说明会。개최목적 写“3분기 경영실적 발표”“실적 설명”，或者只写“2026년 3분기 기업설명회”；
        路演（NDR）、投资者大会（컨퍼런스 / 포럼 / Corp Day）、海外会议不算——它们的 개최목적 也常写“3분기 실적 및 사업 설명”，
        2026-09～11 全市场的 IR 预告里有 21 次由它们顶掉了真正的业绩会日期（审查 events-1）。"""
        p = self.purpose.replace(" ", "")
        q = p.upper().replace("컨퍼런스콜", "").replace("CONFERENCECALL", "")
        m = (self.method or "").upper().replace(" ", "")
        if self.overseas or any(k in q for k in _NOT_EARNINGS) or "NDR" in m or "NON-DEAL" in m:
            return False
        return "실적" in p or bool(re.search(r"([1-4]분기|반기|연간|결산)(기업설명회|IR)", p))

    @property
    def at(self) -> datetime | None:
        """会议时刻（UTC）；没有时间时为 None。"""
        if self.time is None:
            return None
        return datetime.combine(self.day, self.time, tzinfo=KST).astimezone(UTC)

    @property
    def local_time(self) -> str:
        return f"{self.day.isoformat()} {self.time:%H:%M} KST" if self.time else f"{self.day.isoformat()}（KST，时间未定）"

    @property
    def conference_call(self) -> bool:
        m = self.method.lower().replace(" ", "")
        return "conferencecall" in m or "컨퍼런스콜" in m or "컨퍼런스" in m


def parse_ir(html: str) -> IrNotice | None:
    """IR 预告：取文档里**最后一个**第一格以“1. 일시”开头的行（更正文档前面是 정정 表、后面附更正后的完整表），
    以及它后面的 장소 / 3. 개최목적 / 4. 개최방법。找不到日期返回 None。"""
    rows = table_rows(html)
    idx = [i for i, r in enumerate(rows) if r and r[0].replace(" ", "").startswith("1.일시")]
    if not idx:
        return None
    i0 = idx[-1]
    row = rows[i0]
    day = None
    tm = None
    for j, cell in enumerate(row):
        if day is None:
            day = _iso_date(cell)
            if day is not None:
                for later in row[j:]:
                    m = _HHMM_RE.search(later.replace(day.isoformat(), ""))
                    if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
                        tm = time(int(m.group(1)), int(m.group(2)))
                        break
    if day is None:
        return None

    def value(prefix: str) -> str:
        for r in rows[i0:]:
            if r and r[0].replace(" ", "").startswith(prefix):
                v = r[-1] if len(r) > 1 else ""
                return "" if v in ("-", "") else v
        return ""

    place = ""
    for r in rows[i0 + 1:]:
        if r and r[0].replace(" ", "") == "장소":
            place = "" if r[-1] in ("-", "", "장소") else r[-1]
            break
    return IrNotice(day=day, time=tm, purpose=value("3.개최목적"), method=value("4.개최방법"), place=place)


# 잠정실적

_UNIT_RE = re.compile(r"단위\s*:\s*(백만원|억원|조원|천원|원)")
UNIT_MULTIPLIER = {"원": 1.0, "천원": 1e3, "백만원": 1e6, "억원": 1e8, "조원": 1e12}
_TURN = {"흑자전환": "扭亏为盈", "적자전환": "由盈转亏", "적자지속": "持续亏损", "적자확대": "亏损扩大", "적자축소": "亏损收窄"}
_QUARTER_CN = {1: "一", 2: "二", 3: "三", 4: "四"}


def _abs(x: float | None) -> float | None:
    return None if x is None else abs(x)


def _num(s: str) -> float | None:
    s = (s or "").replace(",", "").replace(" ", "").strip()
    if s in ("", "-", "−"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


@dataclass(frozen=True)
class PreliminaryLine:
    """一个科目：当期（韩元）、环比 / 同比（%），转盈转亏时百分比是空、note 写原因。"""

    current_krw: float | None
    qoq_pct: float | None = None
    yoy_pct: float | None = None
    qoq_note: str = ""
    yoy_note: str = ""


@dataclass(frozen=True)
class Preliminary:
    """연결재무제표기준영업(잠정)실적：业绩快报。"""

    unit: str
    consolidated: bool
    year: int | None
    quarter: int | None  # None：期间推不出（或是全年）
    period_start: date | None
    period_end: date | None
    revenue: PreliminaryLine | None
    operating_profit: PreliminaryLine | None
    net_income: PreliminaryLine | None

    @property
    def period_cn(self) -> str:
        if self.year and self.quarter:
            return f"{self.year} 年{_QUARTER_CN[self.quarter]}季度"
        if self.year:
            return f"{self.year} 年"
        return ""

    def summary(self) -> str:
        """一句中文：“2026 年三季度（合并）：营收 104.6 万亿韩元（环比 +31.9%，同比 +327.9%）；营业利润 …”。没有数字返回空串。"""
        parts = []
        for label, line in (("营收", self.revenue), ("营业利润", self.operating_profit), ("净利润", self.net_income)):
            if line is None or line.current_krw is None:
                continue
            chg = [c for c in (_chg("环比", line.qoq_pct, line.qoq_note), _chg("同比", line.yoy_pct, line.yoy_note)) if c]
            parts.append(f"{label} {format_krw(line.current_krw)}" + (f"（{'，'.join(chg)}）" if chg else ""))
        if not parts:
            return ""
        head = self.period_cn + ("（合并）" if self.consolidated else "")
        return (f"{head}：" if head else "") + "；".join(parts)


def _chg(label: str, pct: float | None, note: str) -> str:
    if pct is not None:
        return f"{label} {pct:+.1f}%"
    return f"{label}{note}" if note else ""


def format_krw(amount: float) -> str:
    """韩元金额 → “104.6 万亿韩元” / “1,937 亿韩元” / “50.0 亿韩元” / “3,000 万韩元”。"""
    a = abs(amount)
    sign = "-" if amount < 0 else ""
    if a >= 1e12:
        return f"{sign}{a / 1e12:.1f} 万亿韩元"
    if a >= 1e10:
        return f"{sign}{a / 1e8:,.0f} 亿韩元"
    if a >= 1e8:
        return f"{sign}{a / 1e8:.1f} 亿韩元"
    return f"{sign}{a / 1e4:,.0f} 万韩元"


def parse_preliminary(html: str) -> Preliminary | None:
    """业绩快报（samples.md §3.3 的新旧两种格式与三星的 조원 指引）：单位、期间、매출액 / 영업이익 / 당기순이익 的当期、
    环比 %、同比 %（同比列的位置按表头有没有“흑자적자전환여부”判断）。找不到单位或任何一个科目返回 None。"""
    rows = table_rows(html)
    flat = " ".join(" | ".join(r) for r in rows)
    m = _UNIT_RE.search(flat)
    if not m:
        return None
    unit = m.group(1)
    mult = UNIT_MULTIPLIER[unit]
    # 合并口径：标题（연결재무제표 기준 영업(잠정)실적）或表格（1. 연결실적내용）里写着“연결”
    title = re.search(r"(?is)<title>(.*?)</title>", html)
    consolidated = ("연결재무제표" in title.group(1).replace(" ", "")) if title else "연결실적" in flat.replace(" ", "")

    # 期间：优先 “당기실적 | YYYY-MM-DD | ~ | YYYY-MM-DD”
    start = end = None
    for r in rows:
        if r and r[0].replace(" ", "") == "당기실적":
            ds = [d for d in (_iso_date(c) for c in r[1:]) if d]
            if len(ds) >= 2:
                start, end = ds[0], ds[1]
                break
    year = quarter = None
    if start and end:
        year = end.year
        months = (end.year - start.year) * 12 + end.month - start.month + 1
        if months <= 3:
            quarter = (end.month - 1) // 3 + 1
    else:
        hm = re.search(r"\((\d{4})년\s*/?\s*(\d)분기\)", flat)  # <br> 在表格里变成空格
        if hm:
            year, quarter = int(hm.group(1)), int(hm.group(2))
        else:
            ym = re.search(r"\('?(\d{2})\.(\d)Q\)", flat)
            if ym:
                year, quarter = 2000 + int(ym.group(1)), int(ym.group(2))
    if quarter is not None and not 1 <= quarter <= 4:
        quarter = None

    new_layout = any("흑자적자전환여부" in c.replace(" ", "") for r in rows for c in r)

    def line(name: str) -> PreliminaryLine | None:
        for r in rows:
            if len(r) >= 3 and r[0].replace(" ", "").startswith(name) and r[1].replace(" ", "") == "당해실적":
                v = r[2:]

                def at(k: int, v: list[str] = v) -> str:  # 当场就用；绑定这一行的 v（ruff B023）
                    return v[k] if k < len(v) else ""

                cur = _num(at(0))
                if new_layout:  # 당기 | 전기 | 전기대비% | 흑자적자전환 | 전년동기 | 전년동기대비% | 흑자적자전환
                    qoq, qn, yoy, yn = _num(at(2)), at(3), _num(at(5)), at(6)
                else:  # 당기 | 전기 | 전기대비% | 전년동기 | 전년동기대비%
                    qoq, qn, yoy, yn = _num(at(2)), "", _num(at(4)), ""
                return PreliminaryLine(
                    current_krw=None if cur is None else cur * mult, qoq_pct=qoq, yoy_pct=yoy,
                    qoq_note=_TURN.get(qn.replace(" ", ""), ""), yoy_note=_TURN.get(yn.replace(" ", ""), ""),
                )
        return None

    rev, op, ni = line("매출액"), line("영업이익"), line("당기순이익")
    if rev is None and op is None and ni is None:
        return None
    return Preliminary(unit=unit, consolidated=consolidated, year=year, quarter=quarter, period_start=start,
                       period_end=end, revenue=rev, operating_profit=op, net_income=ni)


# D005 거래계획보고서

_ACODE_RE = re.compile(r'<DOCUMENT-NAME[^>]*ACODE="(\d+)"')
_FIRST_FILED_RE = re.compile(r"최초\s*제출일\s*[:：]?\s*(\d{4})\s*[년.\-/]\s*(\d{1,2})\s*[월.\-/]\s*(\d{1,2})")


@dataclass(frozen=True)
class TradePlanRow:
    """计划里的一笔（TRAN_PLN 组的一行）。sign：方式显示值里的 (+) / (-)，买入 / 受赠是 +1、卖出等是 -1，看不出是 0。"""

    start: date | None
    end: date | None
    method: str  # 韩文显示值，如 장외매도(-)
    sign: int
    security: str  # STR_KND 显示值，如 보통주
    shares: int | None
    unit_price_krw: float | None
    amount_krw: float | None  # TRAN_AMT；赠与等为 None

    @property
    def value_krw(self) -> float | None:
        if self.amount_krw is not None:
            return self.amount_krw
        if self.shares is not None and self.unit_price_krw is not None:
            return self.shares * self.unit_price_krw
        return None


@dataclass(frozen=True)
class TradePlan:
    """임원ㆍ주요주주특정증권등거래계획보고서（D005，2024-07-24 施行：交易开始 30 天前申报）。只取需要的字段，不读个人信息。"""

    person: str  # IFR_NM
    position: str  # STF_PSM（职位）
    relationship: str  # MAIN_SH 显示值（사실상지배주주…；"-" → ""）
    rows: tuple[TradePlanRow, ...]
    pct: float | None  # STR_STK_RT：交易比例（%）
    first_filed: date | None  # 更正报告：<CORRECTION> 里的“정정대상 공시서류의 최초제출일”；原件为 None
    doc_code: str = ""  # DOCUMENT-NAME 的 ACODE（00633 计划；00635 撤回报告）

    @property
    def sales(self) -> tuple[TradePlanRow, ...]:
        return tuple(r for r in self.rows if r.sign < 0)

    @property
    def sale_shares(self) -> int | None:
        xs = [r.shares for r in self.sales if r.shares is not None]
        return sum(xs) if xs else None

    @property
    def sale_value_krw(self) -> float | None:
        xs = [r.value_krw for r in self.sales]
        return sum(xs) if xs and all(x is not None for x in xs) else None

    @property
    def sale_start(self) -> date | None:
        xs = [r.start for r in self.sales if r.start]
        return min(xs) if xs else None

    @property
    def sale_end(self) -> date | None:
        xs = [r.end or r.start for r in self.sales if r.end or r.start]
        return max(xs) if xs else None

    @property
    def sale_methods(self) -> str:
        return "、".join(dict.fromkeys(r.method for r in self.sales if r.method))

    @property
    def market_sale(self) -> bool:
        """减持的几笔是不是都是卖出（장내 / 장외매도、시간외매매）；含赠与（증여(-)）、代物清偿、特别关系解除等时为 False，
        显示成“转让 / 赠与”而不是“出售”（审查 events-5：实际卖出计划里一半的 (-) 行是赠与）。"""
        return bool(self.sales) and all(("매도" in r.method or "시간외" in r.method) for r in self.sales)


def _parse_dart4(xml_text: str):
    """dart4 XML 不保证合法（裸 &、属性里裸 "）：先把不像实体的 & 转义，再用 lxml 的 recover 模式。"""
    from lxml import etree

    fixed = re.sub(r"&(?!#?\w+;)", "&amp;", xml_text)
    fixed = re.sub(r"^\s*<\?xml[^>]*\?>", "", fixed)
    parser = etree.XMLParser(recover=True, huge_tree=True, resolve_entities=False, no_network=True)
    try:
        return etree.fromstring(fixed.encode("utf-8"), parser)
    except etree.XMLSyntaxError as exc:
        raise SourceError(f"[dart] dart4 XML 解析失败：{exc}") from exc


def _cell_text(el) -> str:
    return norm_space("".join(el.itertext()))


def _ymd(s: str | None) -> date | None:
    s = (s or "").strip()
    if not re.fullmatch(r"\d{8}", s):
        return None
    try:
        return datetime.strptime(s, "%Y%m%d").date()
    except ValueError:
        return None


def _first_filed(xml_text: str) -> date | None:
    block = re.search(r"(?s)<CORRECTION\b.*?</CORRECTION>", xml_text)
    text = re.sub(r"<[^>]+>", " ", block.group(0)) if block else ""
    m = _FIRST_FILED_RE.search(text)
    if m is None and not block:
        m = _FIRST_FILED_RE.search(re.sub(r"<[^>]+>", " ", xml_text))
    if m is None:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def parse_trade_plan(xml_text: str) -> TradePlan | None:
    """D005 原文 → TradePlan：人（IFR_NM）、职位（STF_PSM）、MAIN_SH；计划行（TRAN_PLN 组，每行一笔，开始 / 结束日在第一行
    ROWSPAN，后面几行沿用）；比例 STR_STK_RT；更正报告的最初提交日。不是计划报告（撤回报告 00635）或没有计划行返回 None。"""
    m = _ACODE_RE.search(xml_text[:3000])
    doc_code = m.group(1) if m else ""
    if doc_code and doc_code != "00633":
        return None
    root = _parse_dart4(xml_text)
    if root is None:
        return None

    def te(code: str) -> str:
        for el in root.iter("TE"):
            if el.get("ACODE") == code:
                return _cell_text(el)
        return ""

    def tu(code: str) -> str:
        for el in root.iter("TU"):
            if el.get("AUNIT") == code:
                return _cell_text(el)
        return ""

    rows: list[TradePlanRow] = []
    for group in root.iter("TABLE-GROUP"):
        if group.get("ACLASS") != "TRAN_PLN":
            continue
        start = end = None
        for tr in group.iter("TR"):
            cells: dict[str, tuple[str, str]] = {}
            for c in tr:
                if not isinstance(c.tag, str) or c.tag not in ("TE", "TU"):
                    continue
                code = c.get("ACODE") or c.get("AUNIT") or ""
                cells[code] = (c.get("AUNITVALUE") or "", _cell_text(c))
            if "MDF_STR_DT" in cells:
                start = _ymd(cells["MDF_STR_DT"][0])
            if "MDF_END_DT" in cells:
                end = _ymd(cells["MDF_END_DT"][0])
            method = cells.get("MDF_MT", ("", ""))[1]
            if method in ("", "-"):
                continue
            sign = -1 if "(-)" in method else 1 if "(+)" in method else 0
            # 方向只看方式里的 (+) / (-)：实际申报里卖出行的股数、金额有的写成负数（2026-09～11 全市场 28 份卖出计划里 10 份，
            # 且同一份里股数负、金额正的都有，审查 events-2），一律取绝对值，免得写成“拟减持 -5,431,250 股”、合计互相抵消
            shares, price, amount = (_abs(_num(cells.get(k, ("", ""))[1])) for k in ("STR_STK_CNT", "ACI_AMT2", "TRAN_AMT"))
            rows.append(TradePlanRow(
                start=start, end=end, method=method, sign=sign,
                security="" if cells.get("STR_KND", ("", "-"))[1] == "-" else cells.get("STR_KND", ("", ""))[1],
                shares=None if shares is None else int(shares),
                unit_price_krw=price,
                amount_krw=amount,
            ))
    if not rows:
        return None
    rel = tu("MAIN_SH")
    return TradePlan(
        person=te("IFR_NM"), position="" if te("STF_PSM") == "-" else te("STF_PSM"),
        relationship="" if rel == "-" else rel, rows=tuple(rows), pct=_num(te("STR_STK_RT")),
        first_filed=_first_filed(xml_text), doc_code=doc_code,
    )
