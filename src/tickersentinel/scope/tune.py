"""调警报阈值（tsen scope tune / 飞书 /scope tune）：按这只资产最近的波动给建议（也可以直接给数字），
回放对比“原来 / 改后”各推多少条，确认后写入，可以撤销（同 scope/edit.py 的备份）。

可以调的对象，以及写到哪里：
- 持仓、assets.yaml 里的资产 → assets.yaml 里那一项的 alert；
- 夜间篮子 → 主题文件的 overnight_alert。可以用篮子的伪代码、篮子的任何一个成分（成分平时只在相对篮子单独大动时推送，
  整体的涨跌由篮子触发）或主题名指定；
- 没有组成篮子的单只夜间信号 → 主题文件 overnight 里那一项的 alert。
不给数字时按日波动建议（规则同 scope/discover.py）：类别默认值 × 日波动 / 这组默认值针对的日波动（ref_sigma_pct：
美股、海外股票、加密货币 5%，期货 2%）——各资产用同样的“几倍波动”。纯计算 + 回放，不需要大模型。
给数字时只改给出的那几项：“急涨 60:4”只改 60 分钟那一档（其他窗口不变），“60:0”去掉这一档。
"""

from __future__ import annotations

import io
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tickersentinel.config import NIGHT_PREFIX, Settings
from tickersentinel.detect.basket import basket_daily
from tickersentinel.scope.discover import (
    ScopeError,
    class_rules,
    daily_sigma,
    log_returns,
    suggest_day,
    suggest_rapid,
)
from tickersentinel.scope.edit import Change, ScopeEditError, _yaml, read_versioned, replay_preview, settings_after

if TYPE_CHECKING:
    from tickersentinel.sources.base import PriceSource


@dataclass
class TunePlan:
    target: str  # 代码；夜间篮子为伪代码 night:<主题>:<交易所>
    label: str
    where: str  # assets / theme_basket / theme_overnight
    theme_key: str | None
    sigma_pct: float | None
    old: dict[str, Any]  # {"rapid_pct": {...}, "day_pct": [...]}
    new: dict[str, Any]
    basis: str  # 按日波动建议 / 按你给的数字
    change: Change | None = None
    destination: str = ""  # 写到哪个文件的哪一项
    notes: list[str] = field(default_factory=list)
    replay: str = ""

    @property
    def unchanged(self) -> bool:
        return self.old == self.new


def resolve_target(settings: Settings, text: str) -> tuple[str, str, str | None, list[str]]:
    """(代码, 写到哪, 主题, 说明)。"""
    u = settings.universe
    t = (text or "").strip()
    if not t:
        raise ScopeError("需要一个代码，例如 MU；夜间篮子可以写主题名（memory）或篮子里任何一个成分（000660.KS）")
    notes: list[str] = []
    if t in u.themes:  # 主题名 → 它的夜间篮子
        codes = [c for c, (th, _, _) in u.night_baskets.items() if th.key == t]
        if len(codes) != 1:
            raise ScopeError(f"主题 {t} 有 {len(codes)} 个夜间篮子，请写篮子的成分代码来指定")
        return codes[0], "theme_basket", t, notes
    if t.lower().startswith(NIGHT_PREFIX):
        if t not in u.night_baskets:
            raise ScopeError(f"没有夜间篮子 {t}（tsen scope 查看现在的范围）")
        return t, "theme_basket", u.night_baskets[t][0].key, notes
    hit = next((c for c in u.night_baskets if u.label(c) == t or t in u.label(c)), None)
    if hit:
        return hit, "theme_basket", u.night_baskets[hit][0].key, notes
    inst = u.find(t) or u.find(t.upper())
    if inst is None:
        raise ScopeError(f"{t} 不在监控范围里（tsen scope 查看现在的范围）")
    if nb := u.night_basket_of(inst.symbol):  # 篮子的成分只跑“个股特异”，它自己的急涨急跌 / 全天阈值不起作用：调篮子
        th = u.night_baskets[nb][0]
        notes.append(f"{inst.symbol} 是「{u.label(nb)}」的成分：整体的涨跌由篮子触发，所以调的是篮子的阈值；"
                     f"成分单独大动的门槛是主题 {th.key} 的 overnight_single_pct（现在 {th.overnight_single_pct:g}%）")
        return nb, "theme_basket", th.key, notes
    if any(i.symbol == inst.symbol for i in u.watchlist):
        return inst.symbol, "assets", None, notes
    if inst.origin == "theme" and inst.themes:
        return inst.symbol, "theme_overnight", inst.themes[0], notes
    raise ScopeError(f"{inst.symbol} 的阈值不知道该写到哪里")


def _flow(d: dict | list):
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    if isinstance(d, dict):
        m = CommentedMap()
        for k, v in d.items():
            m[k] = _flow(v) if isinstance(v, (dict, list)) else v
        m.fa.set_flow_style()
        return m
    s = CommentedSeq(d)
    s.fa.set_flow_style()
    return s


def _num(x: float) -> float | int:
    return int(x) if float(x) == int(x) else float(x)


def _alert_map(old: dict | None, delta: dict[str, Any]) -> dict:
    """在原来的 alert 上只改变了的那几项（rapid_pct / day_pct），其他项（z、hours、没改的阈值）原样保留——
    没改的不写死，以后调整类别默认时它还能跟着变。旧名 levels_pct 改写成 day_pct。"""
    out = dict(old or {})
    if "levels_pct" in out:
        out["day_pct"] = out.pop("levels_pct")
    if delta.get("rapid_pct") is not None:
        out["rapid_pct"] = {int(w): _num(v) for w, v in delta["rapid_pct"].items()}
    if delta.get("day_pct") is not None:
        out["day_pct"] = [_num(v) for v in delta["day_pct"]]
    return out


def _dump(y, data) -> str:
    buf = io.StringIO()
    y.dump(data, buf)
    return buf.getvalue()


def _rel(path: Path) -> str:
    """config/themes/memory.yaml 这样的写法：配置目录名（config 或 config.local）/ themes / 文件名。"""
    return f"{path.parent.parent.name}/{path.parent.name}/{path.name}"


def plan_change(settings: Settings, plan: TunePlan) -> Change:
    _, assets_path, themes_dir = settings.paths
    y = _yaml()
    delta = {k: v for k, v in plan.new.items() if v != plan.old.get(k)}
    if plan.where == "assets":
        text, digest = read_versioned(assets_path)
        if text is None:
            raise ScopeEditError(f"找不到 {assets_path}")
        data = y.load(text)
        base = {str(assets_path): digest}
        item = next((i for i in data.get("assets") or [] if str(i.get("symbol")) == plan.target), None)
        if item is None:
            raise ScopeEditError(f"assets.yaml 里没找到 {plan.target}")
        item["alert"] = _flow(_alert_map(dict(item.get("alert") or {}), delta))
        files = {str(assets_path): _dump(y, data)}
        where = f"{assets_path.parent.name}/{assets_path.name} 里 {plan.target} 那一项的 alert"
    else:
        path = Path(themes_dir) / f"{plan.theme_key}.yaml"
        text, digest = read_versioned(path)
        if text is None:
            raise ScopeEditError(f"找不到主题文件 {path.name}")
        data = y.load(text)
        base = {str(path): digest}
        if plan.where == "theme_basket":
            data["overnight_alert"] = _flow(_alert_map(dict(data.get("overnight_alert") or {}), delta))
            where = f"{_rel(path)} 的 overnight_alert"
        else:
            from ruamel.yaml.comments import CommentedMap

            ov = data.get("overnight")
            if isinstance(ov, list):  # 列表写法：换成 {代码: 名称}，顺序不变
                ov = CommentedMap((str(c), str(c)) for c in ov)
                data["overnight"] = ov
            elif ov is None:
                ov = data["overnight"] = CommentedMap()
            cur = ov.get(plan.target)
            if isinstance(cur, dict):  # 已经是 {name, alert}：原地改 alert，这一项的注释和格式保留
                cur["alert"] = _flow(_alert_map(dict(cur.get("alert") or {}), delta))
            else:
                ov[plan.target] = _flow({"name": cur or plan.target, "alert": _alert_map({}, delta)})
            where = f"{_rel(path)} 里 overnight 的 {plan.target}"
        files = {str(path): _dump(y, data)}
    plan.destination = where
    return Change("tune", plan.target, f"调整 {plan.label} 的警报标准", files, base=base)


def current_rules(settings: Settings, code: str) -> dict[str, Any]:
    """现在生效的阈值：{"rapid_pct": {窗口: %}, "day_pct": [...]}（和检测用的同一份 rules_for）。"""
    rules = settings.rules_for(code)
    return {"rapid_pct": dict(rules.min_move_pct), "day_pct": list(rules.day_pct)}


def tune_members(settings: Settings, code: str) -> list[str]:
    """算日波动要取哪些代码的日线：夜间篮子取成分，其余就是它自己。"""
    return settings.universe.basket_members(code) if code.startswith(NIGHT_PREFIX) else [code]


def sigma_from_daily(settings: Settings, code: str, daily: dict) -> float | None:
    """日线 → 日波动（%，近 120 个交易日日收益的稳健标准差）；夜间篮子按成分的等权篮子算。"""
    if code.startswith(NIGHT_PREFIX):
        b = basket_daily(daily, tune_members(settings, code))
        daily = {code: b} if b is not None else {}
    r = log_returns({code: daily[code]} if code in daily else {})
    return daily_sigma(r[code]) if code in r else None


async def tune_sigma(settings: Settings, code: str, prices: "PriceSource | None") -> tuple[float | None, list[str]]:
    """(日波动 %, 说明)。取不到日线时为 None，说明里写原因。"""
    if prices is None:
        return None, []
    try:
        daily = await prices.daily_bars(tune_members(settings, code), lookback_days=200)
        return sigma_from_daily(settings, code, daily), []
    except Exception as exc:
        return None, [f"日线取不到，没法按波动给建议（{type(exc).__name__}）"]


def tune_class(settings: Settings, code: str) -> str:
    """建议值按哪一类资产的默认换算：夜间篮子按海外股票。"""
    if code.startswith(NIGHT_PREFIX):
        return "foreign_equity"
    inst = settings.universe.find(code)
    return inst.asset_class if inst is not None else "us_equity"


def suggest_for(settings: Settings, code: str, sigma: float | None) -> dict[str, Any] | None:
    """按日波动建议的阈值（类别默认 × 日波动 / ref_sigma_pct，scope/discover.py）；没有日波动时 None。"""
    if sigma is None:
        return None
    d_rapid, d_day, ref = class_rules(settings, tune_class(settings, code))
    return {"rapid_pct": suggest_rapid(sigma, d_rapid, ref), "day_pct": suggest_day(sigma, d_day, ref)}


def merge_given(old: dict[str, Any], day: list[float] | None, rapid: dict[int, float] | None) -> dict[str, Any]:
    """给了数字时的新阈值：只改给出的窗口，其他窗口保持不变；写 0 去掉这一档；没给全天的档位就照旧。"""
    merged = {**old["rapid_pct"], **{int(w): float(v) for w, v in (rapid or {}).items()}}
    merged = {w: v for w, v in sorted(merged.items()) if v > 0}
    if not merged:
        raise ScopeError("急涨急跌至少要留一档")
    return {"rapid_pct": merged, "day_pct": sorted(float(x) for x in (day or old["day_pct"]))}


async def propose_tune(settings: Settings, text: str, prices: "PriceSource | None", *,
                       day: list[float] | None = None, rapid: dict[int, float] | None = None,
                       replay_days: int = 10) -> TunePlan:
    u = settings.universe
    code, where, theme_key, notes = resolve_target(settings, text)
    old = current_rules(settings, code)
    sigma, why = await tune_sigma(settings, code, prices)
    notes += why
    if day is None and rapid is None:
        new = suggest_for(settings, code, sigma)
        if new is None:
            raise ScopeError("没有日波动数据，给不出建议；可以直接写数字，例如 /scope tune MU 全天 5 8 12 急涨 60:3")
        basis = f"按日波动 σ≈{sigma:.1f}% 建议"
    else:
        new = merge_given(old, day, rapid)
        basis = "按你给的数字"
    plan = TunePlan(code, u.label(code) if u.label(code) != code else code, where, theme_key, sigma, old, new, basis,
                    notes=notes)
    if plan.unchanged:
        return plan
    plan.change = plan_change(settings, plan)
    if prices is not None and replay_days > 0:
        try:
            after = settings_after(settings, plan.change)
            before = await replay_preview(settings, prices, [code], replay_days)
            now = await replay_preview(after, prices, [code], replay_days)
            plan.replay = f"原来：{_count(before)} 条 → 改后：{_count(now)} 条（回放最近 {replay_days} 个交易日）"
        except Exception as exc:
            plan.notes.append(f"回放没做成（{type(exc).__name__}: {exc}）")
    return plan


# ───────── 回放对比（网页的灵敏度页：原来 / 改后逐条比） ─────────

SHIFT_MINUTES = 30  # 原来 / 改后两条异动方向相同、相隔不到这么久：算同一波（只是推送的时刻变了）
RULE_NAMES = {"rapid": "急涨急跌", "day": "全天累计", "idio": "个股特异", "level": "关口（旧）"}


class MemoPrices:
    """同一次对比里“原来 / 改后”两次回放取的是同一份数据：第一次取到的结果记下来，第二次不再联网（也保证两边用的数据一样）。
    只缓存这次对比用到的几次请求，用完即丢。"""

    def __init__(self, inner: "PriceSource"):
        self.inner = inner
        self.name = getattr(inner, "name", "price")
        self._memo: dict[tuple, Any] = {}

    async def _get(self, key: tuple, fn):
        if key not in self._memo:
            self._memo[key] = await fn()
        got = self._memo[key]
        return dict(got) if isinstance(got, dict) else got  # 调用方往字典里加东西（篮子）不影响下一次

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        return await self._get(("i", tuple(symbols), start, end, prepost),
                               lambda: self.inner.intraday_bars(symbols, start, end, prepost=prepost))

    async def overnight_bars(self, symbols, start, end=None):
        return await self._get(("o", tuple(symbols), start, end), lambda: self.inner.overnight_bars(symbols, start, end))

    async def daily_bars(self, symbols, lookback_days):
        return await self._get(("d", tuple(symbols), lookback_days), lambda: self.inner.daily_bars(symbols, lookback_days))

    async def latest_quotes(self, symbols):
        return await self.inner.latest_quotes(symbols)

    async def aclose(self) -> None:
        self._memo.clear()


@dataclass
class ReplayAlert:
    ts: Any  # datetime（UTC）
    day: Any  # date：哪个交易日的段
    segment: str  # 段名（盘前 / 盘中……），盘中为空
    direction: int
    rules: list[str]
    text: str  # 触发条件的说明（和 tsen replay 的明细同一写法）

    @property
    def key(self) -> tuple:
        return (self.ts, self.direction)


@dataclass
class ReplayDiff:
    """原来 / 改后两次回放的对比。"""

    code: str
    days: int
    trading_days: list  # 回放到的交易日（date）
    before: list[ReplayAlert]
    after: list[ReplayAlert]
    before_msgs: int = 0  # 按实盘的合并规则实际会推几条消息
    after_msgs: int = 0

    def matched(self) -> tuple[int, list[tuple[ReplayAlert, ReplayAlert]], list[ReplayAlert], list[ReplayAlert]]:
        """(时间、方向都一样的条数, 同一波但时间变了的 [(原来, 改后)], 改后不再推的, 改后新推的)。
        “同一波”：方向相同、相隔不到 SHIFT_MINUTES 分钟（阈值改了，同一波行情常常早几分钟或晚几分钟才推），按时间就近配对。"""
        exact = {a.key for a in self.after} & {b.key for b in self.before}
        rest_b = [b for b in self.before if b.key not in exact]
        rest_a = [a for a in self.after if a.key not in exact]
        pairs = []
        for b in rest_b:
            cands = [a for a in rest_a if a.direction == b.direction
                     and abs((a.ts - b.ts).total_seconds()) <= SHIFT_MINUTES * 60]
            if cands:
                a = min(cands, key=lambda x: abs((x.ts - b.ts).total_seconds()))
                rest_a.remove(a)
                pairs.append((b, a))
        paired = {id(b) for b, _ in pairs}
        return len(exact), pairs, [b for b in rest_b if id(b) not in paired], rest_a

    @property
    def gone(self) -> list[ReplayAlert]:
        return self.matched()[2]

    @property
    def new(self) -> list[ReplayAlert]:
        return self.matched()[3]

    @property
    def shifted(self) -> list[tuple[ReplayAlert, ReplayAlert]]:
        return self.matched()[1]

    @property
    def kept(self) -> int:
        return self.matched()[0]

    def per_day(self) -> list[tuple[Any, int, int]]:
        """[(交易日, 原来几条, 改后几条)]，按日期。"""
        b, a = Counter(x.day for x in self.before), Counter(x.day for x in self.after)
        return [(d, b.get(d, 0), a.get(d, 0)) for d in self.trading_days]

    def per_rule(self) -> list[tuple[str, int, int]]:
        """[(规则名, 原来几条, 改后几条)]：一条异动同时触发几条规则时各算一次。"""
        b = Counter(r for x in self.before for r in set(x.rules))
        a = Counter(r for x in self.after for r in set(x.rules))
        return [(RULE_NAMES.get(r, r), b.get(r, 0), a.get(r, 0)) for r in RULE_NAMES if b.get(r) or a.get(r)]


def _replay_alerts(res) -> list[ReplayAlert]:
    out = []
    for seg, a in res.alerts:
        text = "；".join(t.describe(a.ref_label) for t in a.triggers) + ("（扩大）" if a.is_escalation else "")
        out.append(ReplayAlert(a.ts, seg.day, a.segment_label, a.direction, [t.rule for t in a.triggers], text))
    return out


async def compare_replay(before: Settings, after: Settings, prices: "PriceSource", code: str, days: int, *,
                         calendar=None, now=None, progress=None) -> ReplayDiff:
    """按原来 / 改后的阈值各回放最近 days 个交易日（只看 code），逐条比对。progress(0–1 的进度, 说明)。
    两次回放用同一份数据（MemoPrices）：第二次不联网，差别只来自阈值。"""
    from tickersentinel.jobs.merge import count_messages
    from tickersentinel.jobs.replay import run_replay
    from tickersentinel.market_calendar import MarketCalendar

    calendar = calendar or MarketCalendar()
    memo = MemoPrices(prices)

    def step(phase: int, label: str):
        if progress is None:
            return None
        return lambda done, total: progress((phase + (done / total if total else 1)) / 2, f"{label}：第 {done}/{total} 段")

    if progress is not None:
        progress(0.0, "取行情数据")
    res_b = await run_replay(before, calendar, memo, days, [code], now=now, progress=step(0, "按原来的标准回放"))
    res_a = await run_replay(after, calendar, memo, days, [code], now=now, progress=step(1, "按改后的标准回放"))
    trading_days = sorted({g.day for g in [*res_b.segments, *res_a.segments]})
    diff = ReplayDiff(code, days, trading_days, _replay_alerts(res_b), _replay_alerts(res_a))
    diff.before_msgs = count_messages([a for _, a in res_b.alerts], before)[0]
    diff.after_msgs = count_messages([a for _, a in res_a.alerts], after)[0]
    if progress is not None:
        progress(1.0, "完成")
    return diff


def _count(text: str) -> str:
    m = re.search(r"共 (\d+) 条", text)
    return m.group(1) if m else "?"


def _fmt(d: dict[str, Any]) -> tuple[str, str]:
    rapid = "、".join(f"{w}分钟 {v:g}%" for w, v in sorted(d["rapid_pct"].items()))
    day = "/".join(f"{x:g}" for x in d["day_pct"]) + "%"
    return rapid, day


def rules_text(d: dict[str, Any]) -> str:
    rapid, day = _fmt(d)
    return f"急涨急跌 {rapid}；全天 {day}"


def tune_intent(plan: TunePlan) -> dict[str, Any]:
    """读者确认的 tune 意图（ScopeEditor.commit 用）：完整的目标值——全天的档位、急涨急跌的每个窗口，
    原来有、改后没有的窗口写 0（去掉）。存这个而不是只存改后的窗口：确认时 merge_given 会把没写的窗口从现在的阈值里合并回来。"""
    rapid: dict[str, float] = {str(int(w)): 0.0 for w in plan.old["rapid_pct"]}
    rapid.update({str(int(w)): float(v) for w, v in plan.new["rapid_pct"].items()})
    return {"kind": "tune", "target": plan.target, "day": [float(x) for x in plan.new["day_pct"]], "rapid": rapid}


def tune_expected(plan: TunePlan) -> dict[str, Any]:
    """读者看到的预览（ScopeEditor.commit 比对用）：改前、改后的阈值 + 出方案时文件的指纹。JSON 友好（存进飞书的待确认）。
    改前的也要存：意图是完整的目标值，出方案时内存里的配置过期了（单独运行的 tsen web、tsen run 热更新前那一分钟），或者预览之后
    别处改了阈值 / 继承来的默认值，确认时会把那些改动悄悄改回去、或把继承值写死（第五轮复查 scope-1 / integration-1）。"""
    def norm(d: dict[str, Any]) -> dict[str, Any]:
        return {"rapid_pct": {str(int(w)): float(v) for w, v in d["rapid_pct"].items()},
                "day_pct": [float(x) for x in d["day_pct"]]}

    out: dict[str, Any] = {"rules": norm(plan.new), "old": norm(plan.old)}
    if plan.change is not None and plan.change.base is not None:
        out["base"] = dict(plan.change.base)
    return out


_NUM = r"\d+(?:\.\d+)?"


def parse_day_arg(text: str) -> list[float]:
    """命令行 --day 5,8,12 的严格解析：每一项都必须是正数，写错就报错（不像飞书里的 parse_numbers 那样宽松地跳过）。"""
    items = [x for x in re.split(r"[,，\s]+", (text or "").strip()) if x]
    if not items:
        raise ValueError("--day 没写档位：例如 --day 5,8,12")
    out = []
    for x in items:
        x = x.rstrip("%")
        if not re.fullmatch(_NUM, x) or float(x) <= 0:
            raise ValueError(f"--day 里的 {x!r} 不是正数：写成 --day 5,8,12（全天累计的档位，%）")
        out.append(float(x))
    if len(set(out)) != len(out):
        raise ValueError(f"--day 里有重复的档位：{text}")
    return sorted(out)


def parse_rapid_arg(text: str) -> dict[int, float]:
    """命令行 --rapid 5:1.5,60:3 的严格解析：每一项都必须是“窗口分钟:幅度%”（幅度 0 = 去掉这一档），写错就报错。"""
    items = [x for x in re.split(r"[,，\s]+", (text or "").strip()) if x]
    if not items:
        raise ValueError("--rapid 没写窗口：例如 --rapid 5:1.5,60:3")
    out: dict[int, float] = {}
    for x in items:
        m = re.fullmatch(rf"(\d+)\s*[:：]\s*({_NUM})%?", x)
        if m is None or int(m.group(1)) <= 0:
            raise ValueError(f"--rapid 里的 {x!r} 不是“窗口分钟:幅度%”：写成 --rapid 5:1.5,60:3（60:0 去掉 60 分钟那一档）")
        w = int(m.group(1))
        if w in out:
            raise ValueError(f"--rapid 里 {w} 分钟写了两遍：{text}")
        out[w] = float(m.group(2))
    return out


def render_tune(plan: TunePlan) -> str:
    sig = f"，日波动 σ≈{plan.sigma_pct:.1f}%" if plan.sigma_pct and "σ" not in plan.basis else ""
    lines = [f"**调整 {plan.label} 的警报标准**（{plan.basis}{sig}）"]
    (orap, oday), (nrap, nday) = _fmt(plan.old), _fmt(plan.new)
    if plan.unchanged:
        lines.append(f"- 现在的标准已经是这样了（急涨急跌 {orap}；全天 {oday}），不用改")
    else:
        lines.append(f"- 急涨急跌：{orap} → {nrap}" if orap != nrap else f"- 急涨急跌：{orap}（不变）")
        lines.append(f"- 全天：{oday} → {nday}" if oday != nday else f"- 全天：{oday}（不变）")
        if plan.sigma_pct:
            lo = plan.new["day_pct"][0] / plan.sigma_pct
            lines.append(f"- 改后全天最低一档 ≈ {lo:.1f}σ")
        if plan.replay:
            lines.append(f"- {plan.replay}")
        if plan.destination:
            lines.append(f"- 写入：{plan.destination}")
    lines += [f"- 注意：{n}" for n in plan.notes]
    return "\n".join(lines)


def parse_numbers(text: str) -> tuple[list[float] | None, dict[int, float] | None]:
    """“全天 5 8 12 急涨 5:2 60:3” → ([5, 8, 12], {5: 2, 60: 3})。只写数字时当全天的档位（旧写法“关口”也认）。
    急涨急跌只改写出来的窗口，其他窗口不变；“60:0”去掉这一档。"""
    t = text.replace("，", " ").replace(",", " ").replace("%", " ")
    rapid = {int(w): float(v) for w, v in re.findall(r"(\d+)\s*[:：]\s*(\d+(?:\.\d+)?)", t)} or None
    t2 = re.sub(r"\d+\s*[:：]\s*\d+(?:\.\d+)?", " ", t)
    # 边界只看 ASCII 字母数字：Python 的 \w 含汉字，“全天5 8 12”里紧贴汉字的 5 会被丢掉（scope-2）
    nums = [float(x) for x in re.findall(r"(?<![A-Za-z0-9_.])(\d+(?:\.\d+)?)(?![A-Za-z0-9_.])", t2)]
    return (sorted(nums) if nums else None), rapid


__all__ = ["TunePlan", "propose_tune", "render_tune", "resolve_target", "parse_numbers", "plan_change", "current_rules",
           "sigma_from_daily", "tune_sigma", "suggest_for", "merge_given", "compare_replay", "ReplayDiff", "MemoPrices",
           "tune_intent", "tune_expected", "rules_text", "parse_day_arg", "parse_rapid_arg"]
