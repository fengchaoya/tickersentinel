"""持仓页“编辑”的写入核心：scope/yamltext.py（按位置改 yaml，注释不丢）和 scope/details.py（只写变了的字段、核对写法、影响谁）。"""

import copy
import random
import shutil
from pathlib import Path

import pytest
import yaml

from tickersentinel.config import load_settings
from tickersentinel.scope import details, yamltext
from tickersentinel.scope.details import DetailError, plan_edit
from tickersentinel.scope.edit import ScopeConflict, ScopeEditor, settings_after

from conftest import TEST_CONFIG

THEME = """\
# 开头的说明
name: 存储芯片
benchmark: SOXX                  # 费城半导体 ETF

peers:                           # 残差相关
  WDC: 西部数据                  # 0.72
  "285A.T": 铠侠

catalysts:
  # 云厂商
  MSFT: 微软
  ORCL: 甲骨文
  # AI 芯片
  NVDA: 英伟达

news:
  en: ["DRAM prices", "HBM"]     # 英文
indicators:
  - {key: krw, name: 美元/韩元, symbol: "KRW=X"}   # 汇率
  - {key: kospi, name: KOSPI, symbol: "^KS11"}     # 大盘
"""


# ───────── yamltext ─────────


def test_sync_touches_only_the_changed_lines():
    new = yaml.safe_load(THEME)
    del new["catalysts"]["ORCL"]
    new["peers"]["STX"] = "希捷"
    new["indicators"].pop(0)
    new["note"] = "第一行\n第二行: #不是注释"
    out = yamltext.sync(THEME, (), new)
    assert yaml.safe_load(out) == new
    old, now = THEME.splitlines(), out.splitlines()
    assert [x for x in old if x not in now] == ["  ORCL: 甲骨文", '  - {key: krw, name: 美元/韩元, symbol: "KRW=X"}   # 汇率']
    assert [x for x in now if x not in old] == ["  STX: 希捷", 'note: "第一行\\n第二行: #不是注释"']
    assert now.index("  STX: 希捷") == now.index('  "285A.T": 铠侠') + 1  # 接在最后一项后面，不落到空行之后
    assert "  # AI 芯片" in now  # 删掉 ORCL 不带走下一组的小标题


def test_sync_drops_the_stale_comment_of_a_replaced_benchmark():
    out = yamltext.sync(THEME, (), {**yaml.safe_load(THEME), "benchmark": "SMH"})
    assert "benchmark: SMH\n" in out and "费城半导体" not in out


@pytest.mark.parametrize("v", ["NO", "on", "null", "1.5", "005930", "a: b", "x #y", "'q\"", "[a", "- x", "", " 前后空格 ", "2026-12-23",
                               "多\n行", "~", "=", "a\tb", "<<", "é, è", "\u2028"])
def test_any_text_survives_as_value_key_and_list_item(v):
    for new in ({"peers": {"MU": v}}, {"news": {"en": [v, "z"]}}, {"peers": {v or "k": "x"}}):
        data = {**yaml.safe_load(THEME), **new}
        assert yaml.safe_load(yamltext.sync(THEME, (), data)) == data


def test_random_edits_always_read_back_exactly():
    rnd = random.Random(7)
    texts = [THEME, *(p.read_text(encoding="utf-8") for p in sorted((TEST_CONFIG.parent / "themes").glob("*.yaml")))]
    for _ in range(80):
        text = rnd.choice(texts)
        new = yaml.safe_load(text)
        for sec in ("peers", "overnight", "catalysts"):
            for code in list(new.get(sec) or {}):
                if rnd.random() < 0.3:
                    del new[sec][code]
            for n in range(rnd.randint(0, 2)):
                new.setdefault(sec, {})[f"N{n}{rnd.randint(0, 9)}"] = rnd.choice(["甲", "a: b", "no", "x\ny"])
            if not new.get(sec):
                new.pop(sec, None)
        assert yaml.safe_load(yamltext.sync(text, (), copy.deepcopy(new))) == new


def test_block_scalars_and_missing_final_newline():
    text = "a: |\n  一\n  二\n# 说明\nb: >-\n  x\n  y\nc: 1"
    out = yamltext.sync(text, (), {"b": "x y", "c": 2, "d": [1]})
    assert yaml.safe_load(out) == {"b": "x y", "c": 2, "d": [1]} and "# 说明" in out
    out = yamltext.sync(text, (), {"a": "新", "b": "z", "c": 1})
    assert yaml.safe_load(out) == {"a": "新", "b": "z", "c": 1} and "# 说明" in out


def test_unusual_yaml_is_refused_instead_of_guessed():
    with pytest.raises(yamltext.YamlEditError):  # 别名：改一处会连带另一处
        yamltext.sync("a: &x {k: 1}\nb: *x\n", (), {"a": {"k": 2}, "b": {"k": 1}})
    with pytest.raises(yamltext.YamlEditError):
        yamltext.sync("a: 1\n", ("没有", "这条"), 2)


# ───────── details ─────────


@pytest.fixture
def s(tmp_path, monkeypatch):
    dst = tmp_path / "config"
    shutil.copytree(TEST_CONFIG.parent, dst)
    text = (dst / "settings.yaml").read_text(encoding="utf-8")
    (dst / "settings.yaml").write_text(text.replace("sqlite_path: data/tickersentinel.sqlite3",
                                                    f"sqlite_path: {tmp_path / 'data' / 'db.sqlite3'}"), encoding="utf-8")
    for var in ("TICKERSENTINEL_SETTINGS", "TICKERSENTINEL_ASSETS", "TICKERSENTINEL_THEMES"):
        monkeypatch.delenv(var, raising=False)
    return load_settings(dst / "settings.yaml", load_env=False)


def _file(s, name):
    return Path(s.paths[1]) if name == "assets" else Path(s.paths[2]) / f"{name}.yaml"


def test_submitting_the_form_unchanged_changes_nothing(s):
    for i in s.universe.watchlist:
        plan = plan_edit(s, i.symbol, {k: v for k, v in details.asset_values(i).items() if k in details.asset_fields(s, i)},
                         {k: details.theme_values(s.universe.themes[k]) for k in i.themes})
        assert plan.change is None and plan.diffs == []


def test_asset_edit_only_touches_that_item(s):
    plan = plan_edit(s, "mu", {"name": "美光", "note": "背景", "hours": "24x5", "monitor": False, "queries": {"en": ["Micron"]}})
    assert list(plan.change.files) == [str(_file(s, "assets"))] and plan.shared == {}
    before = yaml.safe_load(_file(s, "assets").read_text(encoding="utf-8"))
    after = yaml.safe_load(plan.change.files[str(_file(s, "assets"))])
    assert [x for x in after["assets"] if x["symbol"] != "MU"] == [x for x in before["assets"] if x["symbol"] != "MU"]
    mu = settings_after(s, plan.change).universe.find("MU")
    assert (mu.name, mu.note, mu.alert.hours, mu.monitor, mu.queries) == ("美光", "背景", "24x5", False, {"en": ["Micron"]})
    assert (mu.alert.rapid_pct, mu.alert.day_pct) == ((a.rapid_pct, a.day_pct) if (a := s.universe.find("MU").alert) else (None, None))


def test_theme_edit_lists_who_else_is_affected_and_keeps_overnight_alerts(s):
    th = details.theme_values(s.universe.themes["memory"])
    code = next(k for k, o in s.universe.themes["memory"].overnight.items() if o.alert)
    for x in th["overnight"]:
        if x["symbol"] == code:
            x["name"] = "新名字"
    th["peers"].append({"symbol": "stx", "name": "希捷"})
    plan = plan_edit(s, "MU", {}, {"memory": th})
    assert set(plan.shared["memory"]) == {"SNDK", "SKHY"} and plan.new_codes == {"STX": "peers"}
    assert "SNDK" in plan.change.summary
    new = settings_after(s, plan.change).universe.themes["memory"]
    assert new.peers["STX"] == "希捷" and new.overnight[code].name == "新名字"
    assert new.overnight[code].alert == s.universe.themes["memory"].overnight[code].alert


def test_new_theme_and_back_to_none(s):
    key = details.new_theme_key(s, "MU")
    vals = {"new": True, "name": "云", "benchmark": "basket", "peers": [{"symbol": "MSFT", "name": ""}, {"symbol": "ORCL", "name": ""}],
            "indicators": [{"symbol": "KRW=X", "name": "韩元"}, {"symbol": "^TNX", "name": ""}]}
    plan = plan_edit(s, "MU", {"themes": [key]}, {key: vals})
    assert plan.created == [key] and plan.change.base[str(_file(s, key))] is None
    u = settings_after(s, plan.change).universe
    assert u.benchmark_for("MU") == f"basket:{key}" and "MU" not in u.theme_holdings("memory")
    assert [(i.kind, i.ref) for i in u.themes[key].indicators] == [("level", "24h"), ("yield", "close")]
    assert settings_after(s, plan_edit(s, "MU", {"themes": []}).change).universe.benchmark_for("MU") == s.universe.themes["default"].benchmark
    with pytest.raises(DetailError):  # 新建了却没归入
        plan_edit(s, "MU", {"themes": ["memory"]}, {key: vals})
    with pytest.raises(DetailError):  # 不能借新建盖掉已有的
        plan_edit(s, "MU", {"themes": ["optics"]}, {"optics": {"new": True, "name": "x"}})


@pytest.mark.parametrize("asset, themes", [
    ({"name": "  "}, {}), ({"note": "x" * 2001}, {}), ({"queries": {"ja": ["メモリ"]}}, {}), ({"hours": "sometimes"}, {}),
    ({"themes": ["nope"]}, {}), ({"class": "crypto"}, {}), ({"monitor": "no"}, {}), ({"queries": ["x"]}, {}),
    ({}, {"memory": {"peers": [{"symbol": "a b"}]}}), ({}, {"memory": {"peers": [{"symbol": "IFX.DE"}]}}),
    ({}, {"memory": {"peers": [{"symbol": "^SOX"}]}}), ({}, {"memory": {"overnight": [{"symbol": "AAPL"}]}}),
    ({}, {"memory": {"benchmark": "^SOX"}}), ({}, {"memory": {"benchmark": ""}}), ({}, {"memory": {"name": ""}}),
    ({}, {"memory": {"benchmark": "basket", "peers": [{"symbol": "WDC"}]}}),
    ({}, {"memory": {"benchmark": "basket", "peers": [{"symbol": "WDC"}, {"symbol": "MU"}]}}),  # 去掉 MU 自己只剩 1 只
    ({}, {"nope": {"name": "x"}}), ({}, {"default": {"focus": "x"}}), ({}, {"../x": {"new": True, "name": "x"}}),
])
def test_bad_forms_are_refused_with_a_readable_reason(s, asset, themes):
    with pytest.raises(DetailError) as e:
        plan_edit(s, "MU", asset, themes)
    assert str(e.value) and "{" not in str(e.value)


def test_old_codes_are_not_second_guessed(s):
    """配置里原来就写着的（不管现在收不收）照旧留着，不能因为改别的字段就报错。"""
    path = _file(s, "memory")
    path.write_text(path.read_text(encoding="utf-8").replace("peers:", "peers:\n  IFX.DE: 英飞凌", 1), encoding="utf-8")
    s = ScopeEditor(s).reload()
    vals = {**details.theme_values(s.universe.themes["memory"]), "focus": "新的描述"}
    assert [d.field for d in plan_edit(s, "MU", {}, {"memory": vals}).diffs] == ["focus"]


def test_watch_only_items_have_fewer_fields(s):
    skhy = s.universe.find("SKHY")
    assert "themes" in details.asset_fields(s, skhy)  # 测试配置里 SKHY 是持仓
    path = _file(s, "assets")
    path.write_text(path.read_text(encoding="utf-8") + "  - {symbol: GC=F, name: 黄金, class: future, holding: false}\n", encoding="utf-8")
    s = ScopeEditor(s).reload()
    assert details.asset_fields(s, s.universe.find("GC=F")) == ["name", "monitor"]
    with pytest.raises(DetailError):
        plan_edit(s, "GC=F", {"queries": {"en": ["gold"]}})


async def test_commit_undo_and_conflict(s):
    editor = ScopeEditor(s)
    before = _file(s, "assets").read_bytes()
    base = details.config_files(s)
    done = await editor.commit({"kind": "edit", "symbol": "MU", "asset": {"note": "背景"}}, {"base": base})
    assert done.settings.universe.find("MU").note == "背景" and editor.history()[-1]["action"] == "edit"
    with pytest.raises(ScopeConflict):  # 旧表单：文件已经变了
        await editor.commit({"kind": "edit", "symbol": "SNDK", "asset": {"note": "x"}}, {"base": base})
    same = await editor.commit({"kind": "edit", "symbol": "MU", "asset": {"note": "背景"}})
    assert same.change is None
    await editor.commit({"kind": "undo"})
    assert _file(s, "assets").read_bytes() == before


# ───────── 审查发现的（2026-12-23） ─────────


def test_changing_one_list_item_keeps_the_comments_of_the_others():
    new = yaml.safe_load(THEME)
    new["indicators"][0]["name"] = "韩元"
    out = yamltext.sync(THEME, (), new)
    assert yaml.safe_load(out) == new and "# 汇率" in out and "# 大盘" in out and yamltext.lost_comments(THEME, out) == []
    text = "news:\n  en:\n    - DRAM   # 一\n    - NAND   # 二\n    - HBM    # 三\n"
    out = yamltext.sync(text, (), {"news": {"en": ["DRAM x", "NAND", "新", "HBM"]}})
    assert yaml.safe_load(out) == {"news": {"en": ["DRAM x", "NAND", "新", "HBM"]}}
    assert all(c in out for c in ("# 一", "# 二", "# 三"))
    text = "a:\n  - {key: x,   # 说明\n     name: 甲}   # 尾\n"
    out = yamltext.sync(text, (), {"a": [{"key": "x", "name": "乙", "k": 1}]})
    assert "# 说明" in out and "# 尾" in out and yaml.safe_load(out) == {"a": [{"key": "x", "name": "乙", "k": 1}]}


def test_code_list_becomes_a_map_without_losing_its_comments():
    text = "peers:\n  - WDC   # 0.72\n  # 第二组\n  - STX   # 0.60\nx: 1\n"
    new = {"peers": {"WDC": "", "STX": "", "MRVL": "迈威尔"}, "x": 1}
    out = yamltext.sync(text, (), new)
    assert yaml.safe_load(out) == new and all(c in out for c in ("# 0.72", "# 第二组", "# 0.60"))


def test_lost_comments_ignores_hashes_inside_text():
    assert yamltext.comments('a: "x # y"  # 真的\n# 整行\nb: c#d\n') == ["# 真的", "# 整行"]
    assert yamltext.lost_comments("a: 1  # 甲\nb: 2  # 乙\n", "b: 2  # 乙\n") == ["# 甲"]


def test_untouched_fields_are_never_rewritten_or_checked(s):
    path = _file(s, "memory")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["focus"] = "长" * 201
    raw["note"] = "一\n二\n"
    raw["news"]["en"] = [f"q{i}" for i in range(12)]
    raw["news"]["zh"] = []
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    s = ScopeEditor(s).reload()
    vals = details.theme_values(s.universe.themes["memory"])
    assert plan_edit(s, "MU", {}, {"memory": vals}).change is None
    plan = plan_edit(s, "MU", {"name": "美光"}, {"memory": {**vals, "note": "一\n二"}})  # 只差末尾的换行也不算改
    assert [d.field for d in plan.diffs] == ["name"] and len(plan.change.files) == 1
    assert plan_edit(s, "MU", {}, {"memory": {**vals, "news": {**vals["news"], "en": vals["news"]["en"][::-1]}}}).change is None  # 只换顺序
    with pytest.raises(DetailError):
        plan_edit(s, "MU", {}, {"memory": {**vals, "news": {**vals["news"], "en": [*vals["news"]["en"], "再加"]}}})


def test_benchmark_must_fit_the_holding(s):
    with pytest.raises(DetailError) as e:
        plan_edit(s, "MU", {}, {"memory": {"benchmark": "MU"}})
    assert e.value.at == ("memory", "benchmark")
    path = _file(s, "optics")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw.update(benchmark="basket", peers=["COHR", "MU"])
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    s = ScopeEditor(s).reload()
    with pytest.raises(DetailError):  # 归进去之后篮子去掉它自己只剩 1 只；表单里带没带主题的内容都要拦
        plan_edit(s, "MU", {"themes": ["optics"]})
    with pytest.raises(DetailError):
        plan_edit(s, "MU", {"themes": ["optics"]}, {"optics": details.theme_values(s.universe.themes["optics"])})
    assert plan_edit(s, "SNDK", {"themes": ["optics"]}).change is not None


def test_removed_then_added_again_keeps_its_name(s):
    vals = details.theme_values(s.universe.themes["memory"])
    first = vals["peers"][0]
    vals["peers"] = [*vals["peers"][1:], {"symbol": first["symbol"], "name": "", "_new": True}]
    assert plan_edit(s, "MU", {}, {"memory": vals}).change is None


def test_explicit_default_theme_is_not_a_change(s):
    path = _file(s, "assets")
    path.write_text(path.read_text(encoding="utf-8") + "  - {symbol: AAPL, name: 苹果, theme: default}\n", encoding="utf-8")
    s = ScopeEditor(s).reload()
    assert plan_edit(s, "AAPL", {"themes": []}).change is None
    assert plan_edit(s, "AAPL", {"themes": ["memory"]}).change is not None


@pytest.mark.parametrize("key", ["mu\n", "MU", "", "a/b", "x" * 60])
def test_new_theme_file_names_are_strict(s, key):
    with pytest.raises(DetailError):
        plan_edit(s, "MU", {"themes": [key]}, {key: {"new": True, "name": "x"}})


def test_errors_say_where(s):
    for asset, themes, at in [({"name": ""}, {}, ("asset", "name")), ({}, {"memory": {"peers": [{"symbol": "a b"}]}}, ("memory", "peers")),
                              ({"themes": ["nope"]}, {}, ("asset", "themes"))]:
        with pytest.raises(DetailError) as e:
            plan_edit(s, "MU", asset, themes)
        assert e.value.at == at
