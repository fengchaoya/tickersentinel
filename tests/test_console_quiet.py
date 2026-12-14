"""macOS app 的后台服务（TICKERSENTINEL_LAUNCHED_BY=app、stdout 不是终端）：console 推送的正文（含启动横幅）不打印、改记日志，
launchd.log 只留 WARNING 以上和崩溃回溯；在终端里运行时行为不变（notify/console.py）。"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import subprocess
import sys
import textwrap

import pytest

from tickersentinel.models import Message
from tickersentinel.notify import console
from tickersentinel.notify.console import LAUNCHED_BY_ENV, ConsoleNotifier

BANNER = Message(title="✅ tickersentinel 已启动", body="今日日程：\n- 异动监控", kind="info")


class _TTY(io.StringIO):
    def isatty(self) -> bool:
        return True


def _send(notifier: ConsoleNotifier, msg: Message = BANNER) -> str:
    return asyncio.run(notifier.send(msg))


def test_terminal_without_env_prints(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv(LAUNCHED_BY_ENV, raising=False)
    n = ConsoleNotifier(tmp_path / "outbox.log")
    assert not n.echo_to_log
    _send(n)
    assert "tickersentinel 已启动" in capsys.readouterr().out
    assert "tickersentinel 已启动" in (tmp_path / "outbox.log").read_text(encoding="utf-8")


def test_app_background_logs_instead_of_printing(monkeypatch, capsys, caplog, tmp_path):
    monkeypatch.setenv(LAUNCHED_BY_ENV, "app")  # capsys 接住的 stdout 不是终端，和 launchd 一样
    n = ConsoleNotifier(tmp_path / "outbox.log")
    assert n.echo_to_log
    with caplog.at_level(logging.INFO, logger=console.__name__):
        mid = _send(n)
    assert capsys.readouterr().out == ""
    rec = [r for r in caplog.records if r.name == console.__name__]
    assert len(rec) == 1 and rec[0].levelno == logging.INFO
    assert "tickersentinel 已启动" in rec[0].getMessage() and "今日日程" in rec[0].getMessage()
    # 其余照旧：outbox.log 照写，sent 照记
    assert "tickersentinel 已启动" in (tmp_path / "outbox.log").read_text(encoding="utf-8")
    assert n.sent == [(mid, BANNER)]


def test_app_env_but_on_terminal_still_prints(monkeypatch):
    """有人在终端里手工带着这个环境变量跑：stdout 是终端就照旧打印。"""
    monkeypatch.setenv(LAUNCHED_BY_ENV, "app")
    out = _TTY()
    monkeypatch.setattr(sys, "stdout", out)
    n = ConsoleNotifier()
    assert not n.echo_to_log
    _send(n)
    assert "tickersentinel 已启动" in out.getvalue()


@pytest.mark.parametrize("value", ["", "cli", "APP"])
def test_other_env_values_print(monkeypatch, capsys, value):
    monkeypatch.setenv(LAUNCHED_BY_ENV, value)
    _send(ConsoleNotifier())
    assert "tickersentinel 已启动" in capsys.readouterr().out


def test_echo_false_stays_silent(monkeypatch, capsys, caplog):
    monkeypatch.setenv(LAUNCHED_BY_ENV, "app")
    with caplog.at_level(logging.INFO, logger=console.__name__):
        _send(ConsoleNotifier(echo=False))
    assert capsys.readouterr().out == ""
    assert not [r for r in caplog.records if r.name == console.__name__]


def _run_like_launchd(tmp_path, env_value: str | None):
    """子进程里按 tsen run 的样子配日志（--log-file）、发一条启动横幅和一条 WARNING；stdout / stderr 都是管道（launchd 接进 launchd.log）。"""
    log_file = tmp_path / "logs" / "tsen.log"
    code = textwrap.dedent(f"""
        import asyncio, logging
        from pathlib import Path
        from tickersentinel import cli
        from tickersentinel.models import Message
        from tickersentinel.notify.console import ConsoleNotifier
        cli.setup_logging("INFO", Path({str(log_file)!r}))
        n = ConsoleNotifier()
        asyncio.run(n.send(Message(title="✅ tickersentinel 已启动", body="今日日程：每 60 秒", kind="info")))
        logging.getLogger("tickersentinel.sources").warning("未配置 FINNHUB_API_KEY")
    """)
    env = {k: v for k, v in os.environ.items() if k != LAUNCHED_BY_ENV}
    env.update({"PYTHONPATH": os.pathsep.join(sys.path), "PYTHONIOENCODING": "utf-8"})
    if env_value is not None:
        env[LAUNCHED_BY_ENV] = env_value
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8", env=env,
                       cwd=tmp_path, timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout, r.stderr, log_file.read_text(encoding="utf-8")


def test_launchd_log_only_gets_warnings(tmp_path):
    out, err, text = _run_like_launchd(tmp_path, "app")
    launchd_log = out + err
    assert "tickersentinel 已启动" not in launchd_log and "今日日程" not in launchd_log
    assert "WARNING" in err and "未配置 FINNHUB_API_KEY" in err
    assert out == ""
    # 横幅和推送正文进了滚动日志
    assert "INFO    tickersentinel.notify.console: 推送（info）：" in text and "今日日程：每 60 秒" in text
    assert "未配置 FINNHUB_API_KEY" in text


def test_without_app_env_pipes_still_get_banner(tmp_path):
    """不是 app 启动的（例如 nohup tsen run > x.log）：和以前一样打印横幅。"""
    out, _err, text = _run_like_launchd(tmp_path, None)
    assert "tickersentinel 已启动" in out
    assert "推送（info）" not in text
