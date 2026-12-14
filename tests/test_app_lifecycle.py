"""App 组装与常驻运行的边界（审查 low 项 app-3 / -5 / -6 / -7）。"""

import asyncio
import json
import re
import shutil
import signal

import pytest

from tickersentinel import worktree
from tickersentinel.app import App
from tickersentinel.barstore import BarStore
from tickersentinel.config import load_settings
from tickersentinel.storage import Storage

from conftest import TEST_CONFIG


# ───────── app-3：路径里的 # 和 % ─────────

@pytest.mark.parametrize("dirname", ["C# projects", "50%25 dir", "a?b"])
def test_readonly_copies_work_with_uri_special_characters(tmp_path, dirname):
    """原来路径直接拼进 SQLite URI：# 之后被当成片段丢掉（读写打开别处的空文件，预览看不到历史），%xx 直接报错。"""
    d = tmp_path / dirname
    d.mkdir()
    st = Storage(d / "db.sqlite3")
    st.kv_set("k", "v")
    st.close()
    before = sorted(p.name for p in tmp_path.iterdir())
    copy = Storage.in_memory_copy(d / "db.sqlite3")
    assert copy.kv_get("k") == "v"
    copy.close()

    BarStore(d / "bars.sqlite3").close()
    ro = BarStore(d / "bars.sqlite3", readonly=True)
    assert ro.conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] > 0
    ro.close()
    assert sorted(p.name for p in tmp_path.iterdir()) == before  # 没在别处建出空文件


# ───────── 公共：离线的 App ─────────

@pytest.fixture
def cfg_copy(tmp_path, monkeypatch):
    dst = tmp_path / "config"
    shutil.copytree(TEST_CONFIG.parent, dst)
    text = (dst / "settings.yaml").read_text(encoding="utf-8")
    text = text.replace("sqlite_path: data/tickersentinel.sqlite3", f"sqlite_path: {tmp_path / 'data' / 'db.sqlite3'}")
    text = text.replace("bars_path: data/bars.sqlite3", f"bars_path: {tmp_path / 'data' / 'bars.sqlite3'}")
    if "bars_path:" not in text:  # 测试配置里没写 bars_path（用默认的 data/bars.sqlite3）：不补上就会打开项目根目录的分钟线库
        text = re.sub(r"^(\s*)sqlite_path: (.*)$", lambda m: f"{m.group(0)}\n{m.group(1)}bars_path: {tmp_path / 'data' / 'bars.sqlite3'}",
                      text, count=1, flags=re.M)
    # 不然测试里的 console 推送会追加到项目根目录的 data/outbox.log（在主目录跑测试时就是正式的 data/）
    text = text.replace("console_log_path: data/outbox.log", f"console_log_path: {tmp_path / 'data' / 'outbox.log'}")
    values = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
    assert not re.search(r"(?<![/\w])data/", values), "settings.yaml 里还有相对 data/ 的路径，要换到 tmp_path"
    (dst / "settings.yaml").write_text(text, encoding="utf-8")
    for var in ("TICKERSENTINEL_SETTINGS", "TICKERSENTINEL_ASSETS", "TICKERSENTINEL_THEMES"):
        monkeypatch.delenv(var, raising=False)
    return load_settings(dst / "settings.yaml", load_env=False), dst


def offline(s):
    # 记成运行时覆盖：热更新从磁盘重读时套上同样的值，不算 settings.yaml 的改动
    s.override("events.macro.enabled", False)
    s.override("sources.news.google_news_rss.enabled", False)
    s.override("sources.filings.sec_edgar.enabled", False)
    return s


# ───────── app-5：worktree 的覆盖不算 settings.yaml 的改动 ─────────

async def test_worktree_overrides_do_not_look_like_settings_changes(cfg_copy):
    """worktree 里 protect 把推送换成 console（磁盘上仍是 feishu）：原来每次热更新都误报“settings.yaml 的改动要重启”。"""
    s, dst = cfg_copy
    assert s.notify.provider == "feishu"
    if worktree.main_checkout(worktree.CODE_ROOT) is None:  # 在主目录跑测试：protect 什么都不做，直接用 override 模拟
        s.override("notify.provider", "console")
    else:
        assert worktree.protect(s, cmd="run", env={}) is not None
    assert s.notify.provider == "console"
    app = App(offline(s), dry_run=True)
    assets = dst / "assets.yaml"
    assets.write_text(assets.read_text(encoding="utf-8") + "\n# 只加了一行注释\n", encoding="utf-8")
    await app.maybe_reload_scope()
    assert app.notifier.sent == []  # 范围没变、settings.yaml 也没改：什么都不推
    cfg = dst / "settings.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8").replace("cooldown_minutes: 15", "cooldown_minutes: 20"), encoding="utf-8")
    await app.maybe_reload_scope()  # 真的改了 settings.yaml：记成“要重启”（写明改了哪一项），不再当出错推送
    assert app.notifier.sent == [] and app.pending_restart == ["monitor.price.cooldown_minutes"]
    assert s.notify.provider == "console"
    await app.aclose()


# ───────── app-6：退出时不无限期等归因 ─────────

async def test_shutdown_gives_up_on_a_hung_attribution(cfg_copy):
    s, _ = cfg_copy
    app = App(offline(s), dry_run=True)
    hung = asyncio.create_task(asyncio.sleep(3600))  # 本地模型一直不返回
    app.monitor._tasks.add(hung)
    hung.add_done_callback(app.monitor._tasks.discard)
    assert await app.drain_attribution(timeout=0.05) == 1
    assert hung.cancelled() and not app.monitor._tasks
    assert await app.drain_attribution(timeout=0.05) == 0  # 没有在跑的：直接返回
    await app.aclose()


async def test_second_ctrl_c_during_shutdown_is_not_swallowed():
    """退出开始后卸掉 stop.set：再按 Ctrl+C 恢复成 KeyboardInterrupt（原来一直装着，第二次也只是再 set 一次）。"""
    from tickersentinel.app import install_stop_signals, release_stop_signals

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    sigs = install_stop_signals(loop, stop.set)
    assert signal.SIGINT in sigs
    release_stop_signals(loop, sigs)
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL


# ───────── app-7：不开盘中监控时照样有心跳、照样热更新 ─────────

async def test_heartbeat_and_reload_run_without_the_monitor(cfg_copy):
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    from tickersentinel.jobs.scheduler import Planner
    from tickersentinel.scope.edit import add_asset_text

    s, dst = cfg_copy
    s.monitor.enabled = False
    s.events.enabled = False
    s.bars.enabled = False
    app = App(offline(s))  # 正式库（在 tmp 里）：心跳只写正式库
    try:
        sched = AsyncIOScheduler(timezone=s.tz)
        Planner(app, sched).install()
        jobs = {j.id: j for j in sched.get_jobs()}
        assert "monitor:tick" not in jobs
        job = jobs["runtime:heartbeat"]
        assert job.max_instances == 1 and job.coalesce and job.misfire_grace_time is None
        assets = dst / "assets.yaml"
        assets.write_text(add_asset_text(assets.read_text(encoding="utf-8"),
                                         {"symbol": "LITE", "name": "Lumentum", "theme": "optics"}, "测试加入"),
                          encoding="utf-8")
        await job.func()
        assert "LITE" in s.universe.symbols  # 读到了新范围
        hb = json.loads(app.storage.kv_get("runtime:heartbeat"))
        assert hb["pid"] and hb["at"]
    finally:
        await app.aclose()


def test_changed_settings_lists_dotted_keys():
    from tickersentinel.app import changed_settings, restart_notice

    old = {"bars": {"extra_symbols": [], "sip_repair": True}, "monitor": {"price": {"day_pct": [5, 8]}}, "log_level": "INFO"}
    new = {"bars": {"extra_symbols": ["QQQ"], "sip_repair": True}, "monitor": {"price": {"day_pct": [5, 9]}}, "log_level": "DEBUG",
           "web": {"port": 1}}
    assert changed_settings(old, new) == ["bars.extra_symbols", "log_level", "monitor.price.day_pct", "web"]
    assert changed_settings(old, old) == []
    assert restart_notice(["bars.extra_symbols"]) == "settings.yaml 改了 bars.extra_symbols，要重启 tsen run 才生效（监控范围以外的改动不会热更新）"
    many = restart_notice([f"a.k{i}" for i in range(10)])
    assert "a.k7" in many and "a.k8" not in many and "等 10 项" in many
