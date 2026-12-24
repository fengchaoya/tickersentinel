"""灵敏度页（/tune，web/pages/tune.py）：总表、建议与预览、回放对比（后台任务）、确认写入、撤销、预览模式不写。
全部离线：配置是测试配置的临时副本，行情是合成的（conftest.build_market），回放在后台线程里跑假数据源。"""

import asyncio
import re
import shutil
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from tickersentinel.config import load_settings  # noqa: E402
from tickersentinel.models import Alert, Trigger  # noqa: E402
from tickersentinel.scope.edit import settings_after  # noqa: E402
from tickersentinel.scope.tune import MemoPrices, ReplayAlert, ReplayDiff, compare_replay, propose_tune  # noqa: E402
from tickersentinel.sources.base import SourceError  # noqa: E402
from tickersentinel.storage import Storage  # noqa: E402
from tickersentinel.web.tune_data import build_rows, group_rows, rule_sources  # noqa: E402
from tickersentinel.web.tune_jobs import Busy, TuneJobs  # noqa: E402

from conftest import TARGET_DAY, TEST_CONFIG, FakePriceSource, build_market  # noqa: E402
from web_support import client, make_ctx, write_headers  # noqa: E402

SHOCK = {("MU", TARGET_DAY, 120): -0.06}  # 一分钟里跌 6%：急涨急跌和全天累计都会触发
QUIET = {"day": "9 12 15", "rapid": "5:10 15:10 30:10 60:10"}  # 改成这样，上面那一下就不推了


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """测试配置的副本（settings / assets / themes），数据库和备份都在 tmp 里。"""
    dst = tmp_path / "config"
    shutil.copytree(TEST_CONFIG.parent, dst)
    text = (dst / "settings.yaml").read_text(encoding="utf-8")
    text = text.replace("sqlite_path: data/tickersentinel.sqlite3", f"sqlite_path: {tmp_path / 'data' / 'db.sqlite3'}")
    (dst / "settings.yaml").write_text(text, encoding="utf-8")
    for var in ("TICKERSENTINEL_SETTINGS", "TICKERSENTINEL_ASSETS", "TICKERSENTINEL_THEMES"):
        monkeypatch.delenv(var, raising=False)
    return load_settings(dst / "settings.yaml", load_env=False), tmp_path


@pytest.fixture
def market(calendar):
    return build_market(calendar, n_prior=7, shocks=SHOCK)


def _now(m):
    return m.target.close + timedelta(hours=5)  # 当天盘后（美东 20:00）也结束了


def _alert(symbol, ts):
    t = Trigger(rule="rapid", direction=-1, move_pct=-3.0, window_minutes=30, z=-5.0)
    return Alert(symbol=symbol, ts=ts, price=100.0, prev_close=104.0, triggers=[t], window_minutes=30, move_pct=-3.0,
                 benchmark_move_pct=-1.0, beta=1.2, abnormal_move_pct=-1.8, volume_ratio=2.0, peers_move_pct={},
                 segment="regular", benchmark="SOXX")


async def _wait(c, job_id, limit=60.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < limit:
        r = await c.get(f"/api/tune/jobs/{job_id}")
        j = r.json()
        if j["status"] != "running":
            return j
        await asyncio.sleep(0.1)
    raise AssertionError("回放一分钟还没跑完")


# ───────── 总表 ─────────


def test_rows_cover_every_kind_with_sources_sigma_and_counts(cfg, market):
    s, _ = cfg
    st = Storage(":memory:")
    now = _now(market)
    st.record_alert(_alert("MU", now - timedelta(days=2)), "2026-10-07")
    st.record_alert(_alert("MU", now - timedelta(days=20)), "2026-09-19")
    rows = {r.code: r for r in build_rows(s, st, now, sigmas={"MU": 2.5})}
    kinds = {r.kind for r in rows.values()}
    assert {"holding", "night_basket", "night_member", "overnight"} <= kinds
    mu = rows["MU"]
    assert mu.counts == {7: 1, 30: 2} and rows["SNDK"].counts == {7: 0, 30: 0}
    assert mu.rapid == [(5, 1.5), (15, 2.5), (30, 3.0), (60, 3.0)] and mu.day == [5, 8, 12]
    assert mu.sources["day"] == "美股默认（assets.yaml defaults）"
    assert mu.mult(5) == pytest.approx(2.0) and mu.ref_mult["day"] == pytest.approx(1.0)  # 默认 5% 针对 σ=5%：1σ
    kioxia = rows["285A.T"]
    assert kioxia.kind == "overnight" and kioxia.sources["day"] == "主题 memory 的 overnight 本项"
    member = rows["000660.KS"]
    assert member.idio_only and member.target == "night:memory:XKRX" and member.single_pct == 3.0
    basket = rows["night:memory:XKRX"]
    assert basket.sources["rapid"] == "海外股票默认（assets.yaml defaults）"
    order = list(rows)
    assert order.index("000660.KS") == order.index("night:memory:XKRX") + 1  # 成分紧跟在篮子后面


def test_groups_keep_members_with_their_basket_and_mark_custom_thresholds(cfg):
    """总表一个类别一个框：篮子成分留在篮子那个框里；阈值写在自己那一项（含主题的 overnight）里的才算“自己设的”。"""
    s, _ = cfg
    rows = build_rows(s, None, datetime(2026, 12, 1, tzinfo=UTC))
    groups = group_rows(rows)
    assert [r for _, items in groups for r in items] == rows and len({name for name, _ in groups}) == len(groups)
    names = {r.code: name for name, items in groups for r in items}
    assert names["MU"] == "持仓" and names["000660.KS"] == names["night:memory:XKRX"] == "夜间篮子" and names["285A.T"] == "夜间信号"
    own = {r.code: r.own for r in rows}
    assert own["MU"] == "" and own["285A.T"] == "主题 memory 的 overnight 本项" and own["000660.KS"] == ""


def test_sources_follow_the_override_order(cfg):
    s, tmp = cfg
    assets = tmp / "config" / "assets.yaml"
    assets.write_text(assets.read_text(encoding="utf-8").replace(
        "    theme: memory                # config/themes/memory.yaml",
        "    theme: memory                # config/themes/memory.yaml\n    alert: {day_pct: [6, 9]}"), encoding="utf-8")
    s2 = load_settings(tmp / "config" / "settings.yaml", load_env=False)
    src = rule_sources(s2, "MU")
    assert src["day"] == "assets.yaml 本项" and src["rapid"] == "美股默认（assets.yaml defaults）"


async def test_page_lists_everything_and_the_table_partial_adds_sigma(cfg, market):
    s, _ = cfg
    ctx = make_ctx(s, prices=FakePriceSource(market), now=_now(market))
    async with client(ctx) as c:
        r = await c.get("/tune")
        assert r.status_code == 200
        assert 'href="/tune"' in r.text and "灵敏度" in r.text  # 导航里有
        assert "MU" in r.text and "夜间篮子" in r.text and "篮子成分" in r.text and "自己设的" in r.text and "tn-skel" in r.text
        r = await c.get("/partials/tune/table")
        assert r.status_code == 200 and "tn-skel" not in r.text and "σ" in r.text
        assert "%</td>" in r.text  # 日波动一列有数字（合成的 MU 日线）
        r = await c.get("/tune?code=000660.KS")  # 成分 → 调的是篮子
        assert r.status_code == 200 and 'data-code="night:memory:XKRX"' in r.text and "成分" in r.text
        r = await c.get("/tune?code=ZZZZ")
        assert r.status_code == 200 and "不在监控范围" in r.text


# ───────── 建议与预览 ─────────


async def test_side_list_marks_the_selected_asset(cfg, market):
    """选了一只：左边的列表标出选中的；篮子成分不单列，点成分调的是篮子。代码认不出时退回总表。"""
    s, _ = cfg
    async with client(make_ctx(s, prices=FakePriceSource(market), now=_now(market))) as c:
        for code, target in (("MU", "MU"), ("000660.KS", "night%3Amemory%3AXKRX")):
            html = (await c.get("/tune", params={"code": code})).text
            side = html[html.index('id="tn-side"'):html.index("</nav>", html.index('id="tn-side"'))]
            on = re.findall(r'<a href="/tune\?code=([^"]+)" class="on" aria-current="true">', side)
            assert [x.replace(":", "%3A") for x in on] == [target]
            assert 'href="/tune?code=000660.KS"' not in side and "285A.T" in side
        html = (await c.get("/tune", params={"code": "NOPE"})).text
        assert 'id="tn-side"' not in html and 'id="tn-table"' in html


async def test_plan_suggests_from_volatility_and_previews_given_numbers(cfg, market):
    s, _ = cfg
    ctx = make_ctx(s, prices=FakePriceSource(market), now=_now(market))
    async with client(ctx) as c:
        r = await c.get("/api/tune/plan", params={"code": "MU", "suggest": 1})
        assert r.status_code == 200, r.text
        p = r.json()
        assert p["sigma"] and p["basis"].startswith("按日波动") and p["target"] == "MU"
        r = await c.get("/api/tune/plan", params={"code": "MU", "day": "6 10 15", "rapid": "60:4"})
        p = r.json()
        assert "5 / 8 / 12" in p["html"] and '<td class="tn-new">6 / 10 / 15</td>' in p["html"] and "<i>60′</i>4<" in p["html"]
        assert p["new"]["rapid"] == "5:1.5 15:2.5 30:3 60:4"  # 只改写出来的窗口
        assert "assets.yaml 里 MU 那一项的 alert" in p["destination"] and p["can_write"]
        p = (await c.get("/api/tune/plan", params={"code": "MU", "rapid": "60:0"})).json()
        assert p["new"]["rapid"] == "5:1.5 15:2.5 30:3"  # 60:0 去掉这一档
        p = (await c.get("/api/tune/plan", params={"code": "MU"})).json()
        assert p["unchanged"] and not p["can_write"] and "不用改" in p["html"]  # 两项都空着 = 不改
        for bad in ({"day": "abc"}, {"day": "60:3"}, {"rapid": "3 4"}, {"day": "0 5"}):
            r = await c.get("/api/tune/plan", params={"code": "MU", **bad})
            assert r.status_code == 400 and r.json()["detail"]


async def test_english_plan_has_no_chinese_left(cfg, market):
    s, _ = cfg
    async with client(make_ctx(s, prices=FakePriceSource(market), now=_now(market))) as c:
        for code, where in (("MU", "alert of MU in"), ("night:memory:XKRX", "overnight_alert in"), ("285A.T", "entry 285A.T in")):
            p = (await c.get("/api/tune/plan", params={"code": code, "day": "7 11 17", "lang": "en"})).json()
            assert p["can_write"] and where in p["destination"]
            assert not re.search(r"[\u4e00-\u9fff]", p["destination"] + p["html"]), p
        html = (await c.get("/tune", params={"code": "000660.KS", "lang": "en"})).text
        assert "is part of “" in html


async def test_table_without_daily_bars_shows_dashes_not_a_loading_bar(cfg, market):
    s, _ = cfg

    class Broken(FakePriceSource):
        async def daily_bars(self, *a, **k):
            raise SourceError("断网")

    for prices in (None, Broken(market)):
        async with client(make_ctx(s, prices=prices, now=_now(market))) as c:
            r = await c.get("/partials/tune/table")
            assert r.status_code == 200 and "tn-alert" in r.text
            assert "tn-skel" not in r.text and "—" in r.text


async def test_plan_reports_the_current_thresholds_and_where_they_come_from(cfg, market):
    """别处改过标准后，页面照 now 更新“现在 …”那句和“恢复现在的”用的数：和页面第一次渲染的写法一样。"""
    s, _ = cfg
    async with client(make_ctx(s, prices=FakePriceSource(market), now=_now(market))) as c:
        html = (await c.get("/tune", params={"code": "MU"})).text
        p = (await c.get("/api/tune/plan", params={"code": "MU", "day": "7 11 17"})).json()
    assert p["now"]["day"].startswith("现在 ") and p["now"]["rapid"] != p["now"]["day"]
    for k in ("day", "rapid"):
        assert f'<p id="tn-{k}-h">{p["now"][k]}</p>' in html and f'data-current="{p["old"][k]}"' in html


def test_tune_js_follows_changes_made_elsewhere():
    from pathlib import Path

    import tickersentinel.web as web

    js = (Path(web.__file__).parent / "static" / "js" / "tune.js").read_text(encoding="utf-8")
    assert js.count("if (err.status === 409) changed();") == 2  # 撤销、写入被拒都重读现在的标准
    assert "if (syncNow(p)) return preview();" in js and 'addEventListener("tune:changed"' in js
    assert "htmx:beforeSwap" in js and "e.detail.shouldSwap = false" in js


async def test_plan_without_prices_explains_why_there_is_no_suggestion(cfg):
    s, _ = cfg
    async with client(make_ctx(s)) as c:
        r = await c.get("/api/tune/plan", params={"code": "MU", "suggest": 1})
        assert r.status_code == 400 and "没有日波动数据" in r.json()["detail"]
        r = await c.get("/tune?code=MU")
        assert "没有行情数据源" in r.text


# ───────── 写入与撤销 ─────────


async def test_apply_writes_hot_swaps_and_undo_restores(cfg):
    s, tmp = cfg
    assets = tmp / "config" / "assets.yaml"
    original = assets.read_text(encoding="utf-8")
    applied = []

    async def apply_scope(new):  # 代替 App.apply_scope
        applied.append(new)
        s.universe = new.universe
        return ["MU：全天 5/8/12% → 6/10/15%"]

    ctx = make_ctx(s)
    ctx.apply_scope = apply_scope
    async with client(ctx) as c:
        body = {"code": "MU", "day": "6 10 15", "rapid": ""}
        r = await c.post("/api/tune/apply", json=body)  # 没带 token
        assert r.status_code == 403 and assets.read_text(encoding="utf-8") == original
        r = await c.post("/api/tune/apply", headers=write_headers(ctx), json=body)
        assert r.status_code == 200, r.text
        res = r.json()
        assert res["ok"] and res["message"].startswith("已写入：调整 MU 的警报标准") and applied
        assert s.rules_for("MU").day_pct == [6.0, 10.0, 15.0]
        assert "alert: {day_pct: [6, 10, 15]" in assets.read_text(encoding="utf-8")
        r = await c.post("/api/tune/apply", headers=write_headers(ctx), json=body)
        assert r.json() == {"ok": False, "message": "阈值已经是这样了，没有改动。"}
        r = await c.get("/partials/tune/undo")
        assert "调整 MU 的警报标准" in r.text and 'data-tune="undo"' in r.text
        r = await c.post("/api/tune/undo", headers=write_headers(ctx), json={})
        assert r.status_code == 200 and r.json()["message"].startswith("已撤销")
        assert assets.read_text(encoding="utf-8") == original and s.rules_for("MU").day_pct == [5, 8, 12]
        assert "还没有" in (await c.get("/partials/tune/undo")).text


async def test_undo_is_refused_when_the_file_changed_afterwards(cfg):
    s, tmp = cfg
    ctx = make_ctx(s)  # 没有 apply_scope：只换 settings.universe
    async with client(ctx) as c:
        r = await c.post("/api/tune/apply", headers=write_headers(ctx), json={"code": "SNDK", "day": "6 9"})
        assert r.json()["ok"] and s.rules_for("SNDK").day_pct == [6.0, 9.0]
        assets = tmp / "config" / "assets.yaml"
        assets.write_text(assets.read_text(encoding="utf-8") + "\n# 手工加的一行\n", encoding="utf-8")
        r = await c.get("/partials/tune/undo")
        assert "又被改过" in r.text and "--force" in r.text and 'data-tune="undo"' not in r.text
        r = await c.post("/api/tune/undo", headers=write_headers(ctx), json={})
        assert r.status_code == 409 and "又被改过" in r.json()["detail"]
        assert "# 手工加的一行" in assets.read_text(encoding="utf-8")


async def test_undo_names_the_change_it_undoes(cfg):
    """frontother-2：撤销卡片带着那一条的编号；页面打开之后别处又改了一次（最近一次换了），按旧卡片撤销要 409、什么都不动。"""
    import re

    s, tmp = cfg
    assets = tmp / "config" / "assets.yaml"
    ctx = make_ctx(s)
    async with client(ctx) as c:
        assert (await c.post("/api/tune/apply", headers=write_headers(ctx), json={"code": "MU", "day": "6 10 15"})).json()["ok"]
        card = (await c.get("/partials/tune/undo")).text
        first = re.search(r'data-id="([^"]+)"', card).group(1)
        assert "调整 MU 的警报标准" in card
        # 卡片还开着，别处（终端、飞书、另一个标签页）又改了 SNDK
        assert (await c.post("/api/tune/apply", headers=write_headers(ctx), json={"code": "SNDK", "day": "6 9"})).json()["ok"]
        after = assets.read_text(encoding="utf-8")
        r = await c.post("/api/tune/undo", headers=write_headers(ctx), json={"expect": first})
        assert r.status_code == 409 and "SNDK" in r.json()["detail"]
        assert assets.read_text(encoding="utf-8") == after and s.rules_for("SNDK").day_pct == [6.0, 9.0]
        second = re.search(r'data-id="([^"]+)"', (await c.get("/partials/tune/undo")).text).group(1)
        assert second != first
        r = await c.post("/api/tune/undo", headers=write_headers(ctx), json={"expect": second})
        assert r.status_code == 200 and "SNDK" in r.json()["message"] and s.rules_for("MU").day_pct == [6.0, 10.0, 15.0]
    js = (Path(__file__).parents[1] / "src" / "tickersentinel" / "web" / "static" / "js" / "tune.js").read_text(encoding="utf-8")
    assert 'expect: b.getAttribute("data-id")' in js


async def test_preview_mode_never_writes(cfg):
    s, tmp = cfg
    assets = tmp / "config" / "assets.yaml"
    original = assets.read_text(encoding="utf-8")
    ctx = make_ctx(s, mode="preview")
    async with client(ctx) as c:
        r = await c.get("/tune?code=MU")
        assert "不写配置" in r.text
        r = await c.post("/api/tune/apply", headers=write_headers(ctx), json={"code": "MU", "day": "6 10 15"})
        assert r.status_code == 409 and "不写配置" in r.json()["detail"]
        p = (await c.get("/api/tune/plan", params={"code": "MU", "day": "6 10 15"})).json()
        assert not p["can_write"]
        r = await c.post("/api/tune/undo", headers=write_headers(ctx), json={})
        assert r.status_code == 409
    assert assets.read_text(encoding="utf-8") == original


# ───────── 回放对比 ─────────


async def test_compare_replay_lists_what_disappears(cfg, market, calendar):
    s, _ = cfg
    plan = await propose_tune(s, "MU", None, day=[7, 10, 15], rapid={5: 10, 15: 10, 30: 10, 60: 10}, replay_days=0)
    after = settings_after(s, plan.change)
    seen = []
    diff = await compare_replay(s, after, FakePriceSource(market), "MU", 2, calendar=calendar, now=_now(market),
                                progress=lambda f, t: seen.append(f))
    # 原来：那一下急跌（急涨急跌 + 全天 5%）；改后：急涨急跌不推了，全天要等跌到 7% 才推（晚 40 分钟，算“新推的”）
    assert [a.rules for a in diff.gone] == [["rapid", "day"]] and [a.rules for a in diff.new] == [["day"]]
    assert diff.kept == 0 and diff.new[0].ts > diff.gone[0].ts and "7 个点" in diff.new[0].text
    assert TARGET_DAY in diff.trading_days and dict((d, b) for d, b, _ in diff.per_day())[TARGET_DAY] == 1
    assert diff.per_rule() == [("急涨急跌", 1, 0), ("全天累计", 1, 1)]
    assert diff.before_msgs == diff.after_msgs == 1
    assert seen[0] == 0.0 and seen[-1] == 1.0 and seen == sorted(seen)


def test_diff_pairs_the_same_wave_when_only_the_time_moved():
    t = TARGET_DAY

    def ra(minute, direction=-1, rules=("rapid",)):
        from datetime import datetime

        from tickersentinel.timeutil import UTC

        return ReplayAlert(datetime(2026, 10, 9, 14, 0, tzinfo=UTC) + timedelta(minutes=minute), t, "", direction,
                           list(rules), f"第 {minute} 分钟")

    before = [ra(0), ra(100), ra(200, +1), ra(300)]
    after = [ra(0), ra(112), ra(205, -1), ra(400)]  # 100 → 112：同一波；200 涨 vs 205 跌：方向不同，不算
    d = ReplayDiff("MU", 2, [t], before, after)
    kept, shifted, gone, new = d.matched()
    assert kept == 1 and [(b.ts.minute, a.ts.minute) for b, a in shifted] == [(40, 52)]
    assert [x.text for x in gone] == ["第 200 分钟", "第 300 分钟"] and [x.text for x in new] == ["第 205 分钟", "第 400 分钟"]


async def test_memo_prices_fetches_each_request_once(market):
    calls = []

    class Counting(FakePriceSource):
        async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
            calls.append(tuple(symbols))
            return await super().intraday_bars(symbols, start, end, prepost=prepost)

    m = MemoPrices(Counting(market))
    a = await m.intraday_bars(["MU"], market.sessions[0].open)
    a["X"] = None  # 调用方改了返回的字典
    b = await m.intraday_bars(["MU"], market.sessions[0].open)
    assert len(calls) == 1 and "X" not in b


async def test_replay_job_runs_in_the_background_and_reports_the_diff(cfg, market):
    s, _ = cfg
    ctx = make_ctx(s, prices=FakePriceSource(market), now=_now(market))
    ctx.replay_prices = lambda: FakePriceSource(market)
    async with client(ctx) as c:
        r = await c.post("/api/tune/replay", headers=write_headers(ctx), json={"code": "MU", "days": 2})
        assert r.status_code == 400 and "没有改动" in r.json()["detail"]
        r = await c.post("/api/tune/replay", headers=write_headers(ctx), json={"code": "MU", "days": 2, **QUIET})
        assert r.status_code == 200, r.text
        j = await _wait(c, r.json()["id"])
        assert j["status"] == "done" and j["progress"] == 1.0, j
        assert "改后不再推的" in j["html"] and "按规则" in j["html"] and "按天" in j["html"]
        assert (await c.get("/api/tune/jobs/999")).status_code == 404
        # frontother-4（报告附录 B）：结果写明是按哪组数字回放的，写法和预览的“改后”一样，页面据此判断过没过期
        p = (await c.get("/api/tune/plan", params={"code": "MU", **QUIET})).json()
        assert j["new"] == {"day": p["new"]["day"], "rapid": p["new"]["rapid"]}
        assert f'data-day="{p["new"]["day"]}"' in j["html"] and f'data-rapid="{p["new"]["rapid"]}"' in j["html"]
        assert f"全天 {p['new']['day']}；急涨急跌 {p['new']['rapid']}" in j["html"]


def test_tune_js_marks_an_outdated_replay():
    """tune.js：输入一改（schedule）、新预览回来（preview）、回放结果到了，都核对结果是不是这组数字的；
    别的资产的回放在跑（409）时不接着显示它的结果。没有浏览器测试，这里核对关键的几处写法。"""
    import tickersentinel.web as web

    js = (Path(web.__file__).parent / "static" / "js" / "tune.js").read_text(encoding="utf-8")
    sched = js[js.index("function schedule()"):js.index('dayIn.addEventListener("input"')]
    assert "markReplay(null)" in sched
    prev = js[js.index("function preview()"):js.index("function markReplay")]
    assert "markReplay(null)" in prev and "markReplay(p)" in prev
    assert "markReplay(lastPlan)" in js and "err.data.job.code === code" in js and "dataset.ready" not in js


class Blocking(FakePriceSource):
    """取分钟线时卡住，直到放行（测“同一时间只跑一个”和超时）。"""

    def __init__(self, market, gate: threading.Event):
        super().__init__(market)
        self.gate = gate

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        await asyncio.to_thread(self.gate.wait, 10)
        return await super().intraday_bars(symbols, start, end, prepost=prepost)


async def test_only_one_replay_at_a_time_and_a_timeout(cfg, market):
    s, _ = cfg
    plan = await propose_tune(s, "MU", None, day=[7, 10], replay_days=0)
    gate = threading.Event()
    jobs = TuneJobs(timeout=0.5)
    job = jobs.start(s, plan, 2, lambda: Blocking(market, gate), now=_now(market))
    with pytest.raises(Busy):
        jobs.start(s, plan, 2, lambda: FakePriceSource(market), now=_now(market))
    t0 = time.monotonic()
    while job.status == "running" and time.monotonic() - t0 < 10:
        await asyncio.sleep(0.05)
    gate.set()
    assert job.status == "error" and "超过" in job.error
    job2 = jobs.start(s, plan, 2, lambda: FakePriceSource(market), now=_now(market))  # 前一个结束了就能再开
    t0 = time.monotonic()
    while job2.status == "running" and time.monotonic() - t0 < 30:
        await asyncio.sleep(0.05)
    assert job2.status == "done" and job2.result is not None


async def test_busy_replay_returns_409_with_the_running_job(cfg, market):
    s, _ = cfg
    gate = threading.Event()
    ctx = make_ctx(s, prices=FakePriceSource(market), now=_now(market))
    ctx.replay_prices = lambda: Blocking(market, gate)
    try:
        async with client(ctx) as c:
            r1 = await c.post("/api/tune/replay", headers=write_headers(ctx), json={"code": "MU", "days": 2, **QUIET})
            r2 = await c.post("/api/tune/replay", headers=write_headers(ctx), json={"code": "SNDK", "days": 2, "day": "9"})
            assert r2.status_code == 409 and r2.json()["job"]["id"] == r1.json()["id"]
            gate.set()
            assert (await _wait(c, r1.json()["id"]))["status"] == "done"
    finally:
        gate.set()


async def test_undo_refuses_a_change_recorded_for_another_config(cfg, tmp_path):
    """tsen sandbox 把主目录的 data/scope_history 拷进 worktree：记录里的路径指着主目录，撤销不能照着去改那边的文件。"""
    import json

    from tickersentinel.scope.edit import ScopeEditError, ScopeEditor

    s, tmp = cfg
    elsewhere = tmp_path / "main" / "config.local" / "assets.yaml"
    elsewhere.parent.mkdir(parents=True)
    elsewhere.write_text("assets: []\n", encoding="utf-8")
    editor = ScopeEditor(s)
    entry = editor.history_dir / "20261107-163049-add-LITE"
    entry.mkdir(parents=True)
    (entry / "0-assets.yaml").write_text("# 备份\n", encoding="utf-8")
    from tickersentinel.scope.edit import _digest

    (entry / "manifest.json").write_text(json.dumps({
        "action": "add", "symbol": "LITE", "summary": "新增持仓 LITE", "at": "2026-11-07T16:30:49+00:00",
        "backups": {str(elsewhere): "0-assets.yaml"}, "created": [], "written": {str(elsewhere): _digest(elsewhere)}}),
        encoding="utf-8")
    with pytest.raises(ScopeEditError, match="不是现在这份配置的文件"):
        editor.undo(force=True)
    assert elsewhere.read_text(encoding="utf-8") == "assets: []\n"
    ctx = make_ctx(s)
    async with client(ctx) as c:
        r = await c.get("/partials/tune/undo")
        assert "不是现在这份配置的文件" in r.text and 'data-tune="undo"' not in r.text
        r = await c.post("/api/tune/undo", headers=write_headers(ctx), json={})
        assert r.status_code == 409
    assert elsewhere.read_text(encoding="utf-8") == "assets: []\n"


async def test_apply_refuses_when_replanned_numbers_differ_from_the_confirmed_preview(cfg):
    """网页确认框显示的是某一次预览；提交时带上它的“改后”（expect），服务器重新算出来的不一样就不写（409）。"""
    s, tmp = cfg
    assets = tmp / "config" / "assets.yaml"
    original = assets.read_text(encoding="utf-8")
    ctx = make_ctx(s)
    async with client(ctx) as c:
        shown = (await c.get("/api/tune/plan", params={"code": "MU", "day": "6 9 13", "rapid": ""})).json()["new"]
        body = {"code": "MU", "day": "6 9 1", "rapid": "", "expect": {"day": shown["day"], "rapid": shown["rapid"]}}
        r = await c.post("/api/tune/apply", headers=write_headers(ctx), json=body)  # 框里删了一位，确认框还是 6 9 13
        assert r.status_code == 409 and "预览之后标准变了" in r.json()["detail"]
        assert assets.read_text(encoding="utf-8") == original and s.rules_for("MU").day_pct == [5, 8, 12]
        body["day"] = "6 9 13"
        r = await c.post("/api/tune/apply", headers=write_headers(ctx), json=body)
        assert r.status_code == 200 and r.json()["ok"] and s.rules_for("MU").day_pct == [6.0, 9.0, 13.0]


async def test_standalone_web_rereads_config_changed_elsewhere(cfg):
    """webcore-1：单独运行的 tsen web 没有检测任务替它重读配置。别处（tsen scope tune、飞书 /scope）把 MU 改成 6/9/13 之后，
    灵敏度页要显示 6/9/13；填回 5 8 12 能写进去，改别的项时“改动”里不把别处那次算进来。"""
    from tickersentinel.app import App

    s, tmp = cfg
    s.notify.provider = "console"
    s.events.macro.enabled = False
    s.sources.news.google_news_rss.enabled = False
    s.sources.filings.sec_edgar.enabled = False
    app = App(s, dry_run=True)
    ctx = app.web_context("standalone")
    assert ctx.refresh_scope is not None and ctx.refresh_scope.keywords == {"notify": False}  # 推送留给 tsen run
    assert app.web_context("embedded").refresh_scope.keywords == {"notify": True}
    other = load_settings(tmp / "config" / "settings.yaml", load_env=False)  # 另一个进程里的同一份配置
    octx = make_ctx(other)
    async with client(octx) as c:
        r = await c.post("/api/tune/apply", headers=write_headers(octx), json={"code": "MU", "day": "6 9 13"})
        assert r.json()["ok"]
    async with client(ctx) as c:
        page = (await c.get("/tune?code=MU")).text
        assert 'data-current="6 9 13"' in page
        p = (await c.get("/api/tune/plan", params={"code": "MU", "day": "5 8 12"})).json()
        assert p["old"]["day"] == "6 9 13" and not p["unchanged"]
        body = {"code": "MU", "day": "5 8 12", "expect": {"day": p["new"]["day"], "rapid": p["new"]["rapid"]}}
        r = await c.post("/api/tune/apply", headers=write_headers(ctx), json=body)
        assert r.status_code == 200 and r.json()["ok"], r.text
    assert s.rules_for("MU").day_pct == [5, 8, 12]
    assert load_settings(tmp / "config" / "settings.yaml", load_env=False).rules_for("MU").day_pct == [5, 8, 12]
    await app.aclose()


def test_tune_js_posts_the_previewed_numbers():
    """tune.js：确认写入提交的是那份预览用的数字（不是点击那一刻的输入框），输入一变就作废预览、按钮不能点；
    建议值只在输入框还是现在的标准时自动填（不覆盖读者写的）。没有浏览器测试，这里核对关键的几处写法。"""
    from pathlib import Path

    import tickersentinel.web as web

    js = (Path(web.__file__).parent / "static" / "js" / "tune.js").read_text(encoding="utf-8")
    apply = js[js.index('applyBtn.addEventListener("click"'):]
    assert "plan.sent.day" in apply and "expect:" in apply and "inputs()" not in apply.split("});\n")[0]
    sched = js[js.index("function schedule()"):js.index('dayIn.addEventListener("input"')]
    assert "applyBtn.disabled = true" in sched and "lastPlan = null" in sched and "++seq" in sched
    assert "fill && !p.unchanged && untouched()" in js


async def test_threshold_only_change_does_not_refresh_the_event_calendar(cfg, monkeypatch):
    """网页 /tune 写入 / 撤销 → App.apply_scope：只改了阈值，事件收集范围没变，不刷新事件日历（也就不同步飞书日历）；
    范围变了（加了同业）才刷新。"""
    from tickersentinel.app import App

    s, _ = cfg
    s.notify.provider = "console"
    s.events.macro.enabled = False
    s.sources.news.google_news_rss.enabled = False
    s.sources.filings.sec_edgar.enabled = False
    app = App(s, dry_run=True)
    app.dry_run = False  # 只为了走到刷新那一步；refresh_events 换成计数
    refreshed = []

    async def refresh(now=None):
        refreshed.append(now)

    app.refresh_events = refresh
    ctx = make_ctx(s)
    ctx.apply_scope = app.apply_scope
    async with client(ctx) as c:
        r = await c.post("/api/tune/apply", headers=write_headers(ctx), json={"code": "MU", "day": "6 10 15"})
        assert r.json()["ok"] and s.rules_for("MU").day_pct == [6.0, 10.0, 15.0]
        r = await c.post("/api/tune/undo", headers=write_headers(ctx), json={})
        assert r.status_code == 200 and s.rules_for("MU").day_pct == [5, 8, 12]
    await asyncio.sleep(0)
    assert refreshed == []
    new = s.model_copy(deep=True)
    th = new.universe.themes[new.universe.watchlist[0].themes[0]]
    th.peers = {**dict(th.peers), "INTC": "英特尔"}
    await app.apply_scope(new)
    await asyncio.sleep(0)
    assert len(refreshed) == 1 and "INTC" in s.universe.event_symbols
    # 单独运行的 tsen web 重读到别处改的范围（maybe_reload_scope(notify=False)）：不刷新事件日历，交给正在跑的 tsen run，
    # 免得两个进程各请求一遍所有事件来源、出错各推一次（第五轮复查 web-1）
    newer = s.model_copy(deep=True)
    th = newer.universe.themes[newer.universe.watchlist[0].themes[0]]
    th.peers = {**dict(th.peers), "TXN": "德州仪器"}
    await app.apply_scope(newer, refresh_events=False)
    await asyncio.sleep(0)
    assert len(refreshed) == 1 and "TXN" in s.universe.event_symbols
    seen = []

    async def fake_apply(new, *, refresh_events=True):
        seen.append(refresh_events)
        return []

    app.apply_scope = fake_apply
    changed = s.model_copy(deep=True)
    th = changed.universe.themes[changed.universe.watchlist[0].themes[0]]
    th.peers = {**dict(th.peers), "ADI": "亚德诺"}
    import tickersentinel.config as config_mod
    monkeypatch.setattr(config_mod, "load_settings", lambda *a, **k: changed.model_copy(deep=True))
    for notify in (False, True):
        app._scope_sig = None  # 让它以为文件变了
        await app.maybe_reload_scope(notify=notify)
    assert seen == [False, True]
    await app.aclose()


class _GappyDaily:
    """日线源：第一次漏掉 000660.KS（不记进 failed），之后恢复；每次先让出事件循环，好让并发的请求真正重叠。"""

    def __init__(self, gap: bool = True):
        self.gap = gap
        self.calls: list[tuple[str, ...]] = []

    async def daily_bars(self, symbols, lookback_days):
        self.calls.append(tuple(symbols))
        await asyncio.sleep(0.01)
        skip = {"000660.KS"} if self.gap and len(self.calls) == 1 else set()
        return {s: f"bars:{s}" for s in symbols if s not in skip}


async def test_daily_cache_retries_missed_symbol_soon():
    """webcore-3：这一次没返回、又没记进 failed 的代码只记 MISS_TTL 秒，不是半小时：数据源恢复后很快就能取到。"""
    from tickersentinel.web.pages.tune import DailyCache

    inner = _GappyDaily()
    cache = DailyCache(inner)

    def age(seconds):  # 把缓存里的记录往前挪（不改 time.monotonic：事件循环也用它）
        cache._data = {k: (t - seconds, lb, v) for k, (t, lb, v) in cache._data.items()}

    assert set(await cache.daily_bars(["MU", "000660.KS"], 70)) == {"MU"}
    age(5)  # MISS_TTL 之内：不再联网
    assert set(await cache.daily_bars(["MU", "000660.KS"], 70)) == {"MU"}
    assert len(inner.calls) == 1
    age(DailyCache.MISS_TTL)
    assert set(await cache.daily_bars(["MU", "000660.KS"], 70)) == {"MU", "000660.KS"}
    assert inner.calls[1] == ("000660.KS",)  # 取到过的 MU 仍在半小时的缓存里


async def test_daily_cache_coalesces_concurrent_requests():
    """webcore-3：同时到达的两次请求（总表 + 按日波动建议）只联网一次，后到的用前一次的结果。"""
    from tickersentinel.web.pages.tune import DailyCache

    inner = _GappyDaily(gap=False)
    cache = DailyCache(inner)
    a, b = await asyncio.gather(cache.daily_bars(["MU", "SNDK"], 70), cache.daily_bars(["MU"], 70))
    assert set(a) == {"MU", "SNDK"} and set(b) == {"MU"}
    assert len(inner.calls) == 1
