"""命令行的退出码与确认提示（审查 low 项 config-2 / config-8）。"""

import argparse
import asyncio
import io
import os
import shutil
import signal
import sys
import time

import pytest

from tickersentinel import cli, worktree
from tickersentinel.config import load_settings

from conftest import TEST_CONFIG


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture
def cfg_dir(tmp_path, monkeypatch):
    dst = tmp_path / "config"
    shutil.copytree(TEST_CONFIG.parent, dst)
    text = (dst / "settings.yaml").read_text(encoding="utf-8")
    text = text.replace("sqlite_path: data/tickersentinel.sqlite3", f"sqlite_path: {tmp_path / 'data' / 'db.sqlite3'}")
    (dst / "settings.yaml").write_text(text, encoding="utf-8")
    for var in ("TICKERSENTINEL_SETTINGS", "TICKERSENTINEL_ASSETS", "TICKERSENTINEL_THEMES"):
        monkeypatch.delenv(var, raising=False)
    return dst


# ───────── config-2：确认提示处按 Ctrl+C ─────────

def test_ctrl_c_at_the_confirm_prompt_means_no(monkeypatch):
    """在 asyncio.run 里问“确认写入？”时按 Ctrl+C：原来第一次被 asyncio 的 SIGINT 处理吞掉，input() 接着等、输入 y 照样写入。"""
    monkeypatch.setattr(sys, "stdin", _Tty())

    def fake_input(prompt: str) -> str:
        os.kill(os.getpid(), signal.SIGINT)  # 读者按下 Ctrl+C
        time.sleep(1)  # 处理函数在这里（主线程的下一个字节码）运行
        return "y"  # 原来：Ctrl+C 没起作用，读者接着输入了 y

    monkeypatch.setattr("builtins.input", fake_input)
    args = argparse.Namespace(yes=False)

    async def main() -> bool:
        # 和 asyncio.Runner 装的一样：第一次 Ctrl+C 只取消主任务、不抛 KeyboardInterrupt（这里只记下来，免得真的取消）
        hits: list[int] = []
        previous = signal.signal(signal.SIGINT, lambda *_: hits.append(1))
        try:
            return cli._confirmed(args)
        finally:
            assert signal.getsignal(signal.SIGINT) is not signal.default_int_handler  # 问完还原
            signal.signal(signal.SIGINT, previous)

    assert asyncio.run(main()) is False


def test_confirm_prompt_still_accepts_yes(monkeypatch):
    monkeypatch.setattr(sys, "stdin", _Tty())
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert cli._confirmed(argparse.Namespace(yes=False)) is True


# ───────── config-8：失败路径的退出码 ─────────

def test_config_error_exits_2_with_one_line(tmp_path, capsys, monkeypatch):
    (tmp_path / "settings.yaml").write_text("monitor: {interval_seconds: 1}\n", encoding="utf-8")
    monkeypatch.setattr(worktree, "check_code_location", lambda *a, **k: None)
    with pytest.raises(SystemExit) as info:
        cli.main(["--config", str(tmp_path / "settings.yaml"), "scope"])
    assert info.value.code == cli.EXIT_CONFIG
    err = capsys.readouterr().err
    assert err.startswith("tsen：配置错误：") and "interval_seconds" in err and "Traceback" not in err


def test_missing_config_file_exits_2(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(worktree, "check_code_location", lambda *a, **k: None)
    with pytest.raises(SystemExit) as info:
        cli.main(["--config", str(tmp_path / "nope.yaml"), "scope"])
    assert info.value.code == cli.EXIT_CONFIG and "找不到配置文件" in capsys.readouterr().err


def test_ctrl_c_exits_130(cfg_dir, monkeypatch):
    monkeypatch.setattr(worktree, "check_code_location", lambda *a, **k: None)
    monkeypatch.setattr(worktree, "protect", lambda *a, **k: None)

    async def interrupted(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "dispatch", interrupted)
    with pytest.raises(SystemExit) as info:
        cli.main(["--config", str(cfg_dir / "settings.yaml"), "scope"])
    assert info.value.code == cli.EXIT_INTERRUPTED


def _scope_args(**kw) -> argparse.Namespace:
    base = dict(action="remove", symbol=None, yes=True, replay_days=0, force=False, day=None, rapid=None,
                theme=None, no_llm=True, candidates=None, drop=None, keep=None)
    return argparse.Namespace(**{**base, **kw})


async def test_scope_errors_exit_nonzero(cfg_dir):
    s = load_settings(cfg_dir / "settings.yaml", load_env=False)
    with pytest.raises(SystemExit, match="不在 assets.yaml 里"):  # 原来只打印一句，退出码 0
        await cli.cmd_scope(s, _scope_args(symbol="NOPE"))
    with pytest.raises(SystemExit, match="用法"):
        await cli.cmd_scope(s, _scope_args())


async def test_scope_remove_that_breaks_the_config_exits_cleanly(cfg_dir):
    """移除的持仓还被只盯盘资产的 related_to 指着：一行说明、什么都不写（原来 settings_after 冒出整段回溯）。"""
    assets = cfg_dir / "assets.yaml"
    assets.write_text("assets:\n  - {symbol: MU, name: 美光, theme: memory}\n"
                      "  - {symbol: EWY, name: 韩国 ETF, holding: false, related_to: MU}\n", encoding="utf-8")
    before = assets.read_text(encoding="utf-8")
    s = load_settings(cfg_dir / "settings.yaml", load_env=False)
    with pytest.raises(SystemExit, match="EWY 的 related_to"):
        await cli.cmd_scope(s, _scope_args(symbol="MU"))
    assert assets.read_text(encoding="utf-8") == before


async def test_scope_remove_of_the_last_holding_writes(cfg_dir):
    """config-1：卖掉最后一只持仓也能写入（资产清单为空的配置照样读通）。"""
    assets = cfg_dir / "assets.yaml"
    assets.write_text("assets:\n  - {symbol: MU, name: 美光, theme: memory}\n", encoding="utf-8")
    s = load_settings(cfg_dir / "settings.yaml", load_env=False)
    await cli.cmd_scope(s, _scope_args(symbol="MU"))
    assert load_settings(cfg_dir / "settings.yaml", load_env=False).universe.symbols == []


async def test_check_exits_1_when_something_failed(monkeypatch, capsys, settings):
    async def fake_check(_settings):
        print("✅ 行情")
        print("❌ 新闻源 x：挂了")

    monkeypatch.setattr(cli, "_check", fake_check)
    with pytest.raises(SystemExit, match="1 项失败"):
        await cli.cmd_check(settings)
    assert "❌ 新闻源 x" in capsys.readouterr().out

    async def all_good(_settings):
        print("✅ 行情\n⚠️ 只是提醒")

    monkeypatch.setattr(cli, "_check", all_good)
    await cli.cmd_check(settings)
