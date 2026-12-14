"""settings.yaml 的写入（settings_store.py）：只改目标行、按磁盘值改、整套加载验证、指纹核对、备份 / 撤销、原子写、llm_patch。"""

from __future__ import annotations

import difflib
import json
import shutil
import stat
from pathlib import Path

import pytest
import yaml

import tickersentinel.settings_store as store
from tickersentinel.config import Secrets, load_from
from tickersentinel.secrets_store import CUSTOM_KEY_RE
from tickersentinel.settings_store import UNSET, SettingsConflict, SettingsEditor, SettingsError, llm_patch

from conftest import TEST_CONFIG


@pytest.fixture
def cfg(tmp_path):
    """测试配置的副本：放在 config.local/（不假设 config/settings.yaml），主库在 tmp/data/。"""
    d = tmp_path / "config.local"
    shutil.copytree(TEST_CONFIG.parent, d)
    return d


def _settings(cfg: Path, tmp_path: Path):
    s = load_from(cfg / "settings.yaml", cfg / "assets.yaml", cfg / "themes")
    s.secrets = Secrets()
    s.storage.sqlite_path = str(tmp_path / "data" / "tickersentinel.sqlite3")
    return s


@pytest.fixture
def editor(cfg, tmp_path):
    return SettingsEditor(_settings(cfg, tmp_path))


def _diff(a: str, b: str) -> list[str]:
    return [ln for ln in difflib.unified_diff(a.splitlines(), b.splitlines(), lineterm="", n=0)
            if ln[:1] in "+-" and not ln.startswith(("+++", "---"))]


def test_paths_follow_settings(editor, cfg, tmp_path):
    assert editor.path == cfg / "settings.yaml"
    assert editor.history_dir == tmp_path / "data" / "settings_history"  # 和 scope_history 并列


def test_plan_and_commit_changes_only_target_lines(editor, cfg):
    path = cfg / "settings.yaml"
    orig = path.read_text(encoding="utf-8")
    ch = editor.plan({"briefs.premarket.time": "08:15", "monitor.interval_seconds": "90",
                      "notify.feishu_sync.calendar": True})
    assert ch.items == [("briefs.premarket.time", "07:30", "08:15"), ("monitor.interval_seconds", 60, 90),
                        ("notify.feishu_sync.calendar", False, True)]
    assert ch.base == editor.version()
    assert path.read_text(encoding="utf-8") == orig  # plan 不写
    res = editor.commit(ch, expect_base=ch.base)
    new = path.read_text(encoding="utf-8")
    diff = _diff(orig, new)
    assert diff == [
        '-    time: "07:30"                # 本地时间', '+    time: "08:15"                # 本地时间',
        "-  interval_seconds: 60           # 检测频率", "+  interval_seconds: 90           # 检测频率",
    ] + [ln for ln in diff[4:]]
    assert len(diff) == 6 and diff[4].startswith("-    calendar: false") and diff[5].startswith("+    calendar: true")
    assert "# 本地时间" in new  # 注释保留
    assert res.settings.briefs.premarket.time == "08:15" and res.settings.monitor.interval_seconds == 90
    assert res.sha == editor.version() and res.history_id
    entry = editor.history_dir / res.history_id
    assert (entry / "settings.yaml").read_text(encoding="utf-8") == orig
    manifest = json.loads((entry / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["before"] == ch.base and manifest["after"] == res.sha
    assert manifest["items"][0] == ["briefs.premarket.time", "07:30", "08:15"]
    assert editor.last_change()["id"] == res.history_id


def test_time_written_quoted(editor, cfg):
    """08:00 不加引号时 PyYAML 按六十进制读成 480。"""
    editor.commit(ch := editor.plan({"events.digest.time": "21:30"}), expect_base=ch.base)
    data = yaml.safe_load((cfg / "settings.yaml").read_text(encoding="utf-8"))
    assert data["events"]["digest"]["time"] == "21:30"


def test_missing_sections_are_created_and_unset_prunes(editor, cfg):
    path = cfg / "settings.yaml"
    orig = path.read_text(encoding="utf-8")
    assert "web:" not in orig  # 测试配置没有 web 这一节
    ch = editor.plan({"web.up_color": "green", "sources.prices.korea": "naver", "bars.extra_symbols": "QQQ, SPY"})
    res = editor.commit(ch, expect_base=ch.base)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["web"] == {"up_color": "green"} and data["sources"]["prices"]["korea"] == "naver"
    assert data["bars"] == {"extra_symbols": ["QQQ", "SPY"]}
    assert "extra_symbols: [QQQ, SPY]" in path.read_text(encoding="utf-8")  # 标量列表写成行内格式
    assert res.settings.web.up_color == "green"
    ch2 = editor.plan({"web.up_color": UNSET, "bars.extra_symbols": UNSET, "sources.prices.korea": UNSET})
    assert ch2.items == [("web.up_color", "green", "red"), ("bars.extra_symbols", ["QQQ", "SPY"], []),
                         ("sources.prices.korea", "naver", "yfinance")]
    editor.commit(ch2, expect_base=ch2.base)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert "web" not in data and "bars" not in data  # 删空的上层不留 `web: {}`
    assert "korea" not in data["sources"]["prices"] and data["sources"]["prices"]  # 有别的项的上层留着


def test_nullable_none_means_unset(editor):
    ch = editor.plan({"bars.keep_minute_days": 30})
    editor.commit(ch, expect_base=ch.base)
    ch2 = editor.plan({"bars.keep_minute_days": None})
    assert ch2.items == [("bars.keep_minute_days", 30, None)]
    assert "keep_minute_days" not in ch2.text


def test_unchanged_values_are_skipped(editor, cfg):
    path = cfg / "settings.yaml"
    ch = editor.plan({"timezone": "America/Chicago", "monitor.merge_minutes": 10})
    assert ch.items == [] and ch.patch == {} and ch.text == path.read_text(encoding="utf-8")
    res = editor.commit(ch, expect_base=ch.base)
    assert res.history_id is None and editor.last_change() is None
    # 只有一项真变了：没变的那项不进 items，也不改它的原文
    ch = editor.plan({"timezone": "America/Chicago", "monitor.merge_minutes": 5})
    assert ch.items == [("monitor.merge_minutes", 10, 5)] and list(ch.patch) == ["monitor.merge_minutes"]
    assert len(_diff(path.read_text(encoding="utf-8"), ch.text)) == 2


def test_disk_values_not_runtime_overrides(editor, cfg):
    """内存里的运行时覆盖（worktree 沙盒把 notify.provider 换成 console）绝不写回磁盘。"""
    editor.settings.override("notify.provider", "console")
    editor.settings.notify.feishu_sync.bitable = True  # 没登记的内存改动同样不算
    ch = editor.plan({"web.up_color": "green"})
    editor.commit(ch, expect_base=ch.base)
    data = yaml.safe_load((cfg / "settings.yaml").read_text(encoding="utf-8"))
    assert data["notify"]["provider"] == "feishu"
    assert data["notify"]["feishu_sync"]["bitable"] is False
    assert editor.current()["notify"]["provider"] == "feishu"
    assert editor.effective()["notify.provider"] == "feishu"
    assert store.effective(editor.settings)["notify.provider"] == "console"  # 给定的 Settings 照它自己的值


@pytest.mark.parametrize("patch,msg", [
    ({"storage.sqlite_path": "x"}, "不是可以在设置界面改的项"),
    ({"universe.benchmark": "QQQ"}, "不是可以在设置界面改的项"),
    ({"web.up_color": "blue"}, "web.up_color"),
    ({"notify.provider": "telegram"}, "notify.provider"),
    ({"monitor.interval_seconds": 5}, "不能小于"),
    ({"monitor.interval_seconds": "abc"}, "monitor.interval_seconds"),
    ({"monitor.interval_seconds": 1.5}, "整数"),
    ({"attribution.enabled": "maybe"}, "attribution.enabled"),
    ({"timezone": "Mars/Olympus"}, "timezone"),
    ({"timezone": "America"}, "timezone"),  # 时区名打了一半：ZoneInfo 对目录名抛 OSError
    ({"timezone": "../etc"}, "timezone"),
    ({"web.port": "inf"}, "web.port"),
    ({"web.port": "1e400"}, "web.port"),
    ({"web.port": float("-inf")}, "web.port"),
    ({"web.port": float("nan")}, "web.port"),
    ({"briefs.premarket.time": "25:00"}, "briefs.premarket.time"),
    ({"events.collect_times": ["6:40"]}, "events.collect_times"),
    ({"monitor.enabled": None}, "不能留空"),
    ({"llm.tasks": ["local"]}, "字典"),
])
def test_invalid_patches_raise(editor, cfg, patch, msg):
    before = (cfg / "settings.yaml").read_bytes()
    with pytest.raises(SettingsError, match=msg.replace(".", r"\.")):
        editor.plan(patch)
    assert (cfg / "settings.yaml").read_bytes() == before


def test_bool_and_list_coercion(editor):
    ch = editor.plan({"attribution.enabled": "false", "events.collect_times": "06:00, 18:00"})
    assert ch.items == [("attribution.enabled", True, False), ("events.collect_times", ["06:40", "18:30"], ["06:00", "18:00"])]
    assert ch.settings.events.collect_times == ["06:00", "18:00"]


def test_conflict_when_file_changed_after_plan(editor, cfg):
    path = cfg / "settings.yaml"
    ch = editor.plan({"web.up_color": "green"})
    path.write_text(path.read_text(encoding="utf-8") + "\n# 手改了一下\n", encoding="utf-8")
    changed = path.read_bytes()
    with pytest.raises(SettingsConflict, match="请重新载入"):
        editor.commit(ch, expect_base=ch.base)
    assert path.read_bytes() == changed and editor.last_change() is None
    # 界面载入时的指纹和出方案时的对不上，同样拒绝
    ch = editor.plan({"web.up_color": "green"})
    with pytest.raises(SettingsConflict):
        editor.commit(ch, expect_base="0" * 64)


def test_readonly_refuses(cfg, tmp_path):
    ed = SettingsEditor(_settings(cfg, tmp_path), readonly=True)
    ch = ed.plan({"web.up_color": "green"})  # 出方案可以
    with pytest.raises(SettingsError, match="预览模式不写配置"):
        ed.commit(ch, expect_base=ch.base)
    with pytest.raises(SettingsError, match="预览模式不写配置"):
        ed.undo("x")
    assert not ed.history_dir.exists()


def test_commit_restores_when_reload_fails(editor, cfg, monkeypatch):
    path = cfg / "settings.yaml"
    orig = path.read_bytes()
    ch = editor.plan({"web.up_color": "green"})

    def broken(*a, **k):
        raise ValueError("assets.yaml 坏了")

    monkeypatch.setattr(editor, "load", broken)
    with pytest.raises(SettingsError, match="已还原"):
        editor.commit(ch, expect_base=ch.base)
    assert path.read_bytes() == orig
    assert editor.last_change() is None


def test_atomic_write_keeps_mode_and_leaves_nothing(editor, cfg):
    path = cfg / "settings.yaml"
    path.chmod(0o640)
    names = sorted(p.name for p in cfg.iterdir())
    ch = editor.plan({"web.up_color": "green"})
    editor.commit(ch, expect_base=ch.base)
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert sorted(p.name for p in cfg.iterdir()) == names  # 没有留下临时文件


def test_undo_restores_and_checks(editor, cfg):
    path = cfg / "settings.yaml"
    orig = path.read_bytes()
    r1 = editor.commit(c := editor.plan({"web.up_color": "green"}), expect_base=c.base)
    mid = path.read_bytes()
    r2 = editor.commit(c := editor.plan({"monitor.merge_minutes": 3}), expect_base=c.base)
    with pytest.raises(SettingsConflict, match="不是最近一次"):
        editor.undo(r1.history_id)
    res = editor.undo(r2.history_id)
    assert path.read_bytes() == mid
    assert res.items == [("monitor.merge_minutes", 3, 10)] and res.settings.monitor.merge_minutes == 10
    assert editor.last_change()["id"] == r1.history_id  # 撤销掉的那一条不再是“最近一次”
    # 之后又被改过：拒绝
    path.write_bytes(path.read_bytes() + b"\n# x\n")
    with pytest.raises(SettingsConflict, match="又被改过"):
        editor.undo(r1.history_id)
    path.write_bytes(mid)
    editor.undo(r1.history_id)
    assert path.read_bytes() == orig and editor.last_change() is None
    with pytest.raises(SettingsConflict):
        editor.undo(r1.history_id)


def test_undo_refuses_foreign_path(editor):
    r = editor.commit(c := editor.plan({"web.up_color": "green"}), expect_base=c.base)
    m = editor.history_dir / r.history_id / "manifest.json"
    data = json.loads(m.read_text(encoding="utf-8"))
    data["path"] = "/somewhere/else/settings.yaml"  # tsen sandbox 从别处拷来的记录
    m.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(SettingsError, match="不是现在这份配置"):
        editor.undo(r.history_id)


def test_history_is_pruned(editor, monkeypatch):
    monkeypatch.setattr(store, "MAX_HISTORY", 3)
    for n in range(5):
        editor.commit(c := editor.plan({"monitor.merge_minutes": n}), expect_base=c.base)
    assert len(editor.history()) == 3
    assert editor.last_change()["items"] == [["monitor.merge_minutes", 3, 4]]


def test_scope_history_is_separate(editor, tmp_path):
    editor.commit(c := editor.plan({"web.up_color": "green"}), expect_base=c.base)
    assert not (tmp_path / "data" / "scope_history").exists()


# ───────── 大模型档案 ─────────


def test_llm_patch_autofill():
    p = llm_patch({
        "local": {"kind": "openai_compat", "base_url": "http://127.0.0.1:1234/v1", "model": "qwen/qwen3-30b",
                  "reasoning_effort": "low", "temperature": None},
        "lan": {"kind": "openai_compat", "base_url": "http://localhost:1234/v1", "model": "m", "lmstudio": {}},
        "ollama": {"kind": "openai_compat", "base_url": "http://localhost:11434/v1", "model": "llama"},
        "claude": {"kind": "anthropic", "model": "claude-sonnet-5-5"},
        "openai": {"kind": "openai_compat", "base_url": "https://api.openai.com/v1", "model": "gpt-5-mini"},
        "o-model": {"kind": "openai_compat", "base_url": "https://api.openai.com/v1", "model": "o4-mini",
                    "api_key_env": "MY_OPENAI_API_KEY", "max_tokens_param": "max_tokens"},
        "deep-seek": {"kind": "openai_compat", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"},
        "router": {"kind": "openai_compat", "base_url": "https://openrouter.ai/api/v1", "model": "openai/gpt-5"},
    }, {"brief": ["local", "claude"]})
    pr = p["llm.providers"]
    assert pr["local"]["reasoning_effort"] == "none" and "temperature" not in pr["local"]  # LM Studio 必须 none
    assert "api_key_env" not in pr["local"]
    assert pr["lan"]["reasoning_effort"] == "none"
    assert "reasoning_effort" not in pr["ollama"] and "api_key_env" not in pr["ollama"]  # 本机别的服务：不是 LM Studio、不要 key
    assert pr["claude"]["api_key_env"] == "ANTHROPIC_API_KEY"
    assert pr["openai"]["api_key_env"] == "OPENAI_API_KEY"
    assert pr["openai"]["max_tokens_param"] == "max_completion_tokens"
    assert pr["o-model"]["api_key_env"] == "MY_OPENAI_API_KEY" and pr["o-model"]["max_tokens_param"] == "max_tokens"  # 写了的不改
    assert pr["deep-seek"]["api_key_env"] == "DEEP_SEEK_API_KEY" and "max_tokens_param" not in pr["deep-seek"]
    assert pr["router"]["api_key_env"] == "ROUTER_API_KEY" and pr["router"]["max_tokens_param"] == "max_completion_tokens"
    assert p["llm.tasks"] == {"brief": ["local", "claude"]}
    assert llm_patch(None, None) == {}


def test_llm_patch_autofill_avoids_reserved_key_names():
    """档案名叫 anthropic / finnhub / opendart……的 OpenAI 兼容服务：补出来的变量名不能是 .env 里已有用途的密钥
    （否则新 key 覆盖原来那份，或者把真正的 Anthropic 密钥发给第三方）；和别的档案写明的变量名也不撞。"""
    def compat(**kw):
        return {"kind": "openai_compat", "base_url": "https://openrouter.ai/api/v1", "model": "m", **kw}

    pr = llm_patch({"anthropic": compat(), "openai": compat(), "finnhub": compat(), "opendart": compat(),
                    "deepseek": compat(), "mine": compat(api_key_env="ROUTER_API_KEY"), "router": compat(),
                    "claude": {"kind": "anthropic", "model": "claude-sonnet-5-5"}}, None)["llm.providers"]
    assert pr["anthropic"]["api_key_env"] == "LLM_ANTHROPIC_API_KEY"
    assert pr["openai"]["api_key_env"] == "LLM_OPENAI_API_KEY"
    assert pr["finnhub"]["api_key_env"] == "LLM_FINNHUB_API_KEY"
    assert pr["opendart"]["api_key_env"] == "LLM_OPENDART_API_KEY"
    assert pr["deepseek"]["api_key_env"] == "DEEPSEEK_API_KEY"  # 不撞的照旧
    assert pr["mine"]["api_key_env"] == "ROUTER_API_KEY"  # 写明的照用
    assert pr["router"]["api_key_env"] == "LLM_ROUTER_API_KEY"  # 和别的档案写明的撞了
    assert pr["claude"]["api_key_env"] == "ANTHROPIC_API_KEY"  # 真正的 Claude 照旧
    # 两个档案名折成同一个变量名（my-router / my_router）：第二个加序号
    pr = llm_patch({"my-router": compat(), "my_router": compat(), "llm_x": compat(api_key_env="LLM_MY_ROUTER_API_KEY")},
                   None)["llm.providers"]
    assert pr["my-router"]["api_key_env"] == "MY_ROUTER_API_KEY"
    assert pr["my_router"]["api_key_env"] == "LLM_MY_ROUTER_2_API_KEY"
    for cfg in pr.values():
        assert CUSTOM_KEY_RE.match(cfg["api_key_env"])


def test_llm_providers_round_trip_is_noop(editor, cfg):
    eff = editor.effective()
    ch = editor.plan(llm_patch(eff["llm.providers"], eff["llm.tasks"]))
    assert ch.items == []


def test_llm_providers_edit(editor, cfg):
    path = cfg / "settings.yaml"
    orig = path.read_text(encoding="utf-8")
    prov = editor.effective()["llm.providers"]
    prov["local"]["model"] = "qwen/qwen3-30b"
    del prov["openai"]
    del prov["claude_research"]  # 删掉它不报错：加载时自动补回，也不算“删掉了”
    prov["deepseek"] = {"kind": "openai_compat", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"}
    tasks = {"brief": ["local", "deepseek"], "attribution": ["local"], "events": ["local"], "chat": ["local"], "scope": []}
    ch = editor.plan(llm_patch(prov, tasks))
    keys = [k for k, _, _ in ch.items]
    assert keys == ["llm.providers.local", "llm.providers.openai", "llm.providers.deepseek", "llm.tasks.brief"]
    assert ch.items[1][2] is None and ch.items[2][1] is None
    res = editor.commit(ch, expect_base=ch.base)
    s = res.settings
    assert s.llm.providers["local"].model == "qwen/qwen3-30b" and "openai" not in s.llm.providers
    assert s.llm.providers["deepseek"].api_key_env == "DEEPSEEK_API_KEY"
    assert "claude_research" in s.llm.providers and s.llm.tasks.brief == ["local", "deepseek"]
    new = path.read_text(encoding="utf-8")
    assert "model: qwen/qwen3-30b      # 也可以换成" in new  # 原地改，注释保留
    assert "timeout_seconds: 300\n" in new  # 没改的数字不变成 300.0
    assert "lms_path" not in new and "extra_body" not in new  # 默认值、文件里原来没写的字段不写进去
    data = yaml.safe_load(new)
    assert data["llm"]["providers"]["deepseek"] == {"kind": "openai_compat", "base_url": "https://api.deepseek.com/v1",
                                                    "model": "deepseek-chat", "api_key_env": "DEEPSEEK_API_KEY"}
    assert orig.count("\n") - 10 < new.count("\n") < orig.count("\n") + 10


def test_llm_provider_still_referenced_by_task(editor):
    prov = editor.effective()["llm.providers"]
    del prov["local"]
    with pytest.raises(SettingsError, match="llm.tasks"):
        editor.plan(llm_patch(prov, None))


def test_effective_covers_all_fields(editor):
    from tickersentinel.settings_schema import FIELDS

    eff = editor.effective()
    assert set(eff) == {f.key for f in FIELDS} | {"llm.providers", "llm.tasks"}
    json.dumps(eff, ensure_ascii=False)
    assert eff["briefs.premarket.time"] == "07:30" and eff["web.port"] == 8765  # 文件里没写的取 pydantic 默认


def test_modules_import_light():
    """设置相关的三个模块不拖进 pandas / 交易日历 / scope（设置模式的网页、命令行要快）。"""
    import subprocess
    import sys

    code = ("import sys, tickersentinel.settings_store, tickersentinel.secrets_store, tickersentinel.settings_schema;"
            "print(','.join(m for m in ('pandas', 'exchange_calendars', 'tickersentinel.scope', 'httpx') if m in sys.modules))")
    src = Path(store.__file__).resolve().parents[1]
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                         env={"PYTHONPATH": str(src), "PATH": "/usr/bin:/bin", "TICKERSENTINEL_HOME": str(src.parent)})
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == ""


# ───────── 恢复默认不删下一节的标题注释 ─────────


def _comment_lines(text: str) -> list[str]:
    return sorted(ln.strip() for ln in text.splitlines() if ln.lstrip().startswith("#"))


def _assert_comments_kept(before: str, after: str) -> None:
    left = _comment_lines(after)
    missing = []
    for ln in _comment_lines(before):
        if ln in left:
            left.remove(ln)
        else:
            missing.append(ln)
    assert not missing, missing


@pytest.mark.parametrize("source", ["fixture", "example"])
def test_unset_keeps_all_comment_lines(source, tmp_path):
    """ruamel 把下一节的标题注释挂在上一节最后一个键上：删这个键（设置页“恢复默认”）时注释要留下。"""
    from tickersentinel.settings_schema import FIELDS

    d = tmp_path / "cfg"
    src = TEST_CONFIG.parent if source == "fixture" else Path(__file__).resolve().parents[1] / "config"
    shutil.copytree(src, d)
    ed = SettingsEditor(_settings(d, tmp_path))
    orig = (d / "settings.yaml").read_text(encoding="utf-8")
    present = yaml.safe_load(orig)
    tried = 0
    for f in FIELDS:
        node: object = present
        for name in f.key.split("."):
            node = node.get(name, UNSET) if isinstance(node, dict) else UNSET
        if node is UNSET:
            continue
        tried += 1
        ch = ed.plan({f.key: UNSET})
        _assert_comments_kept(orig, ch.text)
    assert tried >= 10


@pytest.mark.parametrize("key,value", [("bars.extra_symbols", ["QQQ"]), ("macro.fed_odds.kalshi", False),
                                       ("sources.filings.dart.enabled", False), ("llm.reader_profile", "简洁")])
def test_set_then_unset_keeps_comments(editor, cfg, key, value):
    path = cfg / "settings.yaml"
    orig = path.read_text(encoding="utf-8")
    ch = editor.plan({key: value})
    editor.commit(ch, expect_base=ch.base)
    mid = path.read_text(encoding="utf-8")
    ch2 = editor.plan({key: UNSET})
    assert ch2.items
    _assert_comments_kept(mid, ch2.text)
    _assert_comments_kept(orig, ch2.text)


def test_removing_provider_keeps_following_comments(editor, cfg):
    path = cfg / "settings.yaml"
    orig = path.read_text(encoding="utf-8")
    prov = editor.effective()["llm.providers"]
    del prov["openai"]
    ch = editor.plan(llm_patch(prov, None))
    assert [k for k, _, _ in ch.items] == ["llm.providers.openai"]
    _assert_comments_kept(orig, ch.text)


def test_llm_patch_private_hosts_need_no_key():
    """局域网 / Tailscale 上的 LM Studio、Ollama 不补 api_key_env（补了会被当成“没配好”跳过）；空字符串 = 明确不要 key。"""
    from tickersentinel.config import LLMProviderCfg
    from tickersentinel.llm.client import build_provider

    urls = {"lan": "http://192.168.1.20:1234/v1", "mdns": "http://mac-studio.local:11434/v1",
            "ts": "http://100.101.102.103:1234/v1", "magic": "http://studio.tail1234.ts.net:1234/v1",
            "bare": "http://studio:11434/v1", "ten": "http://10.0.0.5:8000/v1"}
    p = llm_patch({n: {"kind": "openai_compat", "base_url": u, "model": "qwen", "api_key_env": None}
                   for n, u in urls.items()}, None)["llm.providers"]
    for name in urls:
        assert "api_key_env" not in p[name], name
        assert build_provider(name, LLMProviderCfg(**p[name])).configured
    # 公网上的兼容服务照补；明确不要 key（空字符串）时不补；局域网上要 key 的服务写名字照用
    p = llm_patch({"cloud": {"kind": "openai_compat", "base_url": "https://api.example.com/v1", "model": "m"},
                   "cloud_nokey": {"kind": "openai_compat", "base_url": "https://api.example.com/v1", "model": "m",
                                   "api_key_env": ""},
                   "lan_key": {"kind": "openai_compat", "base_url": "http://192.168.1.20:8000/v1", "model": "m",
                               "api_key_env": "LAN_KEY_API_KEY"},
                   "claude": {"kind": "anthropic", "model": "claude-sonnet-5-5", "api_key_env": ""}},
                  None)["llm.providers"]
    assert p["cloud"]["api_key_env"] == "CLOUD_API_KEY"
    assert "api_key_env" not in p["cloud_nokey"]
    assert p["lan_key"]["api_key_env"] == "LAN_KEY_API_KEY"
    assert p["claude"]["api_key_env"] == "ANTHROPIC_API_KEY"


def test_render_wraps_any_load_error(editor, monkeypatch):
    """整套加载时冒出的任何异常（不只是 ValueError / TypeError）都转成 SettingsError，网页按 400 返回。"""
    def boom(*a, **k):
        raise IsADirectoryError(21, "Is a directory")

    monkeypatch.setattr(store, "load_from", boom)
    with pytest.raises(SettingsError, match="读不通"):
        editor.plan({"monitor.interval_seconds": 90})


@pytest.mark.parametrize("which", ["fixture", "example"])
def test_emptying_a_commented_mapping_still_loads(which, tmp_path):
    """把带注释的映射换成空字典（lmstudio 段恢复默认、extra_body 清空）：以前 ruamel 把 `{}` 写到下一行行首，整份读不通。"""
    root = Path(__file__).resolve().parents[1]
    src = TEST_CONFIG.parent if which == "fixture" else root / "config"
    d = tmp_path / "cfg"
    shutil.copytree(src, d)
    ed = SettingsEditor(_settings(d, tmp_path))
    provs = {n: p.model_dump(exclude_none=True) for n, p in ed.load().llm.providers.items()}
    for cfg_ in provs.values():
        if "lmstudio" in cfg_:
            cfg_["lmstudio"] = {}
        cfg_["extra_body"] = {}
    ch = ed.plan(llm_patch(provs, None))
    ed.commit(ch, expect_base=ch.base)
    text = (d / "settings.yaml").read_text(encoding="utf-8")
    assert "\n{}" not in text
    loaded = load_from(d / "settings.yaml", d / "assets.yaml", d / "themes")
    assert all(p.extra_body == {} for p in loaded.llm.providers.values())


def _reindent(text: str, factor: int = 2) -> str:
    """把 2 空格缩进的 YAML 换成 2×factor 空格（手写的 4 空格文件）。"""
    out = []
    for ln in text.splitlines(keepends=True):
        stripped = ln.lstrip(" ")
        out.append(" " * ((len(ln) - len(stripped)) * factor) + stripped)
    return "".join(out)


def test_four_space_file_changes_only_target_lines(cfg, tmp_path):
    """手写的 4 空格缩进的 settings.yaml：改一项只动那一行（原来 ruamel 按 2 空格写，_splice 对不上原文、整份重排）；
    块状列表整块替换时，后面别的节的标题注释也留着。"""
    path = cfg / "settings.yaml"
    text = _reindent(path.read_text(encoding="utf-8"))
    line = next(ln for ln in text.splitlines(keepends=True) if ln.startswith("    collect_times:"))
    text = text.replace(line, '    collect_times:\n        - "06:40"\n        - "18:30"\n    # digest section\n', 1)
    path.write_text(text, encoding="utf-8")
    assert store._guess_indent(text) == (4, 6, 4)
    ed = SettingsEditor(_settings(cfg, tmp_path))
    ch = ed.plan({"monitor.interval_seconds": 30})
    diff = _diff(text, ch.text)
    assert len(diff) == 2 and diff[0].startswith("-    interval_seconds: 60") and diff[1].startswith("+    interval_seconds: 30"), diff
    ch = ed.plan({"events.collect_times": "06:40, 12:00"})
    assert "    # digest section\n" in ch.text
    assert yaml.safe_load(ch.text)["events"]["collect_times"] == ["06:40", "12:00"]
    assert len(_diff(text, ch.text)) <= 6, _diff(text, ch.text)
    ed.commit(ch, expect_base=ch.base)
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["monitor"]["interval_seconds"] == 60


def test_guess_indent_defaults():
    assert store._guess_indent("a: 1\n") == (2, 4, 2)
    assert store._guess_indent("a:\n  b: 1\n  c:\n  - x\n") == (2, 2, 0)
    assert store._guess_indent("a:\n  b:\n    - x\n") == (2, 4, 2)
