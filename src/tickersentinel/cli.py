"""命令行入口：tsen <命令>（或 python -m tickersentinel <命令>；tsen 是 tickersentinel 的简写）。

  init [--home DIR]         建好数据目录：config/（从示例拷）、.env（从模板生成，权限 600）、data/、logs/；从不覆盖已有文件
  migrate --from DIR [--home DIR] [--force]
                            把旧的源码目录（或别的数据目录）的 .env、config.local/、config/、data/ 搬到数据目录（只读源目录；数据库按快照拷）
  run [--log-file PATH]     常驻运行：定时简报 + 全天候异动监控 + 事件日历 + 飞书对话 + 本机网页 + 分钟线库采集
                            （--log-file 或环境变量 TICKERSENTINEL_LOG_FILE：另写一份滚动日志，5 MB × 5；
                            这时控制台不是终端的话只留 WARNING 以上）
  brief premarket|close|weekly|weekend [--send]
                            立即生成一份简报（默认只打印，加 --send 才走推送渠道；weekend = 开盘前的周末简报，
                            讲现在所在的、或最近一段美股休市）
  tick [--send]             立即检测一次（各资产按自己的交易时段：美股盘前 / 盘中 / 盘后、海外交易所、期货）
  replay [--days 5] [--symbols MU,night:memory:XKRX]
                            用最近 N 个交易日的真实分钟数据回放检测，评估阈值会推送多少条（含合并后的条数）
  events [--send]           刷新事件日历（财报日、内部人拟减持……）并生成一份汇总（默认只打印）
  check                     检查配置、密钥和各数据源的连通性
  macro                     宏观快照（美债利率、原油、金银、美股大盘、VIX、美元……）
  assets                    各资产的警报标准，换算成相当于最近几倍的波动（σ）
  scope                     查看监控范围（持仓 × 主题：基准、同业、夜间信号、相关公司、检索词、板块指标）
  scope add 代码 [--drop A,B] [--keep C]
                            给新持仓找联动、出方案（并入已有主题或新建），回放预览，确认后写入；suggest 只出方案
  scope remove 代码 | undo [--force]
                            移除持仓（主题保留备用）/ 撤销最近一次改动（之后文件又被改过时要 --force）
  scope prompt 代码         打印在 Claude Code 里准备联动候选需要的上下文和格式（结果写到 data/scope_candidates/代码.json）
  scope check               联动体检：同业、夜间信号的联动是否变弱，有没有新的强联动候选
  scope tune 代码 [--day 5,8,12] [--rapid 5:1.5,15:2.5,30:3,60:3]
                            调警报阈值：不给数字就按日波动建议；回放对比改前改后的推送量，确认后写入
  feishu setup | test       飞书：建立长连接并查出 chat_id / 发一条测试消息
  feishu calendar-setup | bitable-setup [--open-id ou_xxx]
                            飞书：一次性建好事件日历 / 异动多维表格并共享给你，打印链接
  feishu sync               飞书：同步事件日历、补齐多维表格、拉回你填的 label / notes
  web [--preview | --setup] [--no-open] [--port 8765]
                            本机网页（总览、异动、简报、日历、宏观）：tsen run 已经在提供就直接打开浏览器；否则单独起一个网页
                            （不检测、不跑定时任务，网页里的提问、标注、“现在补抓”照常写入正式库）；
                            --preview 用正式库的内存副本（网页里的改动不保存）；--setup 设置模式（不盯盘，只有设置 / 持仓 / 首次向导，
                            配置读不通也能打开；默认随机端口，见 setup_server.py）
  bars [--backfill] [--days 29] [--symbols A,B] [--compact] [--repair-volume] [--night] [--force]
                            本地分钟线库：每个代码存到了哪天；--backfill 补历史（不开 tsen run 也能补），--compact 压成 5 分钟线（要设 bars.keep_minute_days）；
                            --repair-volume 用 Alpaca SIP 整天替换美股分钟线（补上 Yahoo 缺的成交量；默认库里全部历史，--days 只修最近几天）；
                            --night 取美股夜盘的正股成交，另存 night_bars（不动 Hyperliquid 夜盘；只给 tsen export night）
  ask "问题"                在终端里向大模型提问（和在飞书里给机器人发消息是同一套逻辑），测试对话效果
  export events|bars|night|hourly|daily|alerts|messages|briefs|attributions [--out DIR] [--days N] [--since YYYY-MM-DD] [--symbols A,B]
                            给外部研究项目导出数据（CSV + manifest，格式见 docs/data-interface.md；只读，tsen run 开着也行）：
                            events 在分钟线库上重跑检测、每次会推送的异动一行（默认顺带导出用到的 bars 和 daily）
  probe [--minutes 30] [--every 10] [--symbols MU,SPY] [--no-ws]
                            开发用：同时盯 Yahoo / Alpaca / Naver 几路行情，量成交到拿到的延迟（开盘时跑；见 latency_probe.py）
  sandbox [--refresh] [--from DIR]
                            开发用：在 git worktree 里拷一份正式数据的快照（.env、配置、data/）：默认从 app 的数据目录拷（正式运行的那一份），
                            它没有主库时退回项目文件夹；--from 指定别的目录，--refresh 重拷（见 worktree.py）

数据目录（HOME）：环境变量 TICKERSENTINEL_HOME > 代码所在的源码检出 > 平台默认目录（macOS 是 ~/Library/Application Support/TickerSentinel），
见 paths.py。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
import sys
from datetime import timedelta
from pathlib import Path

from tickersentinel import paths, production_guard, worktree
from tickersentinel.config import Settings, is_pseudo, load_settings

FEISHU_SYNC_ACTIONS = ("calendar-setup", "bitable-setup", "sync")
# 退出码（脚本 / Claude Code 据此判断成败）：0 成功（含“只预览、没写入”）；1 命令失败（SystemExit("说明")）；
# 2 配置读不通；130 Ctrl+C
EXIT_CONFIG = 2
EXIT_INTERRUPTED = 130


LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
LOG_MAX_BYTES = 5 * 1024 * 1024  # 滚动日志：每个文件 5 MB，留 5 个旧文件（tsen.log.1 … .5）
LOG_BACKUPS = 5


def setup_logging(level: str, log_file: Path | None = None) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format=LOG_FORMAT,
        datefmt="%m-%d %H:%M:%S",
    )
    if log_file is not None:  # 另加一份滚动日志（macOS app 的后台服务看这个）
        add_log_file(log_file)
        if not _stderr_is_tty():
            # 控制台不是终端（launchd 把 stderr 接进不滚动的 logs/launchd.log、nohup 重定向到文件）：控制台只留 WARNING 以上，
            # 否则每条日志在那里再存一份、无限增长，滚动形同虚设。完整的日志在滚动文件里；未捕获的异常回溯照样写 stderr。
            for h in _console_handlers():
                h.setLevel(logging.WARNING)
    for noisy in ("httpx", "httpcore", "peewee", "apscheduler", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)  # 失败由我们自己的 SourceError 汇总报告
    executor_log = logging.getLogger(APSCHEDULER_EXECUTOR_LOGGER)
    if not any(isinstance(f, JobCancelledFilter) for f in executor_log.filters):
        executor_log.addFilter(JobCancelledFilter())


APSCHEDULER_EXECUTOR_LOGGER = "apscheduler.executors.default"


class JobCancelledFilter(logging.Filter):
    """退出 / 重启（SIGTERM，app 的停止和重启都是）时 sched.shutdown 取消正在跑的协程任务（看门狗刚启动时的补刷新、检测、采集……），
    apscheduler 把 CancelledError 当作任务出错，记一条 ERROR 和整段回溯。这是正常收尾：改成一行 INFO、不带回溯。"""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        if isinstance(exc, asyncio.CancelledError):
            record.levelno, record.levelname = logging.INFO, logging.getLevelName(logging.INFO)
            record.msg = "任务 %s 在退出时被取消（正常收尾）"
            record.exc_info, record.exc_text, record.stack_info = None, None, None
        return True


def _stderr_is_tty() -> bool:
    try:
        return sys.stderr.isatty()
    except (AttributeError, ValueError):
        return False


def _console_handlers() -> list[logging.Handler]:
    """basicConfig 加在根 logger 上、写 stderr 的那个处理器（不含日志文件，也不含 pytest 之类加的子类）。"""
    return [h for h in logging.getLogger().handlers
            if type(h) is logging.StreamHandler and getattr(h, "stream", None) in (sys.stderr, sys.__stderr__)]


def add_log_file(path: Path) -> logging.Handler:
    """给根 logger 加一个滚动日志文件（5 MB × 5，UTF-8），目录不存在就建；同一个文件不重复加。"""
    from logging.handlers import RotatingFileHandler

    path = Path(path).expanduser().absolute()
    root = logging.getLogger()
    for h in root.handlers:
        if isinstance(h, RotatingFileHandler) and Path(h.baseFilename) == path:
            return h
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8")
    handler.setFormatter(logging.Formatter(LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S"))  # 文件里留年份：日志会留很久
    root.addHandler(handler)
    return handler


def run_log_file(settings: Settings, cli_value: str | None) -> Path | None:
    """tsen run 的滚动日志：--log-file（相对路径按当前目录）> 环境变量 TICKERSENTINEL_LOG_FILE（可写在 .env；相对路径按数据目录）> 不写。"""
    import os

    if cli_value:
        return Path(cli_value).expanduser().absolute()
    if env := os.getenv(paths.LOG_FILE_ENV):
        return settings.resolve_path(Path(env).expanduser())
    return None


def raise_open_file_limit(target: int = 10240) -> None:
    """把本进程能同时打开的文件数调高到 target（不超过系统硬上限）。

    macOS 终端默认只有 256：常驻运行时网页连接、两个数据库、行情请求、飞书长连接加起来离它不远，
    一旦用完，网页就接不进新连接（2026-10-31 实测）。这里只调本进程的软上限，不改系统设置；失败就算了。
    """
    try:
        import resource
    except ImportError:  # Windows
        return
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = target if hard == resource.RLIM_INFINITY else min(target, hard)
        if soft != resource.RLIM_INFINITY and soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    except (ValueError, OSError):
        pass


def _brief_at(args, settings: Settings):
    """tsen brief weekend --at "2026-12-20 16:30"（开发用，不进帮助）：按这个本地时刻生成，只能预览、只给周末简报。"""
    if not getattr(args, "at", None):
        return None
    from datetime import UTC, datetime

    if args.send or args.kind != "weekend":
        raise SystemExit("tsen：--at 只用于预览周末简报（tsen brief weekend --at …，不加 --send）")
    try:
        naive = datetime.strptime(args.at.strip(), "%Y-%m-%d %H:%M")
    except ValueError:
        raise SystemExit("tsen：--at 的格式是 YYYY-MM-DD HH:MM（本地时间）") from None
    return naive.replace(tzinfo=settings.tz).astimezone(UTC)


def export_symbols(text: str | None) -> list[str] | None:
    """tsen export --symbols：普通代码转大写；伪代码和带 dex 的周末合约（xyz:SP500，库里的前缀是小写）原样。"""
    if not text:
        return None
    return [x if is_pseudo(x) or ":" in x else x.upper() for x in (t.strip() for t in text.split(",")) if x]


def main(argv: list[str] | None = None) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise_open_file_limit()
    parser = argparse.ArgumentParser(prog="tsen", description="tickersentinel：按持仓定制的盯盘与投研小助理")
    parser.add_argument("--config", help="settings.yaml 路径（默认：.env 的 TICKERSENTINEL_SETTINGS，没写就是 config/settings.yaml）")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init", help="建好数据目录：config/（从示例拷）、.env（从模板生成，权限 600）、data/、logs/；从不覆盖已有文件")
    p.add_argument("--home", help="数据目录（等于设环境变量 TICKERSENTINEL_HOME；默认按 TICKERSENTINEL_HOME > 源码检出 > 平台默认目录）")
    p = sub.add_parser("migrate", help="把旧的源码目录（或别的数据目录）的 .env、config.local/、config/、data/ 搬到数据目录（只读源目录）")
    p.add_argument("--from", dest="source", required=True, help="旧目录，例如源码检出的根目录")
    p.add_argument("--home", help="搬到哪个数据目录（默认同 tsen init）")
    p.add_argument("--force", action="store_true",
                   help="数据目录里已有、改过的 .env / config/ / config.local/ 改名备份后照样拷（数据库任何时候都不覆盖）")
    p = sub.add_parser("run", help="常驻运行：定时简报 + 全天候异动监控 + 事件日历 + 飞书对话，并启动本机网页和分钟线库采集")
    p.add_argument("--log-file", help="另写一份滚动日志（5 MB × 5，UTF-8；也可用环境变量 TICKERSENTINEL_LOG_FILE）；"
                        "控制台输出照旧（控制台不是终端时，例如 launchd 接住的 stderr，只留 WARNING 以上）")
    p = sub.add_parser("brief", help="立即生成一份简报")
    p.add_argument("kind", choices=["premarket", "close", "weekly", "weekend"],
                   help="weekend：开盘前的周末简报（周末合约折算的涨跌、周末新闻、议息概率、本周日程）")
    p.add_argument("--send", action="store_true", help="通过配置的推送渠道发送，并记录已读新闻")
    # 开发用（不进帮助）：周末简报按这个本地时刻生成（YYYY-MM-DD HH:MM，settings 的时区），只能预览
    p.add_argument("--at", help=argparse.SUPPRESS)
    p = sub.add_parser("tick", help="立即检测一次（各资产按自己的交易时段）")
    p.add_argument("--send", action="store_true", help="通过配置的推送渠道发送，并写入数据库")
    p = sub.add_parser("replay", help="用最近 N 个交易日的分钟数据回放异动检测")
    p.add_argument("--days", type=int, default=5, help="回放最近几个交易日（默认 5；yfinance 的 1 分钟线只有约 30 天）")
    p.add_argument("--symbols", help="只回放这些代码，逗号分隔，如 MU,SNDK；夜间篮子写伪代码，如 night:memory:XKRX")
    p = sub.add_parser("events", help="刷新事件日历并生成一份汇总")
    p.add_argument("--send", action="store_true", help="通过配置的推送渠道发送，并记为已汇总")
    sub.add_parser("check", help="检查配置、密钥与数据源连通性")
    sub.add_parser("macro", help="查看宏观快照：美债利率、原油、金银、美股大盘、VIX、美元……")
    sub.add_parser("assets", help="列出盯盘资产与警报标准，并和最近的波动对比（调 config/assets.yaml 时参考）")
    p = sub.add_parser("scope", help="监控范围：查看 / 出方案（suggest）/ 加入（add）/ 移除 / 撤销 / 联动体检 / 调阈值（tune）/ "
                                     "给 Claude Code 准备候选（prompt）")
    p.add_argument("action", nargs="?", default="show",
                   choices=["show", "suggest", "add", "remove", "undo", "check", "tune", "prompt"])
    p.add_argument("symbol", nargs="?", help="代码，如 LITE；海外股票带交易所后缀，如 300308.SZ")
    p.add_argument("--theme", help="并入这个已有主题（不写就自动判断：并入联动强的已有主题，或新建）")
    p.add_argument("--no-llm", action="store_true", help="不调用 llm.tasks.scope 配的大模型（默认本来就不调用；准备好的候选文件照用）")
    p.add_argument("--force", action="store_true", help="undo：那次改动之后文件又被改过时也照样还原（会丢掉之后的改动）")
    p.add_argument("--candidates", help="Claude Code 准备的候选文件（JSON）；不写时找 data/scope_candidates/代码.json")
    p.add_argument("--yes", "-y", action="store_true", help="不再询问，直接写入（不是交互终端时不加这个就只预览、不写入）")
    p.add_argument("--drop", help="add / suggest：从方案里去掉这些候选，逗号分隔，如 GLW,VIAV")
    p.add_argument("--keep", help="add / suggest：把默认不选的候选加回来，逗号分隔")
    p.add_argument("--replay-days", type=int, default=None, help="写入前回放几天（add 默认 5，tune 默认 10；0 = 不回放）")
    p.add_argument("--day", "--levels", dest="day", help="tune：全天累计的档位（%%），如 5,8,12；不写就按日波动建议")
    p.add_argument("--rapid", help="tune：急涨急跌下限，如 5:1.5,15:2.5,30:3,60:3（窗口分钟:从高低点算起的涨跌幅%%）")
    p = sub.add_parser("bars", help="本地分钟线库：每个代码存到了哪天；--backfill 补历史（不开 tsen run 也能补）")
    p.add_argument("--backfill", action="store_true", help="补最近 --days 天（默认 bars.backfill_days，29 天）并刷新财政部收益率曲线")
    p.add_argument("--days", type=int, default=None, help="补多少天（Yahoo 的 1 分钟线最多约 30 天）")
    p.add_argument("--symbols", help="只补这些代码，逗号分隔（默认全部：宏观变量 + 持仓、基准、同业、夜间信号）")
    p.add_argument("--compact", action="store_true", help="把超过 bars.keep_minute_days 天的 1 分钟线压成 5 分钟线（没设时不压）")
    p.add_argument("--repair-volume", action="store_true",
                   help="用 Alpaca SIP 整天替换美股分钟线（Yahoo 盘前盘后没有成交量、盘中也会缺）；默认修库里全部历史，--days 只修最近几个交易日")
    p.add_argument("--night", action="store_true",
                   help="取美股夜盘的正股成交（Alpaca SIP + Blue Ocean），另存、不覆盖 Hyperliquid 夜盘；只给 tsen export night 用"
                        "（默认 2026-12-07 起全部，--days 只取最近几晚）")
    p.add_argument("--weekend", action="store_true",
                   help="取美股休市（周末、节假日）时的 Hyperliquid 合约：最近 16 天里休市时段的分钟线 + 约 208 天的 1 小时线"
                        "（tsen run 会自动取；网页宏观页的“周末”视图和周日的开盘前简报用）")
    p.add_argument("--force", action="store_true", help="--repair-volume / --night：已经取过的也重取")
    p = sub.add_parser("web", help="打开本机网页（总览、异动、简报、日历、宏观）；tsen run 会顺带启动，这里也能单独运行"
                                   "（不检测、不跑定时任务）")
    p.add_argument("--preview", action="store_true", help="用正式库的内存副本：网页里的改动不保存（试用、调试用）")
    p.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    p.add_argument("--port", type=int, help="端口（默认 settings.yaml 的 web.port，8765；--setup 时默认随机空闲端口）")
    p.add_argument("--setup", action="store_true",
                   help="设置模式：不盯盘，只开放设置 / 持仓 / 首次向导三页；配置读不通也能打开（先到配置修复页改好）")
    p = sub.add_parser("ask", help="在终端里向大模型提问，测试对话效果")
    p.add_argument("question", help="问题（带空格时用引号括起来）")
    p.add_argument("--keep", action="store_true", help="记住这次问答（与终端会话共享记忆，发 /new 清空）")
    p = sub.add_parser("feishu", help="飞书设置助手")
    p.add_argument("action", choices=["setup", "test", *FEISHU_SYNC_ACTIONS],
                   help="setup：建立长连接，打印发给机器人的消息所在会话的 chat_id；test：向 FEISHU_CHAT_ID 发测试消息；"
                        "calendar-setup / bitable-setup：建好飞书日历 / 多维表格并共享给你；sync：立即同步一次")
    p.add_argument("--open-id", help="你的飞书 open_id（ou_ 开头）。一般不用填：会从和机器人的会话里自动找出来")
    p = sub.add_parser("export", help="给外部研究项目导出数据（CSV + manifest；只读）："
                                      "events / bars / night / hourly / daily / alerts / messages / briefs / attributions")
    p.add_argument("kind", choices=["events", "bars", "night", "hourly", "daily", "alerts", "messages", "briefs", "attributions"])
    p.add_argument("--out", help="输出目录（默认 data/export/）；文件名固定为 <kind>.csv（bars、night 是 .csv.gz），同名覆盖")
    p.add_argument("--days", type=int, default=None,
                   help="events：回放最近几个交易日（默认库里能覆盖的全部）；daily：取多少个交易日（默认 250）")
    p.add_argument("--since", help="bars / night / alerts / messages / briefs / attributions：从这一天起"
                                   "（YYYY-MM-DD，UTC；bars 默认库里最早，其余默认全部）")
    p.add_argument("--symbols", help="events：只回放这些（默认所有盯盘资产，夜间篮子写伪代码）；bars / daily：要哪些代码（必填）；night：默认取过的全部")
    p.add_argument("--no-prices", action="store_true", help="events：不顺带导出 bars 和 daily")
    p = sub.add_parser("probe", help="开发用：量各路行情的延迟（Yahoo 1 分钟线 / 推流、Alpaca IEX 最新成交 / 推流、Naver 首尔），开盘时跑")
    p.add_argument("--minutes", type=float, default=30, help="跑多久（分钟，默认 30）")
    p.add_argument("--every", type=float, default=10, help="轮询类的几路每隔几秒取一次（默认 10；tsen run 自己是 60 秒一次）")
    p.add_argument("--symbols", help="代码，逗号分隔（默认：持仓 + SPY）；首尔代码（.KS）走 Naver")
    p.add_argument("--no-ws", action="store_true", help="不连推流（只测轮询的几路）")
    p.add_argument("--no-naver", action="store_true", help="首尔代码不测 Naver")
    sandbox_help = ("开发用：在 git worktree 里拷一份正式数据的 .env、配置、data/（数据库按快照拷贝），"
                    "之后 worktree 里的 tsen 只用这份副本。默认从 app 的数据目录拷（正式运行的那一份），"
                    "它没有主库时退回项目文件夹")
    p = sub.add_parser("sandbox", help=sandbox_help, description=sandbox_help)  # description：tsen sandbox --help 也看得到默认来源
    p.add_argument("--refresh", action="store_true", help="worktree 里已有副本时，用来源的最新数据重新拷（副本里的改动会丢掉）")
    p.add_argument("--from", dest="source", metavar="DIR", help="从这个目录拷（优先于默认来源）；默认 app 的数据目录"
                                                 "（正式 LaunchAgent 的 TICKERSENTINEL_HOME，没有时 ~/Library/Application Support/TickerSentinel）")
    args = parser.parse_args(argv)

    try:  # 在 git worktree 里运行时的保护（worktree.py）；在主目录运行时什么都不做
        worktree.check_code_location(Path.cwd())
        if args.cmd == "sandbox":
            source = Path(args.source) if args.source else None
            print("\n".join(worktree.make_sandbox(refresh=args.refresh, source=source)))
            return
        if args.cmd in ("init", "migrate"):  # 不读配置：数据目录可能还是空的
            cmd_home(args)
            return
        if args.cmd == "web" and args.setup:  # 设置模式：配置读不通也要能起来，所以在读配置之前分流（保护在 setup_server.guard 里照旧）
            cmd_web_setup(args)
            return
        try:
            settings = load_settings(args.config)
        except (ValueError, FileNotFoundError) as e:  # 含 pydantic 的 ValidationError：一行说明，不是整段回溯
            print(f"tsen：配置错误：{e}", file=sys.stderr)
            raise SystemExit(EXIT_CONFIG) from None
        log_file = run_log_file(settings, args.log_file) if args.cmd == "run" else None
        # 滚动日志也要查：sandbox 拷来的 .env 里可能写着主目录 / app 数据目录的绝对路径，两个 tsen run 会往同一个文件写、各自滚动
        note = worktree.protect(settings, cmd=args.cmd, extra_paths=[log_file] if log_file else None)
        # 项目文件夹里启动 run / web、app 的正式服务又在跑：run 拒绝（会重复推送）、web 提醒（production_guard.py）
        duplicate = production_guard.check(settings, cmd=args.cmd)
    except worktree.WorktreeGuardError as e:
        raise SystemExit(f"tsen：{e}") from None
    except production_guard.DuplicateRunError as e:
        raise SystemExit(f"tsen：{e}") from None
    if duplicate:
        print(duplicate, file=sys.stderr)
    setup_logging("DEBUG" if args.verbose else settings.log_level, log_file)
    if note:
        print(note, file=sys.stderr)
    try:
        asyncio.run(dispatch(args, settings))
    except KeyboardInterrupt:
        raise SystemExit(EXIT_INTERRUPTED) from None


def cmd_home(args: argparse.Namespace) -> None:
    """tsen init / tsen migrate：--home 优先，否则用解析出的数据目录（paths.HOME）。worktree 里不许写主目录和 app 的正式数据目录。"""
    import sqlite3

    from tickersentinel.home import HomeError, init_home, migrate_home

    home = Path(args.home).expanduser().absolute() if args.home else paths.HOME
    worktree.check_target(home)
    try:
        if args.cmd == "init":
            lines = init_home(home)
        else:
            lines = migrate_home(Path(args.source), home, force=args.force)
    except (HomeError, FileNotFoundError, OSError, sqlite3.Error) as e:
        raise SystemExit(f"tsen {args.cmd}：{e}") from None
    print("\n".join(lines))


async def dispatch(args: argparse.Namespace, settings: Settings) -> None:
    from tickersentinel.app import App

    if args.cmd == "run":
        from tickersentinel.runlock import AlreadyRunning, lock_path, single_instance

        try:
            with single_instance(lock_path(settings.resolve_path(settings.storage.sqlite_path))):
                async with App(settings) as app:
                    await app.run_forever()
        except AlreadyRunning as e:
            raise SystemExit(f"tsen：{e}") from None
    elif args.cmd == "brief":
        at = _brief_at(args, settings)
        async with App(settings, dry_run=not args.send) as app:
            if not args.send:  # 预览用内存数据库：先刷新事件日历，简报里才有“近期日程”
                await app.refresh_events()
            await app.run_brief(args.kind, force=True, now=at)  # 手动要求的简报：不受“每天一份”的限制
    elif args.cmd == "tick":
        await cmd_tick(settings, send=args.send)
    elif args.cmd == "replay":
        await cmd_replay(settings, args.days, args.symbols)
    elif args.cmd == "events":
        await cmd_events(settings, send=args.send)
    elif args.cmd == "check":
        await cmd_check(settings)
    elif args.cmd == "macro":
        await cmd_macro(settings)
    elif args.cmd == "bars":
        await cmd_bars(settings, backfill=args.backfill, days=args.days, symbols=args.symbols, compact=args.compact,
                       repair_volume=args.repair_volume, night=args.night, force=args.force, weekend=args.weekend)
    elif args.cmd == "scope":
        await cmd_scope(settings, args)
    elif args.cmd == "assets":
        await cmd_assets(settings)
    elif args.cmd == "feishu" and args.action in FEISHU_SYNC_ACTIONS:
        await cmd_feishu_sync(settings, args.action, open_id=args.open_id)
    elif args.cmd == "feishu":
        await cmd_feishu(settings, args.action)
    elif args.cmd == "ask":
        await cmd_ask(settings, args.question, keep=args.keep)
    elif args.cmd == "export":
        await cmd_export(settings, args)
    elif args.cmd == "probe":
        await cmd_probe(settings, args)
    elif args.cmd == "web":
        await cmd_web(settings, preview=args.preview, open_browser=not args.no_open, port=args.port)


async def cmd_export(settings: Settings, args) -> None:
    from datetime import UTC, datetime

    from tickersentinel.barstore import BarStore
    from tickersentinel.jobs import export as ex
    from tickersentinel.sources import build_price_source
    from tickersentinel.sources.base import SourceError

    out = Path(args.out).expanduser() if args.out else settings.resolve_path("data/export")
    syms = export_symbols(args.symbols)
    try:
        since = datetime.fromisoformat(args.since).replace(tzinfo=UTC) if args.since else None
    except ValueError:
        raise SystemExit(f"tsen export：--since 要写成 YYYY-MM-DD，现在是 {args.since!r}") from None
    if args.days is not None and args.days <= 0:
        raise SystemExit("tsen export：--days 要大于 0")
    params = {k: v for k, v in {"days": args.days, "since": args.since, "symbols": syms}.items() if v is not None}

    if args.kind in ex.MAIN_TABLES:
        df = ex.main_table(settings.resolve_path(settings.storage.sqlite_path), args.kind, since)
        path = ex.write_table(df, out / f"{args.kind}.csv", args.kind, settings, params)
        print(f"{args.kind}：{len(df)} 行 → {path}")
        return
    if args.kind in ("bars", "daily") and not syms:
        raise SystemExit(f"tsen export {args.kind}：要用 --symbols 指定代码（events 会自动带上它用到的）")

    store = BarStore.open_readonly(settings.resolve_path(settings.storage.bars_path))
    prices = build_price_source(settings)
    try:
        written: list[str] = []
        if args.kind == "events":
            shown = {"pct": -1}

            def progress(done: int, total: int) -> None:
                pct = done * 100 // max(total, 1)
                if pct // 10 != shown["pct"] // 10:
                    shown["pct"] = pct
                    print(f"  回放 {done}/{total} 段（{pct}%）", file=sys.stderr, flush=True)

            _, events, days = await ex.replay_events(settings, store, prices, days=args.days, symbols=syms, progress=progress)
            if days == 0:
                raise SystemExit("tsen export：分钟线库是空的（tsen run 会每 2 分钟采集；也可以先 tsen bars --backfill）")
            params["days"] = days
            ex.write_table(events, out / "events.csv", "events", settings, params)
            written.append(f"events：{len(events)} 次异动（{days} 个交易日）")
            if not events.empty and not args.no_prices:
                need = ex.event_symbols(events)
                start = ex.bars_start(events)
                bars = await asyncio.to_thread(ex.bars_frame, store, need, start)
                ex.write_table(bars, out / "bars.csv.gz", "bars", settings, {"symbols": need, "since": start.isoformat()})
                daily = await ex.daily_frame(prices, need, days + 40)
                ex.write_table(daily, out / "daily.csv", "daily", settings, {"symbols": need, "days": days + 40})
                written += [f"bars：{len(bars)} 根 K 线（{len(need)} 个代码）", f"daily：{len(daily)} 个日收盘"]
        elif args.kind == "night":
            want = syms or store.night_symbols()
            df = await asyncio.to_thread(ex.night_frame, store, want, since or datetime(2000, 1, 1, tzinfo=UTC))
            nights = ex.night_nights(store, want, since.date() if since else None)
            ex.write_table(df, out / "night.csv.gz", "night", settings, {**params, "symbols": want}, {"nights": nights})
            written.append(f"night：{len(df)} 根夜盘正股 K 线（{len(want)} 个代码、取过 {len(nights)} 个（代码 × 夜））"
                           + ("" if want else "——库里还没有：tsen run 每天 08:30（美东）后自动取，或 tsen bars --night"))
        elif args.kind == "hourly":
            want = syms or store.hourly_symbols()
            df = await asyncio.to_thread(ex.hourly_frame, store, want, since or datetime(2000, 1, 1, tzinfo=UTC))
            ex.write_table(df, out / "hourly.csv", "hourly", settings, {**params, "symbols": want})
            written.append(f"hourly：{len(df)} 根合约的 1 小时线（{len(want)} 个合约）"
                           + ("" if want else "——库里还没有：tsen run 每天自动取，或 tsen bars --weekend"))
        elif args.kind == "bars":
            first = store.first_ts()
            start = since or first or datetime.now(UTC)
            bars = await asyncio.to_thread(ex.bars_frame, store, syms, start)
            ex.write_table(bars, out / "bars.csv.gz", "bars", settings, params)
            written.append(f"bars：{len(bars)} 根 K 线")
        else:
            daily = await ex.daily_frame(prices, syms, args.days or 250)
            ex.write_table(daily, out / "daily.csv", "daily", settings, params)
            written.append(f"daily：{len(daily)} 个日收盘")
    except SourceError as exc:
        raise SystemExit(f"tsen export：取不到日线（β、参照价、日收盘要用）：{exc}") from None
    finally:
        await prices.aclose()
        store.close()
    print("\n".join(written) + f"\n→ {out}（每个文件旁边有 .manifest.json；格式见 docs/data-interface.md）")


async def cmd_probe(settings: Settings, args) -> None:
    from tickersentinel.latency_probe import LatencyProbe

    if args.minutes <= 0 or args.every <= 0:
        raise SystemExit("tsen probe：--minutes 和 --every 要大于 0")
    if args.symbols:
        symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    else:
        symbols = list(dict.fromkeys([*(s for s in settings.universe.symbols if not is_pseudo(s)), "SPY"]))
    sec = settings.secrets
    alpaca = None
    if sec.alpaca_api_key_id and sec.alpaca_api_secret_key:
        alpaca = (sec.alpaca_api_key_id.get_secret_value(), sec.alpaca_api_secret_key.get_secret_value())
    probe = LatencyProbe(symbols, every=args.every, out_dir=settings.resolve_path("data/latency_probe"), alpaca=alpaca,
                         ws=not args.no_ws, naver=not args.no_naver)
    print(f"延迟探针：{', '.join(symbols)}，跑 {args.minutes:g} 分钟，轮询每 {args.every:g} 秒"
          f"{'' if alpaca else '（没有 Alpaca key：跳过 Alpaca 两路）'}；样本写到 {probe.csv_path}")
    print(await probe.run(args.minutes))
    print(f"\n明细：{probe.csv_path}\n汇总：{probe.csv_path.with_suffix('.txt')}")


def cmd_web_setup(args: argparse.Namespace) -> None:
    """tsen web --setup（setup_server.py）：worktree 里只许用副本、app 的正式数据目录照样拒绝；项目文件夹里正式服务在跑时提醒。"""
    from tickersentinel import setup_server
    from tickersentinel.web import available, missing_deps

    if args.preview:
        raise SystemExit("tsen web：--setup 和 --preview 不能一起用")
    if not available():
        raise SystemExit(f"网页需要额外的依赖（缺 {'、'.join(missing_deps())}）：pip install -e \".[web]\"")
    setup_logging("DEBUG" if args.verbose else "WARNING")
    try:
        setup_server.run(paths.HOME, port=args.port or 0, config=args.config, ready_json=False,
                         open_browser=not args.no_open)
    except setup_server.SetupServerError as e:
        raise SystemExit(f"tsen web --setup：{e}") from None
    except KeyboardInterrupt:
        raise SystemExit(EXIT_INTERRUPTED) from None


async def cmd_web(settings: Settings, *, preview: bool, open_browser: bool, port: int | None) -> None:
    from tickersentinel.web import available, missing_deps

    if not available():
        raise SystemExit(f"网页需要额外的依赖（缺 {'、'.join(missing_deps())}）：pip install -e \".[web]\"")
    from tickersentinel.web.server import run_standalone

    await run_standalone(settings, preview=preview, port=port, open_browser=open_browser)


async def cmd_assets(settings: Settings) -> None:
    from tickersentinel.jobs.calibrate import asset_report
    from tickersentinel.market_calendar import MarketCalendar
    from tickersentinel.sources import build_price_source

    prices = build_price_source(settings)
    try:
        print(await asset_report(settings, MarketCalendar("XNYS"), prices))
    finally:
        await prices.aclose()


def _confirmed(args) -> bool:
    """写配置前的确认：--yes 直接写；交互终端里问一句；不是交互终端（Claude Code、脚本）就只预览、不写。"""
    if args.yes:
        return True
    if not sys.stdin.isatty():
        print("（只是预览，没有写入：确认后加 --yes 再运行一次）")
        return False
    import signal

    # 这里在 asyncio.run 里面：它装的 SIGINT 处理第一次只取消主任务、不抛 KeyboardInterrupt，而事件循环正卡在同步的
    # input() 上——按 Ctrl+C 什么都不发生，再输入 y 照样写入。问的这一会儿换回默认处理，Ctrl+C 当“不写入”
    try:
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    except ValueError:  # 不在主线程：换不了，照旧
        previous = None
    try:
        return input("确认写入？[y/N] ").strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    finally:
        if previous is not None:
            signal.signal(signal.SIGINT, previous)


def _split_symbols(text: str | None) -> list[str]:
    return [x for x in re.split(r"[,，\s]+", text or "") if x]


async def cmd_scope(settings: Settings, args) -> None:
    """tsen scope [show | suggest 代码 | add 代码 | remove 代码 | undo | check | tune 代码 | prompt 代码]。"""
    from tickersentinel.scope import describe_scope
    from tickersentinel.scope.discover import ScopeError, propose, render_proposal
    from tickersentinel.scope.edit import (
        ScopeEditError,
        ScopeEditor,
        describe_change_effects,
        replay_preview,
        settings_after,
    )

    action = args.action
    if action == "show":
        print(describe_scope(settings))
        return
    editor = ScopeEditor(settings)
    if action == "undo":
        hist = editor.history()
        if not hist:
            print("没有可以撤销的改动。")
            return
        last = hist[-1]
        print(f"将撤销最近一次改动：{last['summary']}（{last['at'][:16]}）\n"
              + "\n".join(f"- 还原 {p}" if b else f"- 删掉 {p}" for p, b in last["backups"].items()))
        if not _confirmed(args):
            return
        try:
            done = await editor.commit({"kind": "undo", "force": args.force},
                                       {"summary": last["summary"], "at": last.get("at")})
        except ScopeEditError as exc:
            raise SystemExit(str(exc)) from None
        print(done.summary + "\n" + "\n".join(describe_change_effects(settings, done.settings))
              + "\n正在运行的 tsen run 一分钟内自动读到。")
        return
    if action == "check":
        from tickersentinel.scope.health import linkage_report
        from tickersentinel.sources import build_price_source

        prices = build_price_source(settings)
        try:
            print(await linkage_report(settings, prices))
        finally:
            await prices.aclose()
        return
    if not args.symbol:
        raise SystemExit(f"用法：tsen scope {action} 代码（例如 tsen scope {action} LITE）")
    if action == "prompt":
        from tickersentinel.scope.discover import candidates_brief

        print(await candidates_brief(settings, args.symbol))
        return
    if action == "tune":
        from tickersentinel.scope.discover import ScopeError as _ScopeError
        from tickersentinel.scope.tune import (
            parse_day_arg,
            parse_rapid_arg,
            propose_tune,
            render_tune,
            tune_expected,
            tune_intent,
        )
        from tickersentinel.sources import build_price_source

        try:  # 格式写错就报错退出：不能悄悄丢掉、退回“按日波动建议”（加了 --yes 会照建议写入）
            day = parse_day_arg(args.day) if args.day is not None else None
            rapid = parse_rapid_arg(args.rapid) if args.rapid is not None else None
        except ValueError as exc:
            raise SystemExit(f"tsen scope tune：{exc}") from None
        prices = build_price_source(settings)
        try:
            days = 10 if args.replay_days is None else args.replay_days
            print(f"正在算 {args.symbol} 的日波动" + (f"，并回放最近 {days} 个交易日对比推送量" if days else "") + "……")
            try:
                plan = await propose_tune(settings, args.symbol, prices, day=day, rapid=rapid, replay_days=days)
            except (_ScopeError, ScopeEditError) as exc:
                raise SystemExit(str(exc)) from None
            print(render_tune(plan))
            if plan.unchanged or plan.change is None:
                return
            if not _confirmed(args):
                print("没有改动。")
                return
            try:  # 重算、和上面的预览比对、核对回放 / 等确认期间文件没被别处改过，再写
                done = await editor.commit(tune_intent(plan), tune_expected(plan))
            except (_ScopeError, ScopeEditError) as exc:
                raise SystemExit(str(exc)) from None
            if done.change is None:
                print(done.summary)
                return
            print("已写入（tsen scope undo 可以撤销）。正在运行的 tsen run 会在一分钟内自动读到。")
        finally:
            await prices.aclose()
        return
    if action == "remove":
        try:
            change = editor.plan_remove(args.symbol)
        except ScopeEditError as exc:
            raise SystemExit(str(exc)) from None
        try:
            new = settings_after(settings, change)
        except ScopeEditError as exc:
            raise SystemExit(str(exc)) from None
        print(change.describe())
        print("\n".join(f"- {x}" for x in describe_change_effects(settings, new)))
        if not _confirmed(args):
            print("没有改动。")
            return
        try:
            await editor.commit({"kind": "remove", "symbol": change.symbol}, {"base": change.base})
        except ScopeEditError as exc:
            raise SystemExit(str(exc)) from None
        print("已写入（tsen scope undo 可以撤销）。正在运行的 tsen run 一分钟内自动读到。")
        return

    from tickersentinel.llm.client import LLMClient
    from tickersentinel.sources import build_price_source

    prices = build_price_source(settings)
    llm = None if args.no_llm else LLMClient(settings.llm)
    try:
        print(f"正在给 {args.symbol.upper()} 找联动（Yahoo / Finnhub / 准备好的候选，近一年日线打分），约需 10–30 秒……")
        try:
            prop = await propose(settings, args.symbol, prices, llm=llm, theme=args.theme, candidates_file=args.candidates)
        except ScopeError as exc:
            raise SystemExit(str(exc)) from None
        for sym in _split_symbols(args.drop):
            if not prop.drop(sym):
                print(f"（方案里没有可以去掉的 {sym.upper()}）")
        for sym in _split_symbols(args.keep):
            if not prop.restore(sym):
                print(f"（方案里没有可以加回的 {sym.upper()}）")
        print(render_proposal(prop, settings))
        if action == "suggest":
            return
        try:
            change = editor.plan_add(prop)
        except ScopeEditError as exc:
            raise SystemExit(str(exc)) from None
        try:
            new = settings_after(settings, change)
        except ScopeEditError as exc:
            raise SystemExit(str(exc)) from None
        print("\n" + change.describe())
        print("\n".join(f"- {x}" for x in describe_change_effects(settings, new)))
        days = 5 if args.replay_days is None else args.replay_days
        if days > 0:
            watch = [prop.symbol, *(i.symbol for i in new.universe.monitored
                                     if not i.holding and prop.symbol in i.related_to)]
            try:
                print("- " + await replay_preview(new, prices, watch, days))
            except Exception as exc:
                print(f"- 回放没做成（{type(exc).__name__}: {exc}），不影响写入")
        if not _confirmed(args):
            print("没有改动。")
            return
        try:  # 回放、等确认可能要几分钟：期间文件被别处（飞书 / 网页）改过就不写，免得覆盖掉那次改动
            await editor.commit({"kind": "add", "proposal": prop.to_dict()}, {"base": change.base})
        except (ScopeError, ScopeEditError) as exc:
            raise SystemExit(str(exc)) from None
        print("已写入（tsen scope undo 可以撤销）。正在运行的 tsen run 一分钟内自动读到。")
    finally:
        await prices.aclose()


async def cmd_macro(settings: Settings) -> None:
    from tickersentinel.agents.render import render_macro
    from tickersentinel.market_calendar import MarketCalendar
    from tickersentinel.sources.macro import MacroSource

    from tickersentinel.barstore import BarStore
    from tickersentinel.sources.fed_odds import FedOddsSource
    from tickersentinel.storage import Storage

    fed = store = bars = None
    if settings.macro.fed_odds.enabled:  # 议息概率：会议日期读事件表、ZQ 读分钟线库（都只读；没有就现取）
        db = settings.resolve_path(settings.storage.sqlite_path)
        store = Storage.in_memory_copy(db)
        bars = BarStore.open_readonly(settings.resolve_path(settings.storage.bars_path))
        fed = FedOddsSource(settings, storage=store, bars=bars)
    src = MacroSource(settings, MarketCalendar("XNYS"), fed=fed)
    try:
        msg = render_macro(await src.snapshot(use_cache=False), settings)
        print(f"{msg.title}\n{msg.body}")
    finally:
        if fed is not None:
            await fed.aclose()
        if store is not None:
            store.close()
        if bars is not None:
            bars.close()


async def cmd_bars(settings: Settings, *, backfill: bool, days: int | None, symbols: str | None, compact: bool,
                   repair_volume: bool = False, night: bool = False, force: bool = False, weekend: bool = False) -> None:
    from tickersentinel.barstore import BarStore
    from tickersentinel.jobs.collect import BarCollector
    from tickersentinel.jobs.night_sip import FIRST_DAY, due_nights, night_sources
    from tickersentinel.jobs.sip_repair import due_days, sip_source
    from tickersentinel.market_calendar import MarketCalendar
    from tickersentinel.sources import build_price_source, korea_source
    from tickersentinel.sources.macro import MacroSource
    from tickersentinel.timeutil import fmt_local, utcnow

    calendar = MarketCalendar("XNYS")
    path = settings.resolve_path(settings.storage.bars_path)
    store = BarStore(path)
    prices = build_price_source(settings)
    macro = MacroSource(settings, calendar) if settings.macro.enabled else None
    sip = sip_source(settings) if repair_volume else None
    if repair_volume and sip is None:
        store.close()
        await prices.aclose()
        raise SystemExit("tsen bars --repair-volume：要 Alpaca key（.env 的 ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY），"
                         "并且 settings.yaml 的 bars.sip_repair 没关")
    night_src = night_sources(settings) if night else None
    if night and night_src is None:
        store.close()
        await prices.aclose()
        if sip is not None:
            await sip.aclose()
        raise SystemExit("tsen bars --night：要 Alpaca key（.env 的 ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY），"
                         "并且 settings.yaml 的 bars.night_sip 没关")
    collector = BarCollector(settings, calendar, store, night=prices, macro=macro, korea=korea_source(prices), sip=sip,
                             night_sip=night_src)
    try:
        targets = collector.targets()
        if backfill:
            wanted = [s.strip() for s in symbols.split(",") if s.strip()] if symbols else list(targets)
            n = days if days is not None else settings.bars.backfill_days
            print(f"补 {len(wanted)} 个代码最近 {n} 天的分钟线（逐个下载，约每个几秒）……")
            res = await collector.backfill(wanted, days=n)
            failed = [s for s, v in res.items() if v < 0]
            print(f"写入 {sum(v for v in res.values() if v > 0)} 行" + (f"；失败：{', '.join(failed)}" if failed else ""))
            if macro is not None:
                try:
                    print(f"财政部收益率曲线：{await collector.collect_curve()} 个数")
                except Exception as exc:
                    print(f"财政部收益率曲线没取到：{exc}")
        if repair_volume:
            now = utcnow()
            first = store.first_ts()
            n_days = days if days is not None else (
                len(calendar.sessions_between(first.astimezone(calendar.tz).date(), now.astimezone(calendar.tz).date())) if first else 0)
            want_days = due_days(calendar, now, n_days) if n_days else []
            wanted = [s.strip().upper() for s in symbols.split(",") if s.strip()] if symbols else None
            print(f"用 Alpaca SIP 修补美股分钟线：最近 {len(want_days)} 个交易日" + ("（已经修过的也重修）" if force else "（已经修过的跳过）") + "……")
            res = await collector.repair_volume(now, days=want_days, symbols=wanted, force=force)
            print(f"修了 {res.pairs} 个（代码 × 交易日），写入 {res.rows} 行"
                  + (f"；SIP 没有数据的 {len(res.missing)} 个（{'、'.join(sorted({s for s, _ in res.missing}))}）" if res.missing else "")
                  + (f"；取数失败 {len(res.errors)} 处（再运行一次会补）：{res.errors[0]}" if res.errors else ""))
        if night:
            now = utcnow()
            n_days = days if days is not None else len(calendar.sessions_between(FIRST_DAY, now.astimezone(calendar.tz).date()))
            want_days = due_nights(calendar, now, n_days) if n_days else []
            wanted = [s.strip().upper() for s in symbols.split(",") if s.strip()] if symbols else None
            print(f"取美股夜盘的正股成交（另存 night_bars，不动 Hyperliquid 夜盘）：最近 {len(want_days)} 晚"
                  + ("（已经取过的也重取）" if force else "（已经取过的跳过）") + "……")
            res = await collector.collect_night(now, days=want_days, symbols=wanted, force=force)
            print(f"取到 {res.pairs} 个（代码 × 夜），写入 {res.rows} 行"
                  + (f"；一晚都没有成交的 {len(res.missing)} 个（{'、'.join(sorted({s for s, _ in res.missing}))}）" if res.missing else "")
                  + (f"；取数失败 {len(res.errors)} 处（再运行一次会补）：{res.errors[0]}" if res.errors else ""))
        if weekend:
            if not collector.perp_codes():
                print("周末合约：没有要取的（bars.weekend.enabled 关着，或 sources.night.provider 不是 hyperliquid）")
            else:
                print(f"取 {len(collector.perp_codes())} 个周末合约（Hyperliquid）：最近 16 天里休市时段的分钟线……")
                res = await collector.collect_perps(utcnow())
                failed = [s for s, v in res.items() if v < 0]
                print(f"写入 {sum(v for v in res.values() if v > 0)} 行" + (f"；失败：{', '.join(failed)}" if failed else ""))
                print("1 小时线（全部时段，约 208 天，只给研究导出）……")
                res = await collector.collect_hourly(utcnow())
                failed = [s for s, v in res.items() if v < 0]
                print(f"写入 {sum(v for v in res.values() if v > 0)} 行" + (f"；失败：{', '.join(failed)}" if failed else ""))
        if compact:
            if (keep := settings.bars.keep_minute_days) is None:
                print("压缩：bars.keep_minute_days 没设（默认不压缩），什么都不做")
            else:
                moved = store.compact(utcnow() - timedelta(days=keep))
                print(f"压缩：{moved} 行超过 {keep} 天的 1 分钟线压成了 5 分钟线")
        tz = settings.tz
        print(f"分钟线库：{path}")
        listed = list(dict.fromkeys([*targets, *store.symbols()]))
        perps = set(collector.perp_codes())
        for sym in listed:
            cov = store.coverage(sym)
            mark = "" if sym in targets else "（周末合约）" if sym in perps or ":" in sym else "（已不在监控范围）"
            if cov.first is None:
                print(f"  {sym:<12} 还没有数据{mark}")
                continue
            print(f"  {sym:<12} {fmt_local(cov.first, tz, '%m-%d %H:%M')} → {fmt_local(cov.last, tz, '%m-%d %H:%M')}"
                  f"  {cov.rows:>7} 行" + (f"（其中 5 分钟线 {cov.rows_5m}）" if cov.rows_5m else "") + mark)
        if nights := store.night_coverage():
            print("夜盘正股（night_bars，只给 tsen export night；取过的夜 / 其中有成交的）：")
            print("  " + "  ".join(f"{s} {n}/{k}" for s, (n, k) in sorted(nights.items())))
        if not backfill and any(store.last_ts(s) is None for s in targets):
            print("有代码还没有数据：tsen run 运行时会自动补，或者现在运行 tsen bars --backfill")
    finally:
        await prices.aclose()
        if macro is not None:
            await macro.aclose()
        if sip is not None:
            await sip.aclose()
        if night_src is not None:
            await night_src.aclose()
        store.close()


async def cmd_tick(settings: Settings, send: bool) -> None:
    from tickersentinel.app import App
    from tickersentinel.timeutil import fmt_local, utcnow

    async with App(settings, dry_run=not send) as app:
        now = utcnow()
        live = [g.key for g in app.monitor.groups if (seg := g.clock.segment_at(now)) is not None and g.active(seg)]
        if not live:  # 各资产按自己的钟：美股盘前 / 盘中 / 盘后、海外交易所、期货、加密货币
            nxt = app.calendar.next_session(app.calendar.exchange_date(now))
            if nxt.open <= now:
                nxt = app.calendar.next_session(nxt.day + timedelta(days=1))
            print(f"现在没有资产在交易时段内。美股下一次开盘：{fmt_local(nxt.open, settings.tz, '%m-%d %H:%M')}（本地时间）")
            print("想看检测效果可以先用：tsen replay --days 5")
            return
        alerts = await app.monitor.tick(now)
        await app.monitor.drain()
        print(f"本次检测：{len(alerts)} 条异动" + ("" if alerts else "（没有异动就不推送）"))


async def cmd_events(settings: Settings, send: bool) -> None:
    from tickersentinel.app import App

    async with App(settings, dry_run=not send) as app:
        res = await app.events.refresh()
        print(f"事件来源：{'，'.join(f'{k} {v} 条' for k, v in res.per_source.items()) or '无'}"
              + (f"｜失败：{res.errors}" if res.errors else ""))
        msg = await app.digest.build()
        if msg is None:
            print("没有明天的事件，也没有新增 / 改期：今晚不会推送。")
            return
        if not send:
            print("（预览：用的是全新的内存数据库，内容等同于第一次汇总；实际每晚只推送明天的事件和新增 / 改期）")
        await app.notifier.send(msg)
        if send:
            app.digest.mark_sent()


async def cmd_replay(settings: Settings, days: int, symbols: str | None) -> None:
    from tickersentinel.jobs.replay import run_replay
    from tickersentinel.market_calendar import MarketCalendar
    from tickersentinel.sources import build_price_source

    from tickersentinel.sources.base import SourceError

    prices = build_price_source(settings)
    try:
        syms = ([s.strip() if is_pseudo(s.strip()) else s.strip().upper() for s in symbols.split(",") if s.strip()]
                if symbols else None)  # 夜间篮子的伪代码（night:memory:XKRX）区分大小写
        res = await run_replay(settings, MarketCalendar(), prices, days, syms)
        print(res.report(settings))
    except SourceError as exc:
        raise SystemExit(f"回放失败：取不到分钟数据。{exc}") from None
    finally:
        await prices.aclose()


class _MarkCounter:
    """转发到原来的 stdout，顺便数一数打印了几个 mark（tsen check 的 ❌）。"""

    def __init__(self, target, mark: str):
        self.target, self.mark, self.count = target, mark, 0

    def write(self, text: str) -> int:
        self.count += text.count(self.mark)
        return self.target.write(text)

    def __getattr__(self, name):
        return getattr(self.target, name)


async def cmd_check(settings: Settings) -> None:
    """逐项检查；有一项 ❌ 就以退出码 1 结束（cron / 脚本里能看出来），⚠️ 不算失败。"""
    import contextlib

    counter = _MarkCounter(sys.stdout, "❌")
    with contextlib.redirect_stdout(counter):
        await _check(settings)
    if counter.count:
        raise SystemExit(f"tsen check：{counter.count} 项失败（见上面的 ❌）")


async def _check(settings: Settings) -> None:
    """跑结构化体检（checks.run_checks），按原来的样式随出随打（每跑完一组打一组：大模型、事件刷新可能要几分钟，
    中途 Ctrl-C 时已经出来的结果还在屏幕上）；退出码由 cmd_check 数 ❌ 决定。"""
    from tickersentinel import checks as checks_mod
    from tickersentinel.app import App

    basics: list = []
    head_done = False
    streamed = False

    def emit(lines: list[str]) -> None:
        for line in lines:
            print(line, flush=True)

    def on_group(group: str, rows: list) -> None:
        nonlocal head_done, streamed
        streamed = True
        if group == "basics":  # 开头几行要和密钥那一行排在一起：等 secrets 那一组（不联网，紧跟着）
            basics[:] = rows
            return
        if not head_done:
            head_done = True
            emit(_render_head(basics, rows if group == "secrets" else []))
        if group != "secrets":
            emit(_render_body(rows))

    async with App(settings, dry_run=True) as app:
        result = await checks_mod.run_checks(app, on_group=on_group)
    if not head_done:  # 没有回调（只跑了 basics，或替身）：一次打出来
        emit(_render_head(basics, []) if streamed else _render_checks(result))


CHECK_MARKS = {"ok": "✅", "warn": "⚠️", "bad": "❌", "skip": "—"}
# 说明性的几行：不带状态标记，按“标题：内容”打印（数据目录、范围、行情源、大模型路由）；未来 14 天、议息那一行缩进
_PLAIN_CHECKS = {"basics.home", "basics.scope", "basics.sources", "llm.routes"}
_INDENTED_CHECKS = {"events.upcoming", "fed.line"}


def _check_line(c) -> str:
    text = c.title + (f"：{c.detail}" if c.detail else "") + (f"（{c.hint}）" if c.hint else "")
    return f"{CHECK_MARKS.get(c.status, '?')} {text}"


def _render_checks(checks) -> list[str]:
    """把 run_checks 的结果排成 tsen check 的输出：开头几行说明 + 一行密钥，空行，日历提醒（有的话再空一行），其余逐项。"""
    return (_render_head([c for c in checks if c.group == "basics"], [c for c in checks if c.group == "secrets"])
            + _render_body(checks))


def _render_head(basics, secrets) -> list[str]:
    """开头：数据目录、范围这几行说明 + 一行密钥，空行；日历快到期的提醒（有的话再空一行）。"""
    lines: list[str] = []
    head = [c for c in basics if c.id in _PLAIN_CHECKS]
    for c in head:
        lines.append(f"{c.title}：{c.detail}")
    if secrets:
        lines.append("密钥：" + "  ".join(f"{c.title}{'✅' if c.status == 'ok' else CHECK_MARKS.get(c.status, '?')}"
                                          for c in secrets))
    if head or secrets:
        lines.append("")
    cal = [c for c in basics if c.id not in _PLAIN_CHECKS]
    lines += [_check_line(c) for c in cal]
    if cal:
        lines.append("")
    return lines


def _render_body(checks) -> list[str]:
    """basics、secrets 以外的各项（逐项一行；说明性的不带标记；未来 14 天、议息缩进）。"""
    lines: list[str] = []
    for c in checks:
        if c.group in ("basics", "secrets"):
            continue
        if c.id in _PLAIN_CHECKS:
            lines.append(f"{c.title}：{c.detail}")
        elif c.id in _INDENTED_CHECKS:
            body = c.detail.split("\n")
            if c.id == "events.upcoming":  # 原样式：“  未来 14 天：”一行，下面每条缩进两格
                lines.append(f"  {c.title}：\n" + "\n".join(f"  {x}" for x in body))
            else:
                lines += [f"  {x}" for x in body]
        else:
            lines.append(_check_line(c))
    return lines


async def cmd_feishu(settings: Settings, action: str) -> None:
    from tickersentinel.notify.feishu import (
        FeishuNotifier, make_channel, post, send_test_messages, start_long_connection, stop_long_connection,
    )

    sec = settings.secrets
    app_id, app_secret = sec.get("feishu_app_id"), sec.get("feishu_app_secret")
    if not app_id or not app_secret:
        raise SystemExit("请先在 .env 里填写 FEISHU_APP_ID 和 FEISHU_APP_SECRET（飞书开发者后台 → 凭证与基础信息）。")
    if action == "test":
        try:
            notifier = FeishuNotifier(app_id, app_secret, sec.get("feishu_chat_id"), domain=settings.notify.feishu_domain)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        mid = await send_test_messages(notifier, settings.tz)
        print(f"已发送测试消息（message_id={mid}），请在飞书里查看。")
        return

    # setup：建立长连接，等你在飞书里给机器人发消息，打印该会话的 chat_id
    channel = make_channel(app_id, app_secret, settings.notify.feishu_domain)

    async def on_message(m) -> None:
        print(f"\n收到消息：{m.content_text[:60]!r}\n  会话类型：{m.chat_type}\n  chat_id：{m.chat_id}\n"
              f"  发送人 open_id：{m.sender_id}\n把这一行写进 .env：FEISHU_CHAT_ID={m.chat_id}")
        if m.chat_type == "p2p" and m.sender_id:
            _remember_feishu_owner(settings, m.sender_id)
        await channel.send(m.chat_id, post(f"这个会话的 chat_id 是 `{m.chat_id}`，把它填进 .env 的 FEISHU_CHAT_ID 即可。"),
                           {"reply_to": m.message_id})

    channel.on("message", on_message)
    try:
        await start_long_connection(channel)
    except Exception as exc:
        raise SystemExit(f"长连接建立失败：{exc}\n检查 App ID / Secret 是否正确、应用是否已开通机器人能力。") from None
    identity = await channel.resolve_bot_identity()
    print(f"已连接飞书（机器人：{getattr(identity, 'name', None) or '未知'}）。保持这个窗口运行，然后：\n"
          "  1. 在开发者后台「事件与回调」把订阅方式设为“使用长连接接收事件”并保存，添加事件 im.message.receive_v1；\n"
          "  2. 发布版本后，在飞书里找到这个机器人给它发一句话（或把它拉进群并 @ 它）。\n"
          "这里会打印该会话的 chat_id。按 Ctrl+C 退出。")
    try:
        await asyncio.Event().wait()
    finally:
        print("\n正在断开飞书长连接……")
        await stop_long_connection(channel)


def _remember_feishu_owner(settings: Settings, open_id: str) -> None:
    """tsen feishu setup 在单聊里收到你的消息：把发送人记成你的 open_id（已有的不覆盖）。
    之后 calendar-setup / bitable-setup 直接用它共享，不用再从会话记录里猜（读不到成员列表时不再猜，审查 feishu-4）。"""
    from tickersentinel.notify.feishu import OWNER_KEY
    from tickersentinel.storage import Storage

    try:
        storage = Storage(settings.resolve_path(settings.storage.sqlite_path))
        try:
            if not storage.kv_get(OWNER_KEY):
                storage.kv_set(OWNER_KEY, open_id)
                print("  已记下你的 open_id（日历 / 多维表格会共享给它）")
        finally:
            storage.close()
    except Exception as exc:  # noqa: BLE001 - 记不下来不影响查 chat_id
        print(f"  记录 open_id 失败：{exc}")


async def cmd_feishu_sync(settings: Settings, action: str, open_id: str | None = None, *, api=None) -> None:
    """飞书日历 / 多维表格。calendar-setup、bitable-setup：一次性建好并共享给你（可以重复运行，已有的不会重建）；
    sync：立即同步一次。用正式数据库（与 tsen run 共用；SQLite WAL 允许同时打开）。api 只供测试注入。"""
    from tickersentinel.feishu import FeishuError, FeishuSync
    from tickersentinel.storage import Storage

    storage = Storage(settings.resolve_path(settings.storage.sqlite_path))
    try:
        try:
            fs = FeishuSync.from_settings(settings, storage, api=api)
        except (ValueError, RuntimeError) as exc:
            print(exc)
            return
        try:
            await _feishu_sync_action(fs, settings, action, open_id)
        except FeishuError as exc:
            print("\n❌ " + exc.guidance())
    finally:
        storage.close()


async def _feishu_open_id(fs, override: str | None) -> str | None:
    from tickersentinel.feishu import FeishuError

    try:
        oid = await fs.user_open_id(override=override)
    except FeishuError as exc:
        print("⚠️ 找你的 open_id 时出错：" + exc.guidance())
        oid = None
    if oid:
        print(f"你的 open_id：{oid}")
    else:
        print("⚠️ 没找到你的 open_id，日历 / 表格照样会建好，但先只有应用自己能看到。补救：在单聊里给机器人发一句话\n"
              "   （tsen feishu setup 或 tsen run 运行时会记下你）后重新运行，\n"
              "   或者把 tsen feishu setup 打印的“发送人 open_id”用 --open-id ou_xxx 传进来。")
    return oid


async def _feishu_sync_action(fs, settings: Settings, action: str, open_id: str | None) -> None:
    from tickersentinel.feishu import FeishuError

    cfg = settings.notify.feishu_sync
    if action == "calendar-setup":
        oid = await _feishu_open_id(fs, open_id)
        cid, created = await fs.calendar.ensure_calendar(oid)
        print(f"✅ {'已新建' if created else '已有'}飞书日历「{cfg.calendar_name}」（calendar_id：{cid}）"
              + (f"，你是日历成员（{cfg.calendar_role}）" if oid else ""))
        res = await fs.calendar.sync(open_id=oid)
        print(f"   同步事件日历：{res.summary()}")
        if not res.created + res.updated + res.unchanged:
            print("   （数据库里还没有事件：tsen run 启动后会先刷新事件日历，打开 calendar 开关后自动同步过来）")
        print("下一步：\n"
              f"  1. 在飞书「日历」里订阅它：日历列表旁的「+」→「订阅日历」→ 搜索「{cfg.calendar_name}」→ 订阅。\n"
              "     不想订阅：把 settings.yaml 的 notify.feishu_sync.invite_user 改成 true，日程会作为邀请直接出现在你的主日历里（不发通知）。")
        if not cfg.calendar:
            print("  2. 把 settings.yaml 的 notify.feishu_sync.calendar 改成 true：常驻运行时每次刷新事件日历后自动同步。")
    elif action == "bitable-setup":
        oid = await _feishu_open_id(fs, open_id)
        await fs.bitable.ensure(oid)
        print(f"✅ 飞书多维表格「{cfg.bitable_name}」：{fs.bitable.url or '（链接见飞书「云文档 → 与我共享」）'}"
              + ("，你有完整权限" if oid else ""))
        res, _ = await fs.sync_alerts()
        print(f"   写入已有的异动：{res.summary()}")
        print("下一步：\n  1. 在「label 真实原因」「notes 备注」两列写下事后核实的原因；tsen feishu sync（或常驻运行时每小时）"
              "会把它们拉回 alerts 表。")
        if not cfg.bitable:
            print("  2. 把 settings.yaml 的 notify.feishu_sync.bitable 改成 true：常驻运行时每条异动、归因自动写进表格。")
    else:  # sync
        did = False
        if cfg.calendar or fs.calendar.calendar_id:
            did = True
            try:
                res = await fs.sync_calendar()
                print(f"✅ 飞书日历：{res.summary()}")
            except FeishuError as exc:
                print("❌ 飞书日历：" + exc.guidance())
        if cfg.bitable or fs.bitable.ids:
            did = True
            try:
                res, pulled = await fs.sync_alerts(pull_labels=True)
                print(f"✅ 飞书多维表格：{res.summary()}")
                if pulled is not None:
                    print(f"   拉回标注：{pulled.changed} 条有变化（表格共 {pulled.records} 行"
                          + (f"，{pulled.deleted} 行已被你删除，之后不再写入" if pulled.deleted else "") + "）")
            except FeishuError as exc:
                print("❌ 飞书多维表格：" + exc.guidance())
        if not did:
            print("还没有设置飞书日历或多维表格：先运行 tsen feishu calendar-setup / tsen feishu bitable-setup。")


async def cmd_ask(settings: Settings, question: str, keep: bool) -> None:
    """不加 --keep：用内存数据库，不留记录；加 --keep：用正式数据库里一个“终端”会话的记忆，可以连续追问。"""
    import time

    from tickersentinel.app import App
    from tickersentinel.agents.chat import IncomingMessage

    async with App(settings, dry_run=not keep, copy_db=True) as app:  # 预览也读得到正式库里的异动记录
        if not keep:  # 预览用内存数据库：先刷新事件日历，upcoming_events 工具才有数据
            await app.refresh_events()
        print(f"对话模型：{app.llm.describe('chat')}，思考中……")
        t0 = time.monotonic()
        answer = await app.chat.handle(IncomingMessage(text=question, chat_id="terminal"))
        print(f"\n{answer}\n\n（用时 {time.monotonic() - t0:.0f} 秒）")
        r = app.chat.last_result
        if r is not None:
            print("（工具：" + ("、".join(f"{c.name}{'(失败)' if c.is_error else ''}" for c in r.tool_calls) or "无")
                  + f"；调用模型 {r.rounds} 次，{r.provider}）")
