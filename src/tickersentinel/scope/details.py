"""直接改一只标的的详细信息（网页持仓页的“编辑”）：不用去找 assets.yaml / themes/*.yaml。

一只标的的信息在两个地方：
- 只属于它自己的（assets.yaml 里那一项）：名称、归入哪些主题、公司新闻检索词、补充背景、盯不盯、盯到哪个时段；
- 主题共用的（themes/<主题>.yaml）：基准、同业、夜间信号、相关公司、板块新闻检索词、板块指标、领域描述、补充背景。
  改了对同一主题的全部持仓生效，所以 `DetailPlan.shared` 列出还影响谁。
警报阈值不在这里改（灵敏度页 / tsen scope tune）。

读者提交的是表单里每个字段的目标值；这里和磁盘上现在的配置比，只写真的变了的字段，用 scope/yamltext.py 按位置改文本
（注释、没动的行一字不差）。写入只经 `ScopeEditor.commit({"kind": "edit", …})`。
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from tickersentinel.config import (
    BASKET,
    DEFAULT_THEME,
    YIELD_PROXIES,
    Instrument,
    Settings,
    Theme,
    _infer_class,
    exchange_of,
    is_us_symbol,
)
from tickersentinel.detect.clock import EXTENDED_HOURS
from tickersentinel.scope import yamltext
from tickersentinel.scope.discover import unsupported_exchange
from tickersentinel.scope.edit import Change, ScopeEditError, _digest, read_versioned
from tickersentinel.timeutil import utcnow

if TYPE_CHECKING:
    from collections.abc import Iterable

ASSET_FIELDS = ("name", "themes", "queries", "note", "monitor", "hours")
THEME_FIELDS = ("name", "focus", "benchmark", "peers", "overnight", "catalysts", "news", "indicators", "note")
CODE_LISTS = ("peers", "overnight", "catalysts")
FIELD_LABELS = {"name": "名称", "themes": "主题", "queries": "公司新闻检索词", "note": "补充背景", "monitor": "异动检测",
                "hours": "盯盘时段", "focus": "领域描述", "benchmark": "板块基准", "peers": "同业", "overnight": "夜间信号",
                "catalysts": "相关公司", "news": "板块新闻检索词", "indicators": "板块指标"}
MAX_CODES, MAX_QUERIES = 40, 10
MAX_LEN = {"name": 60, "focus": 200, "note": 2000}
_CODE = re.compile(r"\^?[A-Z0-9][A-Z0-9.=-]{0,19}")
_THEME_KEY = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
_BAD_CHARS = yaml.reader.Reader.NON_PRINTABLE  # yaml 里不能原样写的字符（含孤立代理项）


class DetailError(ScopeEditError):
    """表单填得不对。固定的中文模板 + 变量分开存，网页按界面语言翻（i18n.t(exc.template, **exc.kw)）。"""

    def __init__(self, template: str, **kw: Any):
        super().__init__(template.format(**kw))
        self.template, self.kw = template, kw
        self.at: tuple[str, str] | None = None  # 哪一块（"asset" / 主题的 key）的哪个字段：页面标出来


@dataclass
class Diff:
    where: str  # "asset" 或主题的 key
    field: str
    old: Any
    new: Any


@dataclass
class DetailPlan:
    symbol: str
    change: Change | None  # None：什么都没改
    diffs: list[Diff] = field(default_factory=list)
    shared: dict[str, list[str]] = field(default_factory=dict)  # 改了的主题 → 这个主题的其他持仓（也受影响）
    new_codes: dict[str, str] = field(default_factory=dict)  # 新写进来的代码 → 出现在哪个字段（网页去 Yahoo 核对）
    created: list[str] = field(default_factory=list)  # 新建的主题
    lost: dict[str, list[str]] = field(default_factory=dict)  # 文件 → 跟着去掉的项一起没了的注释


# ───────── 现在的值 ─────────


def config_files(settings: Settings) -> dict[str, str | None]:
    """assets.yaml 和全部主题文件现在的指纹：表单是照这个版本填的，之后任何一个变了都不写（免得拿旧表单盖掉别处的改动）。"""
    _, assets, themes = settings.paths
    files = [Path(assets), *(sorted(Path(themes).glob("*.yaml")) if Path(themes).is_dir() else [])]
    return {str(p): _digest(p) for p in files}


def theme_file(settings: Settings, key: str) -> Path:
    return Path(settings.paths[2]) / f"{key}.yaml"


def hours_options(inst: Instrument) -> list[str]:
    """这只能选的盯盘时段（空 = 用类别默认）；没有可选的（期货、币、没有盘前盘后的交易所）返回空列表。"""
    if inst.asset_class == "us_equity":
        return ["", "regular", "extended", "24x5"]
    if inst.asset_class == "foreign_equity" and exchange_of(inst.symbol) in EXTENDED_HOURS:
        return ["", "regular", "extended"]
    return []


def query_langs(settings: Settings) -> list[str]:
    """检索词能用的语言：程序会检索的（news/hub.LANGS）、settings.yaml 里又配了 Google News 版本的。别的语言写了也不会检索。"""
    from tickersentinel.news.hub import LANGS

    return [x for x in LANGS if x in settings.sources.news.google_news_rss.editions]


def asset_fields(settings: Settings, inst: Instrument) -> list[str]:
    """这一项能在表单里改哪些字段。只盯盘的不归主题、不按自己的检索词找新闻（按 related_to 的持仓找），补充背景只有持仓的 ADR 有人读。"""
    out = list(ASSET_FIELDS) if inst.holding else ["name", "monitor", "hours"]
    if not inst.holding and inst.underlying and inst.underlying in settings.universe.symbols:
        out.insert(1, "note")
    return out if hours_options(inst) else [f for f in out if f != "hours"]


def asset_values(inst: Instrument) -> dict[str, Any]:
    return {"name": inst.name, "themes": list(inst.themes), "queries": {k: list(v) for k, v in inst.queries.items()},
            "note": inst.note, "monitor": inst.monitor, "hours": (inst.alert.hours if inst.alert else None) or ""}


def theme_values(th: Theme) -> dict[str, Any]:
    def codes(m: dict[str, str]) -> list[dict[str, str]]:
        return [{"symbol": k, "name": v} for k, v in m.items()]

    return {"name": th.name, "focus": th.focus, "benchmark": BASKET if th.basket else th.benchmark, "peers": codes(th.peers),
            "overnight": codes({k: o.name for k, o in th.overnight.items()}), "catalysts": codes(th.catalysts),
            "news": {k: list(v) for k, v in th.news.items()},
            "indicators": [{"key": i.key, "symbol": i.symbol, "name": i.name} for i in th.indicators], "note": th.note}


EMPTY_THEME: dict[str, Any] = {"name": "", "focus": "", "benchmark": "SPY", "peers": [], "overnight": [], "catalysts": [],
                               "news": {}, "indicators": [], "note": ""}


def new_theme_key(settings: Settings, symbol: str) -> str:
    """新建主题的文件名：用代码起（000660.KS → 000660-ks），已经有了就加序号。"""
    base = re.sub(r"[^a-z0-9]+", "-", symbol.lower()).strip("-") or "theme"
    taken = {k.lower() for k in settings.universe.themes} | {DEFAULT_THEME}
    n, key = 2, base
    while key in taken or theme_file(settings, key).exists():
        key, n = f"{base}-{n}", n + 1
    return key


# ───────── 核对表单 ─────────


# 原来就写着的值一律照旧：不规整、不追究长度和写法（表单每次提交全部字段，不能因为没动过的字段改写文件、或拦住别的改动）


def _check_form(symbol: Any, asset: Any, themes: Any) -> None:
    """网页交来的 JSON 先核对形状：类型不对、有写不进 yaml 的字符，都在这里拦下。"""
    bad = DetailError("表单的格式不对")
    if not isinstance(symbol, (str, type(None))) or not isinstance(asset or {}, dict) or not isinstance(themes or {}, dict):
        raise bad
    if any(not isinstance(v or {}, dict) for v in (themes or {}).values()):
        raise bad
    if not isinstance((asset or {}).get("themes") or [], list):
        raise bad

    def walk(v: Any) -> None:
        if isinstance(v, str):
            if _BAD_CHARS.search(v):
                raise DetailError("表单里有不能用的控制字符")
        elif isinstance(v, dict):
            for k, x in v.items():
                walk(k)
                walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x)

    walk([symbol, asset, themes])


def _tidy(s: str, fld: str) -> str:
    s = s.replace("\r\n", "\n").replace("\r", "\n").strip()
    return s if fld == "note" else " ".join(s.split())


def _text(v: Any, fld: str, old: str = "") -> str:
    if not isinstance(v, (str, type(None))):
        raise DetailError("{f}的格式不对", f=FIELD_LABELS[fld])
    s = _tidy(v or "", fld)
    if v == old or s == _tidy(old, fld):
        return old
    if len(s) > MAX_LEN[fld]:
        raise DetailError("{f}太长：最多 {n} 个字", f=FIELD_LABELS[fld], n=MAX_LEN[fld])
    return s


def _queries(v: Any, old: dict[str, list[str]], fld: str, langs: list[str]) -> dict[str, list[str]]:
    if not isinstance(v, dict):
        raise DetailError("{f}的格式不对", f=FIELD_LABELS[fld])
    out: dict[str, list[str]] = {k: x for k, x in old.items() if not x and not v.get(k)}  # 原来写着的空列表照旧
    for lang, items in v.items():
        lang = str(lang).strip()
        had = old.get(lang) or []
        if items == old.get(lang):
            out[lang] = items
            continue
        if lang not in old and lang not in langs:  # 写了也不会检索，而且没有任何提示
            raise DetailError("检索词的语言只能是 {l}，{x} 不会被检索", l="、".join(langs) or "—", x=lang or "—")
        if not isinstance(items, list):
            raise DetailError("{f}的格式不对", f=FIELD_LABELS[fld])
        if any(not isinstance(x, str) for x in items):
            raise DetailError("{f}的格式不对", f=FIELD_LABELS[fld])
        qs = list(dict.fromkeys(q for x in items if (q := x if x in had else " ".join(x.split()))))
        if sorted(qs) == sorted(had):  # 只是换了顺序：不影响检索
            qs = had
        if len(qs) > max(MAX_QUERIES, len(had)):
            raise DetailError("{f}：一种语言最多 {n} 条（每条都要单独检索一次）", f=FIELD_LABELS[fld], n=MAX_QUERIES)
        if any(len(q) > 120 and q not in had for q in qs):
            raise DetailError("检索词太长：每条最多 {n} 个字", n=120)
        if qs:
            out[lang] = qs
    return out


def _code(raw: Any, fld: str, old: Iterable[str]) -> str:
    """一个代码：原来就有的照旧（不追究），新写的核对写法和这个字段收不收它。"""
    s = str(raw or "").strip()
    if s in old:
        return s
    s = s.upper()
    if s in old:
        return s
    label = FIELD_LABELS[fld]
    if not _CODE.fullmatch(s):
        raise DetailError("{f}：{s} 不像一个代码（用 Yahoo Finance 的写法，如 MU、005930.KS）", f=label, s=s or "—")
    if fld != "indicators" and unsupported_exchange(s):
        raise DetailError("{f}：{s} 所在的交易所还不支持", f=label, s=s)
    if fld == "overnight":
        if is_us_symbol(s) or s.startswith("^") or s.endswith("=X"):
            raise DetailError("夜间信号要填美股休市时在交易的标的（首尔、东京、香港、上海、深圳、台湾的股票，期货或加密货币），{s} 不是", s=s)
    elif fld in ("peers", "catalysts") and _infer_class(s) not in ("us_equity", "foreign_equity") or (
            fld in ("peers", "catalysts") and (s.startswith("^") or s.endswith("=X"))):
        raise DetailError("{f}只能填股票，{s} 不是", f=label, s=s)
    return s


def _codes(v: Any, fld: str, old: list[dict[str, str]]) -> list[dict[str, str]]:
    if not isinstance(v, list) or any(not isinstance(x, dict) for x in v):
        raise DetailError("{f}的格式不对", f=FIELD_LABELS[fld])
    names = {x["symbol"]: x["name"] for x in old}
    out: dict[str, dict[str, str]] = {}
    for x in v:
        s = _code(x.get("symbol"), fld, names)
        name = _text(x.get("name"), "name", names.get(s, ""))
        if not name and x.get("_new"):  # 去掉之后又加回来、名称空着：用原来的
            name = names.get(s, "")
        out.setdefault(s, {"symbol": s, "name": name})
    if len(out) > max(MAX_CODES, len(old)):
        raise DetailError("{f}最多 {n} 个", f=FIELD_LABELS[fld], n=MAX_CODES)
    return list(out.values())


def _indicators(v: Any, old: list[dict[str, str]], taken: set[str]) -> list[dict[str, str]]:
    if not isinstance(v, list) or any(not isinstance(x, dict) for x in v):
        raise DetailError("{f}的格式不对", f=FIELD_LABELS["indicators"])
    by_key = {x["key"]: x for x in old}
    out: list[dict[str, str]] = []
    keys = set(by_key) | taken
    for x in v:
        cur = by_key.get(str(x.get("key") or ""))
        name = _text(x.get("name"), "name", cur["name"] if cur else "")
        if cur is not None and str(x.get("symbol") or "").strip().upper() == cur["symbol"].upper():
            out.append({**cur, "name": name or cur["name"]})
            continue
        s = _code(x.get("symbol"), "indicators", ())
        if any(o["symbol"].upper() == s for o in out):
            continue
        base = re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_") or "ind"
        key, n = base, 2
        while key in keys:
            key, n = f"{base}_{n}", n + 1
        keys.add(key)
        out.append({"key": key, "symbol": s, "name": name})
    if len(out) > max(10, len(old)):
        raise DetailError("{f}最多 {n} 个", f=FIELD_LABELS["indicators"], n=10)
    return out


def _benchmark(v: Any, old: str) -> str:
    if not isinstance(v, (str, type(None))):
        raise DetailError("{f}的格式不对", f=FIELD_LABELS["benchmark"])
    s = (v or "").strip()
    if s == old:
        return s
    if s.lower() == BASKET:
        return BASKET
    s = s.upper()
    if not _CODE.fullmatch(s) or not is_us_symbol(s) or unsupported_exchange(s):
        raise DetailError("板块基准要填美股的 ETF 或股票代码（如 SOXX），或选“同业篮子”；{s} 不行", s=s or "—")
    return s


def _clean_asset(settings: Settings, inst: Instrument, data: dict[str, Any], new_themes: set[str], pos: list[str]) -> dict[str, Any]:
    """pos：正在核对哪个字段（出错时页面标出来）。"""
    old = asset_values(inst)
    allowed = asset_fields(settings, inst)
    out: dict[str, Any] = {}
    for k, v in data.items():
        pos[:] = ["asset", k]
        if k not in ASSET_FIELDS:
            raise DetailError("不认识的字段：{x}", x=k)
        if k not in allowed and v != old[k]:
            raise DetailError("{s} 的{f}不能在这里改", s=inst.symbol, f=FIELD_LABELS[k])
        if k == "name":
            out[k] = _text(v, "name", old["name"])
            if not out[k]:
                raise DetailError("名称不能空着")
        elif k == "note":
            out[k] = _text(v, "note", old["note"])
        elif k == "queries":
            out[k] = _queries(v, old["queries"], "queries", query_langs(settings))
        elif k == "monitor":
            if not isinstance(v, bool):
                raise DetailError("{f}的格式不对", f=FIELD_LABELS[k])
            out[k] = v
        elif k == "hours":
            out[k] = str(v or "")
            if out[k] != old["hours"] and out[k] not in hours_options(inst):
                raise DetailError("{s} 不能选这个盯盘时段", s=inst.symbol)
        else:
            if not isinstance(v, list):
                raise DetailError("{f}的格式不对", f=FIELD_LABELS[k])
            keys = list(dict.fromkeys(str(x) for x in v if str(x)))
            if keys in ([], [DEFAULT_THEME]) and old["themes"] in ([], [DEFAULT_THEME]):
                keys = old["themes"]  # 默认主题 = 不写 theme：两种写法一个意思，照旧
            elif keys == [DEFAULT_THEME]:
                keys = []
            bad = [x for x in keys if x not in settings.universe.themes and x not in new_themes]
            if bad:
                raise DetailError("没有主题 {k}", k="、".join(bad))
            out[k] = keys
    return out


def _clean_theme(settings: Settings, data: dict[str, Any], old: dict[str, Any], members: list[str], pos: list[str],
                 where: str, joining: str | None = None) -> dict[str, Any]:
    """members：改完后这个主题的持仓；joining：这次新归进来的那只（它和基准配不配也要核对）。"""
    out: dict[str, Any] = {}
    for k, v in data.items():
        if k == "new":
            continue
        pos[:] = [where, k]
        if k not in THEME_FIELDS:
            raise DetailError("不认识的字段：{x}", x=k)
        if k in ("name", "focus", "note"):
            out[k] = _text(v, k, old[k])
            if k == "name" and not out[k]:
                raise DetailError("主题要有个名称")
        elif k == "benchmark":
            out[k] = _benchmark(v, old[k])
        elif k == "news":
            out[k] = _queries(v, old[k], "news", query_langs(settings))
        elif k == "indicators":
            out[k] = _indicators(v, old[k], {i.key for i in settings.macro.indicators})
        else:
            out[k] = _codes(v, k, old[k])
    pos[:] = [where, "overnight"]
    had = {x["symbol"] for x in old["overnight"]}
    if held := [x["symbol"] for x in out.get("overnight", []) if x["symbol"] not in had and x["symbol"] in settings.universe.symbols]:
        raise DetailError("{s} 本身是持仓，会单独盯，不用写进夜间信号", s="、".join(held))
    bench, peers = out.get("benchmark", old["benchmark"]), out.get("peers", old["peers"])
    us = {x["symbol"] for x in peers if is_us_symbol(x["symbol"])}
    pos[:] = [where, "benchmark"]
    changed = bench != old["benchmark"]
    if clash := [m for m in members if m == bench and (changed or m == joining)]:  # 自己对自己回归，异动会全算成板块带动
        raise DetailError("板块基准不能是这个主题的持仓自己（{s}）", s=clash[0])
    # 持仓自己也是同业时，它的篮子不含它自己（留一法）：去掉之后也要够 2 只，只剩 1 只就成了和那一只比
    if bench == BASKET:
        check = members if changed or not _same(peers, old["peers"]) else [joining] if joining and is_us_symbol(joining) else None
        if check is not None and (len(us) < 2 or any(len(us - {m}) < 2 for m in check)):
            raise DetailError("板块基准选了“同业篮子”，同业里除了持仓自己至少要有 2 只美股；不够就把基准改成一只 ETF")
    return out


# ───────── 目标值 → yaml 里的写法 ─────────


def _set(raw: dict, key: str, value: Any, empty: bool) -> None:
    if empty:
        raw.pop(key, None)
    else:
        raw[key] = value


def _raw_codes(raw: Any, rows: list[dict[str, str]]) -> Any:
    """[{symbol, name}] → 原来的写法：列表仍是列表（除非有了名称），{代码: 名称} 仍是映射；夜间信号那一项的 alert / queries 保留。"""
    names = {x["symbol"]: x["name"] for x in rows}
    if isinstance(raw, list) and not any(names.values()):
        return [x for x in raw if str(x) in names] + [s for s in names if s not in {str(x) for x in raw}]
    items = {x: "" for x in raw} if isinstance(raw, list) else dict(raw or {})
    out: dict[Any, Any] = {}
    for k, cur in items.items():
        if str(k) not in names:
            continue
        name = names.pop(str(k))
        if isinstance(cur, dict):
            cur = dict(cur)
            if name != str(cur.get("name") or ""):
                _set(cur, "name", name, not name)
            out[k] = cur
        else:
            out[k] = cur if name == str(cur or "") else name
    return {**out, **names}


def _raw_indicators(raw: Any, rows: list[dict[str, str]], group: str) -> list[dict[str, Any]]:
    cur = {str(x.get("key")): x for x in raw or [] if isinstance(x, dict)}
    out = []
    for r in rows:
        if r["key"] in cur:
            item = dict(cur[r["key"]])
            if r["name"] != str(item.get("name")):
                item["name"] = r["name"]
            out.append(item)
            continue
        s = r["symbol"]
        around_clock = s.endswith(("=X", "=F", "-USD"))
        kind = "yield" if s in YIELD_PROXIES else "level" if s.startswith("^") or s.endswith("=X") else "price"
        out.append({"key": r["key"], "name": r["name"] or s, "symbol": s, "group": group, "kind": kind,
                    "ref": "24h" if around_clock else "close"})
    return out


def _edit_asset(item: dict, diffs: list[Diff]) -> None:
    for d in diffs:
        if d.field == "themes":
            key = "themes" if "themes" in item else "theme"
            _set(item, key, d.new[0] if len(d.new) == 1 else list(d.new), not d.new)
        elif d.field == "monitor":
            _set(item, "monitor", False, d.new)
        elif d.field == "hours":
            alert = dict(item.get("alert") or {})
            _set(alert, "hours", d.new, not d.new)
            _set(item, "alert", alert, not alert)
        else:  # name / queries / note
            _set(item, d.field, d.new, not d.new)


def _edit_theme(raw: dict, diffs: list[Diff], group: str) -> None:
    for d in diffs:
        if d.field in CODE_LISTS:
            _set(raw, d.field, _raw_codes(raw.get(d.field), d.new), not d.new)
        elif d.field == "indicators":
            _set(raw, d.field, _raw_indicators(raw.get(d.field), d.new, group), not d.new)
        else:
            _set(raw, d.field, d.new, not d.new)


def _same(a: Any, b: Any) -> bool:
    """列表里的顺序也算：主题的第一个是主主题；代码列表的顺序不影响任何结果，不算改动。"""
    if isinstance(a, list) and a and isinstance(a[0], dict) and isinstance(b, list):
        return sorted(a, key=lambda x: x["symbol"]) == sorted(b, key=lambda x: x["symbol"])
    return a == b


def _new_theme_text(symbol: str, values: dict[str, Any]) -> str:
    raw: dict[str, Any] = {}
    full = {**EMPTY_THEME, **values}
    _edit_theme(raw, [Diff("", f, None, full[f]) for f in THEME_FIELDS], full["name"])
    lines = [f"# 主题：{utcnow():%Y-%m-%d} 在持仓页编辑 {symbol} 时新建，可以继续在那里改，也可以手工改。\n"]
    for k, v in raw.items():
        entry = yamltext.entry(k, v)
        lines += ["\n", *entry] if len(entry) > 1 else entry
    text = "".join(lines)
    if yaml.safe_load(text) != raw:  # pragma: no cover - 写出和读回必须一致
        raise ScopeEditError("新主题写不出来")
    return text


# ───────── 方案 ─────────


def plan_edit(settings: Settings, symbol: str, asset: dict[str, Any] | None = None,
              themes: dict[str, dict[str, Any]] | None = None) -> DetailPlan:
    """表单的目标值 → 要写的改动。settings 必须是磁盘上现在的配置（ScopeEditor.reload）。只含给出的字段；没变的不写。"""
    pos: list[str] = []
    try:
        return _plan(settings, symbol, asset, themes, pos)
    except DetailError as exc:
        if pos and exc.at is None:
            exc.at = (pos[0], pos[1])
        raise


def _plan(settings: Settings, symbol: str, asset: dict[str, Any] | None, themes: dict[str, dict[str, Any]] | None,
          pos: list[str]) -> DetailPlan:
    _check_form(symbol, asset, themes)
    u = settings.universe
    sym = str(symbol or "").strip().upper()
    inst = next((i for i in u.watchlist if i.symbol.upper() == sym), None)
    if inst is None:
        raise DetailError("{s} 不在 assets.yaml 里", s=sym or "—")
    themes = {str(k): dict(v or {}) for k, v in (themes or {}).items()}
    fresh = {k for k, v in themes.items() if v.get("new")}
    for k in fresh:
        if not _THEME_KEY.fullmatch(k) or k == DEFAULT_THEME or k in u.themes or theme_file(settings, k).exists():
            raise DetailError("主题 {k} 已经有了，或者这个名字不能用", k=k)
    plan = DetailPlan(inst.symbol, None)
    files: dict[str, str] = {}
    joined = [str(x) for x in (asset or {}).get("themes") or []] if "themes" in (asset or {}) else list(inst.themes)

    def members(key: str) -> list[str]:
        others = [s for s in u.theme_holdings(key) if s != inst.symbol]
        return [*others, inst.symbol] if inst.holding and key in (joined or [DEFAULT_THEME]) else others

    def joining(key: str) -> str | None:
        return inst.symbol if key in joined and key not in inst.themes else None

    for key in joined:  # 归入了、但表单里没带它的内容：也核对和它的基准配不配
        if key in u.themes and key not in themes and joining(key):
            _clean_theme(settings, {}, theme_values(u.themes[key]), members(key), pos, "asset", inst.symbol)

    # 主题
    for key, data in themes.items():
        path = theme_file(settings, key)
        if key in fresh:
            vals = _clean_theme(settings, {"name": "", **data}, EMPTY_THEME, members(key), pos, key, joining(key))
            files[str(path)] = _new_theme_text(inst.symbol, vals)
            plan.created.append(key)
            diffs = [Diff(key, f, EMPTY_THEME[f], vals[f]) for f in THEME_FIELDS if f in vals and vals[f] != EMPTY_THEME[f]]
        else:
            if key not in u.themes:
                raise DetailError("没有主题 {k}", k=key)
            old = theme_values(u.themes[key])
            vals = _clean_theme(settings, data, old, members(key), pos, key, joining(key))
            diffs = [Diff(key, f, old[f], vals[f]) for f in THEME_FIELDS if f in vals and not _same(old[f], vals[f])]
            pos.clear()
            if not diffs:
                continue
            text, _ = read_versioned(path)
            if text is None:
                raise DetailError("主题 {k} 没有自己的文件，不能在这里改：新建一个主题，或归入别的主题", k=key)
            raw = copy.deepcopy(yaml.safe_load(text) or {})
            _edit_theme(raw, diffs, vals.get("name", old["name"]))
            files[str(path)] = _sync(text, (), raw, path)
            plan.lost[str(path)] = yamltext.lost_comments(text, files[str(path)])
            others = [s for s in u.theme_holdings(key) if s != inst.symbol]
            if others:
                plan.shared[key] = others
        pos.clear()
        plan.diffs += diffs
        for d in diffs:
            before = d.old if isinstance(d.old, list) else []
            if d.field in (*CODE_LISTS, "indicators"):
                had = {x["symbol"] for x in before}
                plan.new_codes.update({x["symbol"]: d.field for x in d.new if x["symbol"] not in had})
            elif d.field == "benchmark" and d.new != BASKET:
                plan.new_codes.setdefault(d.new, d.field)

    # 它自己那一项
    if asset:
        old = asset_values(inst)
        vals = _clean_asset(settings, inst, asset, fresh, pos)
        pos.clear()
        diffs = [Diff("asset", f, old[f], vals[f]) for f in ASSET_FIELDS if f in vals and vals[f] != old[f]]
        if diffs:
            path = Path(settings.paths[1])
            text, _ = read_versioned(path)
            items = (yaml.safe_load(text or "") or {}).get("assets") or []
            n = next((i for i, x in enumerate(items) if str(x.get("symbol", "")).strip().upper() == sym), None)
            if text is None or n is None:
                raise DetailError("{s} 不在 assets.yaml 里", s=sym)
            item = copy.deepcopy(items[n])
            _edit_asset(item, diffs)
            files[str(path)] = _sync(text, ("assets", n), item, path)
            plan.lost[str(path)] = yamltext.lost_comments(text, files[str(path)])
            plan.diffs = diffs + plan.diffs
    unused = [k for k in fresh if k not in (next((d.new for d in plan.diffs if d.field == "themes"), []))]
    if unused:  # 新建了却没归入：写出去就是一个没人用的文件
        raise DetailError("新建的主题要归入 {s} 才有用", s=inst.symbol)

    if files:
        what = list(dict.fromkeys(FIELD_LABELS[d.field] for d in plan.diffs))
        shared = sorted({s for v in plan.shared.values() for s in v})
        summary = f"修改 {inst.symbol} 的{'、'.join(what)}" + (f"（同主题的 {'、'.join(shared)} 一起生效）" if shared else "")
        plan.change = Change("edit", inst.symbol, summary, files,
                             created=[str(theme_file(settings, k)) for k in plan.created], base=config_files(settings))
        for k in plan.created:  # 新文件：写之前核对它还不存在
            plan.change.base[str(theme_file(settings, k))] = None
    return plan


def _sync(text: str, path: tuple, new: Any, file: Path) -> str:
    try:
        return yamltext.sync(text, path, new)
    except yamltext.YamlEditError as exc:
        raise DetailError("{f} 的写法比较特殊，没把握自动改，没有动它：请直接编辑这个文件", f=file.name) from exc


__all__ = ["ASSET_FIELDS", "THEME_FIELDS", "FIELD_LABELS", "EMPTY_THEME", "DetailError", "DetailPlan", "Diff", "asset_values",
           "theme_values", "asset_fields", "config_files", "hours_options", "new_theme_key", "plan_edit", "query_langs", "theme_file"]
