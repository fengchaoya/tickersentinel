"""设置字段表（settings_schema.py）：每个 key 都是 Settings 里真实存在的路径、choice 的值都能通过校验、生效方式的判断。"""

from __future__ import annotations

import json
import re

import pytest

from tickersentinel import settings_schema as ss
from tickersentinel.config import Settings
from tickersentinel.secrets_store import ENV_KEYS


def _default() -> Settings:
    return Settings.model_validate({"universe": {}})


def _get(obj, key: str):
    for name in key.split("."):
        assert hasattr(obj, name), f"{key}：{type(obj).__name__} 没有 {name}"
        obj = getattr(obj, name)
    return obj


def _nested(key: str, value) -> dict:
    d: dict = {"universe": {}}
    node = d
    *parents, last = key.split(".")
    for name in parents:
        node = node.setdefault(name, {})
    node[last] = value
    return d


def test_every_key_exists_on_settings():
    s = _default()
    for f in ss.FIELDS:
        _get(s, f.key)


def test_keys_unique_and_metadata_valid():
    keys = [f.key for f in ss.FIELDS]
    assert len(keys) == len(set(keys))
    groups = {g for g, _ in ss.GROUPS}
    env_names = {k.name for k in ENV_KEYS}
    for f in ss.FIELDS:
        assert f.group in groups, f.key
        assert f.kind in ss.KINDS, f.key
        assert f.apply in ss.APPLY_MODES, f.key
        assert f.tier in ss.TIERS, f.key
        assert f.label, f.key
        assert set(f.requires) <= env_names, f.key
        if f.kind in ("choice", "weekday"):
            assert f.choices, f.key


def test_every_group_has_fields():
    used = {f.group for f in ss.FIELDS}
    assert used == {g for g, _ in ss.GROUPS}


def test_choice_values_pass_validation():
    for f in ss.FIELDS:
        for value, label in f.choices:
            assert label
            s = Settings.model_validate(_nested(f.key, value))
            assert _get(s, f.key) == value


def test_min_max_pass_validation():
    for f in ss.FIELDS:
        for bound in (f.min, f.max):
            if bound is not None:
                value = int(bound) if f.kind == "int" else bound
                Settings.model_validate(_nested(f.key, value))


def test_kind_matches_default_type():
    s = _default()
    for f in ss.FIELDS:
        v = _get(s, f.key)
        if f.kind == "bool":
            assert isinstance(v, bool), f.key
        elif f.kind == "int":
            assert (v is None and f.nullable) or (isinstance(v, int) and not isinstance(v, bool)), f.key
        elif f.kind == "time":
            assert re.fullmatch(r"\d\d:\d\d", v), f.key
        elif f.kind == "list_str":
            assert isinstance(v, list), f.key
        elif f.kind in ("str", "text", "choice", "timezone", "weekday"):
            assert isinstance(v, str), f.key


def test_hidden_fields_not_in_table():
    keys = {f.key for f in ss.FIELDS}
    for hidden in ("storage.sqlite_path", "storage.bars_path", "web.host", "web.enabled", "log_level",
                   "monitor.prepare_minutes_before_open", "sources.prices.provider", "sources.prices.alpaca_feed",
                   "monitor.price.z_threshold", "monitor.price.day_pct"):
        assert hidden not in keys
    assert not any(k.startswith("monitor.options") for k in keys)
    provider = ss.field("notify.provider")
    assert provider is not None and "telegram" not in [c for c, _ in provider.choices]


@pytest.mark.parametrize("key,mode", [
    ("web.up_color", "hot"),
    ("timezone", "restart"),
    ("briefs.premarket.time", "hot"),
    ("events.digest.enabled", "hot"),
    ("attribution.enabled", "hot"),
    ("macro.attach_to_alerts", "hot"),
    ("macro.enabled", "restart"),
    ("notify.provider", "restart"),
    ("monitor.interval_seconds", "restart"),
    ("web.port", "restart"),
    # llm.* 一律热应用（档案、任务链、更深的路径）
    ("llm.providers.local.model", "hot"),
    ("llm.tasks.brief", "hot"),
    ("llm.brief_max_items", "hot"),
    ("llm", "hot"),
    # 字段下面更深的路径：跟字段走
    ("bars.extra_symbols.0", "restart"),
    ("briefs.premarket.time.x", "hot"),
    # 不在表里 / 只是字段的上层：一律 restart
    ("briefs", "restart"),
    ("briefs.premarket.lookback_hours", "restart"),
    ("storage.sqlite_path", "restart"),
    ("universe.benchmark", "restart"),
    ("nonexistent", "restart"),
])
def test_apply_mode(key, mode):
    assert ss.apply_mode(key) == mode


def test_hot_and_restart_keys_split():
    changed = ["web.up_color", "timezone", "llm.tasks.chat", "monitor.enabled", "briefs.weekly.day_of_week"]
    assert ss.hot_keys(changed) == ["web.up_color", "llm.tasks.chat", "briefs.weekly.day_of_week"]
    assert ss.restart_keys(changed) == ["timezone", "monitor.enabled"]


def test_hot_fields_are_the_agreed_ones():
    """“hot” 只标给第 C 节能热应用的字段（规格里列的）：改这张表时同步改 App.apply_settings 和它的测试。"""
    hot = {f.key for f in ss.FIELDS if f.apply == "hot"}
    assert hot == {
        "web.up_color", "llm.reader_profile", "llm.brief_max_chars", "attribution.enabled", "attribution.use_web_search",
        "chat.enabled", "macro.attach_to_alerts",
        "briefs.premarket.enabled", "briefs.premarket.time", "briefs.close.enabled", "briefs.close.minutes_after_close",
        "briefs.weekly.enabled", "briefs.weekly.day_of_week", "briefs.weekly.time",
        "briefs.weekend.enabled", "briefs.weekend.minutes_before_reopen", "briefs.weekend.min_days",
        "events.digest.enabled", "events.digest.time",
    }


def test_schema_is_json_serializable():
    data = json.loads(json.dumps(ss.schema(), ensure_ascii=False))
    assert [g["id"] for g in data["groups"]] == [g for g, _ in ss.GROUPS]
    assert len(data["fields"]) == len(ss.FIELDS)
    assert data["llm_blocks"] == ["llm.providers", "llm.tasks"]
    up = next(f for f in data["fields"] if f["key"] == "web.up_color")
    assert up["choices"] == [["red", "红涨绿跌"], ["green", "绿涨红跌"]]


def test_field_lookup():
    assert ss.field("web.port").min == 1024
    assert ss.field("nope") is None
