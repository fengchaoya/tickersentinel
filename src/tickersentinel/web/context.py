"""WebContext：网页用到的全部依赖。App.web_context() 组装；测试里直接构造（数据库用内存库，行情用假数据源）。"""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal

from tickersentinel.timeutil import utcnow

if TYPE_CHECKING:
    from pathlib import Path

    from tickersentinel.agents.chat import ChatAgent
    from tickersentinel.app import App
    from tickersentinel.barstore import BarStore
    from tickersentinel.config import Settings
    from tickersentinel.jobs.collect import BarCollector
    from tickersentinel.events.hub import EventHub
    from tickersentinel.market_calendar import MarketCalendar
    from tickersentinel.sources.base import PriceSource
    from tickersentinel.sources.fed_odds import FedOddsSource
    from tickersentinel.sources.macro import MacroSource
    from tickersentinel.storage import Storage

HEARTBEAT_KEY = "runtime:heartbeat"  # tsen run 每次检测写一次（App.write_heartbeat）
HEARTBEAT_STALE = timedelta(minutes=3)  # 超过这么久没有心跳，就当 tsen run 没在运行

Mode = Literal["embedded", "standalone", "preview", "setup"]
MODE_NAMES = {"embedded": "随 tsen run 运行", "standalone": "单独运行（不检测、不跑定时任务；提问、标注、补抓照常写入正式库）",
              "preview": "预览（正式库的内存副本，改动不保存）",
              "setup": "设置模式（盯盘没在运行：只能改设置、持仓，走首次向导）"}


@dataclass
class WebContext:
    # 设置模式（mode = "setup"，setup_server.py）里配置读不通时为 None：这时除了 /setup/repair 和静态文件都重定向过去（web/setup_gate.py）
    settings: "Settings | None"
    storage: "Storage"
    calendar: "MarketCalendar | None"  # 设置模式里没有（不算交易时段）
    prices: "PriceSource | None" = None
    events: "EventHub | None" = None
    macro: "MacroSource | None" = None
    bars: "BarStore | None" = None  # 分钟线库（宏观趋势图、走势图先查这里）
    collector: "BarCollector | None" = None  # 网页上“现在补抓”用；预览模式没有
    chat: "ChatAgent | None" = None  # 网页上提问（和飞书里同一套对话，会话 web）
    # 灵敏度页写入配置之后换上新的监控范围（App.apply_scope：热更新、返回范围的变化）；没有时只换 settings.universe
    apply_scope: "Callable[[Settings], Awaitable[list[str]]] | None" = None
    # 配置文件（assets.yaml / themes/）被别处改了就重读、热更新（App.maybe_reload_scope）。设置模式里是 SetupRuntime.reload：
    # settings.yaml / assets / themes / .env 改过就整套重读（读不通时置 config_error）。单独运行的 tsen web 没有检测任务
    # 每分钟替它查，灵敏度页显示阈值、出方案、写入、撤销前先调一次；测试里没有时不查
    refresh_scope: "Callable[[], Awaitable[None]] | None" = None
    # 灵敏度页的回放对比在单独的线程 / 事件循环里跑，要一个新的行情源（默认 build_price_source）；测试里换成假的
    replay_prices: "Callable[[], PriceSource] | None" = None
    fed: "FedOddsSource | None" = None  # 议息概率（宏观页的表格与小图；macro.fed_odds 关着时没有）
    # 组装这个网页的 App（tsen run 嵌入、tsen web 单独运行、预览都有）：设置页写完配置后的热应用（嵌入时）、体检、待重启项。
    # 测试里可以没有：设置页只写文件、体检返回 503
    app: "App | None" = None
    env_path: "Path | None" = None  # 设置页读写的 .env；None 时取 app.env_path，再没有时数据目录下的（secrets_store.default_env_path）
    mode: Mode = "standalone"
    # ── 设置模式（setup_server.py）和首次向导 / 配置修复页用的 ──
    home: "Path | None" = None  # 数据目录（data/setup.json、配置修复）；None 时 paths.HOME
    config_path: "Path | str | None" = None  # tsen --config 指定的 settings.yaml（配置读不通时修复页按它找文件；None 时 config_paths()）
    config_error: str | None = None  # 配置读不通时的一行说明（appinfo 同款）；设置模式下据此重定向到 /setup/repair
    config_error_detail: str | None = None  # 完整的报错（pydantic 的每一条：哪个文件、哪个键）
    # 设置模式：按需建一个 dry-run 的 App（内存库，和 tsen check 一样）跑体检，用完关。async with ctx.checks_app() as app
    checks_app: "Callable[[], Any] | None" = None
    feishu_blocked: str | None = None  # 不许连飞书的原因（git worktree 沙盒里默认不连）；None = 可以
    token: str = field(default_factory=lambda: secrets.token_urlsafe(24))  # 写请求要带上它（security.py）
    clock: Callable[[], datetime] = utcnow

    @property
    def readonly(self) -> bool:
        """预览模式下网页里的改动不落盘（内存副本），页面上要注明。"""
        return self.mode == "preview"

    @property
    def setup_mode(self) -> bool:
        return self.mode == "setup"

    @property
    def data_home(self) -> "Path":
        from tickersentinel import paths

        return self.home if self.home is not None else paths.HOME

    def heartbeat(self) -> dict[str, Any] | None:
        """tsen run 写的心跳（启动时间、上次检测、推送渠道……）；没有或读不通时 None。"""
        raw = self.storage.kv_get(HEARTBEAT_KEY)
        if not raw:
            return None
        try:
            hb = json.loads(raw)
        except ValueError:
            return None
        return hb if isinstance(hb, dict) else None

    def runtime(self) -> dict[str, Any]:
        """tsen run 是否在运行：{running, heartbeat, age_seconds}。嵌入模式下当然在运行。"""
        hb = self.heartbeat()
        age = None
        if hb and hb.get("at"):
            try:
                age = (self.clock() - datetime.fromisoformat(hb["at"])).total_seconds()
            except (TypeError, ValueError):
                age = None
        running = self.mode == "embedded" or (age is not None and age <= HEARTBEAT_STALE.total_seconds())
        return {"running": running, "heartbeat": hb, "age_seconds": age}
