"""设置页的接口（web/pages/settings.py、web/settings_data.py；设置界面第 2 段）。

- GET /api/settings 的结构；密钥从不出现在任何响应 / 日志里。
- plan 不写文件；save 写对文件（config.local 布局）、嵌入模式下 hot 项立即生效、restart 项进 /api/status 的 restart_required；
  单独运行只写文件；预览 409；没 token 403；冲突 409；校验失败 400 带 key；.env 成功 + settings.yaml 失败的说明；undo。
- 大模型档案：LM Studio 自动关思考、被任务引用的不能删、任务引用不存在的档案 400、档案带的 key 写进它的 api_key_env。
- 探针、体检：换成假的 checks.probe_* / CHECKS，只测接口语义和超时。
- 在 app 里打开的识别（User-Agent / cookie）；字段表、ENV_KEYS 的英文都收进了词表。

全部离线；配置一律是 tmp 里的副本（tests/fixtures/config 不能被写）。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil

import pytest

pytest.importorskip("fastapi")

from tickersentinel import checks, settings_schema  # noqa: E402
from tickersentinel.config import load_settings  # noqa: E402
from tickersentinel.secrets_store import ENV_KEYS, EnvFile  # noqa: E402
from tickersentinel.settings_store import SettingsEditor, SettingsError  # noqa: E402
from tickersentinel.storage import Storage  # noqa: E402
from tickersentinel.web import common  # noqa: E402
from tickersentinel.web.i18n_en import EN  # noqa: E402
from tickersentinel.web.pages import settings as page  # noqa: E402

from conftest import TEST_CONFIG  # noqa: E402
import test_settings_apply as _apply  # noqa: E402
from web_support import client, make_ctx, write_headers  # noqa: E402

CJK = re.compile(r"[　-〿一-鿿＀-￯]")
FINNHUB = "fh-secret-value-1234567890"
ANTHROPIC = "sk-ant-known-secret-abcdefghijkl"
FEISHU_SECRET = "feishu-app-secret-zzzz9999"
ENV_TEXT = (f"FINNHUB_API_KEY={FINNHUB}\nANTHROPIC_API_KEY={ANTHROPIC}\nFEISHU_APP_SECRET={FEISHU_SECRET}\n"
            "FEISHU_CHAT_ID=oc_abc\nSEC_EDGAR_USER_AGENT='tickersentinel me@example.com'\n")
SECRETS = (FINNHUB, ANTHROPIC, FEISHU_SECRET)

# 夹具：tmp 里的配置副本、离线的 App（和 tests/test_settings_apply.py 同一套）
cfg_copy = _apply.cfg_copy
make_app = _apply.make_app


@pytest.fixture(autouse=True)
def keep_environ():
    """嵌入模式保存 .env 后 App.reload_env 会改 os.environ：测完还原。"""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


def _sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _copy_config(tmp_path, name: str = "config"):
    """测试配置的副本（库、日志路径换到 tmp），返回 settings.yaml 的路径。"""
    dst = tmp_path / name
    shutil.copytree(TEST_CONFIG.parent, dst)
    cfg = dst / "settings.yaml"
    text = cfg.read_text(encoding="utf-8")
    text = text.replace("sqlite_path: data/tickersentinel.sqlite3", f"sqlite_path: {tmp_path / 'data' / 'db.sqlite3'}")
    text = text.replace("console_log_path: data/outbox.log", f"console_log_path: {tmp_path / 'data' / 'outbox.log'}")
    cfg.write_text(text, encoding="utf-8")
    return cfg


@pytest.fixture
def standalone(tmp_path, monkeypatch):
    """单独运行的网页（没有 App）：tmp 里的配置副本 + tmp 里的 .env。"""
    for var in ("TICKERSENTINEL_SETTINGS", "TICKERSENTINEL_ASSETS", "TICKERSENTINEL_THEMES"):
        monkeypatch.delenv(var, raising=False)
    cfg = _copy_config(tmp_path)
    s = load_settings(cfg, load_env=False)
    env = tmp_path / ".env"
    env.write_text(ENV_TEXT, encoding="utf-8")

    def make(mode: str = "standalone"):
        ctx = make_ctx(s, storage=Storage(":memory:"), mode=mode)
        ctx.env_path = env
        return ctx

    return make, cfg, env


async def _get(c, **kw):
    r = await c.get("/api/settings", **kw)
    assert r.status_code == 200, r.text
    return r.json()


# ───────── GET ─────────


async def test_get_structure(standalone):
    make, cfg, env = standalone
    ctx = make()
    async with client(ctx) as c:
        d = await _get(c)
    assert d["mode"] == "standalone" and d["readonly"] is False and d["in_app"] is False
    assert d["base"] == _sha(cfg)
    assert [g["key"] for g in d["groups"]] == [g for g, _ in settings_schema.GROUPS]
    by = {f["key"]: f for f in d["fields"]}
    assert list(by) == [f.key for f in settings_schema.FIELDS]
    iv = by["monitor.interval_seconds"]
    assert iv["value"] == 60 and iv["in_file"] is True and iv["default"] == 60 and iv["running"] is None
    assert iv["apply"] == "restart" and iv["min"] == 10
    up = by["web.up_color"]
    assert up["in_file"] is False and up["apply"] == "hot" and up["choices"][0] == {"value": "red", "label": "红涨绿跌"}
    assert by["briefs.weekly.day_of_week"]["choices"][0]["label"] == "周一"
    assert by["sources.prices.official_closes"]["missing"] == ["ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY"]
    assert by["sources.news.finnhub.enabled"]["missing"] == []
    provs = {p["name"]: p for p in d["llm"]["providers"]}
    assert provs["local"]["type"] == "lmstudio" and provs["local"]["is_local"] and provs["local"]["needs_key"] is False
    assert provs["local"]["used_by"] == ["brief", "attribution", "events", "chat"]
    assert provs["anthropic"]["key_set"] is True and provs["anthropic"]["key_tail"] == ANTHROPIC[-4:]
    assert provs["openai"]["type"] == "openai" and provs["openai"]["key_set"] is False
    assert provs["claude_research"]["builtin"] is True and provs["local"]["builtin"] is False
    assert provs["local"]["config"]["reasoning_effort"] == "none"
    assert d["llm"]["tasks"]["brief"] == ["local"] and d["llm"]["task_labels"]["attribution"] == "异动归因"
    assert d["llm"]["running"] is None
    sec = {s["name"]: s for s in d["secrets"]}
    assert sec["FINNHUB_API_KEY"] == {**sec["FINNHUB_API_KEY"], "set": True, "tail": FINNHUB[-4:], "value": None}
    assert sec["FEISHU_CHAT_ID"]["value"] == "oc_abc" and sec["FEISHU_CHAT_ID"]["secret"] is False
    assert sec["OPENDART_API_KEY"]["set"] is False
    assert d["contact_email"] == "me@example.com"
    assert d["pending_restart"] == [] and d["last_change"] is None and d["heartbeat"] is None


async def test_secrets_never_leave_the_kernel(standalone, caplog, monkeypatch):
    make, cfg, env = standalone
    ctx = make()
    caplog.set_level(logging.DEBUG)
    new_key = "sk-ant-brand-new-secret-0000111122223333"
    seen = []

    async def fake_finnhub(key, **kw):
        seen.append(key)
        return checks.Check("news.probe.finnhub", "news", "bad", "Finnhub", f"HTTP 401 for token={key}")

    monkeypatch.setattr(checks, "probe_finnhub", fake_finnhub)
    async with client(ctx) as c:
        texts = [(await c.get("/api/settings")).text]
        r = await c.post("/api/settings/plan", headers=write_headers(ctx), json={"secrets": {"ANTHROPIC_API_KEY": new_key}})
        texts.append(r.text)
        assert r.json()["secrets"] == [{"name": "ANTHROPIC_API_KEY", "label": "Anthropic API Key", "action": "set"}]
        r = await c.post("/api/settings/save", headers=write_headers(ctx), json={"secrets": {"ANTHROPIC_API_KEY": new_key}})
        assert r.status_code == 200, r.text
        texts.append(r.text)
        texts.append((await c.get("/api/settings")).text)
        r = await c.post("/api/settings/test", headers=write_headers(ctx), json={"target": "finnhub"})
        texts.append(r.text)
        # 格式不对的值：说明里只有变量名
        r = await c.post("/api/settings/save", headers=write_headers(ctx), json={"secrets": {"FEISHU_CHAT_ID": "bad\nvalue"}})
        assert r.status_code == 400 and r.json()["key"] == "FEISHU_CHAT_ID"
        texts.append(r.text)
    assert seen == [FINNHUB]  # 没给 key 时用 .env 里已有的
    assert EnvFile(env).values()["ANTHROPIC_API_KEY"] == new_key
    blob = "\n".join(texts) + caplog.text
    for value in (*SECRETS, new_key):
        assert value not in blob
    assert "***" in texts[4]


# ───────── plan / save ─────────


async def test_plan_does_not_write(standalone):
    make, cfg, env = standalone
    ctx = make()
    before, env_before = cfg.read_bytes(), env.read_bytes()
    async with client(ctx) as c:
        r = await c.post("/api/settings/plan", headers=write_headers(ctx),
                         json={"patch": {"monitor.interval_seconds": "120", "web.up_color": "green",
                                         "briefs.premarket.time": "07:30"},  # 和原来一样：不列
                               "contact_email": "new@example.com"})
    assert r.status_code == 200, r.text
    d = r.json()
    items = {i["key"]: i for i in d["items"]}
    assert items["monitor.interval_seconds"] == {"key": "monitor.interval_seconds", "label": "检测频率（秒）", "old": 60,
                                                 "new": 120, "apply": "restart"}
    assert items["web.up_color"]["apply"] == "hot" and "briefs.premarket.time" not in items
    assert {s["name"]: s["action"] for s in d["secrets"]} == {"SEC_EDGAR_USER_AGENT": "set", "BLS_USER_AGENT": "set"}
    sec = {s["name"]: s for s in d["secrets"]}
    assert sec["SEC_EDGAR_USER_AGENT"]["old"] == "tickersentinel me@example.com"
    assert sec["BLS_USER_AGENT"]["new"] == "tickersentinel new@example.com"
    assert cfg.read_bytes() == before and env.read_bytes() == env_before


async def test_save_writes_the_config_local_layout(tmp_path, monkeypatch):
    decoy = _copy_config(tmp_path, "config")
    local = _copy_config(tmp_path, "config.local")
    monkeypatch.setenv("TICKERSENTINEL_SETTINGS", str(local))
    for var in ("TICKERSENTINEL_ASSETS", "TICKERSENTINEL_THEMES"):
        monkeypatch.delenv(var, raising=False)
    s = load_settings(load_env=False)
    assert s.paths[0] == local
    ctx = make_ctx(s, mode="standalone")
    ctx.env_path = tmp_path / ".env"
    decoy_before = decoy.read_bytes()
    async with client(ctx) as c:
        d = await _get(c)
        assert d["settings_path"].endswith("settings.yaml")
        r = await c.post("/api/settings/save", headers=write_headers(ctx),
                         json={"patch": {"monitor.interval_seconds": 90, "web.up_color": "green"}, "expect_base": d["base"]})
        assert r.status_code == 200, r.text
        res = r.json()
    assert "interval_seconds: 90" in local.read_text(encoding="utf-8")
    assert decoy.read_bytes() == decoy_before
    # 单独运行：只写文件，本进程的设置不动；按字段表分“立即生效 / 要重启”
    assert ctx.settings.monitor.interval_seconds == 60
    assert [a["key"] for a in res["applied"]] == ["web.up_color"]
    assert [a["key"] for a in res["restart"]] == ["monitor.interval_seconds"]
    assert res["note"] == "已写入。盯盘没在运行：下次启动时生效。" and res["base"] == _sha(local)
    assert res["last_change"]["can_undo"] is True and len(res["last_change"]["items"]) == 2


async def test_embedded_save_applies_hot_and_marks_restart(make_app, tmp_path):
    app = make_app(env_text=ENV_TEXT)
    ctx = app.web_context("embedded")
    assert ctx.app is app and ctx.env_path == tmp_path / ".env"
    async with client(ctx) as c:
        d = await _get(c)
        by = {f["key"]: f for f in d["fields"]}
        assert by["monitor.interval_seconds"]["running"] == 60
        # worktree 沙盒式的运行时覆盖：running 和 value 不同，但不是“要重启”
        assert by["notify.provider"]["overridden"] is True and by["notify.provider"]["running"] == "console"
        assert d["llm"]["running"]["brief"].startswith("local(")
        r = await c.post("/api/settings/save", headers=write_headers(ctx),
                         json={"patch": {"web.up_color": "green", "monitor.interval_seconds": 120},
                               "secrets": {"FINNHUB_API_KEY": "fh-another-secret-555566667777"},
                               "expect_base": d["base"]})
        assert r.status_code == 200, r.text
        res = r.json()
        assert app.settings.web.up_color == "green"  # hot：本进程立即生效
        assert app.settings.monitor.interval_seconds == 60  # restart：运行中不变
        assert {a["key"] for a in res["applied"]} == {"web.up_color"}
        assert {a["key"] for a in res["restart"]} == {"monitor.interval_seconds", "env:FINNHUB_API_KEY"}
        assert res["note"] == "已生效 1 项；2 项要重启盯盘才生效"
        assert os.environ.get("FINNHUB_API_KEY") == "fh-another-secret-555566667777"  # reload_env 立刻读到
        st = (await c.get("/api/status")).json()
        assert st["restart_required"] == ["monitor.interval_seconds", "env:FINNHUB_API_KEY"]
        assert st["restart_required_labels"] == ["检测频率（秒）", "Finnhub API Key"]
        d2 = await _get(c)
        assert d2["pending_restart"] == st["restart_required"]
        by = {f["key"]: f for f in d2["fields"]}
        assert by["monitor.interval_seconds"]["value"] == 120 and by["monitor.interval_seconds"]["running"] == 60
        # 改回原值：不再要重启
        r = await c.post("/api/settings/save", headers=write_headers(ctx),
                         json={"patch": {"monitor.interval_seconds": 60}, "expect_base": d2["base"]})
        assert r.status_code == 200, r.text
        assert "monitor.interval_seconds" not in r.json()["pending_restart"]


async def test_preview_refuses_writes_and_missing_token_is_403(standalone):
    make, cfg, env = standalone
    ctx = make("preview")
    before = cfg.read_bytes()
    async with client(ctx) as c:
        d = await _get(c)
        assert d["readonly"] is True and d["mode"] == "preview"
        r = await c.post("/api/settings/plan", headers=write_headers(ctx), json={"patch": {"monitor.interval_seconds": 90}})
        assert r.status_code == 200  # 出方案不写，预览里也能看
        r = await c.post("/api/settings/save", headers=write_headers(ctx),
                         json={"patch": {"monitor.interval_seconds": 90}, "expect_base": d["base"]})
        assert r.status_code == 409
        r = await c.post("/api/settings/undo", headers=write_headers(ctx), json={"expect_id": "x"})
        assert r.status_code == 409
    ctx2 = make()
    async with client(ctx2) as c:
        r = await c.post("/api/settings/save", json={"patch": {"monitor.interval_seconds": 90}})
        assert r.status_code == 403
    assert cfg.read_bytes() == before


async def test_conflict_and_validation(standalone):
    make, cfg, env = standalone
    ctx = make()
    async with client(ctx) as c:
        d = await _get(c)
        cfg.write_text(cfg.read_text(encoding="utf-8") + "\n# 别处改了一下\n", encoding="utf-8")
        env_before = env.read_bytes()
        r = await c.post("/api/settings/save", headers=write_headers(ctx),
                         json={"patch": {"monitor.interval_seconds": 90}, "secrets": {"OPENDART_API_KEY": "dart-key-123456789012"},
                               "expect_base": d["base"]})
        assert r.status_code == 409 and r.json()["reload"] is True
        assert env.read_bytes() == env_before  # 冲突时 .env 也没动
        base = (await _get(c))["base"]
        for patch, key in [({"monitor.interval_seconds": 5}, "monitor.interval_seconds"),
                           ({"briefs.premarket.time": "25:99"}, "briefs.premarket.time"),
                           ({"timezone": "America"}, "timezone"),
                           ({"storage.sqlite_path": "x"}, "storage.sqlite_path"),
                           ({"web.up_color": "blue"}, "web.up_color")]:
            r = await c.post("/api/settings/save", headers=write_headers(ctx), json={"patch": patch, "expect_base": base})
            assert r.status_code == 400, (patch, r.text)
            assert r.json()["key"] == key, (patch, r.json())
        r = await c.post("/api/settings/save", headers=write_headers(ctx), json={"contact_email": "not-an-email"})
        assert r.status_code == 400 and r.json()["key"] == "contact_email"
    assert _sha(cfg) == base


async def test_env_saved_but_settings_failed(standalone, monkeypatch):
    make, cfg, env = standalone
    ctx = make()

    def boom(self, change, *, expect_base):
        raise SettingsError("写入后配置读不通，已还原：测试")

    monkeypatch.setattr(SettingsEditor, "commit", boom)
    async with client(ctx) as c:
        d = await _get(c)
        r = await c.post("/api/settings/save", headers=write_headers(ctx),
                         json={"patch": {"monitor.interval_seconds": 90}, "secrets": {"OPENDART_API_KEY": "dart-key-123456789012"},
                               "expect_base": d["base"]})
    assert r.status_code == 400
    body = r.json()
    assert body["detail"].startswith("密钥已保存，其余没保存") and body["secrets_saved"] == ["OPENDART_API_KEY"]
    assert "dart-key-123456789012" not in r.text
    assert EnvFile(env).values()["OPENDART_API_KEY"] == "dart-key-123456789012"
    assert "interval_seconds: 90" not in cfg.read_text(encoding="utf-8")


async def test_undo(standalone):
    make, cfg, env = standalone
    ctx = make()
    original = cfg.read_bytes()
    async with client(ctx) as c:
        d = await _get(c)
        r = await c.post("/api/settings/save", headers=write_headers(ctx),
                         json={"patch": {"monitor.merge_minutes": 3, "llm.reader_profile": None}, "expect_base": d["base"]})
        assert r.status_code == 200, r.text
        last = r.json()["last_change"]
        assert {i["key"] for i in last["items"]} == {"monitor.merge_minutes", "llm.reader_profile"}
        r = await c.post("/api/settings/undo", headers=write_headers(ctx), json={"expect_id": "nope"})
        assert r.status_code == 409 and r.json()["reload"] is True
        r = await c.post("/api/settings/undo", headers=write_headers(ctx), json={"expect_id": last["id"]})
        assert r.status_code == 200, r.text
        assert r.json()["undone"] == last["id"] and r.json()["last_change"] is None
        assert cfg.read_bytes() == original
        # 撤销之后文件又改过：拒绝
        d = await _get(c)
        r = await c.post("/api/settings/save", headers=write_headers(ctx),
                         json={"patch": {"monitor.merge_minutes": 4}, "expect_base": d["base"]})
        cfg.write_text(cfg.read_text(encoding="utf-8") + "# x\n", encoding="utf-8")
        d = await _get(c)
        assert d["last_change"]["can_undo"] is False and d["last_change"]["blocked"]
        r = await c.post("/api/settings/undo", headers=write_headers(ctx), json={"expect_id": d["last_change"]["id"]})
        assert r.status_code == 409


async def test_restore_default_removes_the_key(standalone):
    make, cfg, env = standalone
    ctx = make()
    async with client(ctx) as c:
        d = await _get(c)
        f = next(x for x in d["fields"] if x["key"] == "llm.reader_profile")
        assert f["in_file"] is True and f["value"] != f["default"]
        r = await c.post("/api/settings/save", headers=write_headers(ctx),
                         json={"patch": {"llm.reader_profile": None}, "expect_base": d["base"]})
        assert r.status_code == 200, r.text
        # 文件里写着、但就等于默认值的：恢复默认不算改动（生效值不变），不写
        r = await c.post("/api/settings/plan", headers=write_headers(ctx), json={"patch": {"monitor.interval_seconds": None}})
        assert r.json()["items"] == []
        d = await _get(c)
    f = next(x for x in d["fields"] if x["key"] == "llm.reader_profile")
    assert f["in_file"] is False and f["value"] == f["default"]
    assert "reader_profile" not in cfg.read_text(encoding="utf-8").split("# 读者画像")[1].splitlines()[1]


# ───────── 大模型档案 ─────────


async def test_llm_profiles(standalone):
    make, cfg, env = standalone
    ctx = make()
    async with client(ctx) as c:
        d = await _get(c)
        providers = {p["name"]: p for p in d["llm"]["providers"]}
        # 前端原样回传 GET 给的行（带显示字段），再加两个新的
        sent = {name: dict(p) for name, p in providers.items() if name != "claude_research"}
        sent["studio2"] = {"kind": "openai_compat", "base_url": "http://127.0.0.1:1234/v1", "model": "qwen/qwen3-8b",
                           "lmstudio": True}
        sent["deepseek"] = {"kind": "openai_compat", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat",
                            "key": "ds-secret-key-000011112222"}
        tasks = {**d["llm"]["tasks"], "chat": ["local", "studio2"]}
        r = await c.post("/api/settings/plan", headers=write_headers(ctx), json={"llm": {"providers": sent, "tasks": tasks}})
        assert r.status_code == 200, r.text
        keys = {i["key"] for i in r.json()["items"]}
        assert keys == {"llm.providers.studio2", "llm.providers.deepseek", "llm.tasks.chat"}
        assert r.json()["secrets"] == [{"name": "DEEPSEEK_API_KEY", "label": "DEEPSEEK_API_KEY", "action": "set"}]
        r = await c.post("/api/settings/save", headers=write_headers(ctx),
                         json={"llm": {"providers": sent, "tasks": tasks}, "expect_base": d["base"]})
        assert r.status_code == 200, r.text
        assert "ds-secret-key" not in r.text
        assert all(a["label"] for a in r.json()["applied"]) and not r.json()["restart"]  # 大模型一律热应用
        disk = SettingsEditor(ctx.settings).effective()
        assert disk["llm.providers"]["studio2"]["reasoning_effort"] == "none"  # LM Studio 自动关思考
        assert disk["llm.providers"]["deepseek"]["api_key_env"] == "DEEPSEEK_API_KEY"
        assert "claude_research" in disk["llm.providers"]  # 内置的没传也不删
        assert EnvFile(env).values()["DEEPSEEK_API_KEY"] == "ds-secret-key-000011112222"
        d = await _get(c)
        ds = next(p for p in d["llm"]["providers"] if p["name"] == "deepseek")
        assert ds["key_set"] is True and ds["type"] == "compat" and ds["is_local"] is False
        # 被任务引用的不能删
        base = d["base"]
        without_local = {n: p for n, p in sent.items() if n != "local"}
        r = await c.post("/api/settings/plan", headers=write_headers(ctx), json={"llm": {"providers": without_local}})
        assert r.status_code == 400 and r.json()["key"] == "llm.providers.local"
        # 任务引用不存在的档案
        r = await c.post("/api/settings/save", headers=write_headers(ctx),
                         json={"llm": {"tasks": {"brief": ["ghost"]}}, "expect_base": base})
        assert r.status_code == 400 and r.json()["key"] == "llm.tasks.brief"
        r = await c.post("/api/settings/plan", headers=write_headers(ctx), json={"llm": {"tasks": {"nope": []}}})
        assert r.status_code == 400 and r.json()["key"] == "llm.tasks.nope"
        # 同时拿掉任务里的引用就能删
        tasks2 = {k: [n for n in v if n != "studio2"] for k, v in tasks.items()}
        no_studio = {n: p for n, p in sent.items() if n != "studio2"}
        r = await c.post("/api/settings/plan", headers=write_headers(ctx),
                         json={"llm": {"providers": no_studio, "tasks": tasks2}})
        assert r.status_code == 200 and {"llm.providers.studio2", "llm.tasks.chat"} <= {i["key"] for i in r.json()["items"]}


async def test_llm_profile_with_hand_written_key_name(standalone):
    """手写配置里档案的 api_key_env 不是 *_API_KEY（DEEPSEEK_TOKEN）：设置页看得到填了没有、能改它的值；
    界面上新建 / 改成这种名字的档案 400（.env 只放行 *_API_KEY）。"""
    make, cfg, env = standalone
    token = "ds-token-secret-000011112222"
    env.write_text(ENV_TEXT + f"DEEPSEEK_TOKEN={token}\n", encoding="utf-8")
    text = cfg.read_text(encoding="utf-8")
    text = text.replace("  providers:\n", "  providers:\n    deepseek:\n      kind: openai_compat\n"
                        "      base_url: https://api.deepseek.com/v1\n      model: deepseek-chat\n"
                        "      api_key_env: DEEPSEEK_TOKEN\n", 1)
    cfg.write_text(text, encoding="utf-8")
    ctx = make()
    ctx.settings = load_settings(cfg, load_env=False)
    async with client(ctx) as c:
        d = await _get(c)
        ds = next(p for p in d["llm"]["providers"] if p["name"] == "deepseek")
        assert ds["api_key_env"] == "DEEPSEEK_TOKEN" and ds["key_set"] is True and ds["key_tail"] == token[-4:]
        assert token not in str(d)
        new_token = "ds-token-rotated-999988887777"
        r = await c.post("/api/settings/save", headers=write_headers(ctx),
                         json={"secrets": {"DEEPSEEK_TOKEN": new_token}, "expect_base": d["base"]})
        assert r.status_code == 200, r.text
        assert EnvFile(env).values()["DEEPSEEK_TOKEN"] == new_token
        # 档案带的新 key 也写进 DEEPSEEK_TOKEN
        d = await _get(c)
        providers = {p["name"]: dict(p) for p in d["llm"]["providers"] if p["name"] != "claude_research"}
        providers["deepseek"]["key"] = "ds-token-third-555566667777"
        r = await c.post("/api/settings/save", headers=write_headers(ctx),
                         json={"llm": {"providers": providers}, "expect_base": d["base"]})
        assert r.status_code == 200, r.text
        assert EnvFile(env).values()["DEEPSEEK_TOKEN"] == "ds-token-third-555566667777"
        # 别的不认识的名字照样拒绝
        r = await c.post("/api/settings/plan", headers=write_headers(ctx), json={"secrets": {"OPENROUTER_KEY": "x"}})
        assert r.status_code == 400 and r.json()["key"] == "OPENROUTER_KEY"
        # 界面上新建档案用这种名字：400 指向档案
        d = await _get(c)
        providers = {p["name"]: dict(p) for p in d["llm"]["providers"] if p["name"] != "claude_research"}
        providers["router"] = {"kind": "openai_compat", "base_url": "https://openrouter.ai/api/v1", "model": "m",
                               "api_key_env": "OPENROUTER_KEY"}
        r = await c.post("/api/settings/plan", headers=write_headers(ctx), json={"llm": {"providers": providers}})
        assert r.status_code == 400 and r.json()["key"] == "llm.providers.router"
        assert "ROUTER_API_KEY" in r.json()["detail"]


async def test_compat_profile_named_anthropic_does_not_touch_anthropic_key(standalone):
    """自定义（OpenAI 兼容）档案名叫 anthropic、指向 OpenRouter：它的 key 写进 LLM_ANTHROPIC_API_KEY，原来的 ANTHROPIC_API_KEY 不动。"""
    make, cfg, env = standalone
    EnvFile(env).update({"ANTHROPIC_API_KEY": "sk-ant-real-key-000011112222"})
    ctx = make()
    async with client(ctx) as c:
        d = await _get(c)
        providers = {p["name"]: dict(p) for p in d["llm"]["providers"] if p["name"] != "claude_research"}
        providers["anthropic"] = {"kind": "openai_compat", "base_url": "https://openrouter.ai/api/v1", "model": "m",
                                  "key": "sk-or-router-key-333344445555"}
        r = await c.post("/api/settings/save", headers=write_headers(ctx),
                         json={"llm": {"providers": providers}, "expect_base": d["base"]})
        assert r.status_code == 200, r.text
    vals = EnvFile(env).values()
    assert vals["ANTHROPIC_API_KEY"] == "sk-ant-real-key-000011112222"
    assert vals["LLM_ANTHROPIC_API_KEY"] == "sk-or-router-key-333344445555"
    assert SettingsEditor(ctx.settings).effective()["llm.providers"]["anthropic"]["api_key_env"] == "LLM_ANTHROPIC_API_KEY"


async def test_partial_llm_tasks_keep_the_other_tasks(standalone):
    """只发改了的任务：其余任务保持磁盘上的链（plan 里 llm.tasks 是整块替换，不能把没发的任务变回默认）。"""
    make, cfg, env = standalone
    ctx = make()
    async with client(ctx) as c:
        d = await _get(c)
        before = d["llm"]["tasks"]
        tasks = {**before, "attribution": ["anthropic", "local"], "events": ["anthropic"]}
        r = await c.post("/api/settings/save", headers=write_headers(ctx),
                         json={"llm": {"tasks": tasks}, "expect_base": d["base"]})
        assert r.status_code == 200, r.text
        d = await _get(c)
        r = await c.post("/api/settings/plan", headers=write_headers(ctx), json={"llm": {"tasks": {"brief": ["anthropic"]}}})
        assert r.status_code == 200 and {i["key"] for i in r.json()["items"]} == {"llm.tasks.brief"}
        r = await c.post("/api/settings/save", headers=write_headers(ctx),
                         json={"llm": {"tasks": {"brief": ["anthropic"]}}, "expect_base": d["base"]})
        assert r.status_code == 200, r.text
    disk = SettingsEditor(ctx.settings).effective()["llm.tasks"]
    assert disk["brief"] == ["anthropic"]
    assert disk["attribution"] == ["anthropic", "local"] and disk["events"] == ["anthropic"]
    assert disk["chat"] == before["chat"] and disk["scope"] == before["scope"]


# ───────── 探针 ─────────


async def test_quick_probes_use_candidate_or_saved_keys(standalone, monkeypatch):
    make, cfg, env = standalone
    ctx = make("preview")  # 探针不写：预览里也能用
    got = {}

    async def fake_alpaca(key_id, secret, **kw):
        got["alpaca"] = (key_id, secret)
        return checks.Check("prices.probe.alpaca", "prices", "ok", "Alpaca", "key 可用")

    async def fake_feishu(app_id, app_secret, domain="feishu", **kw):
        got["feishu"] = (app_id, app_secret, domain)
        return checks.Check("notify.probe.feishu", "notify", "ok", "飞书机器人", "机器人「x」")

    async def fake_dart(key, **kw):
        await asyncio.sleep(5)

    monkeypatch.setattr(checks, "probe_alpaca", fake_alpaca)
    monkeypatch.setattr(checks, "probe_feishu", fake_feishu)
    monkeypatch.setattr(checks, "probe_dart", fake_dart)
    monkeypatch.setattr(page, "TEST_TIMEOUT", 0.05)
    async with client(ctx) as c:
        r = await c.post("/api/settings/test", headers=write_headers(ctx),
                         json={"target": "alpaca", "key_id": "kid-123", "secret": "sec-456"})
        assert r.json()["status"] == "ok" and got["alpaca"] == ("kid-123", "sec-456")
        r = await c.post("/api/settings/test", headers=write_headers(ctx), json={"target": "feishu", "app_id": "cli_x"})
        assert r.json()["status"] == "ok" and got["feishu"] == ("cli_x", FEISHU_SECRET, "feishu")
        r = await c.post("/api/settings/test", headers=write_headers(ctx), json={"target": "dart", "key": "k"})
        assert r.json()["status"] == "bad" and "超时" in r.json()["detail"]
        r = await c.post("/api/settings/test", headers=write_headers(ctx), json={"target": "nope"})
        assert r.status_code == 400
        r = await c.post("/api/settings/test", headers={"Cookie": "tsen_lang=en", **write_headers(ctx)},
                         json={"target": "dart", "key": "k"})
        assert r.json()["detail"] == "Timed out (0.05 s)"


async def test_llm_probe_runs_as_a_job(standalone, monkeypatch):
    make, cfg, env = standalone
    ctx = make()
    release = asyncio.Event()
    calls = []

    async def fake_llm(cfg, key, *, name="probe", timeout=0):
        calls.append((cfg, key, name))
        await release.wait()
        return checks.Check(f"llm.probe.{name}", "llm", "ok", f"大模型 {name}", "ok")

    monkeypatch.setattr(checks, "probe_llm", fake_llm)
    async with client(ctx) as c:
        r = await c.post("/api/settings/test", headers=write_headers(ctx),
                         json={"target": "llm", "name": "studio",
                               "provider": {"kind": "openai_compat", "base_url": "http://127.0.0.1:1234/v1", "model": "m",
                                            "lmstudio": {}}})
        assert r.status_code == 200, r.text
        job = r.json()["job"]
        assert job["status"] == "running"
        r = await c.post("/api/settings/test", headers=write_headers(ctx),
                         json={"target": "llm", "name": "anthropic", "provider": {"kind": "anthropic", "model": "x"}})
        assert r.status_code == 409 and r.json()["job"]["id"] == job["id"]
        release.set()
        for _ in range(50):
            await asyncio.sleep(0.01)
            j = (await c.get(f"/api/settings/test/{job['id']}")).json()
            if j["status"] != "running":
                break
        assert j["status"] == "done" and j["check"]["status"] == "ok"
        assert calls[0][0]["reasoning_effort"] == "none" and calls[0][1] is None and calls[0][2] == "studio"
        # Claude 档案没给 key：用 .env 里已有的
        r = await c.post("/api/settings/test", headers=write_headers(ctx),
                         json={"target": "llm", "name": "anthropic", "provider": {"kind": "anthropic", "model": "x"}})
        job2 = r.json()["job"]
        await asyncio.sleep(0.02)
        assert calls[1][1] == ANTHROPIC and ANTHROPIC not in r.text
        assert (await c.get("/api/settings/test/999")).status_code == 404
        assert (await c.get(f"/api/settings/test/{job2['id']}")).json()["status"] == "done"


async def test_llm_job_timeout(standalone, monkeypatch):
    make, cfg, env = standalone
    ctx = make()

    async def slow(cfg, key, **kw):
        await asyncio.sleep(5)

    monkeypatch.setattr(checks, "probe_llm", slow)
    async with client(ctx) as c:
        c._transport.app.state.settings_jobs = page.ProbeJobs(timeout=0.05)
        r = await c.post("/api/settings/test", headers=write_headers(ctx),
                         json={"target": "llm", "name": "x", "provider": {"kind": "anthropic", "model": "x"}})
        job = r.json()["job"]
        await asyncio.sleep(0.2)
        j = (await c.get(f"/api/settings/test/{job['id']}")).json()
    assert j["status"] == "error" and "超时" in j["check"]["detail"]


async def test_lmstudio_probe(standalone, monkeypatch):
    make, cfg, env = standalone
    ctx = make()
    seen = []

    async def fake(base_url, *, lms_path=None, **kw):
        seen.append((base_url, lms_path))
        return {"installed": True, "running": True, "error": None,
                "models": [{"id": "qwen/qwen3-8b", "type": "llm", "state": "loaded", "loaded_context_length": 32768,
                            "max_context_length": 131072, "quantization": "Q4", "arch": "qwen3"}]}

    monkeypatch.setattr(checks, "probe_lmstudio", fake)
    async with client(ctx) as c:
        r = await c.get("/api/settings/lmstudio")
        assert r.status_code == 200 and r.json()["models"][0]["state"] == "loaded"
        assert r.json()["min_context"] == 32768 and r.json()["download_url"].startswith("https://lmstudio")
        assert seen[0] == ("http://127.0.0.1:1234", "~/.lmstudio/bin/lms")  # 只留 scheme://host:port
        r = await c.get("/api/settings/lmstudio", params={"base_url": "http://192.168.1.20:1234/v1"})
        assert r.status_code == 200 and seen[-1][0] == "http://192.168.1.20:1234"
        r = await c.get("/api/settings/lmstudio", params={"base_url": "http://evil.example.com/v1"})
        assert r.status_code == 400 and len(seen) == 2
        # 调用方塞不进路径、查询、用户名密码（别的网站借 tsen 向路由器发任意 GET）
        r = await c.get("/api/settings/lmstudio",
                        params={"base_url": "http://admin:pw@192.168.1.1/cgi-bin/luci/admin/reboot?x=#f"})
        assert r.status_code == 200 and seen[-1][0] == "http://192.168.1.1"
        r = await c.get("/api/settings/lmstudio", params={"base_url": "http://[::1]:1234/v1"})
        assert r.status_code == 200 and seen[-1][0] == "http://[::1]:1234"
        r = await c.get("/api/settings/lmstudio", params={"base_url": "file:///etc/passwd"})
        assert r.status_code == 400
        n = len(seen)
        # 浏览器标明是跨站发来的（<img src=…>）：403，不去探测
        r = await c.get("/api/settings/lmstudio", headers={"Sec-Fetch-Site": "cross-site"})
        assert r.status_code == 403 and len(seen) == n
        r = await c.get("/api/settings/lmstudio", headers={"Sec-Fetch-Site": "same-site"})
        assert r.status_code == 403 and len(seen) == n
        r = await c.get("/api/settings/lmstudio", headers={"Sec-Fetch-Site": "same-origin"})
        assert r.status_code == 200 and len(seen) == n + 1


# ───────── 体检 ─────────


async def test_checks_by_group(make_app, monkeypatch):
    app = make_app(env_text=ENV_TEXT)
    ctx = app.web_context("embedded")

    async def fake_basics(a):
        assert a is app
        return [checks.Check("basics.home", "basics", "ok", "数据目录", f"key {FINNHUB}"),
                checks.Check("basics.x", "basics", "bad", "x", "坏了", "这样修")]

    monkeypatch.setitem(checks.CHECKS, "basics", fake_basics)
    async with client(ctx) as c:
        g = (await c.get("/api/settings/checks/groups")).json()
        assert [x["key"] for x in g["groups"]] == list(checks.GROUPS) and g["available"] is True
        r = await c.post("/api/settings/checks/basics", headers=write_headers(ctx))
        assert r.status_code == 200, r.text
        rows = r.json()["checks"]
        assert [x["status"] for x in rows] == ["ok", "bad"] and rows[1]["hint"] == "这样修"
        assert FINNHUB not in r.text  # run_checks 清洗了 App 用到的密钥
        assert (await c.post("/api/settings/checks/nope", headers=write_headers(ctx))).status_code == 404
    ctx2 = make_ctx(app.settings, mode="standalone")
    async with client(ctx2) as c:
        assert (await c.post("/api/settings/checks/basics", headers=write_headers(ctx2))).status_code == 503


async def test_checks_in_english(make_app, monkeypatch):
    """英文界面：体检的标题、说明都是英文（check_text；逐句的覆盖见 test_web_check_text.py）。"""
    app = make_app(env_text=ENV_TEXT)
    ctx = app.web_context("embedded")

    async def fake_prices(a):
        return [checks.Check("p.1", "prices", "bad", "日线 MU", "无数据"), checks.Check("p.2", "prices", "ok", "日线 LITE", "最新收盘 691.19（2026-12-18）")]

    monkeypatch.setitem(checks.CHECKS, "prices", fake_prices)
    async with client(ctx) as c:
        c.cookies.set("tsen_lang", "en")
        rows = (await c.post("/api/settings/checks/prices", headers=write_headers(ctx))).json()["checks"]
        assert [(r["title"], r["detail"]) for r in rows] == [("Daily bars MU", "no data"), ("Daily bars LITE", "last close 691.19 (2026-12-18)")]
        c.cookies.set("tsen_lang", "zh")
        rows = (await c.post("/api/settings/checks/prices", headers=write_headers(ctx))).json()["checks"]
        assert [r["title"] for r in rows] == ["日线 MU", "日线 LITE"]


# ───────── 在 app 里打开、页面、英文 ─────────


async def test_in_app_detection_and_page(standalone):
    make, cfg, env = standalone
    ctx = make()
    async with client(ctx) as c:
        assert (await _get(c))["in_app"] is False
        ua = "Mozilla/5.0 (Macintosh) AppleWebKit/605.1.15 (KHTML, like Gecko) TickerSentinelApp/0.3.0"
        assert (await _get(c, headers={"User-Agent": ua}))["in_app"] is True
        assert (await _get(c, headers={"Cookie": "tsen_shell=1"}))["in_app"] is True
        assert (await _get(c, headers={"Cookie": "tsen_shell=0"}))["in_app"] is False
        r = await c.get("/settings")
        assert r.status_code == 200 and 'id="settings-root"' in r.text and 'href="/settings"' in r.text
        r = await c.get("/settings?lang=en")
        assert ">Settings</a>" in r.text
    assert ("settings", "设置", "/settings") in common.NAV and common.NAV[-1][0] == "settings"


def test_schema_and_env_keys_have_english():
    missing = []
    for f in settings_schema.FIELDS:
        missing += [s for s in (f.label, f.help, *(lab for _, lab in f.choices)) if s and s not in EN]
    missing += [lab for _, lab in (*settings_schema.GROUPS, *settings_schema.WEEKDAYS) if lab not in EN]
    for k in ENV_KEYS:
        missing += [s for s in (k.label, k.help) if s and s not in EN]
    from tickersentinel.web import settings_data as sd

    missing += [s for s in (*sd.TASK_LABELS.values(), *sd.CHECK_GROUP_LABELS.values(), *sd.PROVIDER_TYPES.values())
                if s not in EN]
    missing = [s for s in missing if CJK.search(s)]  # 纯英文的（Yahoo、Claude、Anthropic API Key）不用收
    assert not missing, "词表里没有：\n" + "\n".join(missing)


async def test_english_payload_has_no_chinese_labels(standalone):
    make, cfg, env = standalone
    ctx = make()
    async with client(ctx) as c:
        d = await _get(c, headers={"Cookie": "tsen_lang=en"})
    texts = [g["label"] for g in d["groups"]]
    for f in d["fields"]:
        texts += [f["label"], f["help"], *(ch["label"] for ch in f["choices"])]
    texts += [s["label"] for s in d["secrets"]] + [s["help"] for s in d["secrets"]]
    texts += list(d["llm"]["task_labels"].values()) + [p["type_label"] for p in d["llm"]["providers"]]
    bad = [x for x in texts if CJK.search(x)]
    assert not bad, bad
    # “盯盘”在词表里是灵敏度页的 Watch only：作为设置分组另译
    assert next(g["label"] for g in d["groups"] if g["key"] == "monitor") == "Monitoring"


# ───────── 页面骨架、全局横幅、在 app 里（前端） ─────────

WEB_DIR = common.HERE
DYNAMIC_IDS = {"st-checks"}  # settings.js 自己建的


def _ids_used_by(script: str) -> set[str]:
    text = (WEB_DIR / "static/js" / script).read_text(encoding="utf-8")
    return set(re.findall(r"(?:getElementById|byId)\(\"([\w-]+)\"\)", text))


async def test_settings_page_skeleton_and_assets(standalone):
    make, cfg, env = standalone
    ctx = make()
    async with client(ctx) as c:
        r = await c.get("/settings")
    html = r.text
    assert r.status_code == 200
    # 组件样式全局引入、排在 app.css 之后；页面布局和脚本带版本号
    app_css, ui_css = html.find("/static/css/app.css?v="), html.find("/static/css/ui.css?v=")
    assert 0 < app_css < ui_css
    assert "/static/css/settings.css?v=" in html and "/static/js/settings.js?v=" in html
    assert html.find("/static/js/app.js?v=") < html.find("/static/js/settings.js?v=")
    # 脚本用到的 DOM 钩子都在页面上
    for el_id in (_ids_used_by("settings.js") | _ids_used_by("app.js")) - DYNAMIC_IDS:
        assert f'id="{el_id}"' in html, el_id
    assert re.search(r'id="st-savebar"[^>]*\bhidden\b', html)
    assert re.search(r'id="restart-banner"[^>]*\bhidden\b', html) and re.search(r'id="restart-overlay"[^>]*\bhidden\b', html)
    assert 'data-readonly="0"' in html and 'href="/settings#pending"' in html
    assert re.search(r'href="/settings" class="tab active" aria-current="page"><svg.*?</svg>设置</a>', html)
    assert html.count('aria-current="page"') == 1
    # 预览模式：页面只读，横幅不提示重启
    async with client(make("preview")) as c:
        html = (await c.get("/settings")).text
    assert 'id="settings-root" class="st-root ui-scope" data-readonly="1"' in html
    assert re.search(r'id="restart-banner"[^>]*data-readonly="1"', html)


async def test_data_shell_marks_the_app_window(standalone):
    make, cfg, env = standalone
    ctx = make()
    ua = "Mozilla/5.0 (Macintosh) AppleWebKit/605.1.15 (KHTML, like Gecko) TickerSentinelApp/0.3.0"
    async with client(ctx) as c:
        for url in ("/settings", "/briefs", "/tune"):
            assert 'data-shell="app"' not in (await c.get(url)).text
            assert re.search(r'<html [^>]*data-shell="app"', (await c.get(url, headers={"User-Agent": ua})).text), url
        r = await c.get("/settings", headers={"Cookie": "tsen_shell=1"})
        assert 'data-shell="app"' in r.text and 'data-in-app="1"' in r.text
        r = await c.get("/settings", headers={"Cookie": "tsen_shell=0"})
        assert 'data-shell="app"' not in r.text and 'data-in-app="0"' in r.text


def test_shell_bridge_and_ui_components_are_shipped():
    app_js = (WEB_DIR / "static/js/app.js").read_text(encoding="utf-8")
    # 外壳的桥：不在 app 里时 available 为假、call 直接 reject（不抛异常）；外壳回调 tsenNativeReply；15 秒超时
    for needle in ("window.tsenNativeReply", "messageHandlers.tsen", "inApp: inApp", "native: native", "NATIVE_TIMEOUT = 15000",
                   'native.call("restart")', "restart_required", "tsen:restarted"):
        assert needle in app_js, needle
    ui_css = (WEB_DIR / "static/css/ui.css").read_text(encoding="utf-8")
    for cls in (".ui-btn-primary", ".ui-btn-danger", ".ui-btn-sm", ".ui-card", ".ui-row", ".ui-switch", ".ui-select", ".ui-input",
                ".ui-badge-ok", ".ui-badge-warn", ".ui-badge-bad", ".ui-badge-muted", ".ui-banner-info", ".ui-banner-warn",
                ".ui-sidenav", ".ui-seg", ".ui-empty", ".ui-skeleton", ".ui-modal", ".ui-diff", ".ui-overlay"):
        assert cls in ui_css, cls
    # 颜色只用 app.css 的变量：ui.css / settings.css 里不写十六进制颜色和 rgb()
    for name in ("ui.css", "settings.css"):
        css = (WEB_DIR / "static/css" / name).read_text(encoding="utf-8")
        assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(", css), name


async def test_payload_says_whether_seoul_is_held(standalone):
    make, cfg, env = standalone
    ctx = make()
    async with client(ctx) as c:
        d = await _get(c)
    want = any(i.symbol.upper().endswith((".KS", ".KQ")) for i in ctx.settings.universe.holdings)
    assert d["has_korea"] is want
