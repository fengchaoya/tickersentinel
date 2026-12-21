"""首次向导的接口（/api/setup）、data/setup.json、tsen init 只在新建时写、配置修复页（/api/repair）的验证与原子写、
设置模式的路由闸门（设置界面第 4 段 §1、§2、§5）。全部离线：设置模式的 WebContext 在进程内组装（setup_server.build_context），
数据目录在 tmp 里（init_home 出来的示例配置，库和日志的路径换成 tmp 里的绝对路径）。"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from tickersentinel import setup_state  # noqa: E402
from tickersentinel.home import init_home, migrate_home  # noqa: E402
from tickersentinel.setup_server import SetupRuntime, build_context  # noqa: E402
from tickersentinel.storage import Storage  # noqa: E402
from web_support import client, make_ctx, write_headers  # noqa: E402


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def make_home(tmp_path: Path) -> Path:
    """tsen init 出来的数据目录；库、推送日志、分钟线库换成 tmp 里的绝对路径（进程内的 PROJECT_ROOT 是源码检出）。"""
    home = tmp_path / "home"
    init_home(home)
    cfg = home / "config" / "settings.yaml"
    text = cfg.read_text(encoding="utf-8")
    for rel in ("data/tickersentinel.sqlite3", "data/bars.sqlite3", "data/outbox.log"):
        text = text.replace(f": {rel}", f": {home / rel}")
    cfg.write_text(text, encoding="utf-8")
    return home


@pytest.fixture
def setup_home(tmp_path, monkeypatch):
    for var in ("TICKERSENTINEL_SETTINGS", "TICKERSENTINEL_ASSETS", "TICKERSENTINEL_THEMES"):
        monkeypatch.delenv(var, raising=False)
    return make_home(tmp_path)


def setup_ctx(home: Path):
    rt = SetupRuntime(home, config=str(home / "config" / "settings.yaml"))
    ctx = build_context(rt)
    ctx.token = "test-token"
    return ctx, rt


# ───────── setup.json / tsen init / appinfo ─────────


def test_init_writes_setup_json_only_when_it_copied_the_example(tmp_path):
    home = tmp_path / "h"
    lines = init_home(home)
    assert any("setup.json" in x for x in lines)
    assert setup_state.read(home)["completed"] is False and setup_state.status(home) == "pending"
    setup_state.write(home, completed=True)
    init_home(home)  # 再跑一次：配置已有，不动 setup.json
    assert setup_state.status(home) == "done"

    old = tmp_path / "old"  # 已有配置的数据目录（老用户）：没有 setup.json = 已完成
    (old / "config").mkdir(parents=True)
    shutil.copy(home / "config" / "settings.yaml", old / "config" / "settings.yaml")
    init_home(old)
    assert not setup_state.path_of(old).exists() and setup_state.status(old) == "done"


def test_migrate_never_marks_setup_pending(tmp_path):
    """migrate 搬来的配置在 config.local/：补齐目录结构时 config/ 从示例拷了一份（没在用），也不算“向导没走完”。"""
    src = tmp_path / "src"
    shutil.copytree(make_home(tmp_path) / "config", src / "config.local")
    (src / ".env").write_text("TICKERSENTINEL_SETTINGS=config.local/settings.yaml\n", encoding="utf-8")
    dst = tmp_path / "dst"
    migrate_home(src, dst)
    assert (dst / "config" / "settings.yaml").is_file()
    assert not setup_state.path_of(dst).exists() and setup_state.status(dst) == "done"


def test_setup_state_write_keeps_completed_when_file_missing(tmp_path):
    home = tmp_path / "h"
    st = setup_state.write(home, step="llm")  # 老用户在 embedded 网页里重走向导：不会变回“未完成”
    assert st["completed"] is True and st["step"] == "llm"
    with pytest.raises(ValueError):
        setup_state.write(home, step="nope")


# ───────── /api/setup ─────────


async def test_api_setup_state_and_steps(setup_home):
    ctx, _ = setup_ctx(setup_home)
    async with client(ctx) as c:
        r = await c.get("/api/setup")
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["status"] == "pending" and d["completed"] is False and d["step"] == "basics"
        assert d["mode"] == "setup" and d["steps_order"][0] == "basics" and d["steps_order"][-1] == "finish"
        st = d["steps"]
        assert st["basics"]["timezone_is_example"] is True and st["basics"]["configured"] is False
        assert st["holdings"]["only_example"] is True and "LITE" in st["holdings"]["examples"]
        assert st["llm"]["is_example"] is True and st["llm"]["choice"] in ("lmstudio", "mixed", "none")
        assert st["notify"]["provider"] == "console" and st["notify"]["feishu_ready"] is False
        assert st["sources"]["contact_email_set"] is False and st["sources"]["has_korea"] is False

        assert (await c.post("/api/setup/step", json={"step": "llm"})).status_code == 403  # 没 token
        r = await c.post("/api/setup/step", headers=write_headers(ctx), json={"step": "llm"})
        assert r.status_code == 200 and r.json()["step"] == "llm"
        r = await c.post("/api/setup/step", headers=write_headers(ctx), json={"step": "bogus"})
        assert r.status_code == 400
        r = await c.post("/api/setup/complete", headers=write_headers(ctx))
        assert r.json()["completed"] is True and r.json()["status"] == "done"
    assert setup_state.status(setup_home) == "done"
    data = json.loads(setup_state.path_of(setup_home).read_text(encoding="utf-8"))
    assert data["version"] == 1 and data["completed"] is True


async def test_basics_confirmed_with_the_example_timezone(setup_home):
    """时区本来就是示例的 America/New_York（在纽约的用户）：在“基本”这一步点了“保存，下一步”（没有要写的改动）就算设置过，
    不再一直挂着“示例时区”的提醒。"""
    ctx, _ = setup_ctx(setup_home)
    async with client(ctx) as c:
        st = (await c.get("/api/setup")).json()["steps"]["basics"]
        assert st["timezone"] == "America/New_York" and st["timezone_is_example"] is True and st["configured"] is False
        r = await c.post("/api/setup/step", headers=write_headers(ctx), json={"step": "holdings", "confirmed": ["basics"]})
        assert r.status_code == 200 and r.json()["step"] == "holdings"
        st = (await c.get("/api/setup")).json()["steps"]["basics"]
        assert st["timezone_is_example"] is False and st["configured"] is True
        # 之后普通的换步骤不会把它抹掉
        await c.post("/api/setup/step", headers=write_headers(ctx), json={"step": "llm"})
        assert (await c.get("/api/setup")).json()["steps"]["basics"]["configured"] is True
        r = await c.post("/api/setup/step", headers=write_headers(ctx), json={"step": "llm", "confirmed": ["bogus"]})
        assert r.status_code == 400
    assert setup_state.confirmed(setup_home) == ["basics"] and setup_state.status(setup_home) == "pending"


async def test_api_setup_reflects_disk_changes(setup_home):
    """每一步的情况从磁盘现推：改了时区、.env 填了联系邮箱，GET 立刻看到（不另存）。"""
    ctx, _ = setup_ctx(setup_home)
    cfg = setup_home / "config" / "settings.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8").replace("timezone: America/New_York", "timezone: Asia/Shanghai"),
                   encoding="utf-8")
    with (setup_home / ".env").open("a", encoding="utf-8") as f:
        f.write("\nSEC_EDGAR_USER_AGENT='tickersentinel me@example.com'\nFINNHUB_API_KEY=abcd1234efgh\n")
    async with client(ctx) as c:
        st = (await c.get("/api/setup")).json()["steps"]
    assert st["basics"]["timezone"] == "Asia/Shanghai" and st["basics"]["configured"] is True
    assert st["sources"]["contact_email"] == "me@example.com" and st["sources"]["keys"]["finnhub"] is True


async def test_skip_marks_completed(setup_home):
    ctx, _ = setup_ctx(setup_home)
    async with client(ctx) as c:
        r = await c.post("/api/setup/skip", headers=write_headers(ctx))
    assert r.status_code == 200 and r.json()["completed"] is True
    assert setup_state.read(setup_home)["skipped"] is True


async def test_setup_page_in_other_modes_and_preview(settings, tmp_path):
    """/setup 在 standalone（embedded 同理）里也能打开，导航是完整的；预览模式写接口 409。"""
    ctx = make_ctx(settings, storage=Storage(":memory:"))
    ctx.home = tmp_path
    async with client(ctx) as c:
        r = await c.get("/setup")
        assert r.status_code == 200 and 'id="setup-root"' in r.text and 'href="/alerts"' in r.text
        r = await c.post("/api/setup/step", headers=write_headers(ctx), json={"step": "notify"})
        assert r.json()["completed"] is True  # 没有 setup.json 的老用户重走：不变回“未完成”
    ctx.mode = "preview"
    async with client(ctx) as c:
        assert (await c.post("/api/setup/complete", headers=write_headers(ctx))).status_code == 409


# ───────── 设置模式的闸门 ─────────


async def test_setup_mode_nav_and_redirects(setup_home):
    ctx, _ = setup_ctx(setup_home)
    async with client(ctx) as c:
        for path in ("/", "/alerts", "/macro", "/tune"):
            r = await c.get(path)
            assert r.status_code == 307 and r.headers["location"] == "/setup", path
        r = await c.get("/api/alerts")
        assert r.status_code == 409 and r.json()["redirect"] == "/setup"
        r = await c.get("/setup")
        assert r.status_code == 200
        assert 'href="/settings"' in r.text and 'href="/holdings"' in r.text and 'href="/setup"' in r.text
        assert 'href="/alerts"' not in r.text and 'data-mode="setup"' in r.text
        side = r.text[r.text.index('<header class="side">'):r.text.index("</header>")]  # 同一个左侧栏，只有三页、不分组
        assert re.findall(r'class="tab[^"]*"[^>]*><svg.*?</svg>([^<]+)</a>', side) == ["设置", "持仓", "向导"]
        assert "tab-gap" not in side and 'class="tab active" aria-current="page"' in side and 'id="status-dot"' in side
        for path in ("/settings", "/holdings", "/setup/repair"):
            assert (await c.get(path)).status_code == 200, path
        r = await c.get("/api/status")
        d = r.json()
        assert d["mode"] == "setup" and d["running"] is False and d["setup"] == "pending"
        assert d["config_error"] is None and d["service_running"] is False and d["home"] == str(setup_home)
        r = await c.get("/partials/status-dot")
        assert r.status_code == 200 and "设置模式" in r.text


async def test_broken_config_redirects_to_repair_and_recovers(setup_home):
    assets = setup_home / "config" / "assets.yaml"
    good = assets.read_text(encoding="utf-8")
    assets.write_text(good + "\n  - [unclosed\n", encoding="utf-8")  # YAML 语法错
    ctx, _ = setup_ctx(setup_home)
    assert ctx.settings is None and ctx.config_error
    async with client(ctx) as c:
        for path in ("/", "/setup", "/settings", "/holdings"):
            r = await c.get(path)
            assert r.status_code == 307 and r.headers["location"] == "/setup/repair", path
        r = await c.get("/api/settings")
        assert r.status_code == 409 and r.json()["repair"] is True
        r = await c.get("/setup/repair")  # 配置读不通也要能渲染（settings 为 None）
        assert r.status_code == 200 and 'id="repair-root"' in r.text and "data-error=" in r.text
        st = (await c.get("/api/status")).json()
        assert st["mode"] == "setup" and st["config_error"]

        d = (await c.get("/api/repair")).json()
        assert d["ok"] is False and d["error"] and d["detail"]
        bad = [f for f in d["files"] if f["suspect"]]
        assert [f["key"] for f in bad] == ["assets"] and bad[0]["errors"]

        f = (await c.get("/api/repair/file", params={"key": "assets"})).json()
        assert f["version"] == _sha(assets) and "[unclosed" in f["text"]
        r = await c.post("/api/repair/validate", headers=write_headers(ctx), json={"key": "assets", "text": f["text"]})
        assert r.json()["ok"] is False
        r = await c.post("/api/repair/validate", headers=write_headers(ctx), json={"key": "assets", "text": good})
        assert r.json()["ok"] is True
        assert "[unclosed" in assets.read_text(encoding="utf-8")  # validate 不写

        # 不通过的不写
        r = await c.post("/api/repair/save", headers=write_headers(ctx),
                         json={"key": "assets", "text": f["text"] + "x: [", "expect": f["version"]})
        assert r.status_code == 400 and r.json()["ok"] is False
        # 指纹不对 409
        r = await c.post("/api/repair/save", headers=write_headers(ctx), json={"key": "assets", "text": good, "expect": "0" * 64})
        assert r.status_code == 409 and r.json()["reload"] is True
        # 通过：原子写、备份进 settings_history、配置读通、下一步回向导
        r = await c.post("/api/repair/save", headers=write_headers(ctx), json={"key": "assets", "text": good, "expect": f["version"]})
        assert r.status_code == 200, r.text
        got = r.json()
        assert got["ok"] is True and got["config_ok"] is True and got["next"] == "/setup"
        assert assets.read_text(encoding="utf-8") == good
        entry = setup_home / "data" / "settings_history" / got["history_id"]
        manifest = json.loads((entry / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["kind"] == "repair" and "[unclosed" in (entry / "assets.yaml").read_text(encoding="utf-8")
        assert ctx.config_error is None and ctx.settings is not None
        assert (await c.get("/setup")).status_code == 200

        # 撤销这次直接编辑：还原成坏的（修复页的撤销不要求还原后读得通），照实报告
        d = (await c.get("/api/repair")).json()
        assert d["ok"] is True and d["settings_undo"]["id"] == got["history_id"] and d["settings_undo"]["can_undo"]
        r = await c.post("/api/repair/undo", headers=write_headers(ctx), json={"kind": "settings", "expect_id": got["history_id"]})
        assert r.status_code == 200 and r.json()["config_ok"] is False
        assert "[unclosed" in assets.read_text(encoding="utf-8")
        assert (await c.get("/")).headers["location"] == "/setup/repair"


async def test_repair_rejects_unknown_keys_and_handles_theme_files(setup_home):
    ctx, _ = setup_ctx(setup_home)
    async with client(ctx) as c:
        for key in ("../.env", "theme:../../x", "theme:nope", "env"):
            r = await c.get("/api/repair/file", params={"key": key})
            assert r.status_code == 400, key
        d = (await c.get("/api/repair")).json()
        themes = [f["key"] for f in d["files"] if f["key"].startswith("theme:")]
        assert themes
        f = (await c.get("/api/repair/file", params={"key": themes[0]})).json()
        r = await c.post("/api/repair/validate", headers=write_headers(ctx),
                         json={"key": themes[0], "text": "name: [1, 2\n"})
        assert r.json()["ok"] is False
        r = await c.post("/api/repair/save", headers=write_headers(ctx),
                         json={"key": themes[0], "text": f["text"] + "\n# ok\n", "expect": f["version"]})
        assert r.status_code == 200 and r.json()["ok"] is True


async def test_repair_scope_undo_without_loadable_config(setup_home):
    """scope_history 的最近一次（持仓页加持仓之类）把配置改坏了：不需要配置读得通，按备份还原。"""
    assets = setup_home / "config" / "assets.yaml"
    good = assets.read_text(encoding="utf-8")
    entry = setup_home / "data" / "scope_history" / "20261213-000000-000000-add-XX"
    entry.mkdir(parents=True)
    (entry / "0-assets.yaml").write_text(good, encoding="utf-8")
    assets.write_text("assets: 3\n", encoding="utf-8")  # 结构不对（pydantic / merge_assets 报错）
    (entry / "manifest.json").write_text(json.dumps({
        "action": "add", "symbol": "XX", "summary": "加入持仓 XX", "at": "2026-12-13T00:00:00+00:00",
        "backups": {str(assets): "0-assets.yaml"}, "written": {str(assets): _sha(assets)}}), encoding="utf-8")
    ctx, _ = setup_ctx(setup_home)
    assert ctx.config_error
    async with client(ctx) as c:
        d = (await c.get("/api/repair")).json()
        assert d["scope_undo"]["can_undo"] and d["scope_undo"]["summary"] == "加入持仓 XX"
        r = await c.post("/api/repair/undo", headers=write_headers(ctx), json={"kind": "scope", "expect_id": "nope"})
        assert r.status_code == 409
        r = await c.post("/api/repair/undo", headers=write_headers(ctx),
                         json={"kind": "scope", "expect_id": d["scope_undo"]["id"]})
        assert r.status_code == 200 and r.json()["config_ok"] is True
    assert assets.read_text(encoding="utf-8") == good and not entry.exists()
    assert ctx.config_error is None


async def test_settings_page_marks_repair_entries(setup_home):
    """修复页直接编辑 assets.yaml 记进 settings_history：设置页的“最近一次修改”指向修复页，不能在设置页撤销。"""
    ctx, _ = setup_ctx(setup_home)
    async with client(ctx) as c:
        f = (await c.get("/api/repair/file", params={"key": "assets"})).json()
        r = await c.post("/api/repair/save", headers=write_headers(ctx),
                         json={"key": "assets", "text": f["text"] + "\n# note\n", "expect": f["version"]})
        assert r.json()["ok"]
        last = (await c.get("/api/settings")).json()["last_change"]
    assert last["can_undo"] is False and "修复页" in last["blocked"] and last["items"][0]["key"] == "file:assets.yaml"


async def test_repair_two_broken_files_can_be_fixed_one_by_one(setup_home):
    """两个文件同时坏了：整套永远读不通。这份自己的错没了、剩下的错都在别的文件上，就允许先存这份（others 报出还坏着的），
    这份还有自己的错照样不存。"""
    cfg_path, assets = setup_home / "config" / "settings.yaml", setup_home / "config" / "assets.yaml"
    good_cfg, good_assets = cfg_path.read_text(encoding="utf-8"), assets.read_text(encoding="utf-8")
    cfg_path.write_text("bogus_key: 1\n" + good_cfg, encoding="utf-8")  # pydantic：多余字段
    assets.write_text(good_assets + "\n  - [unclosed\n", encoding="utf-8")  # YAML 语法错
    ctx, _ = setup_ctx(setup_home)
    async with client(ctx) as c:
        f = (await c.get("/api/repair/file", params={"key": "assets"})).json()
        v = (await c.post("/api/repair/validate", headers=write_headers(ctx), json={"key": "assets", "text": good_assets})).json()
        assert v["ok"] is False and v["own_ok"] is True and v["others"] == ["settings"]
        v = (await c.post("/api/repair/validate", headers=write_headers(ctx), json={"key": "assets", "text": f["text"]})).json()
        assert v["own_ok"] is False and v["others"] == []
        r = await c.post("/api/repair/save", headers=write_headers(ctx), json={"key": "assets", "text": f["text"] + "x", "expect": f["version"]})
        assert r.status_code == 400 and "[unclosed" in assets.read_text(encoding="utf-8")
        r = await c.post("/api/repair/save", headers=write_headers(ctx), json={"key": "assets", "text": good_assets, "expect": f["version"]})
        assert r.status_code == 200, r.text
        got = r.json()
        assert got["ok"] is True and got["config_ok"] is False and got["others"] == ["settings"] and got["history_id"]
        assert assets.read_text(encoding="utf-8") == good_assets
        d = (await c.get("/api/repair")).json()
        assert [x["key"] for x in d["files"] if x["suspect"]] == ["settings"]
        # 再修 settings：读通了，回向导
        f = (await c.get("/api/repair/file", params={"key": "settings"})).json()
        r = await c.post("/api/repair/save", headers=write_headers(ctx), json={"key": "settings", "text": good_cfg, "expect": f["version"]})
        got = r.json()
        assert got["ok"] is True and got["config_ok"] is True and got["others"] == [] and got["next"] == "/setup"
    assert ctx.config_error is None


# ───────── 页面骨架：脚本用到的 DOM 钩子、样式和脚本带版本号 ─────────

WEB_DIR = Path(__file__).resolve().parents[1] / "src" / "tickersentinel" / "web"
JS_CREATED_IDS = {"sw-title", "rp-editor"}  # 脚本自己建的


def _ids_used_by(script: str) -> set[str]:
    import re

    text = (WEB_DIR / "static/js" / script).read_text(encoding="utf-8")
    return set(re.findall(r"getElementById\(\"([\w-]+)\"\)", text))


async def test_setup_page_skeleton_has_script_hooks(setup_home):
    import re

    ctx, _ = setup_ctx(setup_home)
    async with client(ctx) as c:
        html = (await c.get("/setup")).text
        in_app = (await c.get("/setup", headers={"Cookie": "tsen_shell=1"})).text
    for asset in ("css/setup.css", "css/holdings.css", "css/feishu-bind.css", "js/feishu-bind.js", "js/holdings.js", "js/setup.js"):
        assert f"/static/{asset}?v=" in html, asset
    # 绑定组件、持仓页脚本在向导脚本之前
    assert html.find("/static/js/feishu-bind.js?v=") < html.find("/static/js/holdings.js?v=") < html.find("/static/js/setup.js?v=")
    used = _ids_used_by("setup.js") | _ids_used_by("holdings.js") | _ids_used_by("app.js")
    for el_id in used - JS_CREATED_IDS:
        assert f'id="{el_id}"' in html, el_id
    assert re.search(r'id="setup-root"[^>]*data-mode="setup"', html) and 'data-in-app="0"' in html
    assert re.search(r'id="sw-holdings"[^>]*\bhidden\b', html)
    assert re.search(r'id="holdings-root"[^>]*data-replay-days="\d+"', html)
    assert 'data-in-app="1"' in in_app
    # 英文界面：骨架上的文字换成英文
    async with client(ctx) as c:
        en = (await c.get("/setup?lang=en")).text
    assert "Skip the wizard" in en and "Next" in en


async def test_repair_page_skeleton_has_script_hooks(setup_home):
    assets = setup_home / "config" / "assets.yaml"
    assets.write_text(assets.read_text(encoding="utf-8") + "\n  - [unclosed\n", encoding="utf-8")
    ctx, _ = setup_ctx(setup_home)
    async with client(ctx) as c:
        html = (await c.get("/setup/repair")).text
    assert "/static/css/setup.css?v=" in html and "/static/js/repair.js?v=" in html
    for el_id in (_ids_used_by("repair.js") | _ids_used_by("app.js")) - JS_CREATED_IDS:
        assert f'id="{el_id}"' in html, el_id
    assert 'data-error="' in html and 'data-mode="setup"' in html
    # 配置读得通时没有报错横幅（repair.js 读不到它就不管）
    assets.write_text(assets.read_text(encoding="utf-8").replace("\n  - [unclosed\n", ""), encoding="utf-8")
    ctx, _ = setup_ctx(setup_home)
    async with client(ctx) as c:
        html = (await c.get("/setup/repair")).text
    assert 'id="repair-root"' in html and 'id="repair-error"' not in html


async def test_settings_page_loads_feishu_bind_component(setup_home):
    ctx, _ = setup_ctx(setup_home)
    async with client(ctx) as c:
        html = (await c.get("/settings")).text
    assert html.find("/static/js/feishu-bind.js?v=") < html.find("/static/js/settings.js?v=")
    assert "/static/css/feishu-bind.css?v=" in html
    settings_js = (WEB_DIR / "static/js/settings.js").read_text(encoding="utf-8")
    assert '"data-feishu-bind"' in settings_js and "TsenFeishuBind.mount" in settings_js and "TsenFeishuBind.sendTest" in settings_js
    bind_js = (WEB_DIR / "static/js/feishu-bind.js").read_text(encoding="utf-8")
    for needle in ("/api/feishu/guide", "/api/feishu/bind/start", "/confirm", "/cancel", "/api/feishu/test", "window.TsenFeishuBind"):
        assert needle in bind_js, needle
    setup_js = (WEB_DIR / "static/js/setup.js").read_text(encoding="utf-8")
    assert 'native.call("start"' in setup_js and "/api/setup/complete" in setup_js and "/api/setup/skip" in setup_js


def test_new_css_uses_only_color_variables():
    import re

    for name in ("setup.css", "feishu-bind.css", "ui.css"):
        css = (WEB_DIR / "static/css" / name).read_text(encoding="utf-8")
        assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(", css), name


def test_repair_save_never_breaks_a_loadable_config(setup_home):
    """配置读得通时，改一份文件让报错归到别的文件上（settings.yaml 里多写一个和 themes/ 同名的主题），不能当“这一份改好了”写进去
    （2026-12-13 复查）；本来就读不通时，改完后多出来的、别的文件原来没有的错也不行。"""
    import yaml

    from tickersentinel.web import repair_data as rp

    cfg = setup_home / "config" / "settings.yaml"
    cs = rp.ConfigSet(cfg, setup_home / "config" / "assets.yaml", setup_home / "config" / "themes", setup_home / "data")
    assert rp.try_load(cs) is None
    theme = sorted((setup_home / "config" / "themes").glob("*.yaml"))[0].stem
    d = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    d.setdefault("universe", {}).setdefault("themes", {})[theme] = {"name": "x"}
    new = yaml.safe_dump(d, allow_unicode=True)
    v = rp.validate(cs, "settings", new)
    assert v["ok"] is False and v["own_ok"] is False and v["others"] == []
    before = cfg.read_bytes()
    got = rp.save(cs, "settings", new, _sha(cfg))
    assert got["ok"] is False and got["history_id"] is None and cfg.read_bytes() == before
    assert rp.try_load(cs) is None

    # 本来就读不通（assets.yaml 的结构错）：同样的改动把错推到主题文件上（原来没错的文件）也不行
    assets = setup_home / "config" / "assets.yaml"
    a = yaml.safe_load(assets.read_text(encoding="utf-8"))
    a["defaults"]["us_equity"]["z"] = "abc"
    assets.write_text(yaml.safe_dump(a, allow_unicode=True), encoding="utf-8")
    assert set(rp._suspects(cs, rp.try_load(cs))) == {"assets"}
    v = rp.validate(cs, "settings", new)
    assert v["own_ok"] is False and v["others"] == []


def test_migrate_into_a_fresh_init_home_marks_setup_done(tmp_path):
    """先 tsen init（写了 setup.json = 没走完）、再 tsen migrate 到同一个目录：搬来的是老用户的配置，向导记为已完成。"""
    src = tmp_path / "src"
    shutil.copytree(make_home(tmp_path) / "config", src / "config.local")
    (src / ".env").write_text("TICKERSENTINEL_SETTINGS=config.local/settings.yaml\n", encoding="utf-8")
    dst = tmp_path / "dst"
    init_home(dst)
    assert setup_state.status(dst) == "pending"
    migrate_home(src, dst)
    assert setup_state.status(dst) == "done"


def test_repair_save_and_undo_write_through_symlinks(setup_home, tmp_path):
    """settings.yaml / 主题文件是符号链接（放在 dotfiles 里）：修复页保存、撤销改链接指向的文件，链接不被拆成普通文件。"""
    from tickersentinel.web import repair_data as rp

    cfg = setup_home / "config" / "settings.yaml"
    real = tmp_path / "dotfiles" / "settings.yaml"
    real.parent.mkdir()
    shutil.move(cfg, real)
    cfg.symlink_to(real)
    cs = rp.ConfigSet(cfg, setup_home / "config" / "assets.yaml", setup_home / "config" / "themes", setup_home / "data")
    orig = real.read_text(encoding="utf-8")
    new = orig + "\n# 修复页加的一行\n"
    got = rp.save(cs, "settings", new, _sha(cfg))
    assert got["ok"] is True and got["history_id"]
    assert cfg.is_symlink() and real.read_text(encoding="utf-8") == new
    last = rp.settings_last(cs)
    assert last["can_undo"] is True, last
    rp.undo_settings(cs, last["id"])
    assert cfg.is_symlink() and real.read_text(encoding="utf-8") == orig

    theme = sorted((setup_home / "config" / "themes").glob("*.yaml"))[0]
    real_theme = tmp_path / "dotfiles" / theme.name
    shutil.move(theme, real_theme)
    theme.symlink_to(real_theme)
    text = real_theme.read_text(encoding="utf-8") + "\n# x\n"
    got = rp.save(cs, f"theme:{theme.stem}", text, _sha(theme))
    assert got["ok"] is True and theme.is_symlink() and real_theme.read_text(encoding="utf-8") == text
    assert rp.settings_last(cs)["can_undo"] is True  # manifest 记配置里的路径：归属核对照样通过


def test_repair_save_of_scope_files_takes_the_scope_lock(setup_home, monkeypatch):
    """修复页直接保存 assets.yaml / themes/ 时也拿 ScopeEditor 的锁（scope_history/.lock），先 scope 后 settings；
    settings.yaml 只拿 settings_history 的锁。"""
    from tickersentinel.web import repair_data as rp

    taken: list[str] = []
    real_lock = rp._lock

    def spy(directory):
        taken.append(Path(directory).name)
        return real_lock(directory)

    monkeypatch.setattr(rp, "_lock", spy)
    cs = rp.ConfigSet(setup_home / "config" / "settings.yaml", setup_home / "config" / "assets.yaml",
                      setup_home / "config" / "themes", setup_home / "data")
    assets = cs.assets
    rp.save(cs, "assets", assets.read_text(encoding="utf-8") + "\n# x\n", _sha(assets))
    assert taken == [rp.SCOPE_HISTORY, rp.SETTINGS_HISTORY]
    taken.clear()
    rp.save(cs, "settings", cs.settings.read_text(encoding="utf-8") + "\n# x\n", _sha(cs.settings))
    assert taken == [rp.SETTINGS_HISTORY]


def test_repair_save_blocks_while_scope_editor_holds_its_lock(setup_home):
    """另一个进程（这里用另一个打开的文件描述）持着 scope_history/.lock：修复页保存 assets.yaml 要等它放开。"""
    import fcntl
    import threading

    from tickersentinel.web import repair_data as rp

    cs = rp.ConfigSet(setup_home / "config" / "settings.yaml", setup_home / "config" / "assets.yaml",
                      setup_home / "config" / "themes", setup_home / "data")
    lock_dir = cs.data_dir / rp.SCOPE_HISTORY
    lock_dir.mkdir(parents=True, exist_ok=True)
    fh = open(lock_dir / rp.LOCK_FILE, "a+")
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    done = threading.Event()
    text = cs.assets.read_text(encoding="utf-8") + "\n# x\n"
    th = threading.Thread(target=lambda: (rp.save(cs, "assets", text, _sha(cs.assets)), done.set()))
    th.start()
    try:
        assert not done.wait(0.3)  # 还在等锁
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()
    th.join(5)
    assert done.is_set() and cs.assets.read_text(encoding="utf-8") == text


def test_migrate_marks_setup_done_only_when_the_active_config_came_from_source(tmp_path):
    """init → 向导改了 config/settings.yaml → migrate 一个用自己 config/ 的旧目录：.env 换过来了，config/ 因为改过被跳过，
    生效的还是向导改了一半的示例——不能把向导标成已完成。加 --force 搬过来以后才算。"""
    src = tmp_path / "src"
    shutil.copytree(make_home(tmp_path) / "config", src / "config")
    s = src / "config" / "settings.yaml"
    s.write_text(s.read_text(encoding="utf-8") + "\n# 老用户改过的配置\n", encoding="utf-8")
    (src / ".env").write_text("FINNHUB_API_KEY=x\n", encoding="utf-8")
    dst = tmp_path / "dst"
    init_home(dst)
    p = dst / "config" / "settings.yaml"
    p.write_text(p.read_text(encoding="utf-8") + "\n# 向导写的\n", encoding="utf-8")
    lines = migrate_home(src, dst)
    assert any("跳过" in x for x in lines)
    assert setup_state.status(dst) == "pending"
    assert any("仍记为没走完" in x for x in lines)
    migrate_home(src, dst, force=True)
    assert setup_state.status(dst) == "done"
