"""配置校验的边界（审查 low 项 config-1 / -6 / -9）：空资产清单能读通；related_to 写错、成环直接报清楚的错；阈值范围。"""

import shutil

import pytest
from pydantic import ValidationError

from tickersentinel.config import AlertRules, IdioRule, PriceRules, Universe, load_settings
from tickersentinel.scope.edit import ScopeEditError, ScopeEditor, settings_after

from conftest import TEST_CONFIG


def _write(tmp_path, assets: str):
    (tmp_path / "settings.yaml").write_text("universe: {benchmark: SPY}\n", encoding="utf-8")
    (tmp_path / "assets.yaml").write_text(assets, encoding="utf-8")
    return tmp_path / "settings.yaml"


# ───────── config-1：资产清单为空 ─────────

@pytest.mark.parametrize("assets", ["assets: []\n", "assets:\n", "defaults: {}\n"])
def test_empty_asset_list_loads(tmp_path, assets):
    """把 assets 下面全注释掉、写成 [] 或干脆没有 assets 段：配置照样读通（原来是看不懂的 universe.watchlist Field required）。"""
    s = load_settings(_write(tmp_path, assets), load_env=False)
    assert s.universe.watchlist == [] and s.universe.symbols == [] and s.universe.monitored == []


def test_removing_the_last_holding_previews_and_writes(tmp_path):
    """tsen scope remove 最后一只持仓：预览（settings_after）和写入都不再抛 ValidationError。"""
    dst = tmp_path / "config"
    dst.mkdir()
    shutil.copy2(TEST_CONFIG.parent / "settings.yaml", dst / "settings.yaml")
    shutil.copytree(TEST_CONFIG.parent / "themes", dst / "themes")
    (dst / "assets.yaml").write_text("assets:\n  - {symbol: MU, name: 美光, theme: memory}\n", encoding="utf-8")
    s = load_settings(dst / "settings.yaml", load_env=False)
    editor = ScopeEditor(s, data_dir=tmp_path / "data")
    change = editor.plan_remove("MU")
    new = settings_after(s, change)
    assert new.universe.symbols == []


def test_settings_after_turns_a_bad_result_into_a_scope_edit_error(tmp_path):
    """改动之后读不通的配置：预览抛 ScopeEditError（命令行、飞书 /scope 都只认它），不是整段 pydantic 回溯。"""
    dst = tmp_path / "config"
    dst.mkdir()
    shutil.copy2(TEST_CONFIG.parent / "settings.yaml", dst / "settings.yaml")
    shutil.copytree(TEST_CONFIG.parent / "themes", dst / "themes")
    (dst / "assets.yaml").write_text(
        "assets:\n  - {symbol: MU, name: 美光, theme: memory}\n"
        "  - {symbol: EWY, name: 韩国 ETF, holding: false, related_to: MU}\n", encoding="utf-8")
    s = load_settings(dst / "settings.yaml", load_env=False)
    change = ScopeEditor(s, data_dir=tmp_path / "data").plan_remove("MU")
    with pytest.raises(ScopeEditError, match="EWY.*related_to.*MU"):
        settings_after(s, change)


# ───────── config-6：related_to ─────────

def _universe(*items: dict) -> Universe:
    return Universe.model_validate({"watchlist": list(items)})


def test_related_to_must_name_a_holding():
    with pytest.raises(ValidationError, match=r"EWY 的 related_to 写了 MUU.*不是持仓"):
        _universe({"symbol": "MU", "name": "美光"},
                  {"symbol": "EWY", "name": "韩国 ETF", "holding": False, "related_to": ["MUU"]})


def test_related_to_pointing_at_itself_or_a_watch_only_asset_is_rejected():
    """原来指向自己时 theme_keys_of / benchmark_for 无限递归（tsen run 启动即 RecursionError）。"""
    with pytest.raises(ValidationError, match="EWY 的 related_to 写了 EWY"):
        _universe({"symbol": "MU", "name": "美光"},
                  {"symbol": "EWY", "name": "韩国 ETF", "holding": False, "related_to": ["EWY"]})
    with pytest.raises(ValidationError, match="EWY 的 related_to 写了 FXI"):
        _universe({"symbol": "MU", "name": "美光"},
                  {"symbol": "EWY", "name": "韩国 ETF", "holding": False, "related_to": ["FXI"]},
                  {"symbol": "FXI", "name": "中国 ETF", "holding": False, "related_to": ["EWY"]})


def test_valid_related_to_still_works():
    u = _universe({"symbol": "MU", "name": "美光", "theme": "default"},
                  {"symbol": "EWY", "name": "韩国 ETF", "holding": False, "related_to": "MU"})
    assert u.theme_keys_of("EWY") == ["default"]


def test_shipped_configs_still_load():
    """仓库的示例配置和测试夹具都照样读通（新校验不能误伤）。"""
    from tickersentinel.config import PROJECT_ROOT

    for path in (PROJECT_ROOT / "config" / "settings.yaml", TEST_CONFIG):
        load_settings(path, load_env=False)


# ───────── config-9：阈值范围 ─────────

@pytest.mark.parametrize("kwargs", [{"day_pct": [0, 8, 12]}, {"day_pct": [-5]}])
def test_alert_rules_day_pct_must_be_positive(kwargs):
    with pytest.raises(ValidationError, match="day_pct"):
        AlertRules(**kwargs)


@pytest.mark.parametrize("kwargs", [
    {"day_pct": [0, 8]}, {"z_threshold": -4}, {"z_threshold": 0},
    {"min_move_pct": {5: 1.5, 15: 0, 30: 3, 60: 3}}, {"cooldown_minutes": -1}, {"open_warmup_minutes": -5},
])
def test_price_rules_ranges(kwargs):
    with pytest.raises(ValidationError):
        PriceRules(**kwargs)


@pytest.mark.parametrize("kwargs", [{"z_threshold": 0}, {"min_move_pct": -1}, {"min_raw_move_pct": -1}])
def test_idio_rule_ranges(kwargs):
    with pytest.raises(ValidationError):
        IdioRule(**kwargs)


def test_default_rules_are_valid():
    PriceRules()
    IdioRule()
    AlertRules(day_pct=[0.5, 1])
