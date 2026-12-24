"""灵敏度页（/tune）的数据：每个盯盘资产现在的警报标准、每一项从哪来、最近的日波动与“几倍日波动”、最近推了几条。

阈值一律用 Settings.rules_for（和检测同一份），日波动、建议值用 scope/tune.py 的函数（和 tsen scope tune 同一套），
这里只负责整理成表格。“几倍日波动” = 阈值 ÷ 日波动 σ（近 120 个交易日日收益的稳健标准差）：tsen scope tune 按
“类别默认 × σ / ref_sigma_pct” 换算，等于让各资产的阈值是同样几倍的 σ，所以表里同时列出类别默认对应的倍数作参照。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from tickersentinel.config import ASSET_CLASS_NAMES, NIGHT_PREFIX, Settings, default_class_rules, is_pseudo
from tickersentinel.scope.discover import class_rules
from tickersentinel.scope.tune import sigma_from_daily, tune_class, tune_members
from tickersentinel.web import i18n
from tickersentinel.web.i18n import ui_display

if TYPE_CHECKING:
    from tickersentinel.sources.base import PriceSource
    from tickersentinel.storage import Storage

log = logging.getLogger(__name__)

COUNT_DAYS = (7, 30)  # 表里“最近推了几条”的两个窗口（自然日）
KIND_NAMES = {"holding": "持仓", "watch": "只盯盘", "overnight": "夜间信号", "night_basket": "夜间篮子",
              "night_member": "篮子成分"}
KIND_ORDER = {"holding": 0, "watch": 1, "night_basket": 2, "night_member": 3, "overnight": 4}

RULE_ATTRS = (("rapid", "rapid_pct"), ("day", "day_pct"), ("z", "z"))  # 阈值的三项 → AlertRules 的字段


@dataclass
class TuneRow:
    code: str
    display: str
    name: str
    kind: str
    class_name: str
    target: str  # 调这一行时调的是哪个代码（篮子成分 → 篮子）
    idio_only: bool = False  # 篮子成分：只在相对篮子单独大动时推送
    rapid: list[tuple[int, float]] = field(default_factory=list)
    day: list[float] = field(default_factory=list)
    z: float | None = None
    single_pct: float | None = None  # 篮子成分的“单独大动”门槛
    sources: dict[str, str] = field(default_factory=dict)  # rapid / day / z → 从哪来
    sigma: float | None = None  # 日波动 %
    ref_mult: dict[str, Any] = field(default_factory=dict)  # 类别默认对应几倍 σ：{"rapid": {w: x}, "day": x, "ref": σ}
    counts: dict[int, int] = field(default_factory=dict)  # 最近 N 天推了几条
    basket: str | None = None  # 篮子成分所属的篮子
    own: str = ""  # 阈值有单独设的（不全是类别默认）：写在哪

    @property
    def kind_name(self) -> str:
        return i18n.t(KIND_NAMES.get(self.kind, self.kind))

    def mult(self, pct: float | None) -> float | None:
        """阈值相当于几倍日波动。"""
        return pct / self.sigma if pct is not None and self.sigma else None


def _kind(settings: Settings, inst) -> str:
    u = settings.universe
    if inst.symbol.startswith(NIGHT_PREFIX):
        return "night_basket"
    if u.night_basket_of(inst.symbol):
        return "night_member"
    if inst.holding:
        return "holding"
    return "overnight" if inst.origin == "theme" else "watch"


def rule_sources(settings: Settings, code: str) -> dict[str, str]:
    """阈值的每一项（rapid / day / z）从哪来：资产自己写的 > assets.yaml 的 defaults（类别默认） > 内置的类别默认 >
    settings.yaml 的 monitor.price。和 Universe.rules / Settings.rules_for 的叠加顺序一致。"""
    u = settings.universe
    inst = u.find(code)
    cls = inst.asset_class if inst is not None else "us_equity"
    own = inst.alert if inst is not None else None
    if code.startswith(NIGHT_PREFIX):
        th = u.night_baskets[code][0] if code in u.night_baskets else None
        own_label = i18n.t("主题 {k} 的 overnight_alert", k=th.key) if th else i18n.t("主题的 overnight_alert")
    elif inst is not None and inst.origin == "theme":
        own_label = (i18n.t("主题 {k} 的 overnight 本项", k=inst.themes[0]) if inst.themes
                     else i18n.t("主题的 overnight 本项"))
    else:
        own_label = i18n.t("assets.yaml 本项")
    user_cls = u.classes.get(cls) if "classes" in u.model_fields_set else None
    builtin = default_class_rules().get(cls)
    cname = i18n.t(ASSET_CLASS_NAMES.get(cls, cls))
    out = {}
    for key, attr in RULE_ATTRS:
        if own is not None and getattr(own, attr) is not None:
            out[key] = own_label
        elif user_cls is not None and getattr(user_cls, attr) is not None:
            out[key] = i18n.t("{c}默认（assets.yaml defaults）", c=cname)
        elif builtin is not None and getattr(builtin, attr) is not None:
            out[key] = i18n.t("{c}默认（内置）", c=cname)
        else:
            out[key] = i18n.t("全局默认（settings.yaml monitor.price）")
    return out


def build_rows(settings: Settings, storage: "Storage | None", now: datetime,
               sigmas: dict[str, float | None] | None = None) -> list[TuneRow]:
    """全部盯盘资产（持仓、只盯盘、夜间信号、夜间篮子及其成分）各一行。sigmas 没给时日波动一列为空。"""
    u = settings.universe
    counts = {n: (storage.alert_counts_since(now - timedelta(days=n)) if storage is not None else {}) for n in COUNT_DAYS}
    rows = []
    for inst in u.monitored:
        code = inst.symbol
        kind = _kind(settings, inst)
        rules = settings.rules_for(code)
        basket = u.night_basket_of(code) if kind == "night_member" else None
        row = TuneRow(code=code, display=ui_display(u, code), name=i18n.t(inst.name) if not is_pseudo(code) else "",
                      kind=kind, class_name=i18n.t(ASSET_CLASS_NAMES.get(inst.asset_class, "")), target=basket or code,
                      basket=basket, counts={n: c.get(code, 0) for n, c in counts.items()})
        if kind == "night_member":
            row.idio_only = True
            row.single_pct = rules.idiosyncratic.min_move_pct
            row.sources = {"single": i18n.t("主题 {k} 的 overnight_single_pct", k=u.night_baskets[basket][0].key)}
        else:
            row.rapid = [(w, rules.min_move_pct[w]) for w in rules.windows_minutes]
            row.day = list(rules.day_pct)
            row.z = rules.z_threshold
            row.sources = rule_sources(settings, code)
            if inst.alert is not None and (hit := [k for k, a in RULE_ATTRS if getattr(inst.alert, a) is not None]):
                row.own = row.sources[hit[0]]
            d_rapid, d_day, ref = class_rules(settings, tune_class(settings, code))
            row.ref_mult = {"rapid": {w: v / ref for w, v in d_rapid.items()},
                            "day": (d_day[0] / ref) if d_day else None, "ref": ref}
        if sigmas is not None:
            row.sigma = sigmas.get(code)
        rows.append(row)
    rows.sort(key=lambda r: (KIND_ORDER.get(r.kind, 9), r.code))
    out: list[TuneRow] = []  # 篮子成分紧跟在它的篮子后面
    members = [r for r in rows if r.kind == "night_member"]
    for r in rows:
        if r.kind == "night_member":
            continue
        out.append(r)
        if r.kind == "night_basket":
            out += [m for m in members if m.basket == r.code]
    return out


def group_rows(rows: list[TuneRow]) -> list[tuple[str, list[TuneRow]]]:
    """总表按类别分组（页面上一组一个框）：[(类别名, 行)]，沿用 build_rows 的顺序；篮子成分跟着它的篮子，不另成一组。"""
    out: list[tuple[str, list[TuneRow]]] = []
    kind = None
    for r in rows:
        if r.kind != "night_member" and r.kind != kind:
            kind = r.kind
            out.append((i18n.many(KIND_NAMES.get(kind, kind)), []))
        out[-1][1].append(r)
    return out


async def fetch_sigmas(settings: Settings, prices: "PriceSource") -> dict[str, float | None]:
    """全部盯盘资产的日波动（%）：一次取齐所有代码的日线（夜间篮子取成分），和 tsen scope tune 同一个算法（sigma_from_daily）。"""
    codes = [i.symbol for i in settings.universe.monitored]
    need = list(dict.fromkeys(s for c in codes for s in tune_members(settings, c)))
    daily = await prices.daily_bars(need, lookback_days=200)
    out: dict[str, float | None] = {}
    for c in codes:
        try:
            out[c] = sigma_from_daily(settings, c, daily)
        except Exception:  # 某一只的数据有问题：只空这一格
            log.exception("算 %s 的日波动失败", c)
            out[c] = None
    return out


__all__ = ["TuneRow", "build_rows", "group_rows", "fetch_sigmas", "rule_sources", "COUNT_DAYS"]
