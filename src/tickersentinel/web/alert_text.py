"""异动触发条件的界面文案：中文时就是 models.Trigger 的 describe / short（和推送里一样）；英文时按同样的结构写英文。
models.py 里的文案也用在推送、归因提示词和数据库里，所以英文版放在网页这一层，不改它。改了 Trigger.describe / short 的
结构时，这里跟着改（tests/test_web_i18n.py 对每种规则各比一次两边的数字）。"""

from __future__ import annotations

from tickersentinel.models import Trigger
from tickersentinel.web import i18n

_WHERE_EN = {"night": "overnight", "pre": "pre-market", "post": "after-hours"}


def _unit(tr: Trigger) -> str:
    return " pts" if tr.anchor_pct is not None else "%"


def _path(tr: Trigger, ref: str) -> str:
    if tr.anchor_pct is None:
        return ""
    return f"{i18n.t(ref)} {tr.anchor_pct:+.1f}% → {tr.anchor_pct + tr.move_pct:+.1f}%"


def describe(tr: Trigger, ref: str = "较昨收") -> str:
    """一条触发条件的完整说明（ref 是中文的参照价说法，Alert.ref_label）。"""
    if not i18n.is_en():
        return tr.describe(ref)
    up = tr.direction > 0
    ref_en = i18n.t(ref)
    if tr.rule == "rapid":
        z = f"z={tr.z:+.1f}" if tr.z is not None else ""
        if tr.minutes is None:  # 旧记录：固定窗口的端点涨跌
            return f"{tr.window_minutes}-min {'surge' if up else 'drop'} {tr.move_pct:+.1f}% ({z})"
        extra = ", ".join(x for x in (_path(tr, ref), z) if x)
        return (f"{'Rebound' if up else 'Pullback'} of {abs(tr.move_pct):.1f}{_unit(tr)} from the "
                f"{'low' if up else 'high'} in {tr.minutes} min" + (f" ({extra})" if extra else ""))
    if tr.rule == "idio":
        return (f"{tr.window_minutes}-min stock-specific {'strength' if up else 'weakness'} {tr.move_pct:+.1f}% "
                f"(ex-sector, z={tr.z:+.1f})")
    if tr.rule == "day":
        if tr.anchor_ts is None:
            return f"Day: {'up' if up else 'down'} more than {tr.level_pct:g}% {ref_en} (now {tr.move_pct:+.1f}%)"
        took = f", in {tr.minutes} min" if tr.minutes is not None else ""
        where = _WHERE_EN.get(tr.anchor_kind or "", "intraday")
        return (f"Day: {'rebound' if up else 'pullback'} of more than {tr.level_pct:g}{_unit(tr)} from the {where} "
                f"{'low' if up else 'high'} ({_path(tr, ref)}{took})")
    sign = "+" if up else "-"
    return f"{'Broke above' if up else 'Broke below'} the {sign}{tr.level_pct:g}% level {ref_en} (now {tr.move_pct:+.1f}%)"


def short(tr: Trigger, ref: str = "较昨收") -> str:
    """标题用的短说法。"""
    if not i18n.is_en():
        return tr.short(ref)
    up = tr.direction > 0
    if tr.rule == "rapid":
        if tr.minutes is None:
            return f"{tr.window_minutes}-min {'surge' if up else 'drop'} {tr.move_pct:+.1f}%"
        return f"{tr.minutes}-min {'surge' if up else 'drop'} {abs(tr.move_pct):.1f}{_unit(tr)}"
    if tr.rule == "idio":
        return f"Stock-specific {'strength' if up else 'weakness'} {tr.move_pct:+.1f}%"
    if tr.rule == "day":
        if tr.anchor_ts is None:
            return f"{'Up' if up else 'Down'} >{tr.level_pct:g}% {i18n.t(ref)}"
        where = _WHERE_EN.get(tr.anchor_kind or "", "intraday")
        return f"{'Rebound' if up else 'Pullback'} {abs(tr.move_pct):.1f}{_unit(tr)} from {where} {'low' if up else 'high'}"
    sign = "+" if up else "-"
    return f"{'Above' if up else 'Below'} {sign}{tr.level_pct:g}% level"
