"""控制台推送：开发调试用。打印到终端，同时追加写入 data/outbox.log，方便回看。

macOS app 的后台服务（launchd 拉起，`TICKERSENTINEL_LAUNCHED_BY=app`、stdout 不是终端）不打印：stdout 被 launchd 接进不滚动的
logs/launchd.log，那里只该有 WARNING 以上和崩溃回溯。推送正文（含启动横幅“tickersentinel 已启动”）改记一条 INFO 日志，进滚动的 tsen.log
（推送本来也记进 messages 表，网页能看）。在终端里运行时行为不变。
"""

from __future__ import annotations

import itertools
import logging
import os
import sys
from pathlib import Path

from tickersentinel.models import Message
from tickersentinel.notify.base import Notifier
from tickersentinel.timeutil import utcnow

_KIND_BAR = {"brief": "═", "alert": "━", "attribution": "─", "info": "·", "error": "!"}
LAUNCHED_BY_ENV = "TICKERSENTINEL_LAUNCHED_BY"  # macOS 外壳写进 LaunchAgent 的环境变量（值是 app）

_log = logging.getLogger(__name__)


def launched_by_app_in_background() -> bool:
    """由 macOS app 的后台服务启动、stdout 又不是终端（launchd 把它接进 launchd.log）。"""
    if os.environ.get(LAUNCHED_BY_ENV) != "app":
        return False
    try:
        return not sys.stdout.isatty()
    except (AttributeError, ValueError):  # stdout 被换掉 / 已关闭
        return True


class ConsoleNotifier(Notifier):
    name = "console"

    def __init__(self, log_path: Path | None = None, *, echo: bool = True):
        self.log_path = log_path
        self.echo = echo
        self.echo_to_log = launched_by_app_in_background()  # app 的后台服务：正文改记日志，不往 stdout 打
        self.sent: list[tuple[str, Message]] = []  # 便于测试检查
        self._ids = itertools.count(1)

    async def send(self, msg: Message) -> str:
        mid = f"console-{next(self._ids)}"
        bar = _KIND_BAR.get(msg.kind, "─") * 48
        reply = f"  ↳ 回复 {msg.reply_to}\n" if msg.reply_to else ""
        text = f"\n{bar}\n{reply}{msg.title}\n{bar}\n{msg.body}\n"
        if self.echo:
            if self.echo_to_log:
                _log.info("推送（%s）：%s", msg.kind, text.strip("\n"))
            else:
                print(text, flush=True)
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(f"[{utcnow().isoformat(timespec='seconds')}] ({mid}){text}")
        self.sent.append((mid, msg))
        return mid
