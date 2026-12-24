"""持仓页“编辑”：表单的现值、改动的预览（web/pages/holdings.py 的 /api/holdings/edit*）。

规则都在 scope/details.py（只写变了的字段、核对写法、说明还影响谁），这里只管给网页的 JSON、去 Yahoo 核对新写的代码、
按界面语言写“改前 → 改后”和提醒。"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from tickersentinel.config import BASKET, DEFAULT_THEME, Settings, is_us_symbol
from tickersentinel.jobs.collect import collect_targets
from tickersentinel.market_calendar import MarketCalendar
from tickersentinel.scope import details, discover
from tickersentinel.scope.details import DetailError, DetailPlan
from tickersentinel.scope.discover import short_name
from tickersentinel.scope.edit import ScopeEditor, describe_change_effects, settings_after
from tickersentinel.sources.base import SourceError
from tickersentinel.web import i18n
from tickersentinel.web.holdings_data import LOOKUP_TIMEOUT, _class_label, _rel, plan_token, quote_type_problem

LANG_NAMES = {"en": "英文", "zh": "中文", "ko": "韩文"}
HOURS_NAMES = {"": "默认", "regular": "只盯正规时段", "extended": "加上盘前盘后", "24x5": "盘前盘后 + 夜盘（24x5）"}


def current(settings: Settings) -> tuple[Settings, str]:
    """(磁盘上现在的配置, 它的版本号)。先取指纹再读：读的途中被改，写入时指纹对不上，不会盖掉。"""
    token = plan_token(details.config_files(settings))
    return ScopeEditor(settings).reload(), token


def error_text(exc: DetailError) -> str:
    kw = {k: i18n.t(v) if k == "f" else v for k, v in exc.kw.items()}
    return i18n.t(exc.template, **kw)


def _lang_label(code: str) -> str:
    return i18n.t(LANG_NAMES[code]) if code in LANG_NAMES else code


def form_json(settings: Settings, token: str, symbol: str, *, readonly: bool) -> dict[str, Any]:
    u = settings.universe
    sym = symbol.strip().upper()
    inst = next((i for i in u.watchlist if i.symbol.upper() == sym), None)
    if inst is None:
        raise DetailError("{s} 不在 assets.yaml 里", s=sym or "—")
    active = {t.key for t in u.active_themes}
    themes = []
    if inst.holding:
        for key, th in u.themes.items():
            themes.append({"key": key, "name": i18n.t(th.name), "default": key == DEFAULT_THEME, "active": key in active,
                           "editable": details.theme_file(settings, key).exists(), "file": f"themes/{key}.yaml",
                           "holdings": u.theme_holdings(key), "values": details.theme_values(th)})
    langs = details.query_langs(settings)
    for q in [inst.queries, *(t["values"]["news"] for t in themes)]:  # 配置里已经写着、但不会检索的语言也显示出来（标明）
        langs += [x for x in q if x not in langs]
    hours = details.hours_options(inst)
    cls_hours = u.classes.get(inst.asset_class)
    default_hours = (cls_hours.hours if cls_hours else None) or ("extended" if inst.asset_class == "us_equity" else "regular")
    usable = set(details.query_langs(settings))
    return {
        "symbol": inst.symbol, "holding": inst.holding, "class_label": _class_label(inst.asset_class),
        "fields": details.asset_fields(settings, inst), "asset": details.asset_values(inst), "themes": themes,
        "langs": [{"code": x, "label": _lang_label(x), "used": x in usable} for x in langs],
        "hours": [{"value": v, "label": i18n.t("默认（{x}）", x=i18n.t(HOURS_NAMES[default_hours])) if not v
                   else i18n.t(HOURS_NAMES[v])} for v in hours],
        "new_theme": {"key": details.new_theme_key(settings, inst.symbol), "values": details.EMPTY_THEME},
        "fallback_benchmark": u.themes[DEFAULT_THEME].benchmark, "expect": token, "can_write": not readonly,
    }


# ───────── 核对新写的代码 ─────────


def _located(plan: DetailPlan, code: str, exc: DetailError) -> DetailError:
    """这个代码写在哪一块的哪个字段：页面标出来。"""
    exc.at = next(((d.where, d.field) for d in plan.diffs if d.new == code or isinstance(d.new, list) and any(
        isinstance(x, dict) and x["symbol"] == code for x in d.new)), None)
    return exc


async def check_codes(settings: Settings, plan: DetailPlan, payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """新写进来的代码去 Yahoo 核对：查不到、或不是能当同业 / 基准的证券就报错；没填名称的补上。
    Yahoo 连不上不拦（返回一条提醒）。返回 (补好名称的 themes, 提醒)。"""
    themes = {k: dict(v or {}) for k, v in (payload or {}).items()}
    if not plan.new_codes:
        return themes, []
    warn: list[str] = []
    try:
        found = await asyncio.wait_for(discover.yahoo_names(list(plan.new_codes)), LOOKUP_TIMEOUT)
    except (SourceError, TimeoutError):
        found = None
        warn.append(i18n.t("Yahoo 暂时连不上，没有核对新写的代码：{s}", s=i18n.t("、").join(plan.new_codes)))
    if found is not None:
        missing = [s for s in plan.new_codes if s not in found]
        if missing:
            raise _located(plan, missing[0], DetailError(
                "Yahoo 上查不到 {s}：检查一下写法（海外股票要带交易所后缀，如 005930.KS）", s="、".join(missing)))
        for s, fld in plan.new_codes.items():
            if fld != "indicators" and (why := quote_type_problem(s, found[s].quote_type)):
                raise _located(plan, s, DetailError("{f}：{x}", f=details.FIELD_LABELS[fld], x=why))
    u = settings.universe
    for data in themes.values():
        for fld in (*details.CODE_LISTS, "indicators"):
            rows = []
            for x in data.get(fld) or []:
                s = str(x.get("symbol") or "").strip().upper()
                if not str(x.get("name") or "").strip() and s in plan.new_codes:
                    known = u.label(s)
                    name = known if known != s else short_name(found[s].name) if found is not None and s in found else ""
                    x = {**x, "name": name}
                rows.append(x)
            if fld in data:
                data[fld] = rows
    return themes, warn


# ───────── 预览 ─────────


def _item(x: dict[str, str]) -> str:
    return f"{x['name']} {x['symbol']}" if x.get("name") and x["name"] != x["symbol"] else x["symbol"]


def _side(settings: Settings, fld: str, v: Any, other: Any) -> str:
    """一边（改前 / 改后）的文字：列表类只写和另一边不同的那几项。"""
    sep = i18n.t("、")
    if fld in (*details.CODE_LISTS, "indicators"):
        same = [(x["symbol"], x["name"]) for x in other]
        return sep.join(_item(x) for x in v if (x["symbol"], x["name"]) not in same)
    if fld in ("queries", "news"):
        parts = [(lang, [q for q in qs if q not in (other.get(lang) or [])]) for lang, qs in v.items()]
        return " · ".join(f"{_lang_label(lang)}{i18n.t('：')}{', '.join(qs)}" for lang, qs in parts if qs)
    if fld == "themes":
        u = settings.universe
        return sep.join(i18n.t(u.themes[k].name) for k in v) if v else i18n.t("不归入主题")
    if fld == "monitor":
        return i18n.t("检测") if v else i18n.t("不检测")
    if fld == "hours":
        return i18n.t(HOURS_NAMES[v])
    if fld == "benchmark":
        return i18n.t("同业篮子") if v == BASKET else v
    return v


def _warnings(old: Settings, new: Settings, plan: DetailPlan) -> list[str]:
    ou, nu = old.universe, new.universe
    sep = i18n.t("、")
    out = []
    for key, others in plan.shared.items():
        out.append(i18n.t("主题「{n}」是共用的：{s} 也会一起变", n=i18n.t(nu.themes[key].name), s=sep.join(others)))
    after = {t.key for t in nu.active_themes}
    for th in ou.active_themes:
        if th.key not in after and th.key != DEFAULT_THEME:
            out.append(i18n.t("主题「{n}」不再有持仓，整体停用（文件保留，以后再加持仓可以直接用）", n=i18n.t(th.name)))
    inst = nu.find(plan.symbol)
    for d in plan.diffs:
        if d.field == "queries" and not d.new:
            out.append(i18n.t("公司新闻检索词空了：不再按关键词搜它的新闻（公告、财报照常）"))
        elif d.field == "name" and inst is not None and inst.holding and is_us_symbol(inst.symbol):
            if re.search(r"[A-Za-z]{2}", d.old) and not re.search(r"[A-Za-z]{2}", d.new):
                out.append(i18n.t("名称里没有英文名了：纳入纳斯达克 100、罗素 1000 的消息是按英文名查的，会查不到"))
        elif d.field == "monitor" and not d.new:
            out.append(i18n.t("不检测异动：不再推送它的急涨急跌") if plan.symbol in collect_targets(new, MarketCalendar())
                       else i18n.t("不检测异动：不再推送它的急涨急跌，也不再采集它的分钟线（走势图会断）"))
        elif d.field == "hours" and inst is not None:
            if d.new == "24x5" and new.sources.night.provider == "none":
                out.append(i18n.t("夜盘行情没有打开（settings.yaml 的 sources.night）：选了 24x5 也只盯到盘后结束"))
            elif d.new == "extended" and not is_us_symbol(inst.symbol) and new.sources.prices.korea != "naver":
                out.append(i18n.t("首尔的盘前盘后要用 Naver 行情（设置 → 数据源），现在用的 Yahoo 没有这两段的数据"))
    return out


def preview_json(settings: Settings, token: str, plan: DetailPlan, payload: dict[str, Any], warn: list[str], *,
                 readonly: bool) -> dict[str, Any]:
    base = {"symbol": plan.symbol, "payload": payload, "expect": token, "can_write": not readonly}
    if plan.change is None:
        return {**base, "changed": False, "diffs": [], "warnings": [], "changes": [], "effects": []}
    new = settings_after(settings, plan.change)
    diffs = []
    for d in plan.diffs:
        where = plan.symbol if d.where == "asset" else i18n.t("主题「{n}」", n=i18n.t(new.universe.themes[d.where].name))
        diffs.append({"where": where, "shared": plan.shared.get(d.where, []), "field": d.field,
                      "label": i18n.t(details.FIELD_LABELS[d.field]),
                      "old": _side(new, d.field, d.old, d.new) or None, "new": _side(new, d.field, d.new, d.old) or None})
    changes = []
    for path in plan.change.files:
        create = path in plan.change.created
        changes.append({"file": _rel(settings, path), "action": "create" if create else "modify",
                        "text": i18n.t("新建主题") if create
                        else i18n.t("只改有变化的几行；跟着去掉的注释：{c}", c="  ".join(lost)) if (lost := plan.lost.get(path))
                        else i18n.t("只改有变化的几行，注释不动")})
    return {**base, "changed": True, "diffs": diffs, "warnings": [*_warnings(settings, new, plan), *warn], "changes": changes,
            "effects": describe_change_effects(settings, new)}


async def make_preview(settings: Settings, payload: dict[str, Any], *, readonly: bool) -> dict[str, Any]:
    """表单 → 预览。payload = {symbol, asset, themes, expect}；返回里的 payload 是补好名称的那份，确认时原样交回来。"""
    cur, token = current(settings)
    check_token(payload, token)
    sym, asset, themes = payload.get("symbol") or "", payload.get("asset"), payload.get("themes")
    plan = details.plan_edit(cur, sym, asset, themes)
    themes, warn = await check_codes(cur, plan, themes or {})
    if themes:
        plan = details.plan_edit(cur, sym, asset, themes)
    return preview_json(cur, token, plan, {"asset": asset or {}, "themes": themes}, warn, readonly=readonly)


class Stale(DetailError):
    """表单打开之后配置在别处被改过。"""


def check_token(payload: dict[str, Any], token: str) -> None:
    if payload.get("expect") != token:
        raise Stale("打开编辑之后，配置在别处被改过，没有写入：关掉重新打开，再改一次")


__all__ = ["Stale", "check_token", "current", "error_text", "form_json", "make_preview"]
