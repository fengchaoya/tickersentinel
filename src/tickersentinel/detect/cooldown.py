"""冷却与去重：决定候选异动里哪些触发条件需要真正推送。

- 急涨急跌 / 个股特异：同一段（段 key：参照价相同的段共用一个——D 日盘后和下一个交易日的夜盘、盘前、盘中共用；
  各海外交易日各自一个）、同标的、同规则、同方向，
  在有效冷却期内不重复推送；有效冷却期 = max(cooldown_minutes, 上次窗口, 本次窗口)，避免 60 分钟窗口在冷却结束后
  “重新看到”同一波下跌。冷却期内若幅度放大到上次的 escalation_factor 倍以上，仍推送并标记为“扩大”。
  按段区分：盘中最后几分钟推过的急跌，不会压掉盘后（参照价换成今日收盘）开头的财报急跌。
- 全天累计：同一波每一档只推一次；一次跨过多档只推最高的那档。“同一波”不只认起点的时间字符串：两份数据（主源和兜底源）
  给出的高点时刻、价位略有不同，来回切换时同一档原来每切一次推一次（审查 rules-4）。现在新的起点算同一波，只要
  它出现在这一波第一次推送之前（真实数据里，推送之前更远的起点早该是那时的起点，这只能是数据不一致），或者没有比
  推过的起点更远；在推送之后创出的新高（下跌方向；上涨方向是新低）才是新的一波，档位重新计——价格先离开、再回来，
  哪怕只比原来的高点高一点点（先跌 5 个点、涨回去、再跌 5 个点，第二次照样推）。
  同一段里已经推过同方向的急涨急跌、它的起点不早于这一档的起点（同一波）、幅度又已有这一档的 ABSORB 倍，而且推送之后
  价格没有反向收复它幅度的 REBOUND（一半）以上时，这一档不再单独推（和急涨急跌在同一次检测里一起推出去的除外：合在
  同一条推送里）。“收复”这一条是 2026-11-21 加的（审查 rules-2）：早上一次已经涨回去的急跌，不能吞掉下午一路跌下去的
  全天档位。判断只依赖已入库的急涨急跌（推送时刻和价位）和这一段的分钟线（Alert.path），所以重启前后结果一样；
  急涨急跌推在更早一段（同一个 key 的盘后、夜盘……）时，只看得到这一段里有没有收复。
  旧记录里的“关口”（level）当作起点为昨收的全天累计。
- 状态可以从当段已入库的异动恢复（程序重启后不会重复推送）。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from tickersentinel.config import PriceRules
from tickersentinel.models import Alert, Trigger

DAY_RULES = ("day", "level")
ABSORB = 0.75  # 同一波推过的急涨急跌幅度 ≥ 这一档 × 0.75：全天的这一档不再单独推
REBOUND = 0.5  # 急涨急跌推送以后价格反向收复了它幅度的一半以上：之后再越过全天的档位，是读者还不知道的新一波


def anchor_id(tr: Trigger) -> str:
    """全天累计的起点标识：昨收为 "ref"，日内高 / 低点为它的时间。"""
    return "ref" if tr.anchor_ts is None else tr.anchor_ts.isoformat()


def anchor_level(tr: Trigger) -> float | None:
    """起点较参照价几个点；起点就是参照价的（含旧记录的关口）为 0。"""
    if tr.anchor_pct is not None:
        return tr.anchor_pct
    return 0.0 if tr.anchor_ts is None else None


def same_wave(stored: tuple, tr: Trigger) -> bool:
    """推过的全天档位 stored（起点标识, 起点较参照价几个点, 已推最高档, 第一次推送的时刻）算不算 tr 这一波的。"""
    aid, pct, _, first = stored
    if aid == anchor_id(tr) or tr.anchor_ts is None or first is None or tr.anchor_ts <= first:
        return True  # 同一个起点；或者新起点在那次推送之前就有了（数据不一致，不是价格走出了新的一波）
    new = anchor_level(tr)
    return pct is not None and new is not None and -tr.direction * (new - pct) <= 0  # 没有比推过的起点更远


class AlertGate:
    def __init__(self, cfg: PriceRules):
        self.cfg = cfg
        # (段 key, symbol, rule, direction) → (时间, |幅度|, 窗口)
        self._last: dict[tuple, tuple[datetime, float, int]] = {}
        # (段 key, symbol, direction) → 推过的全天档位 [(起点标识, 起点较参照价几个点, 这个起点已推送的最高一档, 第一次推送的时刻)]
        self._day: dict[tuple, list[tuple[str, float | None, float, datetime | None]]] = {}
        # (段 key, symbol, direction) → 推过的急涨急跌 [(起点时间, |幅度|, 推送时刻, 推送时较参照价几个点)]
        self._rapid: dict[tuple, list[tuple[datetime | None, float, datetime, float | None]]] = {}

    def _fired(self, key: tuple, tr: Trigger) -> float:
        return max((row[2] for row in self._day.get(key, []) if same_wave(row, tr)), default=0.0)

    def _absorbed(self, key: tuple, tr: Trigger, alert: Alert) -> bool:
        """这一档是不是已经由同一波的急涨急跌报过了。起点是昨收的（anchor_ts 为 None）：同一段里任何一条都算同一波；
        起点是日内高 / 低点的：急涨急跌的起点不早于它才算（创出新高之后的回落是新的一波，不能被之前的急跌吞掉）。
        推送之后价格反向收复过它幅度的一半以上的，也不算（读者知道的那个位置已经过去了）。"""
        need = ABSORB * (tr.level_pct or 0.0)
        for a_ts, mag, at, pos in self._rapid.get(key, []):
            if at == alert.ts:
                # 同一根 K 线上推过的：回放里两者在同一次检测里一起推（不吸收）。实盘可能先按正在形成的那根推了急涨急跌、
                # 收完时才越过这一档（jobs/monitor._evaluate），照回放的口径单推这一档
                continue
            same_wave = tr.anchor_ts is None or (a_ts is not None and a_ts >= tr.anchor_ts)
            if same_wave and mag >= need and not self._rebounded(alert, tr.direction, at, pos, mag):
                return True
        return False

    @staticmethod
    def _rebounded(alert: Alert, direction: int, at: datetime, pos: float | None, mag: float) -> bool:
        """at 那一刻（较参照价 pos 个点）推过一条幅度 mag 的急涨急跌之后，这一段里价格有没有反向走过 mag × REBOUND。
        都按较参照价的点数比，不按价格：同一个 key 的更早一段（除权日前一晚的盘后）还是拆股前的价格（审查 D-2）。"""
        path, ref = alert.path, alert.prev_close
        if path is None or not ref or pos is None or len(path) == 0:
            return False
        after = path[path.index > at] if path.index[0] <= at else path  # 推在更早一段：这一段整段都在它之后
        if after.empty or not after.notna().any():
            return False
        pts = (after / ref - 1) * 100
        back = (pts.max() - pos) if direction < 0 else (pos - pts.min())
        return back >= REBOUND * mag

    def filter(self, alert: Alert, day: date | str) -> Alert | None:
        kept: list[Trigger] = []
        escalation = False
        for tr in alert.triggers:  # 按 RULE_PRIORITY 排序：急涨急跌先处理，全天累计能看到它有没有留下
            if tr.rule in DAY_RULES:
                key = (day, alert.symbol, tr.direction)
                if tr.level_pct is None or tr.level_pct <= self._fired(key, tr):
                    continue
                together = any(t.rule == "rapid" and t.direction == tr.direction for t in kept)
                if not together and self._absorbed(key, tr, alert):
                    continue
                kept.append(tr)
                continue
            last = self._last.get((day, alert.symbol, tr.rule, tr.direction))
            if last is not None:
                last_ts, last_mag, last_w = last
                cool = timedelta(minutes=max(self.cfg.cooldown_minutes, last_w, tr.window_minutes or 0))
                if alert.ts - last_ts < cool:
                    if abs(tr.move_pct) >= self.cfg.escalation_factor * last_mag:
                        escalation = True
                        kept.append(tr)
                    continue
            kept.append(tr)
        if not kept:
            return None
        # 标题可能变了（如急跌被冷却、只剩全天累计）：拆分上下文随之换成新标题的口径
        return alert.with_triggers(kept, is_escalation=escalation)

    def commit(self, alert: Alert, day: date | str) -> None:
        for tr in alert.triggers:
            if tr.rule in DAY_RULES:
                key = (day, alert.symbol, tr.direction)
                level = max(self._fired(key, tr), tr.level_pct or 0.0)
                rows = self._day.get(key, [])
                first = next((r[3] for r in rows if r[0] == anchor_id(tr)), alert.ts)
                self._day[key] = [*(r for r in rows if r[0] != anchor_id(tr)),
                                  (anchor_id(tr), anchor_level(tr), level, first)]
                continue
            self._last[(day, alert.symbol, tr.rule, tr.direction)] = (alert.ts, abs(tr.move_pct), tr.window_minutes or 0)
            if tr.rule == "rapid":
                pos = (alert.price / alert.prev_close - 1) * 100 if alert.prev_close else None
                self._rapid.setdefault((day, alert.symbol, tr.direction), []).append(
                    (tr.anchor_ts, abs(tr.move_pct), alert.ts, pos))

    def settle(self, alert: Alert, day: date | str) -> list[Trigger]:
        """实盘推过的急涨急跌 / 个股特异可能是按正在形成的那根 K 线推的（jobs/monitor._evaluate），之后这根 K 线还会变；
        alert 是同一根 K 线（同一时刻）后来的样子：把那条记录的幅度、窗口、价位换成它的，之后的冷却、“扩大”、全天档位的吸收
        按它判断——回放记的就是收完的值，不换的话一处差几个点，后面的扩大和吸收会一路分叉。只改记录、不推送；
        没有同一时刻的记录（这根 K 线没推过，或收完时已不越线、没有这条触发）什么都不做。全天档位只记推过哪一档，不用换。
        后来的幅度已到“扩大”（escalation_factor 倍）的不换：交给 filter 按扩大推出去（读者只见过形成时那个小得多的数），commit 再记下。
        返回换过的触发（调用方存进库，重启后 restore 用同样的值，Storage.settle_alert）。"""
        changed: list[Trigger] = []
        for tr in alert.triggers:
            if tr.rule in DAY_RULES:
                continue
            k = (day, alert.symbol, tr.rule, tr.direction)
            last = self._last.get(k)
            if last is None or last[0] != alert.ts or abs(tr.move_pct) >= self.cfg.escalation_factor * last[1]:
                continue
            changed.append(tr)
            self._last[k] = (alert.ts, abs(tr.move_pct), tr.window_minutes or 0)
            if tr.rule == "rapid":
                rk = (day, alert.symbol, tr.direction)
                pos = (alert.price / alert.prev_close - 1) * 100 if alert.prev_close else None
                self._rapid[rk] = [(tr.anchor_ts, abs(tr.move_pct), at, pos) if at == alert.ts else row
                                   for row in self._rapid.get(rk, []) for at in (row[2],)]
        return changed

    def restore(self, alerts: list[Alert], day: date | str) -> None:
        for a in sorted(alerts, key=lambda x: x.ts):
            self.commit(a, day)
