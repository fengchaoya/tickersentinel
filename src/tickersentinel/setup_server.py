"""设置模式网页：python -m tickersentinel.setup_server [--home DIR] [--port 0] [--parent-pid PID]，或 tsen web --setup。

没有盯盘服务时也能用的网页（设置界面第 4 段，.work/settings-ui/stage4-spec.md §1）：不建 App、不连飞书长连接（绑定流程除外）、
不跑任何定时任务、不写主库（WebContext 用内存库）；只开放 设置 / 持仓 / 向导三页（web/setup_gate.py）。**配置读不通也要能起来**：
这时除了配置修复页（/setup/repair）都重定向过去。macOS app 的外壳在“新建数据文件夹之后 / 向导没走完 / 盯盘已停止且配置有错 /
端口冲突”时启动它，读 stdout 的第一行 JSON 拿端口：

    {"event": "ready", "port": 54321, "pid": 12345, "url": "http://127.0.0.1:54321/setup"}

起不来时（端口被占、缺依赖、worktree 保护）打一行 {"event": "error", "error": "…"}，退出码 1。
- 只监听 127.0.0.1；--port 0（默认）= 随机空闲端口。同一套本机检查（Host 白名单 + 写请求带 token，web/security.py）。
- --parent-pid：每 2 秒看一次父进程，父进程没了就退出；收到 SIGTERM / SIGINT 正常退出（退出码 0）。
- 体检按需建一个 App(dry_run=True)（内存库，和 tsen check 一样），几组共用、闲置 60 秒后关；持仓页出方案要的行情源按需建、用完关。
- 配置文件、.env 被改过（设置页写的、手改的）就整套重读；.env 的改动也写进本进程的环境变量（体检、出方案用新的 key）。

轻量：模块顶层只 import 标准库（像 appinfo 一样），--home 要在 import paths 之前设好 TICKERSENTINEL_HOME。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import socket
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tickersentinel.config import Settings
    from tickersentinel.web.context import WebContext

log = logging.getLogger(__name__)

HOST = "127.0.0.1"
PARENT_POLL = 2.0  # 秒
CHECKS_IDLE = 60.0  # 秒：体检用的 dry-run App 闲置多久后关掉


class SetupServerError(RuntimeError):
    """起不来（缺依赖、端口被占、worktree 保护）：说明给外壳 / 终端看。"""


# ───────── 运行时：配置重读、.env 进环境、体检用的 App ─────────


class SetupRuntime:
    """设置模式里替代 App 的那点状态：现在的配置（读不通时记下错误）、.env 写进进程环境、按需建的体检 App。"""

    def __init__(self, home: Path, *, config: str | None = None, env_path: Path | None = None):
        self.home = Path(home)
        self.config_arg = config
        self.env_path = Path(env_path) if env_path is not None else self.home / ".env"
        self._external = set(os.environ)  # 启动前就有的环境变量：.env 不覆盖它们（同 load_dotenv(override=False)）
        self._from_env: dict[str, str] = {}  # 这个进程从 .env 写进环境变量的
        self._sig: tuple | None = None
        self.settings: Settings | None = None
        self.error: str | None = None
        self.detail: str | None = None
        self.ctx: WebContext | None = None
        self._leases: list[dict[str, Any]] = []  # 体检 App：{app, sig, users, retired, timer}
        self._lock = asyncio.Lock()
        self.on_blocked: Any = None  # 重读时撞上 worktree 保护：serve 设成“停掉网页”

    # ── 配置 ──

    def _paths(self) -> tuple[Path, Path, Path]:
        from tickersentinel.config import config_paths

        return config_paths(self.config_arg)

    def signature(self) -> tuple:
        def stat(p: Path) -> tuple | None:
            try:
                st = p.stat()
            except OSError:
                return None
            return (st.st_mtime_ns, st.st_size)

        out: list[Any] = [stat(self.env_path)]
        try:
            cfg, assets, themes = self._paths()
        except Exception:
            return tuple(out)
        out += [str(cfg), stat(cfg), stat(assets)]
        if themes.is_dir():
            out += [(f.name, stat(f)) for f in sorted(themes.glob("*.yaml"))]
        return tuple(out)

    def sync_env(self) -> None:
        """.env 的内容写进本进程的环境变量（启动前就有的不覆盖）；.env 里删掉的也从环境里删掉。"""
        from tickersentinel.secrets_store import EnvFile

        try:
            values = EnvFile(self.env_path).values()
        except Exception:  # 读不通：照旧
            log.warning("读不了 %s", self.env_path, exc_info=True)
            return
        for name in list(self._from_env):
            if not values.get(name):
                os.environ.pop(name, None)
                self._from_env.pop(name, None)
        for name, value in values.items():
            if name in self._external or not value:
                continue
            os.environ[name] = value
            self._from_env[name] = value

    def load(self) -> None:
        """重读 .env 和整套配置；读不通时记下错误，保留上一次读通的配置。"""
        from tickersentinel.appinfo import _one_line
        from tickersentinel.config import load_from
        from tickersentinel.web.repair_data import _error_lines

        self._sig = self.signature()
        self.sync_env()
        try:
            settings = load_from(*self._paths())
        except Exception as exc:  # pydantic、YAML、找不到文件、时区……
            self.protect(None)
            self.error, self.detail = _one_line(exc), "\n".join(_error_lines(exc))
        else:
            self.protect(settings)
            self.settings, self.error, self.detail = settings, None, None
        if self.ctx is not None:
            self.ctx.settings = self.settings
            self.ctx.config_error, self.ctx.config_error_detail = self.error, self.detail

    def protect(self, settings: Settings | None) -> None:
        """worktree 保护（和 tsen run 的 worktree.protect 同样的范围）：配置里的主库、分钟线库、推送日志（设置历史、scope 历史、
        修复页的备份都写在主库旁边）不能在项目文件夹 / 别的 worktree / app 的正式数据目录里。配置读不通时按 settings.yaml 里
        能读出的 storage.sqlite_path 算（修复页的历史目录）。撞上时抛 SetupServerError、不换上这份配置，并通知 serve 退出。"""
        from tickersentinel import worktree

        items: list[Path] = []
        if settings is not None:
            items = worktree._settings_paths(settings)
        else:
            try:
                from tickersentinel.appinfo import _raw_settings_fallback

                _, db = _raw_settings_fallback(self._paths()[0], self.home)
                if db is not None:
                    items = [db]
            except Exception:
                items = []
        if not items:
            return
        try:
            worktree.protect_paths(items)
        except worktree.WorktreeGuardError as exc:
            log.error("设置模式网页：%s", exc)
            if self.on_blocked is not None:
                self.on_blocked()
            raise SetupServerError(str(exc)) from None

    async def reload(self) -> None:
        """WebContext.refresh_scope：文件变了才重读（每个请求都会调，平常只 stat 几个文件）。"""
        if self.signature() != self._sig:
            self.load()

    # ── 体检用的 dry-run App ──

    @contextlib.asynccontextmanager
    async def checks_app(self):
        async with self._lock:
            await self.reload()
            if self.settings is None or self.error is not None:
                raise RuntimeError("config not loadable")
            lease = next((x for x in self._leases if x["sig"] == self._sig and not x["retired"]), None)
            for x in self._leases:  # 配置变了：旧的那个用完就关
                if x is not lease:
                    x["retired"] = True
            if lease is None:
                lease = {"app": self._build_app(), "sig": self._sig, "users": 0, "retired": False, "timer": None}
                self._leases.append(lease)
            if lease["timer"] is not None:
                lease["timer"].cancel()
                lease["timer"] = None
            lease["users"] += 1
        try:
            yield lease["app"]
        finally:
            lease["users"] -= 1
            if lease["users"] == 0:
                if lease["retired"]:
                    await self._close(lease)
                else:
                    lease["timer"] = asyncio.get_running_loop().call_later(
                        CHECKS_IDLE, lambda: asyncio.ensure_future(self._close_idle(lease)))
            await self._close_retired()

    def _build_app(self):
        from tickersentinel.app import App
        from tickersentinel.config import load_from

        settings = load_from(*self._paths())  # 新读一份：App 会改它自己的那份（热应用之类），不和网页共用
        return App(settings, dry_run=True, env_path=self.env_path)

    async def _close_idle(self, lease: dict[str, Any]) -> None:
        if lease["users"] == 0:
            await self._close(lease)

    async def _close_retired(self) -> None:
        for x in list(self._leases):
            if x["retired"] and x["users"] == 0:
                await self._close(x)

    async def _close(self, lease: dict[str, Any]) -> None:
        if lease not in self._leases:
            return
        self._leases.remove(lease)
        if lease["timer"] is not None:
            lease["timer"].cancel()
        try:
            await lease["app"].aclose()
        except Exception:  # pragma: no cover
            log.debug("关闭体检用的 App 出错", exc_info=True)

    async def aclose(self) -> None:
        for lease in list(self._leases):
            lease["users"] = 0
            await self._close(lease)

    # ── 持仓页出方案用的行情源 ──

    def price_source(self):
        from tickersentinel.sources import build_price_source

        if self.settings is None:
            return None
        return build_price_source(self.settings)


# ───────── 组装 ─────────


def build_context(runtime: SetupRuntime, *, feishu_blocked: str | None = None) -> WebContext:
    """设置模式的 WebContext：内存库、没有交易日历 / 行情 / App；refresh_scope = 文件改过就重读。"""
    from tickersentinel.storage import Storage
    from tickersentinel.web.context import WebContext

    ctx = WebContext(settings=None, storage=Storage(":memory:"), calendar=None, mode="setup", home=runtime.home,
                     env_path=runtime.env_path, feishu_blocked=feishu_blocked, config_path=runtime.config_arg)
    runtime.ctx = ctx
    runtime.load()
    ctx.refresh_scope = runtime.reload
    ctx.checks_app = runtime.checks_app
    ctx.replay_prices = runtime.price_source  # 持仓页“找联动”在后台线程里建、用完关（HoldingJobs）
    return ctx


def guard(home: Path, config: str | None = None) -> str | None:
    """worktree 保护（只许用 worktree 自己的副本，app 的正式数据目录照样拒绝）和“项目文件夹里、正式服务在跑”的提醒。
    不需要配置读得通：按 config_paths() 和数据目录算路径。返回要提醒的一行（没有为 None）；拒绝时抛 SetupServerError。"""
    from tickersentinel import production_guard, worktree
    from tickersentinel.config import config_paths

    cfg, assets, themes = config_paths(config)
    items = [cfg, assets, themes, home / ".env", home / "data"]
    try:
        worktree.check_code_location(Path.cwd())
        worktree.protect_paths(items)
    except worktree.WorktreeGuardError as exc:
        raise SetupServerError(str(exc)) from None
    try:
        return production_guard.check_setup(home / "data" / "tickersentinel.sqlite3")
    except Exception:  # 提醒而已
        return None


def _bind(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((HOST, port))
    except OSError as exc:
        sock.close()
        raise SetupServerError(f"port {port} is not available: {exc}") from None
    sock.listen(128)
    sock.set_inheritable(True)
    return sock


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # 进程在，只是不是我们的
        return True
    except OSError:
        return False
    return True


async def serve(runtime: SetupRuntime, *, port: int = 0, parent_pid: int | None = None,
                ready_json: bool = True, open_browser: bool = False) -> None:
    """起设置模式网页，直到收到 SIGTERM / SIGINT、父进程退出。起来以后（ready_json）往 stdout 打一行 ready JSON。"""
    from tickersentinel import worktree
    from tickersentinel.web import available, missing_deps

    if not available():
        raise SetupServerError(f"missing web dependencies: {', '.join(missing_deps())} (pip install -e \".[web]\")")
    import uvicorn

    from tickersentinel.web.factory import create_app
    from tickersentinel.web.pages import feishu_bind
    from tickersentinel.web.server import _uvicorn_config

    ctx = build_context(runtime, feishu_blocked=worktree.feishu_block_reason())  # 配置撞上 worktree 保护时抛 SetupServerError
    sock = _bind(port)
    real_port = sock.getsockname()[1]
    web_app = create_app(ctx)

    class Server(uvicorn.Server):
        """信号自己处理（不让 uvicorn 退出后再把 SIGTERM 重新抛出来、以 -15 结束）。"""

        @contextlib.contextmanager
        def capture_signals(self):
            yield

        def install_signal_handlers(self) -> None:  # 旧版 uvicorn
            pass

    server = Server(_uvicorn_config(web_app, HOST, real_port))
    web_app.state.uvicorn_server = server
    loop = asyncio.get_running_loop()

    def stop(*_: Any) -> None:
        server.should_exit = True

    runtime.on_blocked = stop  # 运行中配置被改成指向受保护的目录：拒绝这一次请求并退出

    handled = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop)
            handled.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):  # 不在主线程（测试）、Windows
            pass

    async def watch_parent() -> None:
        assert parent_pid is not None
        original = os.getppid()
        while not server.should_exit:
            await asyncio.sleep(PARENT_POLL)
            if not _alive(parent_pid) or os.getppid() != original:
                log.warning("父进程 %s 已退出，设置模式网页随之退出", parent_pid)
                server.should_exit = True

    task = asyncio.create_task(server.serve(sockets=[sock]))
    watcher = asyncio.create_task(watch_parent()) if parent_pid else None
    try:
        for _ in range(100):  # 最多等 10 秒
            if server.started or task.done():
                break
            await asyncio.sleep(0.1)
        if not server.started:
            server.should_exit = True
            raise SetupServerError("web server did not start (see the log)")
        url = f"http://{HOST}:{real_port}/setup"
        if ready_json:
            print(json.dumps({"event": "ready", "port": real_port, "pid": os.getpid(), "url": url}), flush=True)
        else:
            print(f"Setup page: {url} (setup mode: monitoring is not running; Ctrl+C to quit)", flush=True)
        if open_browser:
            import webbrowser

            webbrowser.open(url)
        await task
    finally:
        if watcher is not None:
            watcher.cancel()
        for sig in handled:
            with contextlib.suppress(Exception):
                loop.remove_signal_handler(sig)
        if not task.done():
            server.should_exit = True
            with contextlib.suppress(Exception):
                await asyncio.wait_for(task, 5)
        with contextlib.suppress(Exception):
            await feishu_bind.shutdown(web_app)
        await runtime.aclose()
        with contextlib.suppress(Exception):
            sock.close()


def run(home: Path, *, port: int = 0, parent_pid: int | None = None, config: str | None = None,
        ready_json: bool = True, open_browser: bool = False) -> int:
    """同步入口（setup_server.main、cli 的 tsen web --setup）。返回退出码。"""
    runtime = SetupRuntime(home, config=config)
    runtime.sync_env()  # 先把 .env 读进环境：TICKERSENTINEL_SETTINGS 可能写在里面（config_paths 要用）
    note = guard(home, config)
    if note:
        print(note, file=sys.stderr)
    asyncio.run(serve(runtime, port=port, parent_pid=parent_pid, ready_json=ready_json, open_browser=open_browser))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tickersentinel.setup_server",
                                     description="Setup-mode web page (works without the monitoring service, even when the config is broken)")
    parser.add_argument("--home", help="data folder (same as TICKERSENTINEL_HOME)")
    parser.add_argument("--port", type=int, default=0, help="port on 127.0.0.1 (0 = a random free port; default)")
    parser.add_argument("--parent-pid", type=int, default=None, help="exit when this process is gone (checked every 2 s)")
    args = parser.parse_args(argv)
    if args.home:  # 要在 import tickersentinel.paths 之前（HOME 在 import 时算好）
        os.environ["TICKERSENTINEL_HOME"] = str(Path(args.home).expanduser().absolute())
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", stream=sys.stderr)
    try:
        from tickersentinel import paths

        return run(paths.HOME, port=args.port, parent_pid=args.parent_pid)
    except SetupServerError as exc:
        print(json.dumps({"event": "error", "error": str(exc)}, ensure_ascii=False), flush=True)
        return 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
