"""设置模式网页（python -m tickersentinel.setup_server / tsen web --setup；设置界面第 4 段 §1、§6）。

- 子进程（和外壳调用的方式一样，TICKERSENTINEL_HOME 指向临时目录）：ready 行、随机端口、SIGTERM 正常退出、父进程退出就跟着退、
  配置读不通也能起来且重定向到修复页、端口被占时打 error 行。只连 127.0.0.1（conftest 的联网拦截放行本机）。
- 进程内（setup_server.build_context）：设置模式下 /settings 保存只写文件、.env 进环境、体检用 dry-run App 的内存库。
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from tickersentinel import cli, setup_server, worktree  # noqa: E402
from test_web_setup import make_home, setup_ctx  # noqa: E402
from web_support import client, write_headers  # noqa: E402

SRC = str(Path(__file__).resolve().parents[1] / "src")


def _env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("TICKERSENTINEL_")}
    env.update({"PYTHONPATH": os.pathsep.join([SRC, *sys.path]), "TICKERSENTINEL_HOME": str(home)})
    return env


def _start(home: Path, cwd: Path, *args: str) -> tuple[subprocess.Popen, dict]:
    p = subprocess.Popen([sys.executable, "-m", "tickersentinel.setup_server", *args], stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, env=_env(home), cwd=cwd, text=True)
    line = p.stdout.readline()
    assert line, p.stderr.read()
    return p, json.loads(line)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _get(port: int, path: str) -> tuple[int, dict | str, str | None]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(f"http://127.0.0.1:{port}{path}", timeout=20) as r:
            body = r.read().decode("utf-8")
            status, loc = r.status, r.headers.get("location")
    except urllib.error.HTTPError as e:
        body, status, loc = e.read().decode("utf-8"), e.code, e.headers.get("location")
    try:
        return status, json.loads(body), loc
    except ValueError:
        return status, body, loc


def _stop(p: subprocess.Popen) -> int:
    if p.poll() is None:
        p.send_signal(signal.SIGTERM)
    try:
        return p.wait(15)
    finally:
        for f in (p.stdout, p.stderr):
            f.close()


@pytest.fixture
def home(tmp_path, monkeypatch):
    for var in ("TICKERSENTINEL_SETTINGS", "TICKERSENTINEL_ASSETS", "TICKERSENTINEL_THEMES"):
        monkeypatch.delenv(var, raising=False)
    return make_home(tmp_path)


def test_ready_line_random_port_and_sigterm(home, tmp_path):
    p, ready = _start(home, tmp_path)
    try:
        assert ready["event"] == "ready" and ready["pid"] == p.pid
        port = ready["port"]
        assert isinstance(port, int) and port > 0 and ready["url"] == f"http://127.0.0.1:{port}/setup"
        status, st, _ = _get(port, "/api/status")
        assert status == 200 and st["mode"] == "setup" and st["running"] is False
        assert st["setup"] == "pending" and st["config_error"] is None and st["pid"] == p.pid
        assert st["home"] == str(home)
        status, _, loc = _get(port, "/")
        assert status == 307 and loc == "/setup"
        assert _get(port, "/setup")[0] == 200
    finally:
        code = _stop(p)
    assert code == 0  # SIGTERM：正常退出
    assert not (home / "data" / "tickersentinel.sqlite3").exists()  # 不写主库


def test_two_servers_get_different_ports(home, tmp_path):
    p1, r1 = _start(home, tmp_path)
    p2, r2 = _start(home, tmp_path)
    try:
        assert r1["port"] != r2["port"]
    finally:
        _stop(p1)
        _stop(p2)


def test_port_in_use_prints_error_line(home, tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        r = subprocess.run([sys.executable, "-m", "tickersentinel.setup_server", "--port", str(port)],
                           capture_output=True, text=True, env=_env(home), cwd=tmp_path, timeout=60)
    assert r.returncode == 1
    line = json.loads(r.stdout.strip().splitlines()[0])
    assert line["event"] == "error" and str(port) in line["error"]


def test_exits_when_parent_is_gone(home, tmp_path):
    """--parent-pid：父进程退出后 2 秒一次的检查发现它没了，自己退出。"""
    parent = textwrap.dedent(f"""
        import os, subprocess, sys
        p = subprocess.Popen([sys.executable, "-m", "tickersentinel.setup_server", "--parent-pid", str(os.getpid())],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd={str(tmp_path)!r})
        print(p.stdout.readline().decode().strip(), flush=True)
    """)
    r = subprocess.run([sys.executable, "-c", parent], capture_output=True, text=True, env=_env(home), cwd=tmp_path, timeout=60)
    assert r.returncode == 0, r.stderr
    child = json.loads(r.stdout.strip())["pid"]
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.2)
    else:
        os.kill(child, signal.SIGKILL)
        pytest.fail("设置模式网页在父进程退出后没有退出")


def test_starts_with_broken_config_and_redirects_to_repair(home, tmp_path):
    cfg = home / "config" / "settings.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "\nno_such_field: 1\n", encoding="utf-8")
    p, ready = _start(home, tmp_path)
    try:
        port = ready["port"]
        status, st, _ = _get(port, "/api/status")
        assert st["mode"] == "setup" and "no_such_field" in st["config_error"]
        for path in ("/", "/setup", "/settings"):
            status, _, loc = _get(port, path)
            assert status == 307 and loc == "/setup/repair", path
        status, page, _ = _get(port, "/setup/repair")
        assert status == 200 and 'id="repair-root"' in page
        status, d, _ = _get(port, "/api/repair")
        assert d["ok"] is False and any(f["key"] == "settings" and f["suspect"] for f in d["files"])
    finally:
        assert _stop(p) == 0


# ───────── 进程内：设置页在设置模式里 ─────────


async def test_settings_save_in_setup_mode_only_writes_files(home):
    ctx, rt = setup_ctx(home)
    cfg = home / "config" / "settings.yaml"
    async with client(ctx) as c:
        d = (await c.get("/api/settings")).json()
        assert d["mode"] == "setup" and d["pending_restart"] == []
        r = await c.post("/api/settings/save", headers=write_headers(ctx),
                         json={"patch": {"web.up_color": "green"}, "secrets": {"FINNHUB_API_KEY": "fh_test_key_123"},
                               "expect_base": d["base"]})
        assert r.status_code == 200, r.text
        res = r.json()
        assert res["restart"] == [] and res["pending_restart"] == []
        assert res["note"] == "已写入：启动盯盘后生效。"
        assert {x["key"] for x in res["applied"]} == {"web.up_color", "env:FINNHUB_API_KEY"}
    assert "up_color: green" in cfg.read_text(encoding="utf-8")
    assert "FINNHUB_API_KEY=fh_test_key_123" in (home / ".env").read_text(encoding="utf-8")
    assert ctx.settings.web.up_color == "green"  # 本进程按磁盘重读
    assert os.environ.get("FINNHUB_API_KEY") == "fh_test_key_123"  # .env 进了本进程的环境（体检要用）
    async with client(ctx) as c:  # 页面也跟着新配置渲染
        assert 'data-up="green"' in (await c.get("/settings")).text


async def test_settings_save_in_setup_mode_while_the_service_runs_says_restart(home):
    """端口被占、服务照常在跑却没起网页时，外壳打开设置模式改端口：写入后要“重启盯盘”才生效（不是“启动盯盘后”）；
    GET /api/settings 的 service_running 让确认框也这样说。"""
    from tickersentinel.runlock import lock_path, single_instance

    ctx, rt = setup_ctx(home)
    db = ctx.settings.resolve_path(ctx.settings.storage.sqlite_path)
    async with client(ctx) as c:
        assert (await c.get("/api/settings")).json()["service_running"] is False
        with single_instance(lock_path(db)):
            d = (await c.get("/api/settings")).json()
            assert d["service_running"] is True
            r = await c.post("/api/settings/save", headers=write_headers(ctx),
                             json={"patch": {"web.port": 8799}, "expect_base": d["base"]})
            assert r.status_code == 200, r.text
            res = r.json()
            assert res["note"] == "已写入：重启盯盘后生效。" and [x["key"] for x in res["restart"]] == ["web.port"]


async def test_checks_use_an_on_demand_dry_run_app(home, monkeypatch):
    ctx, rt = setup_ctx(home)
    with (home / ".env").open("a", encoding="utf-8") as f:
        f.write("\nFINNHUB_API_KEY=fh_from_env_file\n")
    async with client(ctx) as c:
        g = (await c.get("/api/settings/checks/groups")).json()
        assert g["available"] is True
        r = await c.post("/api/settings/checks/secrets", headers=write_headers(ctx))
        assert r.status_code == 200, r.text
        rows = {x["id"]: x["status"] for x in r.json()["checks"]}
        assert rows["secrets.finnhub_api_key"] == "ok"  # 用的是 .env 里刚写的
        assert len(rt._leases) == 1
        app = rt._leases[0]["app"]
        assert app.dry_run is True and app.collector is None
        assert app.storage.conn.execute("PRAGMA database_list").fetchone()[2] == ""  # 内存库
        await c.post("/api/settings/checks/basics", headers=write_headers(ctx))
        assert len(rt._leases) == 1 and rt._leases[0]["app"] is app  # 几组共用
    await rt.aclose()
    assert rt._leases == []
    assert not (home / "data" / "tickersentinel.sqlite3").exists()


async def test_holdings_page_can_lookup_in_setup_mode(home):
    ctx, rt = setup_ctx(home)
    assert ctx.replay_prices is not None and ctx.prices is None  # 出方案的行情源按需建（HoldingJobs 用完关）
    async with client(ctx) as c:
        r = await c.get("/holdings")
        assert r.status_code == 200 and 'data-can-lookup="1"' in r.text
        d = (await c.get("/api/holdings")).json()
        assert d["mode"] == "setup" and [h["symbol"] for h in d["holdings"]] == ["LITE"]


# ───────── 保护：worktree、tsen web --setup 在读配置之前分流 ─────────


def test_worktree_guards_for_setup_mode(tmp_path):
    from test_worktree import make_checkouts

    main, wt = make_checkouts(tmp_path)
    with pytest.raises(worktree.WorktreeGuardError, match="tsen sandbox"):
        worktree.protect_paths([main / "config" / "settings.yaml", main / "data"], code_root=wt)
    worktree.protect_paths([wt / "config" / "settings.yaml", wt / "data"], code_root=wt)  # 自己的副本可以
    worktree.protect_paths([main / "config" / "settings.yaml"], code_root=main)  # 主目录里运行：不管
    assert worktree.feishu_block_reason(code_root=wt, env={}) is not None
    assert worktree.feishu_block_reason(code_root=wt, env={worktree.ALLOW_FEISHU_ENV: "1"}) is None
    assert worktree.feishu_block_reason(code_root=main, env={}) is None


def test_tsen_web_setup_branches_before_loading_config(tmp_path, monkeypatch):
    calls = {}

    def fake_run(home, **kw):
        calls.update(kw, home=home)
        return 0

    def boom(*a, **k):
        raise AssertionError("tsen web --setup 不该先读配置")

    monkeypatch.setattr(setup_server, "run", fake_run)
    monkeypatch.setattr(cli, "load_settings", boom)
    cli.main(["web", "--setup", "--no-open", "--port", "0"])
    assert calls["ready_json"] is False and calls["open_browser"] is False and calls["port"] == 0
    with pytest.raises(SystemExit):
        cli.main(["web", "--setup", "--preview"])


def test_setup_server_module_is_light():
    """外壳启动它时要快：模块本身只 import 标准库。"""
    heavy = ("pandas", "fastapi", "tickersentinel.app", "tickersentinel.config")
    code = f"import sys; import tickersentinel.setup_server; print(','.join(m for m in {heavy!r} if m in sys.modules))"
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "PYTHONPATH": os.pathsep.join([SRC, *sys.path])})
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == ""


async def test_setup_runtime_guards_storage_paths_from_settings(tmp_path, monkeypatch):
    """设置模式也按配置里的 storage.sqlite_path 等查 worktree 保护（设置历史、scope 历史、修复页的备份都写在主库旁边）：
    启动时撞上就起不来；运行中配置被改成指向受保护目录时，不换上新配置、请求失败、网页退出（2026-12-13 复查）。"""
    for var in ("TICKERSENTINEL_SETTINGS", "TICKERSENTINEL_ASSETS", "TICKERSENTINEL_THEMES"):
        monkeypatch.delenv(var, raising=False)
    forbidden = tmp_path / "prod"
    seen: list[list[Path]] = []

    def fake_protect(items, **kw):
        seen.append([Path(p) for p in items])
        bad = [p for p in items if Path(p).is_relative_to(forbidden)]
        if bad:
            raise worktree.WorktreeGuardError(f"不能读写 app 的正式数据目录：{bad[0]}")

    monkeypatch.setattr(worktree, "protect_paths", fake_protect)
    home = make_home(tmp_path)
    cfg = home / "config" / "settings.yaml"
    ctx, rt = setup_ctx(home)  # 自己的目录：可以
    assert ctx.settings is not None and any(p.name == "tickersentinel.sqlite3" for p in seen[-1])
    stopped = []
    rt.on_blocked = lambda: stopped.append(True)
    good = ctx.settings
    text = cfg.read_text(encoding="utf-8").replace(str(home / "data" / "tickersentinel.sqlite3"),
                                                   str(forbidden / "data" / "tickersentinel.sqlite3"))
    cfg.write_text(text, encoding="utf-8")
    with pytest.raises(setup_server.SetupServerError, match="正式数据目录"):
        await rt.reload()
    assert stopped and ctx.settings is good  # 没换上指向正式目录的配置

    # 配置读不通时按 settings.yaml 里能读出的 storage.sqlite_path 查（修复页的历史目录）
    cfg.write_text(text + "\nbogus_key: 1\n", encoding="utf-8")
    with pytest.raises(setup_server.SetupServerError):
        await rt.reload()
    with pytest.raises(setup_server.SetupServerError):  # 启动时撞上：起不来
        setup_ctx(home)
