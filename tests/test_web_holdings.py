"""持仓页的接口（/api/holdings，web/pages/holdings.py + web/holdings_data.py）：列表与示例标记、查代码、出方案的后台任务
（找联动 / 直接添加）、勾掉加回、确认写入（嵌入热更新 / 单独运行只写文件）、删除、撤销、预览模式与 token、冲突、一次一个、方案过期。
全部离线：配置是测试配置的临时副本，Yahoo 和行情是假的（test_scope 的 synthetic_daily / yahoo 夹具）。"""

import asyncio
import json
import re
import shutil
import threading
import time
from pathlib import Path

import pytest
import yaml

pytest.importorskip("fastapi")

from tickersentinel.config import load_settings  # noqa: E402
from tickersentinel.scope import discover  # noqa: E402
from tickersentinel.scope import edit as scope_edit  # noqa: E402
from tickersentinel.sources.base import SourceError  # noqa: E402
from tickersentinel.web import holdings_data as hd  # noqa: E402

from conftest import TEST_CONFIG  # noqa: E402
from test_scope import LLM_JSON, FakePrices, synthetic_daily  # noqa: E402
from test_scope import yahoo  # noqa: E402,F401  假的 Yahoo（夹具；测试里用 usefixtures 引用）
from web_support import client, make_ctx, write_headers  # noqa: E402


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """测试配置的副本（settings / assets / themes），数据库、备份、候选文件都在 tmp 里。"""
    dst = tmp_path / "config"
    shutil.copytree(TEST_CONFIG.parent, dst)
    text = (dst / "settings.yaml").read_text(encoding="utf-8")
    text = text.replace("sqlite_path: data/tickersentinel.sqlite3", f"sqlite_path: {tmp_path / 'data' / 'db.sqlite3'}")
    (dst / "settings.yaml").write_text(text, encoding="utf-8")
    for var in ("TICKERSENTINEL_SETTINGS", "TICKERSENTINEL_ASSETS", "TICKERSENTINEL_THEMES"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(hd, "example_config_dir", lambda: None)
    return load_settings(dst / "settings.yaml", load_env=False), tmp_path


def _ctx(settings, mode="standalone", prices_factory=None):
    daily = synthetic_daily()
    ctx = make_ctx(settings, prices=FakePrices(daily), mode=mode)
    ctx.replay_prices = prices_factory or (lambda: FakePrices(daily))
    return ctx


def _candidates(tmp):
    """Claude Code 准备的候选（data/scope_candidates/NEWCO.json）：propose 自动读，不调用大模型。"""
    d = tmp / "data" / "scope_candidates"
    d.mkdir(parents=True, exist_ok=True)
    (d / "NEWCO.json").write_text(json.dumps(LLM_JSON, ensure_ascii=False), encoding="utf-8")


async def _wait(c, job_id, limit=60.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < limit:
        r = await c.get(f"/api/holdings/jobs/{job_id}")
        assert r.status_code == 200, r.text
        j = r.json()
        if j["state"] != "running":
            return j
        await asyncio.sleep(0.05)
    raise AssertionError("一分钟还没出方案")


async def _plan(c, ctx, body):
    r = await c.post("/api/holdings/plan", headers=write_headers(ctx), json=body)
    assert r.status_code == 200, r.text
    return await _wait(c, r.json()["job"])


# ───────── 列表 ─────────


async def test_list_has_holdings_watch_themes_and_example_flags(cfg, tmp_path, monkeypatch):
    s, tmp = cfg
    # 示例配置：MU 那一项和现在的一字不差（示例），SNDK 改了名字（不是示例）
    items = yaml.safe_load((tmp / "config" / "assets.yaml").read_text(encoding="utf-8"))["assets"]
    ex = tmp_path / "example"
    ex.mkdir()
    sndk = {**next(i for i in items if i["symbol"] == "SNDK"), "name": "别的名字"}
    mu = next(i for i in items if i["symbol"] == "MU")
    (ex / "assets.yaml").write_text(yaml.safe_dump({"assets": [mu, sndk]}, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(hd, "example_config_dir", lambda: ex)
    ctx = _ctx(s)
    async with client(ctx) as c:
        r = await c.get("/api/holdings")
        assert r.status_code == 200, r.text
        d = r.json()
    assert d["mode"] == "standalone" and d["readonly"] is False and d["last_change"] is None and d["empty_note"] is None
    rows = {h["symbol"]: h for h in d["holdings"]}
    assert list(rows) == ["MU", "SNDK", "SKHY"]
    mu = rows["MU"]
    assert mu["example"] is True and rows["SNDK"]["example"] is False
    assert mu["class"] == "us_equity" and mu["class_label"] == "美股" and mu["themes"][0]["key"] == "memory"
    assert mu["benchmark_symbol"] and mu["benchmark"] and len(mu["peers"]) <= hd.PEERS_SHOWN and mu["peers_full"]
    assert mu["alert_summary"].startswith("急涨急跌 5分钟 1.5%") and "全天 5/8/12%" in mu["alert_summary"]
    assert mu["alert"]["day_pct"] == [5, 8, 12] and mu["queries"]["en"]
    assert {x["symbol"] for x in mu["overnight"]} >= {"285A.T"}
    assert rows["SKHY"]["underlying"] == "000660.KS"
    watch = {w["symbol"]: w for w in d["watch"]}
    kx = watch["285A.T"]
    assert kx["origin"] == "theme" and kx["removable"] is False and "memory" in json.dumps(kx["themes"])
    assert "来自主题" in kx["why_not"]
    assert not any(w.startswith("night:") for w in watch)  # 篮子伪代码不列
    themes = {t["key"]: t for t in d["themes"]}
    assert themes["memory"]["active"] and set(themes["memory"]["members"]) == {"MU", "SNDK", "SKHY"}
    assert d["themes"][-1]["key"] == "default"
    async with client(ctx) as c:  # 英文界面
        d = (await c.get("/api/holdings", headers={"Cookie": "tsen_lang=en"})).json()
    assert d["holdings"][0]["alert_summary"].startswith("Sharp move 5-min 1.5%")


async def test_page_skeleton_and_nav(cfg):
    s, _ = cfg
    async with client(_ctx(s)) as c:
        r = await c.get("/holdings")
        assert r.status_code == 200 and 'id="holdings-root"' in r.text and 'href="/holdings"' in r.text
        nav = r.text
        assert nav.index('href="/macro"') < nav.index('href="/holdings"') < nav.index('href="/tune"')


WEB_DIR = Path(hd.__file__).resolve().parent


def _ids_used_by(script: str) -> set[str]:
    text = (WEB_DIR / "static/js" / script).read_text(encoding="utf-8")
    return set(re.findall(r"(?:getElementById|byId)\(\"([\w-]+)\"\)", text))


async def test_page_loads_the_script_and_has_its_dom_hooks(cfg):
    """页面骨架：holdings.css / holdings.js 带版本号、排在 app.js 之后；脚本用 getElementById 取的节点都在页面上；
    添加面板和“＋ 添加持仓”按钮默认藏着（脚本读完数据再决定）；预览模式 data-readonly="1"。"""
    s, _ = cfg
    async with client(_ctx(s)) as c:
        html = (await c.get("/holdings")).text
    assert "/static/css/holdings.css?v=" in html and "/static/js/holdings.js?v=" in html
    assert html.find("/static/js/app.js?v=") < html.find("/static/js/holdings.js?v=")
    for el_id in _ids_used_by("holdings.js"):
        assert f'id="{el_id}"' in html, el_id
    assert re.search(r'id="hd-add"[^>]*\bhidden\b', html) and re.search(r'id="hd-add-open"[^>]*\bhidden\b', html)
    assert re.search(r'id="holdings-root"[^>]*data-readonly="0"[^>]*data-own-errors', html, re.S)
    assert 'data-can-lookup="1"' in html
    async with client(_ctx(s, mode="preview")) as c:
        html = (await c.get("/holdings")).text
    assert re.search(r'id="holdings-root"[^>]*data-readonly="1"', html)


def test_script_talks_only_to_the_holdings_api_through_tsen_fetch():
    """脚本和接口的约定：用到的接口都在；写请求走 tsen.fetch（自动带 token），没有裸 fetch；调阈值链到 /tune?code=。
    CSS 只用 app.css 的颜色变量。"""
    js = (WEB_DIR / "static/js/holdings.js").read_text(encoding="utf-8")
    for url in ('"/api/holdings"', '"/api/holdings/lookup?symbol="', '"/api/holdings/plan"', '"/api/holdings/jobs/"',
                '"/api/holdings/plan/"', '"/toggle"', '"/api/holdings/apply"', '"/api/holdings/remove/plan"',
                '"/api/holdings/remove"', '"/api/holdings/undo"', '"/tune?code="'):
        assert url in js, url
    assert "T.fetch(" in js and not re.search(r"(?<![\w.])fetch\(", js)
    css = (WEB_DIR / "static/css/holdings.css").read_text(encoding="utf-8")
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(", css)


async def test_payload_has_the_fields_the_script_reads(cfg):
    """holdings.js 读的字段都在 /api/holdings 里（改接口时别把页面弄空）。"""
    s, _ = cfg
    async with client(_ctx(s)) as c:
        d = (await c.get("/api/holdings")).json()
    assert {"readonly", "after_write", "holdings", "watch", "themes", "last_change", "empty_note", "replay_days"} <= set(d)
    row = d["holdings"][0]
    assert {"symbol", "display", "name", "class", "class_label", "themes", "benchmark", "benchmark_members", "peers",
            "peers_more", "peers_full", "overnight", "queries", "sector_queries", "alert_summary", "adr", "underlying",
            "example", "monitor"} <= set(row)
    assert {"key", "name", "default"} <= set(row["themes"][0])
    w = d["watch"][0]
    assert {"symbol", "display", "label", "class_label", "exchange", "origin", "themes", "related_to", "basket",
            "underlying", "alert_summary", "example", "removable", "why_not"} <= set(w)
    assert {"key", "name", "default", "members"} <= set(d["themes"][0])


# ───────── 查代码 ─────────


@pytest.mark.usefixtures("yahoo")
async def test_lookup_results(cfg, monkeypatch):
    s, _ = cfg
    async with client(_ctx(s)) as c:
        d = (await c.get("/api/holdings/lookup", params={"symbol": " newco "})).json()
        assert d["symbol"] == "NEWCO" and d["found"] and d["supported"] and d["can_add"] and d["already"] is None
        assert d["name"] == "NewCo Holdings Inc." and d["class"] == "us_equity"
        d = (await c.get("/api/holdings/lookup", params={"symbol": "NOPE"})).json()
        assert not d["found"] and not d["can_add"] and "查不到 NOPE" in d["reason"]
        d = (await c.get("/api/holdings/lookup", params={"symbol": "ASML.AS"})).json()
        assert not d["supported"] and "交易所" in d["reason"]
        d = (await c.get("/api/holdings/lookup", params={"symbol": "KRW=X"})).json()
        assert not d["supported"] and "汇率" in d["reason"]
        names = {"NEWCO": "NewCo Holdings Inc.", "MU": "Micron"}
        monkeypatch.setattr(discover, "yahoo_names", lambda syms, timeout=15.0: _names(names, syms))
        d = (await c.get("/api/holdings/lookup", params={"symbol": "MU"})).json()
        assert d["already"] == "holding" and not d["can_add"] and "已经是持仓" in d["reason"]
        assert (await c.get("/api/holdings/lookup", params={"symbol": ""})).status_code == 400

        async def broken(symbols, timeout=15.0):
            raise SourceError("[yahoo] HTTP 500")

        monkeypatch.setattr(discover, "yahoo_names", broken)
        r = await c.get("/api/holdings/lookup", params={"symbol": "NEWCO"})
        assert r.status_code == 502 and "HTTP 500" in r.json()["detail"]


async def _names(names, symbols):
    from tickersentinel.sources.peer_candidates import Profile

    return {x: Profile(x, names[x], quote_type="EQUITY") for x in symbols if x in names}


# ───────── 找联动：出方案 → 勾掉加回 → 写入（嵌入模式热更新） ─────────


@pytest.mark.usefixtures("yahoo")
async def test_linked_plan_toggle_and_apply_embedded(cfg):
    s, tmp = cfg
    _candidates(tmp)
    ctx = _ctx(s, mode="embedded")
    applied = []

    async def apply_scope(new):
        applied.append(new)
        ctx.settings.universe = new.universe
        return ["开始盯盘：NEWCO"]

    ctx.apply_scope = apply_scope
    async with client(ctx) as c:
        j = await _plan(c, ctx, {"symbol": "newco", "mode": "linked"})
        assert j["state"] == "done", j
        p = j["result"]
        assert p["symbol"] == "NEWCO" and p["mode"] == "linked" and p["theme"]["new"] and p["theme"]["key"] == "widgets"
        assert p["theme"]["file"] == "themes/widgets.yaml"
        assert p["benchmark"]["symbol"] == "basket" and set(p["benchmark"]["members"]) == {"PEER1", "PEER2", "PEER3"}
        assert [x["symbol"] for x in p["overnight"] if x["chosen"]] == ["FOREIGN.KS"]
        assert {x["symbol"] for x in p["catalysts"]} == {"MSFT", "BIGCUST"}
        assert "NOISE" in {x["symbol"] for x in p["rejected"]}
        assert p["replay"] is not None and p["replay"]["days"] == 5 and p["replay"]["text"], p["replay"]
        assert {c_["file"] for c_ in p["changes"]} == {"assets.yaml", "themes/widgets.yaml"}
        assert any("小部件" in e for e in p["effects"]) and p["expect"] and p["can_write"]
        assert p["alert"]["text"] and "html" in p and p["expires_in"] > 0
        pid = p["id"]
        # 勾掉一只：篮子还有两只；再勾掉一只：篮子凑不齐，退回 ETF
        r = await c.post(f"/api/holdings/plan/{pid}/toggle", headers=write_headers(ctx), json={"symbol": "PEER1", "chosen": False})
        assert r.status_code == 200, r.text
        p = r.json()
        assert p["benchmark"]["symbol"] == "basket" and set(p["benchmark"]["members"]) == {"PEER2", "PEER3"}
        assert not next(x for x in p["peers"] if x["symbol"] == "PEER1")["chosen"] and p["toggled"]
        p = (await c.post(f"/api/holdings/plan/{pid}/toggle", headers=write_headers(ctx),
                          json={"symbol": "PEER2", "chosen": False})).json()
        assert p["benchmark"]["symbol"] != "basket" and p["replay"]["stale"]
        p = (await c.post(f"/api/holdings/plan/{pid}/toggle", headers=write_headers(ctx),
                          json={"symbol": "NOISE", "chosen": True})).json()  # 没选上的加回来
        assert next(x for x in p["peers"] if x["symbol"] == "NOISE")["chosen"]
        r = await c.post(f"/api/holdings/plan/{pid}/toggle", headers=write_headers(ctx), json={"symbol": "ZZZ", "chosen": False})
        assert r.status_code == 400
        # 确认写入
        r = await c.post("/api/holdings/apply", headers=write_headers(ctx), json={"id": pid, "expect": p["expect"]})
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["ok"] and out["changes"] == ["开始盯盘：NEWCO"] and out["note"] == "已经生效，不用重启。"
        assert out["last_change"]["can_undo"] and "NEWCO" in out["last_change"]["summary"]
        assert len(applied) == 1 and "NEWCO" in applied[0].universe.symbols
        theme = (tmp / "config" / "themes" / "widgets.yaml").read_text(encoding="utf-8")
        assert "PEER1" not in theme and "NOISE" in theme and "basket" not in theme.split("benchmark:")[1].split("\n")[0]
        assert "symbol: NEWCO" in (tmp / "config" / "assets.yaml").read_text(encoding="utf-8")
        # 用过的方案不能再写
        r = await c.post("/api/holdings/apply", headers=write_headers(ctx), json={"id": pid})
        assert r.status_code == 404


# ───────── 直接添加：不找联动、不回放；单独运行只写文件 ─────────


@pytest.mark.usefixtures("yahoo")
async def test_simple_plan_skips_linkage_and_replay_and_standalone_only_writes_files(cfg, monkeypatch):
    s, tmp = cfg

    async def no(*a, **k):
        raise AssertionError("直接添加不该找联动 / 回放")

    monkeypatch.setattr(discover, "propose", no)
    monkeypatch.setattr(scope_edit, "replay_preview", no)
    ctx = _ctx(s)
    async with client(ctx) as c:
        j = await _plan(c, ctx, {"symbol": "NEWCO", "mode": "simple"})
        assert j["state"] == "done", j
        p = j["result"]
        assert p["mode"] == "simple" and p["theme"]["key"] == "default" and not p["theme"]["new"]
        assert p["replay"] is None and p["peers"] == [] and p["overnight"] == []
        assert p["sigma"] and p["alert"]["sigma"] == p["sigma"]  # 取到日线：按自己的日波动换算
        assert [c_["file"] for c_ in p["changes"]] == ["assets.yaml"]
        assert any("直接添加" in n for n in p["notes"])
        r = await c.post("/api/holdings/apply", headers=write_headers(ctx), json={"id": p["id"], "expect": p["expect"]})
        assert r.status_code == 200, r.text
        out = r.json()
        assert "tsen run 没在运行" in out["note"] and "NEWCO" in ctx.settings.universe.symbols
    assert not (tmp / "config" / "themes" / "default.yaml").exists()
    text = (tmp / "config" / "assets.yaml").read_text(encoding="utf-8")
    assert "symbol: NEWCO" in text and "theme:" not in text.split("symbol: NEWCO")[1].split("- symbol")[0]


@pytest.mark.usefixtures("yahoo")
async def test_new_listing_is_flagged_at_lookup_and_both_modes_give_a_writable_plan(cfg, monkeypatch):
    """刚上市的股票（2026-12-19 作者加 ANT 时遇到）：查代码时就说明；“直接添加”和“找联动”都能走到写入。"""
    from datetime import timedelta

    from tickersentinel.sources.peer_candidates import Profile
    from tickersentinel.timeutil import utcnow

    s, _ = cfg
    listed = utcnow().date() - timedelta(days=30)

    async def names(symbols, timeout=15.0):
        return {x: Profile(x, "NewCo, PBC", quote_type="EQUITY", first_trade=listed) for x in symbols}

    monkeypatch.setattr(discover, "yahoo_names", names)
    daily = synthetic_daily()
    daily["NEWCO"] = daily["NEWCO"].tail(21)
    ctx = _ctx(s, prices_factory=lambda: FakePrices(daily))
    async with client(ctx) as c:
        d = (await c.get("/api/holdings/lookup", params={"symbol": "NEWCO"})).json()
        assert d["can_add"] and d["reason"] is None
        new = d["new_listing"]
        assert new["first_trade"] == listed.isoformat() and 15 <= new["days"] <= 23 and new["ready"] in new["text"]
        assert (await c.get("/api/holdings/lookup", params={"symbol": "000990.KS"})).json()["new_listing"] is None  # 不是美股：本来就不打分
        linked = await _plan(c, ctx, {"symbol": "NEWCO", "mode": "linked"})
        simple = await _plan(c, ctx, {"symbol": "NEWCO", "mode": "simple"})
        for j in (linked, simple):
            assert j["state"] == "done", j
            p = j["result"]
            assert p["theme"]["default"] and discover.NEW_LISTING_NOTE in p["notes"] and p["queries"] == {"en": ["NewCo"]}
        en = (await c.get(f"/api/holdings/plan/{p['id']}", cookies={"tsen_lang": "en"})).json()
        assert en["notes"][0].startswith("Newly listed")
        r = await c.post("/api/holdings/apply", headers=write_headers(ctx), json={"id": p["id"], "expect": p["expect"]})
        assert r.status_code == 200, r.text
        assert "NEWCO" in ctx.settings.universe.symbols


@pytest.mark.usefixtures("yahoo")
async def test_simple_plan_into_an_existing_theme(cfg):
    s, _ = cfg
    ctx = _ctx(s)
    async with client(ctx) as c:
        p = (await _plan(c, ctx, {"symbol": "NEWCO", "mode": "simple", "theme": "memory"}))["result"]
        assert p["theme"]["key"] == "memory" and p["benchmark"]["from_theme"]
        r = await c.post("/api/holdings/plan", headers=write_headers(ctx), json={"symbol": "NEWCO", "theme": "nope"})
        assert r.status_code == 400
        r = await c.post("/api/holdings/plan", headers=write_headers(ctx), json={"symbol": "MU", "mode": "simple"})
        assert r.status_code == 400 and "已经是持仓" in r.json()["detail"]
        r = await c.post("/api/holdings/plan", headers=write_headers(ctx), json={"symbol": "NEWCO", "mode": "bogus"})
        assert r.status_code == 400


# ───────── 预览模式、token、冲突 ─────────


@pytest.mark.usefixtures("yahoo")
async def test_preview_mode_plans_but_never_writes(cfg):
    s, tmp = cfg
    before = (tmp / "config" / "assets.yaml").read_text(encoding="utf-8")
    ctx = _ctx(s, mode="preview")
    async with client(ctx) as c:
        p = (await _plan(c, ctx, {"symbol": "NEWCO", "mode": "simple"}))["result"]
        assert p["can_write"] is False
        r = await c.post("/api/holdings/apply", headers=write_headers(ctx), json={"id": p["id"]})
        assert r.status_code == 409
        rp = (await c.post("/api/holdings/remove/plan", headers=write_headers(ctx), json={"symbol": "SNDK"})).json()
        assert rp["can_write"] is False
        r = await c.post("/api/holdings/remove", headers=write_headers(ctx), json={"symbol": "SNDK", "expect": rp["expect"]})
        assert r.status_code == 409
        r = await c.post("/api/holdings/undo", headers=write_headers(ctx), json={})
        assert r.status_code == 409
    assert (tmp / "config" / "assets.yaml").read_text(encoding="utf-8") == before


async def test_write_endpoints_need_the_token(cfg):
    s, _ = cfg
    async with client(_ctx(s)) as c:
        for url, body in (("/api/holdings/plan", {"symbol": "NEWCO"}), ("/api/holdings/apply", {"id": "x"}),
                          ("/api/holdings/remove", {"symbol": "SNDK"}), ("/api/holdings/undo", {})):
            r = await c.post(url, json=body)
            assert r.status_code == 403, url


@pytest.mark.usefixtures("yahoo")
async def test_apply_refuses_when_the_files_changed_after_the_plan(cfg):
    s, tmp = cfg
    ctx = _ctx(s)
    assets = tmp / "config" / "assets.yaml"
    async with client(ctx) as c:
        p = (await _plan(c, ctx, {"symbol": "NEWCO", "mode": "simple"}))["result"]
        r = await c.post("/api/holdings/apply", headers=write_headers(ctx), json={"id": p["id"], "expect": "stale"})
        assert r.status_code == 409  # 页面上的方案是旧的
        assets.write_text(assets.read_text(encoding="utf-8") + "# 别处改了一下\n", encoding="utf-8")
        r = await c.post("/api/holdings/apply", headers=write_headers(ctx), json={"id": p["id"], "expect": p["expect"]})
        assert r.status_code == 409 and "别处被改过" in r.json()["detail"]
    assert "NEWCO" not in assets.read_text(encoding="utf-8")


# ───────── 删除与撤销 ─────────


async def test_remove_then_undo(cfg):
    s, tmp = cfg
    assets = tmp / "config" / "assets.yaml"
    original = assets.read_text(encoding="utf-8")
    ctx = _ctx(s)
    async with client(ctx) as c:
        r = await c.post("/api/holdings/remove/plan", headers=write_headers(ctx), json={"symbol": "sndk"})
        assert r.status_code == 200, r.text
        rp = r.json()
        assert rp["symbol"] == "SNDK" and rp["changes"][0]["file"] == "assets.yaml" and rp["expect"]
        assert rp["summary"].startswith("移除 SNDK") and rp["warnings"] == [] and rp["warning"] is None
        # 主题的夜间信号在这里删不了；不在 assets.yaml 里的也不行
        r = await c.post("/api/holdings/remove/plan", headers=write_headers(ctx), json={"symbol": "285A.T"})
        assert r.status_code == 400 and "夜间信号" in r.json()["detail"]
        r = await c.post("/api/holdings/remove/plan", headers=write_headers(ctx), json={"symbol": "ZZZZ"})
        assert r.status_code == 400
        # 确认框之后文件被改过 → 409
        assets.write_text(original + "# x\n", encoding="utf-8")
        r = await c.post("/api/holdings/remove", headers=write_headers(ctx), json={"symbol": "SNDK", "expect": rp["expect"]})
        assert r.status_code == 409
        assets.write_text(original, encoding="utf-8")
        r = await c.post("/api/holdings/remove", headers=write_headers(ctx), json={"symbol": "SNDK", "expect": rp["expect"]})
        assert r.status_code == 200, r.text
        assert "SNDK" not in ctx.settings.universe.symbols and "symbol: SNDK" not in assets.read_text(encoding="utf-8")
        u = (await c.get("/api/holdings/undo")).json()["last_change"]
        assert u["can_undo"] and u["action"] == "remove" and u["label"]
        assert (await c.get("/api/holdings")).json()["last_change"]["id"] == u["id"]
        r = await c.post("/api/holdings/undo", headers=write_headers(ctx), json={"expect": "not-the-latest"})
        assert r.status_code == 409
        r = await c.post("/api/holdings/undo", headers=write_headers(ctx), json={"expect": u["id"]})
        assert r.status_code == 200, r.text
        assert r.json()["message"].startswith("已撤销") and "SNDK" in ctx.settings.universe.symbols
        assert (await c.get("/api/holdings/undo")).json()["last_change"] is None
    assert assets.read_text(encoding="utf-8") == original


async def test_removing_the_last_holding_of_a_theme_warns(cfg):
    s, tmp = cfg
    ctx = _ctx(s)
    async with client(ctx) as c:
        for sym in ("SNDK", "SKHY"):
            rp = (await c.post("/api/holdings/remove/plan", headers=write_headers(ctx), json={"symbol": sym})).json()
            r = await c.post("/api/holdings/remove", headers=write_headers(ctx), json={"symbol": sym, "expect": rp["expect"]})
            assert r.status_code == 200, r.text
        rp = (await c.post("/api/holdings/remove/plan", headers=write_headers(ctx), json={"symbol": "MU"})).json()
        assert any("不再有持仓" in w for w in rp["warnings"]) and any("没有持仓了" in w for w in rp["warnings"])
        assert rp["warning"]


# ───────── 一次一个、方案过期 ─────────


class SlowPrices(FakePrices):
    def __init__(self, daily, gate):
        super().__init__(daily)
        self.gate = gate

    async def daily_bars(self, symbols, lookback_days):
        await asyncio.to_thread(self.gate.wait, 10)
        return await super().daily_bars(symbols, lookback_days)


@pytest.mark.usefixtures("yahoo")
async def test_only_one_plan_job_at_a_time_and_plans_expire(cfg, monkeypatch):
    s, _ = cfg
    gate = threading.Event()
    daily = synthetic_daily()
    ctx = _ctx(s, prices_factory=lambda: SlowPrices(daily, gate))
    async with client(ctx) as c:
        r = await c.post("/api/holdings/plan", headers=write_headers(ctx), json={"symbol": "NEWCO", "mode": "simple"})
        first = r.json()["job"]
        r = await c.post("/api/holdings/plan", headers=write_headers(ctx), json={"symbol": "NEWCO", "mode": "simple"})
        assert r.status_code == 409 and r.json()["job"]["id"] == first and r.json()["job"]["state"] == "running"
        gate.set()
        j = await _wait(c, first)
        assert j["state"] == "done"
        pid = j["result"]["id"]
        assert (await c.get(f"/api/holdings/plan/{pid}")).status_code == 200
        monkeypatch.setattr(hd, "PLAN_TTL", 0.0)
        j = (await c.get(f"/api/holdings/jobs/{first}")).json()
        assert j["state"] == "error" and "过期" in j["error"]
        r = await c.post("/api/holdings/apply", headers=write_headers(ctx), json={"id": pid})
        assert r.status_code in (404, 410)
        assert (await c.get("/api/holdings/plan/nope")).status_code == 404
        assert (await c.get("/api/holdings/jobs/999")).status_code == 404


@pytest.mark.usefixtures("yahoo")
async def test_expired_plan_answers_410(cfg, monkeypatch):
    s, _ = cfg
    ctx = _ctx(s)
    async with client(ctx) as c:
        pid = (await _plan(c, ctx, {"symbol": "NEWCO", "mode": "simple"}))["result"]["id"]
        monkeypatch.setattr(hd, "PLAN_TTL", 0.0)
        r = await c.post("/api/holdings/apply", headers=write_headers(ctx), json={"id": pid})
        assert r.status_code == 410 and "过期" in r.json()["detail"]


@pytest.mark.usefixtures("yahoo")
async def test_plan_job_errors_are_readable(cfg):
    s, _ = cfg
    ctx = _ctx(s)
    async with client(ctx) as c:
        j = await _plan(c, ctx, {"symbol": "NOPE", "mode": "simple"})
        assert j["state"] == "error" and "查不到 NOPE" in j["error"] and j["result"] is None


# ───────── 复查修复（stage3-fix） ─────────


@pytest.mark.usefixtures("yahoo")
async def test_joining_an_existing_theme_has_read_only_picks(cfg):
    """并入已有主题时 plan_add 不写主题文件：候选标成不能勾（toggleable: false），toggle 400，写入的文件只有 assets.yaml。"""
    s, tmp = cfg
    theme_file = tmp / "config" / "themes" / "memory.yaml"
    before = theme_file.read_bytes()
    ctx = _ctx(s)
    async with client(ctx) as c:
        j = await _plan(c, ctx, {"symbol": "NEWCO", "mode": "linked", "theme": "memory"})
        assert j["state"] == "done", j
        assert j["theme"] == "memory"
        p = j["result"]
        assert not p["theme"]["new"] and p["toggleable"] is False and p["peers"]
        assert all(x["toggleable"] is False for x in p["peers"] + p["overnight"] + p["catalysts"] + p["rejected"])
        sym = p["peers"][0]["symbol"]
        r = await c.post(f"/api/holdings/plan/{p['id']}/toggle", headers=write_headers(ctx), json={"symbol": sym, "chosen": False})
        assert r.status_code == 400 and "不改主题文件" in r.json()["detail"]
        p2 = (await c.get(f"/api/holdings/plan/{p['id']}")).json()
        assert p2["peers"][0]["chosen"] and not p2["toggled"]
        assert [x["file"] for x in p2["changes"]] == ["assets.yaml"]
        r = await c.post("/api/holdings/apply", headers=write_headers(ctx), json={"id": p["id"], "expect": p["expect"]})
        assert r.status_code == 200, r.text
    assert theme_file.read_bytes() == before


@pytest.mark.usefixtures("yahoo")
async def test_new_theme_picks_are_toggleable(cfg):
    s, tmp = cfg
    _candidates(tmp)
    ctx = _ctx(s)
    async with client(ctx) as c:
        p = (await _plan(c, ctx, {"symbol": "NEWCO", "mode": "linked"}))["result"]
    assert p["theme"]["new"] and p["toggleable"] and all(x["toggleable"] for x in p["peers"])


async def test_standalone_web_does_not_refresh_the_event_calendar(cfg):
    """单独运行的 tsen web 加 / 删持仓（事件范围变了）后 apply_scope 不刷新事件日历：交给 tsen run 热更新时做（第五轮复查 web-1）；
    嵌入 tsen run 的网页照常刷新。"""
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
    try:
        for mode, peer, want in (("standalone", ("INTC", "英特尔"), 0), ("embedded", ("TXN", "德州仪器"), 1)):
            ctx = app.web_context(mode)
            new = s.model_copy(deep=True)
            th = new.universe.themes[new.universe.watchlist[0].themes[0]]
            th.peers = {**dict(th.peers), peer[0]: peer[1]}
            await ctx.apply_scope(new)
            await asyncio.sleep(0)
            assert len(refreshed) == want and peer[0] in s.universe.event_symbols, mode
    finally:
        await app.aclose()


def test_example_flags_off_when_running_on_the_example_file_itself(cfg, monkeypatch):
    """源码检出直接用 config/（没有 config.local/）：示例配置就是现在这份文件，自己和自己比全都一样，不标示例。"""
    s, tmp = cfg
    monkeypatch.setattr(hd, "example_config_dir", lambda: tmp / "config")
    assert hd.example_symbols(s) == set()


@pytest.mark.usefixtures("yahoo")
async def test_plan_rejects_symbols_that_cannot_be_holdings(cfg, monkeypatch):
    """出方案和查代码同一套核对（向导可能不先查代码）：不支持的交易所、指数、汇率直接 400；直接添加还核对 Yahoo 的 quoteType。"""
    s, _ = cfg
    ctx = _ctx(s)
    async with client(ctx) as c:
        for body in ({"symbol": "ASML.AS", "mode": "linked"}, {"symbol": "SAP.DE", "mode": "simple"},
                     {"symbol": "EURUSD=X", "mode": "simple"}, {"symbol": "^GSPC", "mode": "linked"}):
            r = await c.post("/api/holdings/plan", headers=write_headers(ctx), json=body)
            assert r.status_code == 400, body
            assert "交易所" in r.json()["detail"] or "指数 / 汇率" in r.json()["detail"], body

        async def fund(symbols, timeout=15.0):
            from tickersentinel.sources.peer_candidates import Profile

            return {x: Profile(x, "Some Fund", quote_type="MUTUALFUND") for x in symbols}

        monkeypatch.setattr(discover, "yahoo_names", fund)
        j = await _plan(c, ctx, {"symbol": "FUNDX", "mode": "simple"})
        assert j["state"] == "error" and "MUTUALFUND" in j["error"]


def test_expired_plans_stay_expired_after_pruning(monkeypatch):
    """下一个方案进来时清掉了过期的：再来取仍答“已过期”（410），不是“没有这个方案”（404）。"""
    store = hd.PlanStore()

    def plan(pid):
        return hd.HoldingPlan(pid, "simple", None, {}, "t", None, [])  # type: ignore[arg-type]

    store.put(plan("a"))
    monkeypatch.setattr(hd, "PLAN_TTL", 0.0)
    store.put(plan("b"))  # 顺手清掉过期的 a（b 也立刻过期）
    assert store.lookup("a") == ("expired", None)
    assert store.lookup("b") == ("expired", None)
    assert store.lookup("zzz") == ("missing", None)


@pytest.mark.usefixtures("yahoo")
async def test_cancel_frees_the_slot_and_drops_the_result(cfg):
    s, _ = cfg
    gate = threading.Event()
    daily = synthetic_daily()
    ctx = _ctx(s, prices_factory=lambda: SlowPrices(daily, gate))
    try:
        async with client(ctx) as c:
            r = await c.post("/api/holdings/plan", headers=write_headers(ctx), json={"symbol": "NEWCO", "mode": "simple"})
            first = r.json()["job"]
            r = await c.post("/api/holdings/plan", headers=write_headers(ctx),
                             json={"symbol": "NEWCO", "mode": "simple", "theme": "memory"})
            assert r.status_code == 409 and r.json()["job"]["theme"] is None  # 前端据此看出不是同一个方案
            assert (await c.post(f"/api/holdings/jobs/{first}/cancel")).status_code == 403  # 要 token
            r = await c.post(f"/api/holdings/jobs/{first}/cancel", headers=write_headers(ctx))
            assert r.status_code == 200, r.text
            j = r.json()
            assert j["state"] == "error" and j["cancelled"] and j["error"] == "已取消"
            assert (await c.post("/api/holdings/jobs/999/cancel", headers=write_headers(ctx))).status_code == 404
            # 位置腾出来了：马上可以出别的方案（不再 409）
            r = await c.post("/api/holdings/plan", headers=write_headers(ctx), json={"symbol": "NEWCO", "mode": "simple"})
            assert r.status_code == 200, r.text
            second = r.json()["job"]
            gate.set()
            assert (await _wait(c, second))["state"] == "done"
            j = (await c.get(f"/api/holdings/jobs/{first}")).json()
            assert j["state"] == "error" and j["cancelled"] and j["result"] is None and j["plan_id"] is None
    finally:
        gate.set()


def test_script_cancels_jobs_checks_theme_and_guards_modals():
    js = (WEB_DIR / "static/js/holdings.js").read_text(encoding="utf-8")
    assert '"/cancel"' in js and "cancelJob(A)" in js  # [取消] 真的取消后台任务
    assert '(other.theme || "") === (A.theme || "")' in js  # 409 时只跟同一个主题的任务
    assert "stopImmediatePropagation" in js and "modalRoot.lastElementChild !== overlay" in js
    assert 'focus: "cancel"' in js and "removePending" in js
    assert "p.toggleable === false" in js


# ───────── 编辑详细信息 ─────────


async def _form(c, sym):
    r = await c.get("/api/holdings/edit", params={"symbol": sym})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.usefixtures("yahoo")
async def test_edit_form_preview_write_and_undo(cfg):
    s, tmp = cfg
    ctx = _ctx(s)
    before = {p: p.read_bytes() for p in [tmp / "config/assets.yaml", tmp / "config/themes/memory.yaml"]}
    async with client(ctx) as c:
        f = await _form(c, "mu")
        th = {t["key"]: t for t in f["themes"]}
        assert f["asset"]["themes"] == ["memory"] and th["memory"]["editable"] and not th["default"]["editable"]
        assert {"SNDK", "SKHY"} < set(th["memory"]["holdings"]) and [x["code"] for x in f["langs"]][:3] == ["en", "ko", "zh"]
        vals = th["memory"]["values"]
        vals["peers"].append({"symbol": "peer1", "name": ""})
        body = {"symbol": "MU", "expect": f["expect"], "asset": {**f["asset"], "note": "背景"}, "themes": {"memory": vals}}
        r = await c.post("/api/holdings/edit/plan", json=body, headers=write_headers(ctx))
        assert r.status_code == 200, r.text
        p = r.json()
        assert p["changed"] and [d["field"] for d in p["diffs"]] == ["note", "peers"]
        assert p["diffs"][1]["new"] == "Peer One PEER1" and p["diffs"][1]["old"] is None  # 没填名称的用 Yahoo 的补上
        assert any("SNDK" in w for w in p["warnings"]) and {x["file"] for x in p["changes"]} == {"assets.yaml", "themes/memory.yaml"}
        assert all(p_.read_bytes() == b for p_, b in before.items())  # 预览不写
        r = await c.post("/api/holdings/edit", json={"symbol": "MU", "expect": p["expect"], **p["payload"]}, headers=write_headers(ctx))
        assert r.status_code == 200 and r.json()["ok"], r.text
        row = next(h for h in (await c.get("/api/holdings")).json()["holdings"] if h["symbol"] == "MU")
        assert row["note"] == "背景" and "PEER1" in [x["symbol"] for x in row["peers_full"]]
        # 拿旧表单再写：别处改过，拒绝
        r = await c.post("/api/holdings/edit/plan", json=body, headers=write_headers(ctx))
        assert r.status_code == 409
        r = await c.post("/api/holdings/edit", json=body, headers=write_headers(ctx))
        assert r.status_code == 409
        r = await c.post("/api/holdings/undo", json={}, headers=write_headers(ctx))
        assert r.status_code == 200, r.text
    assert all(p_.read_bytes() == b for p_, b in before.items())


@pytest.mark.usefixtures("yahoo")
async def test_edit_checks_new_codes_with_yahoo(cfg, monkeypatch):
    s, _ = cfg
    ctx = _ctx(s)
    async with client(ctx) as c:
        f = await _form(c, "MU")
        body = {"symbol": "MU", "expect": f["expect"], "asset": {}, "themes": {"memory": {"catalysts": [{"symbol": "NOPE", "name": "x"}]}}}
        r = await c.post("/api/holdings/edit/plan", json=body, headers=write_headers(ctx))
        assert r.status_code == 400 and "NOPE" in r.json()["detail"]
        r = await c.post("/api/holdings/edit/plan", json=body, headers={**write_headers(ctx), "Cookie": "tsen_lang=en"})
        assert not re.search("[\u4e00-\u9fff]", r.json()["detail"])

        async def down(symbols, timeout=15.0):
            raise SourceError("连不上")

        monkeypatch.setattr(discover, "yahoo_names", down)
        r = await c.post("/api/holdings/edit/plan", json=body, headers=write_headers(ctx))
        assert r.status_code == 200 and any("NOPE" in w for w in r.json()["warnings"])  # 连不上不拦，但要说没核对


async def test_edit_in_preview_mode_and_bad_requests(cfg):
    s, tmp = cfg
    ctx = _ctx(s, mode="preview")
    before = (tmp / "config/assets.yaml").read_bytes()
    async with client(ctx) as c:
        f = await _form(c, "MU")
        assert f["can_write"] is False
        body = {"symbol": "MU", "expect": f["expect"], "asset": {"note": "x"}}
        r = await c.post("/api/holdings/edit/plan", json=body, headers=write_headers(ctx))
        assert r.status_code == 200 and r.json()["can_write"] is False
        assert (await c.post("/api/holdings/edit", json=body, headers=write_headers(ctx))).status_code == 409
        assert (await c.post("/api/holdings/edit", json=body)).status_code == 403
        assert (await c.get("/api/holdings/edit", params={"symbol": "ZZZ"})).status_code == 400
        for bad in ({"asset": []}, {"asset": "x"}, {"themes": {"memory": 1}}, {"asset": {"queries": 3}}, {"themes": {"memory": {"peers": [1]}}}):
            r = await c.post("/api/holdings/edit/plan", json={**body, "asset": {}, **bad}, headers=write_headers(ctx))
            assert r.status_code == (200 if bad == {"asset": []} else 400), bad
    assert (tmp / "config/assets.yaml").read_bytes() == before


async def test_cards_show_theme_details_and_not_the_adr_as_a_signal(cfg):
    s, _ = cfg
    async with client(_ctx(s)) as c:
        d = (await c.get("/api/holdings")).json()
    mu = next(h for h in d["holdings"] if h["symbol"] == "MU")
    assert mu["catalysts"] and mu["indicators"] and "note" in mu
    assert next(w for w in d["watch"] if w["symbol"] == "285A.T")["edit_in"] in ("MU", "SNDK")


def test_every_edit_message_has_english():
    """编辑表单的报错、字段名是动态翻译的（i18n.t(exc.template)），test_web_i18n 扫不到。"""
    from tickersentinel.scope import details
    from tickersentinel.web import holding_edit_data as he
    from tickersentinel.web.i18n_en import EN

    src = Path(details.__file__).read_text(encoding="utf-8") + Path(he.__file__).read_text(encoding="utf-8")
    msgs = set(re.findall(r'(?:DetailError|Stale)\(\s*"([^"]+)"', src))
    assert len(msgs) > 20
    for m in msgs | set(details.FIELD_LABELS.values()) | set(he.LANG_NAMES.values()) | set(he.HOURS_NAMES.values()):
        assert m in EN, m


def test_edit_script_contract():
    js = (WEB_DIR / "static/js/holding-edit.js").read_text(encoding="utf-8")
    for url in ('"/api/holdings/edit?symbol="', '"/api/holdings/edit/plan"', '"/api/holdings/edit"'):
        assert url in js, url
    assert "innerHTML" not in js and not re.search(r"(?<![\w.])fetch\(", js) and "canClose: leave" in js
    html = (WEB_DIR / "templates/holdings/index.html").read_text(encoding="utf-8")
    assert html.index("static('js/holding-edit.js')") < html.index("static('js/holdings.js')")


async def test_malformed_edit_requests_are_400_on_both_endpoints(cfg):
    s, tmp = cfg
    ctx = _ctx(s)
    before = (tmp / "config/assets.yaml").read_bytes()
    async with client(ctx) as c:
        f = await _form(c, "MU")
        bad = [{"asset": "x"}, {"asset": 5}, {"asset": ["themes"]}, {"themes": [1]}, {"themes": "ab"}, {"themes": {"memory": 1}},
               {"asset": {"themes": 3}}, {"asset": {"themes": True}}, {"asset": {"name": {"a": 1}}}, {"asset": {"note": True}},
               {"asset": {"name": "x\x90"}}, {"asset": {"\ud800": 1}}, {"themes": {"\ud800": {}}}, {"asset": {"queries": {"en": [1]}}},
               {"themes": {"mu\n": {"new": True, "name": "x"}}, "asset": {"themes": ["mu\n"]}}, {"themes": {"memory": {"benchmark": []}}},
               {"asset": {"themes": ["n"]}, "themes": {"n": {"new": True, "name": "\udc00"}}}]
        for body in bad:
            for url in ("/api/holdings/edit/plan", "/api/holdings/edit"):
                r = await c.post(url, content=json.dumps({"symbol": "MU", "expect": f["expect"], **body}),
                                 headers={**write_headers(ctx), "Content-Type": "application/json"})
                assert r.status_code == 400, (url, body, r.status_code, r.text)
    assert (tmp / "config/assets.yaml").read_bytes() == before


async def test_edit_error_points_at_the_field_and_warnings_match_reality(cfg):
    s, tmp = cfg
    path = tmp / "config/themes/memory.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("  WDC: 西部数据\n", "  WDC: 西部数据  # 0.72 实测\n", 1), encoding="utf-8")
    ctx = _ctx(s)
    async with client(ctx) as c:
        f = await _form(c, "MU")

        async def plan(**body):
            return await c.post("/api/holdings/edit/plan", json={"symbol": "MU", "expect": f["expect"], **body}, headers=write_headers(ctx))

        r = await plan(themes={"memory": {"benchmark": "^SOX"}})
        assert r.status_code == 400 and r.json()["at"] == ["memory", "benchmark"]
        w = " ".join((await plan(asset={"monitor": False})).json()["warnings"])
        assert "不再推送" in w and "分钟线" not in w  # 同主题还有别的持仓：它是同期对比对象，照样采集
        vals = next(t for t in f["themes"] if t["key"] == "memory")["values"]
        r = (await plan(themes={"memory": {"peers": [x for x in vals["peers"] if x["symbol"] != "WDC"]}})).json()
        assert "# 0.72 实测" in r["changes"][0]["text"]  # 跟着去掉的注释写出来


def test_every_page_with_the_holdings_script_loads_the_editor_first():
    """首次向导也用 holdings.js：少了 holding-edit.js 整段脚本就抛错，加不了股票。"""
    n = 0
    for p in (WEB_DIR / "templates").rglob("*.html"):
        html = p.read_text(encoding="utf-8")
        if "static('js/holdings.js')" in html:
            n += 1
            assert -1 < html.find("static('js/holding-edit.js')") < html.index("static('js/holdings.js')"), p.name
    assert n == 2
