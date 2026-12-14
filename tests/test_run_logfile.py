"""tsen run --log-file / TICKERSENTINEL_LOG_FILE：控制台照旧，另写一份滚动日志（5 MB × 5，UTF-8；docs/macos-app.md §3.5）。"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import textwrap
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest

from tickersentinel import cli, paths


@pytest.fixture
def root_handlers():
    """测试里加到根 logger 上的处理器，结束时摘掉并关闭（不影响别的测试）。"""
    root = logging.getLogger()
    before = list(root.handlers)
    level = root.level
    yield root
    for h in root.handlers:
        if h not in before:
            root.removeHandler(h)
            h.close()
    root.setLevel(level)


def test_add_log_file_creates_dir_and_writes_utf8(tmp_path, root_handlers):
    path = tmp_path / "nested" / "logs" / "tsen.log"
    h = cli.add_log_file(path)
    assert isinstance(h, RotatingFileHandler)
    assert h.maxBytes == 5 * 1024 * 1024 and h.backupCount == 5
    assert cli.add_log_file(path) is h  # 同一个文件不重复加
    root_handlers.setLevel(logging.INFO)
    logging.getLogger("tickersentinel.test").info("异动：MU 急跌 3.1%%")
    h.flush()
    text = path.read_text(encoding="utf-8")
    assert "异动：MU 急跌 3.1%" in text and "tickersentinel.test" in text


def test_log_file_rotates(tmp_path, root_handlers, monkeypatch):
    monkeypatch.setattr(cli, "LOG_MAX_BYTES", 2000)
    path = tmp_path / "logs" / "tsen.log"
    cli.add_log_file(path)
    root_handlers.setLevel(logging.INFO)
    log = logging.getLogger("tickersentinel.test")
    for i in range(400):
        log.info("第 %d 行 %s", i, "x" * 80)
    names = sorted(p.name for p in path.parent.iterdir())
    assert names == ["tsen.log", "tsen.log.1", "tsen.log.2", "tsen.log.3", "tsen.log.4", "tsen.log.5"]  # 最多留 5 个旧文件
    assert all(p.stat().st_size <= 2000 for p in path.parent.iterdir())


def _run_logging(tmp_path: Path, *, tty: bool) -> tuple[str, str]:
    """在子进程里调用 setup_logging（pytest 自己往根 logger 挂了处理器，basicConfig 在进程内什么都不做，测不出控制台那一路），
    打一条 INFO、一条 WARNING，返回 (stderr, 日志文件)。tty=True 时把 sys.stderr.isatty 换成真。"""
    path = tmp_path / "logs" / "tsen.log"
    code = textwrap.dedent(f"""
        import logging, sys
        from pathlib import Path
        from tickersentinel import cli
        if {tty!r}:
            cli._stderr_is_tty = lambda: True
        cli.setup_logging("INFO", Path({str(path)!r}))
        logging.getLogger("tickersentinel.t").info("普通信息")
        logging.getLogger("tickersentinel.t").warning("要注意")
    """)
    env = {k: v for k, v in os.environ.items() if not k.startswith("TICKERSENTINEL_")}
    env.update({"PYTHONPATH": os.pathsep.join(sys.path), "PYTHONIOENCODING": "utf-8"})
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8", env=env,
                       cwd=tmp_path, timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stderr, path.read_text(encoding="utf-8")


def test_setup_logging_console_on_terminal(tmp_path):
    """在终端里：控制台照旧（INFO 也有），文件里也全有。"""
    err, text = _run_logging(tmp_path, tty=True)
    assert "普通信息" in err and "要注意" in err
    assert "普通信息" in text and "要注意" in text


def test_setup_logging_console_not_a_terminal(tmp_path):
    """stderr 不是终端（launchd 接进不滚动的 launchd.log）：控制台只留 WARNING 以上，完整日志在滚动文件里。"""
    err, text = _run_logging(tmp_path, tty=False)
    assert "要注意" in err and "普通信息" not in err
    assert "普通信息" in text and "要注意" in text


def test_setup_logging_without_file_keeps_info_on_console(tmp_path):
    code = 'import logging; from tickersentinel import cli; cli.setup_logging("INFO"); logging.getLogger("x").info("普通信息")'
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path), "PYTHONIOENCODING": "utf-8"}
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8", env=env,
                       cwd=tmp_path, timeout=60)
    assert r.returncode == 0 and "普通信息" in r.stderr


def test_run_log_file_sources(tmp_path, monkeypatch, settings):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(paths.LOG_FILE_ENV, raising=False)
    assert cli.run_log_file(settings, None) is None
    assert cli.run_log_file(settings, "rel/tsen.log") == tmp_path / "rel" / "tsen.log"  # 命令行：相对当前目录
    monkeypatch.setenv(paths.LOG_FILE_ENV, "logs/x.log")
    assert cli.run_log_file(settings, None) == settings.resolve_path("logs/x.log")  # 环境变量：相对数据目录
    assert cli.run_log_file(settings, str(tmp_path / "a.log")) == tmp_path / "a.log"  # 命令行优先
    monkeypatch.setenv(paths.LOG_FILE_ENV, str(tmp_path / "abs.log"))
    assert cli.run_log_file(settings, None) == Path(tmp_path / "abs.log")


def test_cli_run_passes_log_file(tmp_path, monkeypatch, root_handlers):
    """tsen run --log-file：解析参数、加上滚动日志后才进入常驻运行（这里把常驻运行换掉）。别的命令不加日志文件。"""
    from conftest import TEST_CONFIG

    seen = []

    async def fake_dispatch(args, settings):
        seen.append(args.cmd)

    monkeypatch.setattr(cli, "dispatch", fake_dispatch)
    monkeypatch.setenv(paths.LOG_FILE_ENV, str(tmp_path / "env.log"))
    path = tmp_path / "logs" / "tsen.log"
    cli.main(["--config", str(TEST_CONFIG), "run", "--log-file", str(path)])
    files = [Path(h.baseFilename) for h in root_handlers.handlers if isinstance(h, RotatingFileHandler)]
    assert seen == ["run"] and files == [path] and path.parent.is_dir()
    cli.main(["--config", str(TEST_CONFIG), "scope"])  # 不是 run：环境变量也不生效
    assert [Path(h.baseFilename) for h in root_handlers.handlers if isinstance(h, RotatingFileHandler)] == [path]


def test_cancelled_scheduler_job_is_logged_as_info_without_traceback(tmp_path, root_handlers):
    """退出时 apscheduler 取消正在跑的协程任务：原来记 ERROR + CancelledError 回溯，改成一行 INFO；真正的异常照旧是 ERROR + 回溯。"""
    import asyncio

    path = tmp_path / "logs" / "tsen.log"
    h = cli.add_log_file(path)
    root_handlers.setLevel(logging.INFO)
    cli.setup_logging("INFO")
    log = logging.getLogger(cli.APSCHEDULER_EXECUTOR_LOGGER)
    for exc in (asyncio.CancelledError(), RuntimeError("真的出错了")):
        try:
            raise exc
        except BaseException:
            log.exception('Job "%s" raised an exception', "Planner.watchdog")
    h.flush()
    text = path.read_text(encoding="utf-8")
    assert "INFO    apscheduler.executors.default: 任务 Planner.watchdog 在退出时被取消（正常收尾）" in text
    assert "CancelledError" not in text
    assert "ERROR   apscheduler.executors.default: Job \"Planner.watchdog\" raised an exception" in text
    assert "RuntimeError: 真的出错了" in text
    cli.setup_logging("INFO")
    assert sum(isinstance(f, cli.JobCancelledFilter) for f in log.filters) == 1  # 重复调用不重复加
