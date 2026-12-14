"""简报存档页的数据：briefs 表 + messages 表里的简报，合并去重、筛选、按日分组、分页、关键词搜索。

两张表的关系：
- briefs 表：App.run_brief 推送成功后才写（kind = premarket / close / weekly 明确），从第一份简报起就有；
- messages 表（notify/recording.py）：之后才加的，每条推送都记，包括没送达的（ok = 0，briefs 表里没有）。
同一份简报两边都有时合成一条：ok 的消息先按渠道消息 ID（飞书 om_xxx）对上，对不上再按“标题相同、正文长度相同”，
都要求标题相同、时间相差不超过 MATCH_WINDOW（briefs.created_at 是定时点，消息是推送那一刻；本地模型写简报实测晚 1–31 分钟）。
console 渠道的消息 ID 是进程内计数、重启会重复，所以 ID 相同也要标题、时间对得上。

每条的 key：b<briefs.id>（两边都有、或只在 briefs 表）/ m<messages.id>（只在 messages 表）；合并了的 m<id> 也认得出（跳到 b<id>）。
列表只读标题和正文开头（PREVIEW_CHARS），正文按需单独取；搜索在库里做（LIKE），不把全部正文读进内存。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from tickersentinel.storage import Storage
from tickersentinel.timeutil import fmt_local, weekday_cn
from tickersentinel.web import i18n
from tickersentinel.web.common import to_dt
from tickersentinel.web.markdown import strip_md

log = logging.getLogger(__name__)

KINDS = [("premarket", "盘前"), ("close", "收盘"), ("weekly", "周报")]
KIND_NAMES = dict(KINDS)
FULL_NAMES = {"premarket": "盘前简报", "close": "收盘简报", "weekly": "周报"}
# agents/brief.TITLES 的开头：只在 messages 表里的那几条靠标题认出种类
TITLE_MARKS = {"premarket": ("☀️ 盘前简报", "盘前简报"), "close": ("🌙 收盘简报", "收盘简报"), "weekly": ("📅 周报", "周报")}
CHANNEL_NAMES = {"feishu": "飞书", "console": "终端", "telegram": "Telegram"}

MATCH_WINDOW = timedelta(hours=2)
PREVIEW_CHARS = 600  # 列表里每条只读这么多字的正文
PREVIEW_LEN = 140  # 显示的摘要长度
PAGE_SIZE = 40
MAX_QUERY = 100
ASK_MAX = 6000  # 和 web/pages/chat.MAX_CONTEXT 一致：“问一下”带上的正文最多这么多字


@dataclass
class BriefEntry:
    key: str  # b<briefs.id> / m<messages.id>
    kind: str  # premarket / close / weekly；认不出时为 ""
    title: str
    at: datetime | None  # 简报的时刻：briefs.created_at（定时点），只有消息时为推送时刻
    brief_id: int | None = None
    message_ids: list[int] = field(default_factory=list)  # messages 表里对应的记录（通常 0 或 1 条）
    sent_at: datetime | None = None  # 推送时刻（消息表里有才知道）
    channel: str | None = None
    channel_message_id: str | None = None
    ok: bool = True
    error: str | None = None
    head: str = ""  # 正文开头（列表的摘要用）
    length: int = 0  # 正文字数
    body: str | None = None  # 详情页才取

    @property
    def kind_name(self) -> str:
        return i18n.t(KIND_NAMES.get(self.kind, "简报"))

    @property
    def full_name(self) -> str:
        return i18n.t(FULL_NAMES.get(self.kind, "简报"))

    @property
    def clean_title(self) -> str:
        t = (self.title or "").strip()
        for mark in ("☀️", "🌙", "📅"):
            if t.startswith(mark):
                t = t[len(mark):].strip()
        return i18n.brief_title(t) if t else self.full_name

    @property
    def preview(self) -> str:
        lines = [ln.strip() for ln in strip_md(self.head).splitlines() if ln.strip()]
        text = " · ".join(lines)
        return text if len(text) <= PREVIEW_LEN else text[:PREVIEW_LEN - 1] + "…"

    @property
    def channel_name(self) -> str:
        return i18n.t(CHANNEL_NAMES.get(self.channel or "", self.channel or ""))

    @property
    def status(self) -> str:
        """sent（已推送）/ failed（没送达）。briefs 表只记推送成功的，所以只有消息表里 ok = 0 的才算没送达。"""
        return "sent" if self.ok else "failed"

    @property
    def status_name(self) -> str:
        if not self.ok:
            return i18n.t("未送达")
        return i18n.t("已推送 · {c}", c=self.channel_name) if self.channel_name else i18n.t("已推送")

    @property
    def delay_minutes(self) -> int | None:
        """推送比定时点晚了几分钟（大模型写简报的时间）；不知道或不到 2 分钟时为 None。"""
        if self.brief_id is None or self.sent_at is None or self.at is None:
            return None
        m = int((self.sent_at - self.at).total_seconds() // 60)
        return m if m >= 2 else None

    def ask_text(self) -> str:
        """“问一下”带给对话的正文：标题 + 去掉 Markdown 的正文。"""
        text = f"{self.title}\n{strip_md(self.body if self.body is not None else self.head)}".strip()
        return text[:ASK_MAX]


def kind_of_title(title: str | None) -> str:
    t = (title or "").strip()
    for kind, marks in TITLE_MARKS.items():
        if any(t.startswith(m) for m in marks):
            return kind
    return ""


def _query(storage: Storage, sql: str, params: tuple = ()) -> list[dict]:
    with storage._lock:  # noqa: SLF001 - 只读查询（和 overview_feed 一样）
        rows = storage.conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def load_entries(storage: Storage) -> list[BriefEntry]:
    """全部简报（不含正文），合并去重，从晚到早。"""
    try:
        briefs = _query(storage, "SELECT id, kind, created_at, title, message_id, length(body) AS n,"
                                 f" substr(body, 1, {PREVIEW_CHARS}) AS head FROM briefs")
        msgs = _query(storage, "SELECT id, sent_at, title, channel, message_id, ok, error, length(body) AS n,"
                               f" substr(body, 1, {PREVIEW_CHARS}) AS head FROM messages WHERE kind = 'brief'")
    except Exception as exc:  # noqa: BLE001 - 库坏了不让整页出错
        log.warning("读取简报失败：%s", exc)
        return []
    entries: list[BriefEntry] = []
    for r in briefs:
        kind = str(r.get("kind") or "")
        entries.append(BriefEntry(
            key=f"b{r['id']}", kind=kind if kind in KIND_NAMES else kind_of_title(r.get("title")),
            title=r.get("title") or "", at=to_dt(r.get("created_at")), brief_id=int(r["id"]),
            channel_message_id=r.get("message_id") or None, head=r.get("head") or "", length=int(r.get("n") or 0)))
    taken: set[int] = set()  # 已经合并了消息的 briefs id

    def candidates(m: dict) -> list[BriefEntry]:
        sent = to_dt(m.get("sent_at"))
        if sent is None:
            return []
        es = [e for e in entries if e.brief_id not in taken and e.at is not None
              and abs(sent - e.at) <= MATCH_WINDOW and (e.title or "") == (m.get("title") or "")]
        return sorted(es, key=lambda e: abs((sent - e.at).total_seconds()))  # type: ignore[operator]

    # 先按渠道消息 ID 配对（最可靠），再按正文长度；没送达的消息不和 briefs 行合并（briefs 只记送达的）
    pending = sorted(msgs, key=lambda x: int(x["id"]))
    for pass_ in ("mid", "len"):
        rest: list[dict] = []
        for m in pending:
            match = None
            if bool(m.get("ok", 1)):
                for e in candidates(m):
                    if pass_ == "mid" and m.get("message_id") and m["message_id"] == e.channel_message_id:
                        match = e
                        break
                    if pass_ == "len" and int(m.get("n") or 0) == e.length:
                        match = e
                        break
            if match is None:
                rest.append(m)
                continue
            taken.add(match.brief_id)  # type: ignore[arg-type]
            match.message_ids.append(int(m["id"]))
            match.sent_at = to_dt(m.get("sent_at"))
            match.channel = m.get("channel") or None
            match.channel_message_id = m.get("message_id") or match.channel_message_id
        pending = rest
    for m in pending:
        entries.append(BriefEntry(
            key=f"m{m['id']}", kind=kind_of_title(m.get("title")), title=m.get("title") or "",
            at=to_dt(m.get("sent_at")), message_ids=[int(m["id"])], sent_at=to_dt(m.get("sent_at")),
            channel=m.get("channel") or None, channel_message_id=m.get("message_id") or None,
            ok=bool(m.get("ok", 1)), error=m.get("error") or None, head=m.get("head") or "",
            length=int(m.get("n") or 0)))
    entries.sort(key=lambda e: (e.at.timestamp() if e.at else 0.0, e.brief_id or 0,
                                e.message_ids[0] if e.message_ids else 0), reverse=True)
    return entries


def search_keys(storage: Storage, q: str) -> set[str]:
    """标题或正文里含 q 的简报 key（b<id> / m<id>；英文不分大小写）。"""
    like = _like(q)
    keys: set[str] = set()
    try:
        for r in _query(storage, "SELECT id FROM briefs WHERE title LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\'",
                        (like, like)):
            keys.add(f"b{r['id']}")
        for r in _query(storage, "SELECT id FROM messages WHERE kind = 'brief' AND"
                                 " (title LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\')", (like, like)):
            keys.add(f"m{r['id']}")
    except Exception as exc:  # noqa: BLE001
        log.warning("搜索简报失败：%s", exc)
    return keys


def entry_keys(e: BriefEntry) -> set[str]:
    keys = {f"m{i}" for i in e.message_ids}
    if e.brief_id is not None:
        keys.add(f"b{e.brief_id}")
    return keys


def normalize_key(key: str) -> str | None:
    """路径里的 key：b<数字> / m<数字>，纯数字当 b<数字>；别的写法为 None。"""
    k = (key or "").strip().lower()
    if k.isdigit():
        k = "b" + k
    if len(k) < 2 or len(k) > 13 or k[0] not in "bm" or not k[1:].isdigit():
        return None
    return k


def find(entries: list[BriefEntry], key: str) -> int | None:
    """key 在列表里的位置；合并了的 m<id> 也找得到。"""
    k = normalize_key(key)
    if k is None:
        return None
    for i, e in enumerate(entries):
        if e.key == k or k in entry_keys(e):
            return i
    return None


def load_body(storage: Storage, e: BriefEntry) -> str:
    try:
        if e.brief_id is not None:
            rows = _query(storage, "SELECT body FROM briefs WHERE id = ?", (e.brief_id,))
        else:
            rows = _query(storage, "SELECT body FROM messages WHERE id = ?", (e.message_ids[0],))
    except Exception as exc:  # noqa: BLE001
        log.warning("读取简报正文失败：%s", exc)
        return e.head
    return (rows[0].get("body") or "") if rows else e.head


def with_body(storage: Storage, e: BriefEntry) -> BriefEntry:
    return replace(e, body=load_body(storage, e))


# ───────── 筛选 ─────────


def _parse_date(raw: Any) -> date | None:
    try:
        return date.fromisoformat(str(raw).strip()) if raw else None
    except ValueError:
        return None


def _parse_month(raw: Any) -> tuple[int, int] | None:
    s = str(raw or "").strip()
    try:
        y, m = s.split("-")
        y_i, m_i = int(y), int(m)
    except ValueError:
        return None
    return (y_i, m_i) if 1 <= m_i <= 12 and 2000 <= y_i <= 2100 else None


@dataclass
class Filters:
    kind: str = ""  # "" = 全部
    month: str = ""  # YYYY-MM
    start: date | None = None  # 本地日期，含
    end: date | None = None  # 本地日期，含
    q: str = ""
    page: int = 1

    @classmethod
    def parse(cls, params: Any) -> "Filters":
        kind = str(params.get("kind") or "")
        month = str(params.get("month") or "").strip()
        try:
            page = max(1, min(int(params.get("page") or 1), 10_000))
        except (TypeError, ValueError):
            page = 1
        start, end = _parse_date(params.get("from")), _parse_date(params.get("to"))
        if start and end and start > end:
            start, end = end, start
        mon = _parse_month(month)
        return cls(kind=kind if kind in KIND_NAMES else "", month=f"{mon[0]:04d}-{mon[1]:02d}" if mon else "",
                   start=start, end=end, q=str(params.get("q") or "").strip()[:MAX_QUERY], page=page)

    @property
    def active(self) -> bool:
        return bool(self.kind or self.month or self.start or self.end or self.q)

    @property
    def has_range(self) -> bool:
        return bool(self.month or self.start or self.end)

    def query(self, **over: Any) -> str:
        """当前筛选的查询串（over 覆盖某几项，键 start / end 对应网址里的 from / to；空值不写）。
        改了翻页以外的项回到第 1 页。"""
        vals: dict[str, Any] = {"kind": self.kind, "month": self.month,
                                "from": self.start.isoformat() if self.start else "",
                                "to": self.end.isoformat() if self.end else "", "q": self.q, "page": self.page}
        if over and "page" not in over:
            vals["page"] = 1
        for k, v in over.items():
            if isinstance(v, date):
                v = v.isoformat()
            vals["from" if k == "start" else "to" if k == "end" else k] = v
        if str(vals["page"]) == "1":
            vals["page"] = ""
        pairs = [(k, v) for k, v in vals.items() if v not in ("", None)]
        return ("?" + urlencode(pairs)) if pairs else ""

    def keep(self) -> str:
        """详情页链接带上的筛选（不含页码）：上一份 / 下一份按同样的筛选走。"""
        return self.query(page=1)


def apply(entries: list[BriefEntry], f: Filters, tz, storage: Storage | None = None) -> list[BriefEntry]:
    out = entries
    if f.kind:
        out = [e for e in out if e.kind == f.kind]
    if f.has_range:
        mon = _parse_month(f.month)

        def ok(e: BriefEntry) -> bool:
            if e.at is None:
                return False
            d = e.at.astimezone(tz).date()
            if mon and (d.year, d.month) != mon:
                return False
            return not (f.start and d < f.start) and not (f.end and d > f.end)

        out = [e for e in out if ok(e)]
    if f.q and storage is not None:
        hits = search_keys(storage, f.q)
        out = [e for e in out if entry_keys(e) & hits]
    return out


_MONTHS_EN = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _month_text(k: str) -> str:
    """'2026-12' → “2026 年 12 月” / “Dec 2026”。"""
    if i18n.is_en():
        return f"{_MONTHS_EN[int(k[5:]) - 1]} {k[:4]}"
    return f"{k[:4]} 年 {int(k[5:])} 月"


def _weekday(ts: datetime, tz) -> str:
    return i18n.weekday(ts.astimezone(tz).weekday()) if i18n.is_en() else weekday_cn(ts, tz)


def months(entries: list[BriefEntry], tz) -> list[dict[str, Any]]:
    """有简报的月份（从晚到早）：[{value: YYYY-MM, text, count}]。"""
    counts: dict[str, int] = {}
    for e in entries:
        if e.at is not None:
            k = e.at.astimezone(tz).strftime("%Y-%m")
            counts[k] = counts.get(k, 0) + 1
    return [{"value": k, "text": _month_text(k), "count": n} for k, n in sorted(counts.items(), reverse=True)]


def counts_by_kind(entries: list[BriefEntry]) -> dict[str, int]:
    out = {k: 0 for k in KIND_NAMES}
    for e in entries:
        if e.kind in out:
            out[e.kind] += 1
    return out


@dataclass
class Page:
    items: list[BriefEntry]
    page: int
    pages: int
    total: int

    @property
    def has_prev(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page < self.pages


def paginate(entries: list[BriefEntry], page: int, size: int | None = None) -> Page:
    size = size or PAGE_SIZE
    pages = max(1, -(-len(entries) // size))
    page = max(1, min(page, pages))
    return Page(entries[(page - 1) * size: page * size], page, pages, len(entries))


def group_by_day(entries: list[BriefEntry], tz) -> list[dict[str, Any]]:
    """按本地日期分组（entries 已从晚到早）：[{day, title, rows}]。"""
    groups: list[dict[str, Any]] = []
    for e in entries:
        day = e.at.astimezone(tz).date() if e.at else None
        if not groups or groups[-1]["day"] != day:
            title = f"{fmt_local(e.at, tz, '%Y-%m-%d')} {_weekday(e.at, tz)}" if e.at else i18n.t("时间未知")
            groups.append({"day": day, "title": title, "rows": []})
        groups[-1]["rows"].append(e)
    return groups
