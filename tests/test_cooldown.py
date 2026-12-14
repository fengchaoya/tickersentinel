from datetime import date, timedelta

from tickersentinel.config import PriceRules
from tickersentinel.detect.cooldown import AlertGate
from tickersentinel.models import Alert, Trigger
from tickersentinel.storage import Storage

from conftest import utc

DAY = date(2026, 10, 9)
T0 = utc(2026, 10, 9, 15, 0)


def alert(*triggers, ts=T0, symbol="MU"):
    return Alert(symbol=symbol, ts=ts, price=100.0, prev_close=103.0, triggers=list(triggers), window_minutes=5,
                 move_pct=triggers[0].move_pct, benchmark_move_pct=-0.2, beta=1.3, abnormal_move_pct=-2.5, volume_ratio=2.0)


def rapid(move, w=5, z=-6.0):
    return Trigger("rapid", 1 if move > 0 else -1, move, window_minutes=w, z=z)


def level(move, lv):
    return Trigger("level", 1 if move > 0 else -1, move, level_pct=lv)


def pass_through(gate, a, day=DAY):
    out = gate.filter(a, day)
    if out:
        gate.commit(out, day)
    return out


def test_same_direction_suppressed_within_cooldown():
    gate = AlertGate(PriceRules(cooldown_minutes=15))
    assert pass_through(gate, alert(rapid(-2.0))) is not None
    assert pass_through(gate, alert(rapid(-2.1), ts=T0 + timedelta(minutes=5))) is None
    assert pass_through(gate, alert(rapid(-2.0), ts=T0 + timedelta(minutes=16))) is not None


def test_effective_cooldown_is_at_least_the_window():
    gate = AlertGate(PriceRules(cooldown_minutes=15))
    assert pass_through(gate, alert(rapid(-3.6, w=30))) is not None
    # 30 分钟窗口在第 20 分钟仍“看得到”同一波下跌，不应重复推送
    assert pass_through(gate, alert(rapid(-3.7, w=30), ts=T0 + timedelta(minutes=20))) is None
    assert pass_through(gate, alert(rapid(-3.7, w=30), ts=T0 + timedelta(minutes=31))) is not None


def test_escalation_passes_within_cooldown():
    gate = AlertGate(PriceRules(cooldown_minutes=15, escalation_factor=1.5))
    pass_through(gate, alert(rapid(-2.0)))
    out = pass_through(gate, alert(rapid(-3.1, w=15), ts=T0 + timedelta(minutes=3)))
    assert out is not None and out.is_escalation
    # 再次扩大需要相对上一次（-3.1%）再放大 1.5 倍
    assert pass_through(gate, alert(rapid(-4.0, w=15), ts=T0 + timedelta(minutes=6))) is None


def test_opposite_direction_not_suppressed():
    gate = AlertGate(PriceRules())
    pass_through(gate, alert(rapid(-2.0)))
    assert pass_through(gate, alert(rapid(+2.0), ts=T0 + timedelta(minutes=2))) is not None


def test_levels_fire_once_per_day_and_only_upwards():
    gate = AlertGate(PriceRules())
    assert pass_through(gate, alert(level(-3.2, 3))) is not None
    assert pass_through(gate, alert(level(-3.9, 3), ts=T0 + timedelta(hours=1))) is None
    assert pass_through(gate, alert(level(-5.4, 5), ts=T0 + timedelta(hours=2))) is not None
    # 第二天重新计算
    assert pass_through(gate, alert(level(-3.1, 3)), day=DAY + timedelta(days=3)) is not None


def test_mixed_triggers_keep_only_new_parts():
    gate = AlertGate(PriceRules())
    pass_through(gate, alert(level(-3.2, 3)))
    out = pass_through(gate, alert(rapid(-2.0), level(-3.5, 3), ts=T0 + timedelta(minutes=1)))
    assert out is not None and [t.rule for t in out.triggers] == ["rapid"]


def test_restore_from_storage_prevents_duplicates_after_restart():
    st = Storage(":memory:")
    a = alert(rapid(-2.0), level(-3.2, 3))
    st.record_alert(a, DAY.isoformat())
    gate = AlertGate(PriceRules())
    gate.restore(st.alerts_for_day(DAY.isoformat()), DAY)
    assert pass_through(gate, alert(rapid(-2.1), ts=T0 + timedelta(minutes=4))) is None
    assert pass_through(gate, alert(level(-3.4, 3), ts=T0 + timedelta(minutes=4))) is None
    restored = st.alerts_for_day(DAY.isoformat())[0]
    assert restored.triggers[0].rule == "rapid" and restored.ts == T0 and restored.id == a.id


def day(move, lv, anchor=None, anchor_pct=0.0):
    return Trigger("day", 1 if move > 0 else -1, move, level_pct=lv, anchor_ts=anchor, anchor_pct=anchor_pct,
                   minutes=None if anchor is None else 30)


def test_day_steps_fire_once_per_anchor_and_reset_on_a_new_high():
    gate = AlertGate(PriceRules())
    h1, h2 = T0 - timedelta(hours=2), T0 + timedelta(hours=1)
    assert pass_through(gate, alert(day(-5.2, 5, h1, 1.0))) is not None  # 从 h1 的高点回落 5 个点
    assert pass_through(gate, alert(day(-6.0, 5, h1, 1.0), ts=T0 + timedelta(minutes=30))) is None  # 同一起点、同一档
    assert pass_through(gate, alert(day(-8.1, 8, h1, 1.0), ts=T0 + timedelta(minutes=40))) is not None  # 下一档
    # 涨回去、创出新高 h2 之后又跌 5 个点：新的一波，档位重新计
    assert pass_through(gate, alert(day(-5.1, 5, h2, 2.0), ts=T0 + timedelta(hours=2))) is not None
    # 上涨方向自己算；旧记录的“关口”当作起点为昨收的全天累计
    assert pass_through(gate, alert(day(5.5, 5), ts=T0 + timedelta(hours=3))) is not None
    assert pass_through(gate, alert(level(5.9, 5), ts=T0 + timedelta(hours=4))) is None


def test_day_trigger_text_and_storage_roundtrip(tmp_path):
    t = day(-3.1, 3, T0 - timedelta(minutes=40), 2.0)
    assert t.describe() == "全天：从日内高点回落超 3 个点（较昨收 +2.0% → -1.1%，用时 30 分钟）"
    assert t.short() == "从日内高点回落 3.1 个点" and day(-5.4, 5).short("较今日收盘") == "较今日收盘跌超 5%"
    r = Trigger("rapid", -1, -3.0, window_minutes=60, z=-4.5, anchor_ts=T0, anchor_pct=2.0, minutes=40)
    assert r.describe() == "40分钟内从高点回落 3.0 个点（较昨收 +2.0% → -1.0%，z=-4.5）" and r.short() == "40分钟急跌 3.0 个点"
    assert Trigger("rapid", -1, -2.0, window_minutes=5, z=-6.0).short() == "5分钟急跌 -2.0%"  # 旧记录照旧显示
    s = Storage(str(tmp_path / "db.sqlite3"))
    s.record_alert(alert(r, t), DAY.isoformat())
    back = s.alerts_for_day(DAY.isoformat())[0]
    assert back.triggers[0] == r and back.triggers[1] == t  # 起点时间存进库、读回来一样（冷却能从库里恢复）


def rapid_at(move, anchor, w=60):
    return Trigger("rapid", 1 if move > 0 else -1, move, window_minutes=w, z=6.0 if move > 0 else -6.0,
                   anchor_ts=anchor, anchor_pct=1.0, minutes=10)


def test_day_step_absorbed_only_by_the_same_wave():
    """全天的档位：同一波（急涨急跌的起点不早于它）已经推过幅度相当的急跌时不再单独推——急跌在冷却中、仍出现在候选里也一样；
    创出新高之后的新一波不被之前的急跌吞掉；判断只依赖入库的急涨急跌，重启前后一样。"""
    gate = AlertGate(PriceRules())
    h = T0 - timedelta(minutes=30)
    assert pass_through(gate, alert(rapid_at(-4.4, h))) is not None
    assert pass_through(gate, alert(rapid_at(-5.0, h), day(-5.1, 5, h, 1.0), ts=T0 + timedelta(minutes=9))) is None
    h2 = T0 + timedelta(minutes=20)  # 新高
    out = pass_through(gate, alert(day(-5.2, 5, h2, 2.0), ts=T0 + timedelta(minutes=50)))
    assert out is not None and [t.rule for t in out.triggers] == ["day"]
    restarted = AlertGate(PriceRules())
    restarted.restore([alert(rapid_at(-4.4, h))], DAY)
    assert pass_through(restarted, alert(day(-5.1, 5, h, 1.0), ts=T0 + timedelta(hours=3))) is None
    # 同一次检测里一起触发的：合在同一条推送里，全天这一档照样带上
    fresh = AlertGate(PriceRules())
    out = pass_through(fresh, alert(rapid_at(-5.0, h), day(-5.1, 5, h, 1.0)))
    assert [t.rule for t in out.triggers] == ["rapid", "day"]


def test_cooldown_does_not_carry_over_into_the_post_market():
    """盘中最后几分钟推过的急跌，不压盘后（参照价换成今日收盘，另一个段 key）开头的财报急跌。"""
    gate = AlertGate(PriceRules())
    assert pass_through(gate, alert(rapid_at(-3.2, T0)), day="2026-10-09") is not None
    assert pass_through(gate, alert(rapid_at(-3.5, T0), ts=T0 + timedelta(minutes=5)), day="2026-10-09") is None
    assert pass_through(gate, alert(rapid_at(-4.5, T0), ts=T0 + timedelta(minutes=11)), day="2026-10-09:post") is not None


# ───────── 正在形成的那根 K 线（2026-12-05，jobs/monitor._evaluate 先评估收完的、再带上正在形成的） ─────────


def test_settle_replaces_a_forming_push_with_the_closed_values():
    """实盘按正在形成的那根推了 -2.0%（ts = 那一分钟），收完是 -3.5%：同一时刻的冷却记录换成 -3.5%，不推第二次；
    之后的“扩大”按 -3.5% 算（回放记的就是收完的值）。不同时刻的、没推过的规则不动。"""
    gate = AlertGate(PriceRules(cooldown_minutes=15, escalation_factor=2.0))
    assert pass_through(gate, alert(rapid(-2.0))) is not None
    closed = alert(rapid(-3.5))
    gate.settle(closed, DAY)
    assert pass_through(gate, closed) is None  # 同一根 K 线：冷却里，-3.5 也不到 -3.5 的 2 倍
    assert pass_through(gate, alert(rapid(-5.0, w=15), ts=T0 + timedelta(minutes=3))) is None  # 原来按 -2.0 算会是“扩大”
    assert pass_through(gate, alert(rapid(-7.1, w=15), ts=T0 + timedelta(minutes=4))).is_escalation
    later = AlertGate(PriceRules(escalation_factor=2.0))
    pass_through(later, alert(rapid(-2.0)))
    later.settle(alert(rapid(-3.5), ts=T0 + timedelta(minutes=1)), DAY)  # 另一根 K 线：不是同一条记录
    assert later.filter(alert(rapid(-4.1, w=15), ts=T0 + timedelta(minutes=2)), DAY).is_escalation


def test_rapid_on_the_same_bar_does_not_absorb_the_day_step():
    """实盘先按正在形成的那根推了急跌，收完时同一根 K 线才越过全天 5%：回放里两者在同一次检测里一起推，这一档照样单推；
    下一分钟及以后才越过的，照旧被这条急跌吸收。"""
    h = T0 - timedelta(minutes=30)
    gate = AlertGate(PriceRules())
    assert pass_through(gate, alert(rapid_at(-4.4, h))) is not None
    out = pass_through(gate, alert(rapid_at(-4.6, h), day(-5.1, 5, h, 1.0)))
    assert out is not None and [t.rule for t in out.triggers] == ["day"]
    gate = AlertGate(PriceRules())
    pass_through(gate, alert(rapid_at(-4.4, h)))
    assert pass_through(gate, alert(day(-5.1, 5, h, 1.0), ts=T0 + timedelta(minutes=1))) is None


def test_settle_leaves_an_escalation_to_filter():
    """形成时推了 -2.0%，收完是 -4.5%（≥ 2 倍）：不换记录，按“扩大”推出去（读者只见过 -2.0）；之后的记录是 -4.5（和回放一样）。"""
    gate = AlertGate(PriceRules(cooldown_minutes=15, escalation_factor=2.0))
    assert pass_through(gate, alert(rapid(-2.0))) is not None
    closed = alert(rapid(-4.5))
    assert gate.settle(closed, DAY) == []
    out = pass_through(gate, closed)
    assert out is not None and out.is_escalation
    assert pass_through(gate, alert(rapid(-8.9, w=15), ts=T0 + timedelta(minutes=3))) is None  # 下一次扩大按 -4.5 算


def test_settled_values_survive_a_restart(tmp_path):
    """settle 换过的值存进库（Storage.settle_alert）：重启后 restore 用 alerts_for_gate 恢复成同样的值，冷却判断和不重启时一样；
    推送时的值（alerts_for_day，数据集）不变。"""
    st = Storage(tmp_path / "db.sqlite3")
    gate = AlertGate(PriceRules(cooldown_minutes=15, escalation_factor=2.0))
    pushed = pass_through(gate, alert(rapid(-2.0)), day="k")
    st.record_alert(pushed, "k")
    closed = alert(rapid(-3.5))
    changed = gate.settle(closed, "k")
    assert [t.move_pct for t in changed] == [-3.5]
    st.settle_alert("k", closed.symbol, closed.ts, closed.price, changed)
    nxt = alert(rapid(-4.1, w=15), ts=T0 + timedelta(minutes=3))
    assert gate.filter(nxt, "k") is None  # 不重启：按 -3.5 算，-4.1 不是扩大
    restarted = AlertGate(PriceRules(cooldown_minutes=15, escalation_factor=2.0))
    restarted.restore(st.alerts_for_gate("k"), "k")
    assert restarted.filter(nxt, "k") is None  # 原来恢复成 -2.0，-4.1 被当成“扩大”推出去
    assert st.alerts_for_day("k")[0].triggers[0].move_pct == -2.0


def test_old_database_gets_settled_column(tmp_path):
    import sqlite3

    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, symbol TEXT NOT NULL,"
                 " ts TEXT NOT NULL, session_day TEXT NOT NULL, rule TEXT NOT NULL, direction INTEGER NOT NULL, price REAL,"
                 " prev_close REAL, window_minutes INTEGER, move_pct REAL, benchmark_move_pct REAL, beta REAL,"
                 " abnormal_move_pct REAL, volume_ratio REAL, peers_json TEXT, triggers_json TEXT NOT NULL,"
                 " is_escalation INTEGER NOT NULL DEFAULT 0, message_id TEXT, attribution_text TEXT, attribution_json TEXT,"
                 " label TEXT, notes TEXT, macro_json TEXT, segment TEXT, benchmark TEXT)")
    conn.commit()
    conn.close()
    st = Storage(path)
    assert "settled_json" in {r[1] for r in st.conn.execute("PRAGMA table_info(alerts)")}
    a = alert(rapid(-2.0))
    st.record_alert(a, "k")
    st.settle_alert("k", a.symbol, a.ts, 99.0, [rapid(-3.0)])
    got = st.alerts_for_gate("k")[0]
    assert got.triggers[0].move_pct == -3.0 and got.price == 99.0
    st.close()
