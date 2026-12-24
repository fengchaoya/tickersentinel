"""持仓页（/holdings）与首次向导“我的股票”那一步共用的数据（设置界面第 3 段，.work/settings-ui/stage3-spec.md）。

监控范围的语义一律复用 scope/（决策 19）：加持仓的“找联动”就是 tsen scope add 的 propose + replay_preview，“直接添加”
也用 Proposal 表达、走同一个 ScopeEditor.plan_add；写入只经 ScopeEditor.commit。这里只负责：
- 现在的持仓 / 只盯盘资产 / 主题整理成 JSON（build_payload）；
- 查代码（lookup，Yahoo 批量报价 discover.yahoo_names，带超时）；
- 出方案的后台任务（HoldingJobs：单独的线程和事件循环，一次一个，照 web/tune_jobs.py）和方案的暂存（PlanStore：按编号存在
  内存里、30 分钟过期，前端只回传编号，不回传整个方案）；
- 方案 / 删除方案的 JSON（plan_json、remove_payload）。

expect（指纹）：方案出来时读到的每个文件的指纹（Change.base）再做一次哈希，给前端的是这个短字符串（plan_token）；
确认时核对它，再拿服务器存着的 base 交给 commit 去和磁盘比（前端回传的东西不当路径用）。
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from tickersentinel.config import (
    ASSET_CLASS_NAMES,
    DEFAULT_THEME,
    EXCHANGE_NAMES,
    Settings,
    _infer_class,
    exchange_of,
    is_pseudo,
    is_us_symbol,
)
from tickersentinel.scope import discover
from tickersentinel.scope import edit as scope_edit
from tickersentinel.scope.discover import Pick, Proposal, ScopeError, short_name
from tickersentinel.sources.base import SourceError
from tickersentinel.timeutil import utcnow
from tickersentinel.web import i18n
from tickersentinel.web.i18n import ui_display, ui_label

if TYPE_CHECKING:
    from tickersentinel.llm.client import LLMClient
    from tickersentinel.scope.edit import Change
    from tickersentinel.sources.base import PriceSource

log = logging.getLogger(__name__)

PLAN_TTL = 1800.0  # 秒：方案在服务器内存里留多久（同飞书 /scope 的待确认 30 分钟）
PLAN_TIMEOUT = 300.0  # 秒：出一个方案（找联动 + 回放）最多多久
LOOKUP_TIMEOUT = 20.0  # 秒：查代码
REPLAY_DAYS = 5  # 同 tsen scope add
KEEP = 8  # 内存里最多留几个方案 / 任务
MODES = ("linked", "simple")
PEERS_SHOWN = 4  # 卡片上直接列几个同业（其余在 peers_full）


# ───────── 警报标准的一句话 ─────────


def alert_raw(settings: Settings, code: str) -> dict[str, Any]:
    """现在生效的警报标准（和检测同一份 rules_for）：{rapid_pct: {窗口: %}, day_pct: [...], z, idio_only, single_pct}。"""
    r = settings.rules_for(code)
    if r.rules == ["idio"]:  # 夜间篮子的成分：只在相对篮子单独大动时推
        return {"idio_only": True, "single_pct": r.idiosyncratic.min_move_pct}
    return {"idio_only": False, "rapid_pct": {str(w): r.min_move_pct[w] for w in r.windows_minutes},
            "day_pct": list(r.day_pct), "z": r.z_threshold}


def rules_summary(rapid: dict[Any, float], day: list[float]) -> str:
    """{窗口: %} + 全天档位 → 一句话。中文就是 tsen scope tune 的 rules_text（同一个函数），英文同样的结构。"""
    from tickersentinel.scope.tune import rules_text

    rp = {int(w): float(v) for w, v in (rapid or {}).items()}
    if not i18n.is_en():
        return rules_text({"rapid_pct": rp, "day_pct": list(day or [])})
    sharp = ", ".join(f"{w}-min {v:g}%" for w, v in sorted(rp.items()))
    return f"Sharp move {sharp}; day " + "/".join(f"{float(x):g}" for x in day or []) + "%"


def alert_summary(settings: Settings, code: str) -> str:
    raw = alert_raw(settings, code)
    if raw["idio_only"]:
        return i18n.t("只在相对篮子单独大动 ±{p}% 时推送", p=f"{raw['single_pct']:g}")
    return rules_summary(raw["rapid_pct"], raw["day_pct"])


# ───────── 示例配置里的同一项 ─────────

_EXAMPLES: dict[str, Any] = {}


def example_config_dir() -> Path | None:
    """包里的示例配置（wheel）或源码检出的 config/；都没有时 None。测试里换掉。"""
    from tickersentinel import paths

    try:
        return paths.example_config_dir()
    except FileNotFoundError:
        return None


def _asset_items(path: Path) -> dict[str, dict[str, Any]]:
    """assets.yaml 的 assets 列表 → {代码: 原样的那一项}；读不通 / 不存在时空。按文件的修改时间缓存。"""
    import yaml

    try:
        st = path.stat()
    except OSError:
        return {}
    key = (str(path), st.st_mtime_ns, st.st_size)
    hit = _EXAMPLES.get(str(path))
    if hit is not None and hit[0] == key:
        return hit[1]
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        data = {}
    out = {}
    for it in (data.get("assets") or []) if isinstance(data, dict) else []:
        if isinstance(it, dict) and it.get("symbol"):
            out.setdefault(str(it["symbol"]).strip().upper(), it)
    _EXAMPLES[str(path)] = (key, out)
    return out


def example_symbols(settings: Settings) -> set[str]:
    """和示例配置（example_config/assets.yaml）里同一项完全一样的代码：界面上标“示例，可删除”。
    现在用的就是示例那一份文件时（源码检出里直接用 config/，没有 config.local/）不比：自己和自己比每一项都“一样”，
    连读者刚在这页加的持仓也会被标成示例；这时分不出哪些是没改过的示例，一律不标。"""
    from tickersentinel import paths

    d = example_config_dir()
    if d is None:
        return set()
    ex_path, my_path = d / "assets.yaml", Path(settings.paths[1])
    try:
        if ex_path.exists() and my_path.exists() and paths.same_path(ex_path, my_path):
            return set()
    except OSError:
        return set()
    ex = _asset_items(ex_path)
    mine = _asset_items(my_path)
    return {s for s, it in mine.items() if s in ex and ex[s] == it}


# ───────── 现在的范围 ─────────


def _class_label(cls: str) -> str:
    return i18n.t(ASSET_CLASS_NAMES.get(cls, cls))


def _theme_refs(settings: Settings, keys: list[str]) -> list[dict[str, Any]]:
    u = settings.universe
    return [{"key": k, "name": i18n.t(u.themes[k].name), "default": k == DEFAULT_THEME} for k in keys if k in u.themes]


def _exchange(code: str) -> dict[str, str] | None:
    ex = exchange_of(code)
    return {"code": ex, "name": i18n.t(EXCHANGE_NAMES.get(ex, ex))} if ex else None


def _signals_for(settings: Settings, symbol: str) -> list[dict[str, Any]]:
    """替这只持仓盯着的只盯盘资产（主题的夜间信号、assets.yaml 里 related_to 指着它的）。篮子伪代码不列，成分标上篮子。"""
    u = settings.universe
    out = []
    for i in u.monitored:
        if i.holding or is_pseudo(i.symbol) or symbol not in i.related_to:
            continue
        if (i.underlying or "").upper() == symbol.upper():  # 它自己的 ADR：卡片上另有一行，不是夜间信号
            continue
        nb = u.night_basket_of(i.symbol)
        out.append({"symbol": i.symbol, "label": ui_label(u, i.symbol), "exchange": _exchange(i.symbol),
                    "origin": i.origin, "basket": ui_display(u, nb) if nb else None})
    return out


def _sector_queries(settings: Settings, symbol: str) -> dict[str, list[str]]:
    """这只股票所属主题的板块新闻检索词（合并各主题，语言 → 检索词）。"""
    out: dict[str, list[str]] = {}
    for qs in settings.universe.sector_news([symbol]).values():
        for lang, items in qs.items():
            out.setdefault(lang, [])
            out[lang] += [q for q in items if q not in out[lang]]
    return out


def _theme_items(u, symbol: str, what: str) -> list[dict[str, str]]:
    """这只股票所属主题的相关公司 / 板块指标：[{symbol, label}]。"""
    out: dict[str, str] = {}
    for k in u.theme_keys_of(symbol):
        th = u.themes[k]
        for s, name in ([(i.symbol, i.name) for i in th.indicators] if what == "indicators" else th.catalysts.items()):
            out.setdefault(s, i18n.t(name or s))
    return [{"symbol": s, "label": v} for s, v in out.items()]


def holding_row(settings: Settings, inst, examples: set[str]) -> dict[str, Any]:
    u = settings.universe
    sym = inst.symbol
    bench = u.benchmark_for(sym)
    peers = [p for p in u.peers_for(sym) if p != sym]
    adr = u.adr_of(sym)
    return {
        "symbol": sym, "name": inst.name, "display": ui_display(u, sym), "class": inst.asset_class,
        "class_label": _class_label(inst.asset_class), "themes": _theme_refs(settings, u.theme_keys_of(sym)),
        "holding": True, "monitor": inst.monitor, "hours": settings.hours_for(sym),
        "benchmark": ui_label(u, bench) if bench else None, "benchmark_symbol": bench,
        "benchmark_members": u.basket_members(bench) if bench and is_pseudo(bench) else [],
        "peers": [ui_label(u, p) for p in peers[:PEERS_SHOWN]], "peers_more": max(0, len(peers) - PEERS_SHOWN),
        "peers_full": [{"symbol": p, "label": ui_label(u, p)} for p in peers],
        "overnight": _signals_for(settings, sym),
        "catalysts": _theme_items(u, sym, "catalysts"), "indicators": _theme_items(u, sym, "indicators"), "note": inst.note,
        "queries": inst.queries, "sector_queries": _sector_queries(settings, sym),
        "alert": alert_raw(settings, sym), "alert_summary": alert_summary(settings, sym) if inst.monitor
        else i18n.t("不做异动检测（只在简报、新闻、对话里）"),
        "underlying": inst.underlying, "adr": adr.symbol if adr is not None else None,
        "example": sym.upper() in examples, "removable": True,
    }


def watch_row(settings: Settings, inst, examples: set[str]) -> dict[str, Any]:
    """只盯盘的资产：assets.yaml 里 holding: false 的（可以删），主题的夜间信号（来自主题，在这里删不了）。"""
    u = settings.universe
    sym = inst.symbol
    keys = list(inst.themes) if inst.origin == "theme" else u.theme_keys_of(sym)
    nb = u.night_basket_of(sym)
    from_theme = inst.origin == "theme"
    theme_key = next((k for k in keys if k in u.themes and sym in u.themes[k].overnight and u.theme_holdings(k)), None) if from_theme else None
    holder = u.theme_holdings(theme_key)[0] if theme_key else None
    return {
        "symbol": sym, "name": inst.name, "display": ui_display(u, sym), "label": ui_label(u, sym),
        "class": inst.asset_class, "class_label": _class_label(inst.asset_class),
        "themes": _theme_refs(settings, keys), "holding": False, "monitor": inst.monitor,
        "origin": inst.origin, "related_to": list(inst.related_to), "underlying": inst.underlying,
        "exchange": _exchange(sym), "basket": ui_display(u, nb) if nb else None,
        "alert": alert_raw(settings, sym), "alert_summary": alert_summary(settings, sym) if inst.monitor
        else i18n.t("不做异动检测（只在简报、新闻、对话里）"),
        "example": (not from_theme) and sym.upper() in examples, "removable": not from_theme,
        # 主题的夜间信号在哪只持仓的“编辑”里改（主题共用，挑它替着盯的第一只）
        "edit_in": holder, "edit_theme": theme_key if holder else None,
        "why_not": (i18n.t("来自主题「{n}」的夜间信号：在对应持仓的“编辑”里去掉",
                           n="、".join(i18n.t(u.themes[k].name) for k in keys if k in u.themes) or "—")
                    if from_theme else None),
    }


def themes_list(settings: Settings) -> list[dict[str, Any]]:
    """全部主题（“加进已有主题”的下拉也用它）：生效的在前，默认主题最后。"""
    u = settings.universe
    active = [t.key for t in u.active_themes]
    order = sorted(u.themes, key=lambda k: (k == DEFAULT_THEME, k not in active, k))
    out = []
    for k in order:
        th = u.themes[k]
        bench = th.basket_code if th.basket else th.benchmark
        out.append({"key": k, "name": i18n.t(th.name), "focus": th.focus, "default": k == DEFAULT_THEME,
                    "active": k in active, "benchmark": ui_label(u, bench), "benchmark_symbol": bench,
                    "members": u.theme_holdings(k),
                    "peers": [{"symbol": p, "label": ui_label(u, p)} for p in th.peers],
                    "overnight": [{"symbol": c, "label": ui_label(u, c)} for c in th.overnight],
                    "catalysts": len(th.catalysts)})
    return out


def build_payload(settings: Settings, *, mode: str, readonly: bool, running: bool,
                  last_change: dict[str, Any] | None, after_write: str) -> dict[str, Any]:
    u = settings.universe
    examples = example_symbols(settings)
    holdings = [holding_row(settings, i, examples) for i in u.holdings]
    watch = [watch_row(settings, i, examples) for i in u.instruments
             if not i.holding and not is_pseudo(i.symbol)]
    return {"mode": mode, "readonly": readonly, "running": running, "after_write": after_write,
            "holdings": holdings, "watch": watch, "themes": themes_list(settings), "last_change": last_change,
            "empty_note": None if holdings else i18n.t("还没有持仓：现在只有宏观快照和宏观日程。加一只持仓，盯盘、简报、事件日历才会围绕它。"),
            "replay_days": REPLAY_DAYS}


# ───────── 查代码 ─────────

_NOT_STOCK = ("=X",)  # 汇率：Yahoo 查得到，但不是能持有的证券（宏观变量在设置页加）
_NOT_HOLDABLE = ("INDEX", "CURRENCY", "MUTUALFUND")  # Yahoo 的 quoteType：不能当持仓


def symbol_problem(symbol: str) -> str | None:
    """不用联网就能看出不能当持仓的代码（不支持的交易所后缀、指数、汇率）→ 可读的原因；没问题 None。
    查代码（lookup）和出方案（POST /api/holdings/plan，向导直接调它，不一定先查过）共用。"""
    sym = (symbol or "").strip().upper()
    if discover.unsupported_exchange(sym):
        return i18n.t("暂不支持这个交易所的代码（海外股票只支持 {s}）", s=discover._supported_text())
    if sym.startswith("^") or sym.endswith(_NOT_STOCK):
        return i18n.t("{s} 是指数 / 汇率，不能当持仓：要看它的涨跌，在设置页的宏观变量里加", s=sym)
    return None


def quote_type_problem(symbol: str, quote_type: str | None) -> str | None:
    if (quote_type or "").upper() in _NOT_HOLDABLE:
        return i18n.t("{s} 在 Yahoo 上是 {q}，不能当持仓", s=symbol, q=quote_type)
    return None


async def lookup(settings: Settings, symbol: str, timeout: float = LOOKUP_TIMEOUT) -> dict[str, Any]:
    """用 Yahoo 批量报价查一个代码（discover.yahoo_names，和 tsen scope add 第一步一样）。Yahoo 出错 / 超时抛 SourceError。"""
    u = settings.universe
    sym = (symbol or "").strip().upper()
    if not sym:
        raise ValueError(i18n.t("需要一个代码，例如 LITE"))
    cls = _infer_class(sym)
    already = "holding" if sym in u.symbols else ("watch" if u.find(sym) is not None else None)
    out: dict[str, Any] = {"symbol": sym, "name": None, "exchange": None, "quote_type": None, "class": cls,
                           "class_label": _class_label(cls), "found": False, "supported": True, "reason": None,
                           "already": already, "can_add": False, "theme_hint": None, "new_listing": None}
    if (why := symbol_problem(sym)) is not None:
        out.update(supported=False, reason=why)
        return out
    try:
        names = await asyncio.wait_for(discover.yahoo_names([sym]), timeout)
    except TimeoutError as exc:
        raise SourceError(i18n.t("Yahoo 超过 {n} 秒没有回应，稍后再试", n=f"{timeout:g}")) from exc
    if sym not in names:
        out.update(supported=False, reason=i18n.t("Yahoo 上查不到 {s}：代码对吗？海外股票要带交易所后缀，如 300308.SZ、000660.KS", s=sym))
        return out
    p = names[sym]
    out.update(found=True, name=p.name, exchange=p.exchange or None, quote_type=p.quote_type or None)
    if (why := quote_type_problem(sym, p.quote_type)) is not None:
        out.update(supported=False, reason=why)
        return out
    if already == "holding":
        out["reason"] = i18n.t("{s} 已经是持仓", s=sym)
        return out
    if already == "watch":
        inst = u.find(sym)
        out["reason"] = (i18n.t("{s} 现在是只盯盘：添加后改成持仓（原来那一项的设置保留）", s=sym) if inst.origin == "assets"
                         else i18n.t("{s} 现在是主题的夜间信号：添加后它也是持仓", s=sym))
    if cls != "us_equity":
        out["theme_hint"] = i18n.t("不是美股：只按类别默认的警报标准盯盘，不做板块拆分，找联动也只是核对名字和类别")
    elif (new := discover.listing_progress(p.first_trade)) is not None:  # 刚上市：找联动打不了分，页面直接选“直接添加”
        days, ready = new
        out["new_listing"] = {"first_trade": p.first_trade.isoformat(), "days": days, "ready": ready.isoformat(),
                              "text": i18n.t("{d} 才上市，有 {n} 个交易日的日线；打分要 60 个以上，大约 {r} 以后才能找联动",
                                             d=p.first_trade.isoformat(), n=days, r=ready.isoformat())}
    out["can_add"] = True
    return out


# ───────── 出方案 ─────────


async def simple_proposal(settings: Settings, symbol: str, prices: "PriceSource | None", *,
                          theme: str | None = None) -> Proposal:
    """“直接添加”：不找联动，只核对名字和类别，归入默认主题（或指定的已有主题）；阈值按类别默认，能取到日线就按它自己的
    日波动换算（suggest_rapid / suggest_day，和 propose 同一套），取不到照用默认。用 Proposal 表达，写入走同一个 plan_add。"""
    u = settings.universe
    sym = (symbol or "").strip().upper()
    if not sym:
        raise ScopeError("需要一个代码，例如 LITE")
    if sym in u.symbols:
        raise ScopeError(f"{sym} 已经是持仓（tsen scope 查看现在的范围）")
    if theme is not None and theme not in u.themes:
        have = "、".join(k for k in u.themes if k != DEFAULT_THEME)
        raise ScopeError(f"没有主题 {theme}；现有：{have}")
    if (why := symbol_problem(sym)) is not None:
        raise ScopeError(why)
    try:
        names = await discover.yahoo_names([sym])
    except SourceError as exc:
        raise ScopeError(f"Yahoo 暂时查不到 {sym} 的资料（{exc}），稍后再试") from exc
    if sym not in names:
        raise ScopeError(f"Yahoo 上查不到 {sym}：代码对吗？海外股票要带交易所后缀，如 300308.SZ、000660.KS")
    if (why := quote_type_problem(sym, names[sym].quote_type)) is not None:
        raise ScopeError(why)
    name = names[sym].name or sym
    cls = _infer_class(sym)
    key = theme or DEFAULT_THEME
    th = u.themes[key]
    prop = Proposal(symbol=sym, name=name, asset_class=cls, theme_key=key, theme_name=th.name, new_theme=False,
                    created=utcnow().isoformat())
    prop.benchmark = th.benchmark
    prop.queries = {"en": [short_name(name)]}
    notes = ["直接添加：没有找联动（同业、板块基准、夜间信号）；以后可以删掉再用“找联动”重新加"]
    if cls == "us_equity" and discover.listing_progress(names[sym].first_trade) is not None:
        notes = [discover.NEW_LISTING_NOTE]
    sigma = None
    if prices is not None:
        try:
            daily = await prices.daily_bars([sym], lookback_days=discover.LOOKBACK_DAYS)
            r = discover.log_returns(daily)
            sigma = discover.daily_sigma(r[sym]) if sym in r else None
        except Exception:  # 取不到日线：照用类别默认
            log.info("直接添加 %s：日线没取到", sym, exc_info=True)
    if sigma is None:
        notes.append(discover.DEFAULT_ALERT_NOTE)
    prop.sigma_pct = sigma
    d_rapid, d_day, ref = discover.class_rules(settings, cls)
    prop.rapid = discover.suggest_rapid(sigma, d_rapid, ref)
    prop.day_pct = discover.suggest_day(sigma, d_day, ref)
    prop.notes = notes
    return prop


def plan_token(base: dict[str, str | None] | None) -> str:
    """方案出来时读到的文件指纹（Change.base）→ 给前端的短字符串（expect）。"""
    blob = json.dumps(sorted((base or {}).items()), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:20]


def _rel(settings: Settings, path: str) -> str:
    """配置文件的显示名：assets.yaml / themes/x.yaml。"""
    p = Path(path)
    return f"{p.parent.name}/{p.name}" if p.parent == Path(settings.paths[2]) else p.name


def change_lines(settings: Settings, change: "Change", prop: Proposal | None = None) -> list[dict[str, Any]]:
    """改哪些文件、各改什么：[{file, action: create|modify, text}]。"""
    out = []
    assets = str(settings.paths[1])
    for path in change.files:
        create = path in change.created
        if path == assets:
            if change.action == "remove":
                text = i18n.t("删掉 {s} 那一项（前后的注释不动）", s=change.symbol)
            elif change.summary.startswith("把 "):
                text = i18n.t("把 {s} 那一项从只盯盘改成持仓（原有设置保留）", s=change.symbol)
            else:
                text = i18n.t("加一项 {s}（名称、类别、主题、检索词、和类别默认不同的警报标准）", s=change.symbol)
        else:
            text = (i18n.t("新建主题「{n}」：基准、同业、夜间信号、相关公司、检索词、板块指标", n=prop.theme_name if prop else Path(path).stem)
                    if create else i18n.t("修改"))
        out.append({"file": _rel(settings, path), "action": "create" if create else "modify", "text": text})
    return out


@dataclass
class HoldingPlan:
    """一个加持仓的方案（存在服务器内存里，按 id 取）。prop 可以被 toggle 改；base / token 是出方案那一刻的文件指纹，不变。"""

    id: str
    mode: str
    prop: Proposal
    base: dict[str, str | None]
    token: str
    change: "Change"
    effects: list[str]
    replay: dict[str, Any] | None = None
    created: float = field(default_factory=time.monotonic)
    toggled: bool = False  # 勾掉 / 加回过：回放预览没有重算

    def expired(self, now: float | None = None) -> bool:
        return (now if now is not None else time.monotonic()) - self.created > PLAN_TTL


def compute_change(settings: Settings, prop: Proposal) -> tuple["Change", list[str]]:
    """Proposal → (要写的改动, 范围的变化)：和 tsen scope add 同一个 plan_add / settings_after / describe_change_effects。"""
    change = scope_edit.ScopeEditor(settings).plan_add(prop)
    new = scope_edit.settings_after(settings, change)
    return change, scope_edit.describe_change_effects(settings, new)


TOMBSTONES = 64  # 记住多少个过期方案的编号（过期后仍答 410“已过期”，不是 404“没有这个方案”）


class PlanStore:
    def __init__(self):
        self._plans: dict[str, HoldingPlan] = {}
        self._expired: dict[str, None] = {}  # 过期删掉的方案编号（按删的先后，最多 TOMBSTONES 个）
        self._lock = threading.Lock()

    def put(self, plan: HoldingPlan) -> None:
        with self._lock:
            self._prune()
            self._plans[plan.id] = plan
            for old in sorted(self._plans.values(), key=lambda p: p.created)[:-KEEP]:
                self._plans.pop(old.id, None)

    def get(self, plan_id: str) -> HoldingPlan | None:
        """None：没有这个方案；过期的也当没有（顺便删掉）。用 lookup 分清两种情况。"""
        state, plan = self.lookup(plan_id)
        return plan if state == "ok" else None

    def lookup(self, plan_id: str) -> tuple[str, HoldingPlan | None]:
        """("ok", 方案) / ("expired", None) / ("missing", None)。"""
        with self._lock:
            plan = self._plans.get(str(plan_id))
            if plan is None:
                return ("expired" if str(plan_id) in self._expired else "missing"), None
            if plan.expired():
                self._bury(plan.id)
                return "expired", None
            return "ok", plan

    def pop(self, plan_id: str) -> None:
        with self._lock:
            self._plans.pop(str(plan_id), None)

    def _prune(self) -> None:
        for pid in [k for k, p in self._plans.items() if p.expired()]:
            self._bury(pid)

    def _bury(self, plan_id: str) -> None:
        """删掉过期的方案，记下编号：之后再来取答“已过期”。"""
        self._plans.pop(plan_id, None)
        self._expired.pop(plan_id, None)
        self._expired[plan_id] = None
        while len(self._expired) > TOMBSTONES:
            self._expired.pop(next(iter(self._expired)))


# ───────── 后台任务（照 web/tune_jobs.py） ─────────


class Busy(Exception):
    def __init__(self, job: "PlanJob"):
        super().__init__(i18n.t("已经有一个方案在算（{x}），等它算完再试", x=job.symbol))
        self.job = job


@dataclass
class PlanJob:
    id: int
    symbol: str
    mode: str
    theme: str | None
    state: str = "running"  # running / done / error
    phase: str = "排队"
    error: str = ""
    error_kw: dict[str, Any] = field(default_factory=dict)  # error 是带 {变量} 的固定文案时的变量（读的时候再翻）
    plan_id: str | None = None
    started: float = field(default_factory=time.monotonic)
    finished: float | None = None
    cancelled: bool = False
    # 后台线程里的事件循环和任务（取消用）
    loop: asyncio.AbstractEventLoop | None = field(default=None, repr=False)
    task: "asyncio.Task | None" = field(default=None, repr=False)

    @property
    def elapsed(self) -> float:
        return (self.finished or time.monotonic()) - self.started


def _default_llm(settings: Settings) -> "LLMClient | None":
    """llm.tasks.scope 配了供应商才建（默认空：不调用任何 API，候选只读 data/scope_candidates/）。"""
    if not settings.llm.tasks.scope:
        return None
    from tickersentinel.llm.client import LLMClient

    return LLMClient(settings.llm)


class HoldingJobs:
    """出方案的后台任务：propose 要取近一年日线、回放要取几天的分钟线（几十秒），放进单独的线程和事件循环，
    不占网页（嵌入 tsen run 时也是盘中检测）的事件循环。同一时间只跑一个；结果是 PlanStore 里的一个方案。"""

    def __init__(self, timeout: float = PLAN_TIMEOUT, llm_factory: Callable[[Settings], Any] = _default_llm):
        self.timeout = timeout
        self.llm_factory = llm_factory
        self.plans = PlanStore()
        self._ids = itertools.count(1)
        self._jobs: dict[int, PlanJob] = {}
        self._lock = threading.Lock()

    def get(self, job_id: int) -> PlanJob | None:
        return self._jobs.get(job_id)

    def running(self) -> PlanJob | None:
        return next((j for j in self._jobs.values() if j.state == "running"), None)

    def start(self, before: Settings, symbol: str, mode: str, theme: str | None,
              prices_factory: Callable[[], "PriceSource | None"], *, replay_days: int = REPLAY_DAYS) -> PlanJob:
        with self._lock:
            if (cur := self.running()) is not None:
                raise Busy(cur)
            job = PlanJob(next(self._ids), symbol, mode, theme)
            self._jobs[job.id] = job
            for old in sorted(self._jobs)[:-KEEP]:
                self._jobs.pop(old, None)
        th = threading.Thread(target=self._run, args=(job, before, prices_factory, replay_days),
                              name=f"holdings-plan-{job.id}", daemon=True)
        th.start()
        return job

    def cancel(self, job_id: int) -> PlanJob | None:
        """取消一个还在算的任务：马上标成已取消、腾出位置（之后可以出别的方案）；后台的任务也取消掉（挂在线程里的
        网络请求等它自己超时，结果丢掉）。已经结束的任务原样返回；没有这个任务 None。"""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state != "running":
                return job
            job.cancelled = True
            self._finish(job, error="已取消")
            loop, task = job.loop, job.task
        if loop is not None and task is not None:
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:  # 事件循环刚好已经关了
                pass
        return job

    def _run(self, job: PlanJob, before: Settings, prices_factory, replay_days: int) -> None:
        async def main() -> None:
            job.loop, job.task = asyncio.get_running_loop(), asyncio.current_task()
            if job.state != "running":  # 线程还没起来就被取消了
                return
            await self._plan(job, before, prices_factory, replay_days)

        try:
            asyncio.run(main())
        except asyncio.CancelledError:  # 读者取消：任务已经标好了
            pass
        except (ScopeError, scope_edit.ScopeEditError) as exc:
            self._finish(job, error=str(exc))
        except Exception as exc:
            self._finish(job, error=f"{type(exc).__name__}: {exc}")
            log.warning("持仓页出方案失败：%s", job.error, exc_info=True)
        finally:
            if job.state == "running":  # pragma: no cover - 不该出现
                self._finish(job, error="出方案意外中止")

    @staticmethod
    def _finish(job: PlanJob, *, error: str = "", plan_id: str | None = None, **kw: Any) -> None:
        if job.state != "running":
            return
        job.finished = time.monotonic()
        if error:
            job.state, job.error, job.error_kw = "error", error, kw
        else:
            job.state, job.phase, job.plan_id = "done", "完成", plan_id

    async def _plan(self, job: PlanJob, before: Settings, prices_factory, replay_days: int) -> None:
        prices = prices_factory()
        llm = None
        try:
            async def work() -> HoldingPlan:
                nonlocal llm
                if job.mode == "linked":
                    if prices is None:
                        raise ScopeError("没有行情数据源，没法给联动打分：换“直接添加”，或检查行情设置")
                    job.phase = "找联动候选、用近一年日线打分"
                    llm = self.llm_factory(before)
                    prop = await discover.propose(before, job.symbol, prices, llm=llm, theme=job.theme)
                else:
                    job.phase = "核对代码和类别"
                    prop = await simple_proposal(before, job.symbol, prices, theme=job.theme)
                job.phase = "算要改的配置"
                change, effects = compute_change(before, prop)
                replay = None
                if job.mode == "linked" and replay_days > 0:
                    job.phase = "回放最近几个交易日"
                    replay = await _replay(before, prop, change, prices, replay_days)
                base = dict(change.base or {})
                return HoldingPlan(secrets.token_hex(6), job.mode, prop, base, plan_token(base), change, effects, replay)

            plan = await asyncio.wait_for(work(), self.timeout)
            if job.state == "running":  # 算完之前被取消了：结果丢掉
                self.plans.put(plan)
                self._finish(job, plan_id=plan.id)
        except TimeoutError:
            self._finish(job, error="超过 {n} 秒还没算完，放弃了（数据源太慢？稍后再试，或换“直接添加”）", n=f"{self.timeout:g}")
        finally:
            for res in (prices, llm):
                if res is not None:
                    try:
                        await res.aclose()
                    except Exception:  # pragma: no cover
                        log.debug("关闭出方案用的数据源失败", exc_info=True)


async def _replay(before: Settings, prop: Proposal, change: "Change", prices, days: int) -> dict[str, Any]:
    """按改动后的配置回放最近 days 个交易日（同 tsen scope add：只看新持仓和替它盯着的只盯盘资产）。"""
    import re

    new = scope_edit.settings_after(before, change)
    watch = [prop.symbol, *(i.symbol for i in new.universe.monitored if not i.holding and prop.symbol in i.related_to)]
    try:
        text = await scope_edit.replay_preview(new, prices, watch, days)
    except Exception as exc:
        log.info("持仓页的回放预览没做成", exc_info=True)
        return {"alerts": None, "days": days, "text": f"回放没做成（{type(exc).__name__}），不影响写入", "ok": False,
                "error": type(exc).__name__}
    m = re.search(r"共 (\d+) 条", text)
    return {"alerts": int(m.group(1)) if m else None, "days": days, "text": text, "ok": m is not None, "error": None}


def job_json(job: PlanJob, plans: PlanStore, *, readonly: bool, settings: Settings) -> dict[str, Any]:
    out: dict[str, Any] = {"id": job.id, "symbol": job.symbol, "mode": job.mode, "theme": job.theme,
                           "state": job.state, "cancelled": job.cancelled,
                           # 说明在后台线程里写（那里没有界面语言），读的时候再翻
                           "progress": i18n.t(job.phase), "error": i18n.t(job.error, **job.error_kw) if job.error else None,
                           "elapsed": round(job.elapsed, 1), "result": None, "plan_id": job.plan_id}
    if job.state == "done" and job.plan_id:
        state, plan = plans.lookup(job.plan_id)
        if plan is None:
            out.update(state="error", error=i18n.t("方案已过期（超过 30 分钟），重新出方案") if state == "expired"
                       else i18n.t("方案已经用过或不在了，重新出方案"))
        else:
            out["result"] = plan_json(plan, settings, readonly=readonly)
    return out


# ───────── 方案的 JSON ─────────


def _pick(p: Pick, *, kind: str, toggleable: bool) -> dict[str, Any]:
    out = {"symbol": p.symbol, "name": p.name or p.symbol, "score": p.score, "n": p.n, "note": p.note,
           "chosen": p.chosen, "kind": kind, "toggleable": toggleable}
    if not is_us_symbol(p.symbol):
        out["exchange"] = _exchange(p.symbol)
    if p.alert:
        out["alert"] = rules_summary(p.alert.get("rapid_pct") or {}, p.alert.get("day_pct") or [])
    return out


def _alert_json(settings: Settings, prop: Proposal) -> dict[str, Any]:
    d_rapid, d_day, ref = discover.class_rules(settings, prop.asset_class)
    rapid = dict(prop.rapid) or d_rapid
    day = list(prop.day_pct) or d_day
    default = {int(w): float(v) for w, v in rapid.items()} == {int(w): float(v) for w, v in d_rapid.items()} \
        and [float(x) for x in day] == [float(x) for x in d_day]
    if prop.sigma_pct and not default:
        basis = i18n.t("按它自己的日波动 σ≈{s}% 换算（类别默认按 {r}% 定）", s=f"{prop.sigma_pct:.1f}", r=f"{ref:g}")
    elif prop.sigma_pct:
        basis = i18n.t("日波动 σ≈{s}%，和类别默认差不多：用类别默认", s=f"{prop.sigma_pct:.1f}")
    else:
        basis = i18n.t("{c}的默认警报标准", c=_class_label(prop.asset_class))
    out: dict[str, Any] = {"rapid_pct": {str(w): v for w, v in sorted(rapid.items())}, "day_pct": day,
                           "text": rules_summary(rapid, day), "sigma": prop.sigma_pct, "ref_sigma": ref,
                           "default": default, "basis": basis, "overnight_alert": None}
    if prop.overnight_alert:
        oa = prop.overnight_alert
        out["overnight_alert"] = {"rapid_pct": {str(w): v for w, v in (oa.get("rapid_pct") or {}).items()},
                                  "day_pct": oa.get("day_pct") or [],
                                  "text": rules_summary(oa.get("rapid_pct") or {}, oa.get("day_pct") or [])}
    return out


def _benchmark_json(settings: Settings, prop: Proposal) -> dict[str, Any]:
    u = settings.universe
    b = prop.benchmark
    others = [{"symbol": k, "label": ui_label(u, k), "score": v}
              for k, v in sorted(prop.bench_scores.items(), key=lambda kv: -kv[1]) if k not in ("basket", b)][:4]
    if prop.asset_class != "us_equity":  # 海外股票、期货、加密货币不拆分板块（Universe.benchmark_for）
        return {"symbol": None, "label": i18n.t("不做板块拆分（不是美股）"), "members": [], "score": None, "others": [],
                "from_theme": False}
    if not prop.new_theme and prop.theme_key in u.themes:  # 并入已有主题（含默认主题）：沿用主题的基准
        th = u.themes[prop.theme_key]
        code = th.basket_code if th.basket else th.benchmark
        return {"symbol": code, "label": ui_label(u, code), "members": u.basket_members(code) if th.basket else [],
                "score": None, "others": [], "from_theme": True}
    if b == "basket":
        members = [x.symbol for x in prop.chosen("peers") if is_us_symbol(x.symbol)]
        return {"symbol": "basket", "label": i18n.t("同业等权篮子"), "members": members,
                "score": prop.bench_scores.get("basket"), "others": others, "from_theme": False}
    return {"symbol": b, "label": ui_label(u, b), "members": [], "score": prop.bench_scores.get(b),
            "others": others, "from_theme": False}


def plan_json(plan: HoldingPlan, settings: Settings, *, readonly: bool) -> dict[str, Any]:
    """PlanJSON（见 .work/settings-ui/stage3-backend.md）。按读的时候的界面语言生成。"""
    from tickersentinel.web.markdown import md_to_html

    p = plan.prop
    left = max(0.0, PLAN_TTL - (time.monotonic() - plan.created))
    replay = dict(plan.replay) if plan.replay else None
    if replay is not None:
        if i18n.is_en():  # 中文就是 replay_preview 的原文（带每个代码几条）；英文按结构另写
            if replay.get("alerts") is not None:
                replay["text"] = i18n.t("按建议的警报标准回放最近 {d} 个交易日：共 {n} 条", d=replay["days"], n=replay["alerts"])
            elif replay.get("error"):
                replay["text"] = i18n.t("回放没做成（{e}），不影响写入", e=replay["error"])
            else:
                replay["text"] = i18n.t("回放：最近 {d} 个交易日没有可回放的时段", d=replay["days"])
        replay["stale"] = plan.toggled
    return {
        "id": plan.id, "symbol": p.symbol, "name": p.name, "class": p.asset_class, "class_label": _class_label(p.asset_class),
        "mode": plan.mode, "sigma": p.sigma_pct,
        "theme": {"key": p.theme_key, "name": i18n.t(p.theme_name), "new": p.new_theme, "focus": p.focus,
                  "join_score": p.join_score, "file": f"themes/{p.theme_key}.yaml" if p.new_theme else None,
                  "default": p.theme_key == DEFAULT_THEME},
        "benchmark": _benchmark_json(settings, p),
        # 勾掉 / 加回只对新建主题有用：并入已有主题时不写主题文件，这些就是主题里原有的（toggle 拒绝）
        "peers": [_pick(x, kind="peers", toggleable=p.new_theme) for x in p.peers],
        "overnight": [_pick(x, kind="overnight", toggleable=p.new_theme) for x in p.overnight],
        "catalysts": [_pick(x, kind="catalysts", toggleable=p.new_theme) for x in p.catalysts],
        "rejected": [_pick(x, kind="rejected", toggleable=p.new_theme) for x in p.rejected],
        "toggleable": p.new_theme,
        "indicators": [{"symbol": i.get("symbol"), "name": i.get("name")} for i in p.indicators],
        "news": p.news, "queries": p.queries, "sources": p.sources,
        "alert": _alert_json(settings, p), "replay": replay, "notes": [i18n.t(n) for n in p.notes],
        "changes": change_lines(settings, plan.change, p), "effects": list(plan.effects),
        "summary": plan.change.summary, "expect": plan.token,
        "html": str(md_to_html(discover.render_proposal(p, settings))),
        "can_write": not readonly, "expires_in": round(left), "toggled": plan.toggled,
    }


def toggle(plan: HoldingPlan, settings: Settings, symbol: str, chosen: bool) -> bool:
    """勾掉 / 加回一个候选（Proposal.drop / restore；篮子基准随成分变化由 drop 处理），再按现在的配置重算改动。
    返回 False：方案里没有可以这样改的。文件指纹（base / token）照旧：确认时仍按出方案那一刻的版本核对。
    并入已有主题（含默认主题）时抛 ScopeError：plan_add 不写主题文件，勾选改不了要写的东西（同业等是主题里原有的）。"""
    p = plan.prop
    if not p.new_theme:
        why = "并入已有主题时不改主题文件：同业、夜间信号、相关公司都是主题「{n}」里原有的，勾掉也不会生效；要改，加好之后点持仓卡片上的“编辑”"
        raise ScopeError(i18n.t(why, n=i18n.t(p.theme_name)))
    ok = p.restore(symbol) if chosen else p.drop(symbol)
    if not ok:
        return False
    plan.change, plan.effects = compute_change(settings, p)
    plan.toggled = True
    return True


# ───────── 删除 ─────────


def remove_payload(settings: Settings, symbol: str, *, readonly: bool) -> tuple["Change", dict[str, Any]]:
    """删一项（持仓或 assets.yaml 里只盯盘的）：tsen scope remove 的 plan_remove + 预览。另外提示两种情况：
    只盯盘的资产 related_to 指着它（删了配置读不通，先改那一项）、ADR 的 underlying 指着它（删后 ADR 不再归到持仓名下）。"""
    u = settings.universe
    sym = (symbol or "").strip().upper()
    if not sym:
        raise ScopeError("需要一个代码")
    blockers = [i.symbol for i in u.watchlist if not i.holding and sym in [r.upper() for r in i.related_to]]
    if blockers:
        raise scope_edit.ScopeEditError(
            f"只盯盘的 {'、'.join(blockers)} 的 related_to 指着 {sym}：先删掉它们，或改掉它们的 related_to，再删 {sym}")
    change = scope_edit.ScopeEditor(settings).plan_remove(sym)
    new = scope_edit.settings_after(settings, change)
    effects = scope_edit.describe_change_effects(settings, new)
    warnings = []
    for i in u.watchlist:
        if not i.holding and (i.underlying or "").upper() == sym:
            warnings.append(i18n.t("只盯盘的 {a} 的 underlying 指着 {s}：删掉后它的事件、公告、新闻不再归到持仓名下（要的话一起删掉它）",
                                   a=i.symbol, s=sym))
    inst = u.find(change.symbol)
    if inst is not None and inst.holding:
        for k in inst.themes or [DEFAULT_THEME]:
            if k in u.themes and k != DEFAULT_THEME and not [s for s in u.theme_holdings(k) if s != change.symbol]:
                warnings.append(i18n.t("主题「{n}」不再有持仓，整体停用（文件保留，以后再加持仓可以直接用）", n=i18n.t(u.themes[k].name)))
        if not [s for s in u.symbols if s != change.symbol]:
            warnings.append(i18n.t("删掉后没有持仓了：只剩宏观快照和宏观日程"))
    return change, {
        "symbol": change.symbol, "summary": change.summary, "changes": change_lines(settings, change),
        "effects": effects, "expect": plan_token(change.base), "warnings": warnings,
        "warning": ("; " if i18n.is_en() else "；").join(warnings) or None,
        "can_write": not readonly,
    }


__all__ = ["build_payload", "lookup", "simple_proposal", "HoldingJobs", "HoldingPlan", "PlanStore", "Busy", "plan_json",
           "job_json", "toggle", "remove_payload", "plan_token", "alert_summary", "example_symbols", "PLAN_TTL"]
