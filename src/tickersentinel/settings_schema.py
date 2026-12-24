"""设置字段表：settings.yaml 里哪些字段进设置界面、怎么显示、改了怎么生效（热应用 / 要重启）。

纯数据，只 import 标准库：网页（设置页 / 首次向导）直接把它序列化给前端，内核的 `App.apply_settings` 按 `apply_mode`
决定哪些改动原地生效、哪些记成“待重启”。默认值不写在这里，一律取 config.py 的 pydantic 默认。

- key 是 settings.yaml 里的点路径；必须是 Settings 模型里真实存在的路径（tests/test_settings_schema.py 守着）。
- apply：hot = 写完就能在运行中的 tsen run 里生效（App.apply_settings 原地改叶子 / 重装定时任务 / 重建大模型档案）；
  restart = 要重启 tsen run。拿不准的一律 restart。不在表里的路径一律 restart，llm.* 一律 hot（LLMClient.reconfigure）。
- 不放进界面的：storage.*（换库）、web.host / web.enabled（app 的窗口就是网页）、monitor.options（占位）、
  monitor.prepare_minutes_before_open（已废弃）、sources.prices.provider / alpaca_feed、log_level、Telegram（未实现）。
  警报阈值（monitor.price 的四项、assets.yaml）走灵敏度页（/tune），持仓与主题走 ScopeEditor。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

KINDS = ("bool", "int", "float", "str", "text", "time", "choice", "timezone", "list_str", "weekday")
APPLY_MODES = ("hot", "restart")
TIERS = ("common", "advanced")

GROUPS: tuple[tuple[str, str], ...] = (
    ("general", "通用"),
    ("llm", "大模型"),
    ("notify", "推送"),
    ("sources", "数据源"),
    ("schedule", "定时任务"),
    ("monitor", "盯盘"),
    ("advanced", "高级"),
)

# 整块替换的 llm 结构（档案、任务链）：界面有专门的编辑器（settings_store.llm_patch 生成），不是单个字段
LLM_BLOCK_KEYS = ("llm.providers", "llm.tasks")

ALPACA_KEYS = ("ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY")
FEISHU_APP_KEYS = ("FEISHU_APP_ID", "FEISHU_APP_SECRET")

WEEKDAYS: tuple[tuple[str, str], ...] = (
    ("mon", "周一"), ("tue", "周二"), ("wed", "周三"), ("thu", "周四"), ("fri", "周五"), ("sat", "周六"), ("sun", "周日"),
)


@dataclass(frozen=True)
class Field:
    key: str  # settings.yaml 里的点路径，如 "briefs.premarket.time"
    group: str  # GROUPS 之一
    kind: str  # KINDS 之一
    label: str  # 中文（网页层再过 i18n）
    help: str = ""  # 中文说明：做什么、填了 / 不填会怎样
    choices: tuple[tuple[str, str], ...] = ()  # (值, 中文标签)；kind 为 choice / weekday 时用
    apply: str = "restart"  # "hot" | "restart"
    tier: str = "common"  # "common" | "advanced"
    min: float | None = None
    max: float | None = None
    requires: tuple[str, ...] = ()  # 依赖的 .env 键（界面提示“要先填 X”）
    nullable: bool = False  # 可以留空（写 null / 删掉这一项 = 用默认：例如 bars.keep_minute_days 留空 = 不压缩）

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["choices"] = [list(c) for c in self.choices]
        d["requires"] = list(self.requires)
        return d


FIELDS: tuple[Field, ...] = (
    # ───────── 通用 ─────────
    Field("timezone", "general", "timezone", "时区",
          "推送里显示的时间、定时简报和事件汇总都按这个时区（IANA 名称，如 America/Chicago、Asia/Shanghai）。"
          "一般和这台电脑的时区一样。"),
    Field("web.up_color", "general", "choice", "涨跌颜色",
          "red：红涨绿跌（A 股、港股习惯）；green：绿涨红跌（美股习惯）。网页导航栏里也能临时切换。",
          choices=(("red", "红涨绿跌"), ("green", "绿涨红跌")), apply="hot"),
    Field("llm.reader_profile", "general", "text", "读者画像",
          "写进大模型提示词的一段话：你是谁、熟悉什么、喜欢什么样的表达。简报、归因、对话都会参考。", apply="hot"),

    # ───────── 大模型（通用字段；档案和任务链另有专门的编辑器） ─────────
    Field("llm.brief_max_chars", "llm", "int", "简报长度（字）",
          "大模型写简报时的目标字数。越长信息越多，本机模型生成也越慢。", apply="hot", tier="advanced", min=200, max=5000),
    Field("attribution.enabled", "llm", "bool", "异动归因",
          "出现异动先推快讯，再检索新闻、让大模型分析最可能的原因，作为回复挂在快讯下面。关掉只推快讯。", apply="hot"),
    Field("attribution.use_web_search", "llm", "bool", "归因时联网检索",
          "只对 Claude（Anthropic）档案有效：让 Claude 用服务器端检索补充新闻，按次计费。本机模型和 OpenAI 档案不受影响。",
          apply="hot"),
    Field("chat.enabled", "llm", "bool", "对话",
          "在飞书或网页里向助理提问（带只读的查询工具）。关掉后提问不再回答。", apply="hot"),

    # ───────── 推送 ─────────
    Field("notify.provider", "notify", "choice", "推送渠道",
          "console：只在 app 的窗口（网页消息流）里看；feishu：推到飞书，手机上能收、能回复提问（要先配好飞书应用）。",
          choices=(("console", "只在 app 里看"), ("feishu", "飞书"))),
    Field("notify.feishu_domain", "notify", "choice", "飞书版本",
          "feishu：飞书（open.feishu.cn）；lark：国际版 Lark（open.larksuite.com）。",
          choices=(("feishu", "飞书"), ("lark", "Lark（国际版）")), tier="advanced"),
    Field("notify.feishu_sync.calendar", "notify", "bool", "同步飞书日历",
          "把事件日历（财报、宏观日程……）同步成飞书日程。要先建好日历（tsen feishu calendar-setup）。",
          requires=FEISHU_APP_KEYS),
    Field("notify.feishu_sync.bitable", "notify", "bool", "同步飞书多维表格",
          "把每条异动和归因写进飞书多维表格；你在表格里填的标注每小时拉回本机。要先建好表格（tsen feishu bitable-setup）。",
          requires=FEISHU_APP_KEYS),

    # ───────── 数据源 ─────────
    Field("sources.prices.korea", "sources", "choice", "首尔股票行情",
          "yfinance：Yahoo（默认；延迟约 20 分钟、14:59 以后没有、没有 NXT 盘前盘后）。"
          "naver：Naver 证券的非官方接口（实时、含收盘竞价和 NXT 08:00–20:00；robots.txt 不允许抓取，接口随时可能变，"
          "取不到时自动退回 Yahoo）。只影响 .KS / .KQ 代码的分钟线和报价，日线一律 Yahoo。",
          choices=(("yfinance", "Yahoo（默认）"), ("naver", "Naver（实时，非官方接口）"))),
    Field("macro.enabled", "sources", "bool", "宏观快照",
          "利率、原油、黄金、股指、美元等宏观变量的实时快照：异动推送、对话、网页宏观页都用它。"),
    Field("macro.attach_to_alerts", "sources", "bool", "异动推送附宏观快照",
          "在每条异动推送末尾附一段宏观变量的涨跌（并交给归因参考）。", apply="hot"),
    Field("macro.fed_odds.enabled", "sources", "bool", "议息概率",
          "按联邦基金期货算市场隐含的下次议息结果概率（类似 CME FedWatch），附在宏观快照里。"),
    Field("macro.fed_odds.kalshi", "sources", "bool", "Kalshi 议息市场对照",
          "同时取 Kalshi 议息市场的报价作对照（公开行情，不要 key）。", tier="advanced"),
    Field("sources.news.finnhub.enabled", "sources", "bool", "Finnhub 新闻",
          "公司新闻和财报日历。要 FINNHUB_API_KEY，没填时自动跳过。", tier="advanced", requires=("FINNHUB_API_KEY",)),
    Field("sources.news.google_news_rss.enabled", "sources", "bool", "Google 新闻",
          "Google News RSS（不要 key）。", tier="advanced"),
    Field("sources.filings.sec_edgar.enabled", "sources", "bool", "SEC 公告",
          "美股公司在 SEC 的公告（8-K、Form 4……）。需要联系邮箱（SEC_EDGAR_USER_AGENT），否则可能被限流。",
          tier="advanced", requires=("SEC_EDGAR_USER_AGENT",)),
    Field("sources.filings.dart.enabled", "sources", "bool", "韩国 DART 公告",
          "首尔代码（.KS / .KQ）的公告、业绩说明会、内部人交易计划。要 OPENDART_API_KEY，没填时自动跳过。",
          tier="advanced", requires=("OPENDART_API_KEY",)),
    Field("sources.prices.fallback", "sources", "choice", "行情兜底",
          "主源（Yahoo）出错或缺代码时由谁补。alpaca 要 Alpaca 的 key，没填时自动不启用。",
          choices=(("none", "不兜底"), ("yfinance", "Yahoo"), ("alpaca", "Alpaca")), tier="advanced"),
    Field("sources.prices.official_closes", "sources", "bool", "官方收盘价",
          "日线收盘价换成 Alpaca SIP 的官方收盘（Yahoo 的偶尔不准）。要 Alpaca 的 key。",
          tier="advanced", requires=ALPACA_KEYS),

    # ───────── 定时任务（都在运行中重装定时任务，不用重启） ─────────
    Field("briefs.premarket.enabled", "schedule", "bool", "盘前简报",
          "每个交易日开盘前推一份简报：隔夜新闻、公告、今天的事件。", apply="hot"),
    Field("briefs.premarket.time", "schedule", "time", "盘前简报时间",
          "本地时间（上面“时区”那一项），HH:MM。", apply="hot"),
    Field("briefs.close.enabled", "schedule", "bool", "收盘简报",
          "每个交易日收盘后推一份简报：当天的涨跌、异动、新闻。", apply="hot"),
    Field("briefs.close.minutes_after_close", "schedule", "int", "收盘后几分钟发",
          "按交易所的收盘时间算（提前收盘日自动提前）。", apply="hot", min=0, max=240),
    Field("briefs.weekly.enabled", "schedule", "bool", "周报", "每周一份：一周的涨跌、异动、下周的事件。", apply="hot"),
    Field("briefs.weekly.day_of_week", "schedule", "weekday", "周报在周几发", choices=WEEKDAYS, apply="hot"),
    Field("briefs.weekly.time", "schedule", "time", "周报时间", "本地时间，HH:MM。", apply="hot"),
    Field("briefs.weekend.enabled", "schedule", "bool", "周末简报",
          "每个周末（含连着周末的长假）在新一周美股夜盘开盘前推一份：周末合约折算的涨跌、周末新闻、议息概率、本周日程。",
          apply="hot"),
    Field("briefs.weekend.minutes_before_reopen", "schedule", "int", "夜盘重开前几分钟发",
          "美股夜盘在休市最后一天美东 20:00 重开；150 = 美东 17:30（早于 CME 期货和首尔开盘）。",
          apply="hot", min=30, max=1440),
    Field("briefs.weekend.min_days", "schedule", "int", "至少休市几天才发",
          "2 = 只在周末和长假发，单独一天的节假日不发。", apply="hot", tier="advanced", min=1, max=10),
    Field("events.digest.enabled", "schedule", "bool", "每晚事件汇总",
          "每天晚上汇总明天的事件和新增 / 改期的日程；没有内容就不推送。", apply="hot"),
    Field("events.digest.time", "schedule", "time", "事件汇总时间", "本地时间，HH:MM。", apply="hot"),

    # ───────── 盯盘（高级；警报阈值在灵敏度页） ─────────
    Field("monitor.enabled", "monitor", "bool", "异动监控",
          "全天候盯盘、只在急涨急跌时推送。关掉后不再检测异动（简报、事件日历照常）。", tier="advanced"),
    Field("monitor.interval_seconds", "monitor", "int", "检测频率（秒）",
          "每隔多少秒检测一次。越短越及时，行情请求也越多。", tier="advanced", min=10, max=900),
    Field("monitor.merge_minutes", "monitor", "int", "合并推送（分钟）",
          "同一主题几只同方向一起异动时合成一条推送；之后这么多分钟内跟着动的挂在第一条下面。0 = 每只单独推。",
          tier="advanced", min=0, max=60),
    Field("monitor.price.cooldown_minutes", "monitor", "int", "冷却（分钟）",
          "同一标的同方向推过之后，这么久内不再推同一规则（幅度扩大到 2 倍仍会推“扩大”）。", tier="advanced", min=0, max=1440),
    Field("monitor.price.idiosyncratic.enabled", "monitor", "bool", "个股特异异动",
          "剔除板块之后个股自己的异常涨跌也推送（规则 C）。默认关。", tier="advanced"),

    # ───────── 高级 ─────────
    Field("web.port", "advanced", "int", "网页端口",
          "本机网页（也就是 app 的窗口）用的端口。只有和别的程序冲突时才需要改；改了要重启盯盘才生效，app 的窗口在重启后自动切到新端口。",
          tier="advanced", min=1024, max=65535),
    Field("bars.keep_minute_days", "advanced", "int", "1 分钟线保留天数",
          "超过这么多天的 1 分钟线压成 5 分钟线（省约 3/4 空间）。留空 = 不压缩、一直保留"
          "（免费数据源大多只给最近几十天的 1 分钟线，过后补不回来）。", tier="advanced", min=7, max=3650, nullable=True),
    Field("bars.extra_symbols", "advanced", "list_str", "额外存的代码",
          "只存分钟线、不检测不显示的代码（例如研究要用的 QQQ）。", tier="advanced"),
    Field("events.collect_times", "advanced", "list_str", "事件日历刷新时刻",
          "每天几点刷新事件日历（本地时间，HH:MM，可以写多个）。", tier="advanced"),
)

_BY_KEY = {f.key: f for f in FIELDS}


def field(key: str) -> Field | None:
    return _BY_KEY.get(key)


def apply_mode(key: str) -> str:
    """点路径（字段本身、字段下面更深的路径，或 app.changed_settings 的输出）→ "hot" / "restart"。
    llm.* 一律 hot（档案、任务链由 LLMClient.reconfigure 重建）；不在表里的一律 restart。"""
    if key == "llm" or key.startswith("llm."):
        return "hot"
    f = _BY_KEY.get(key)
    if f is None:
        # 字段下面更深的路径（例如列表、字典值的某一项）：取最长的那个前缀字段
        parts = key.split(".")
        for i in range(len(parts) - 1, 0, -1):
            f = _BY_KEY.get(".".join(parts[:i]))
            if f is not None:
                break
    return f.apply if f is not None else "restart"


def hot_keys(changed: list[str]) -> list[str]:
    return [k for k in changed if apply_mode(k) == "hot"]


def restart_keys(changed: list[str]) -> list[str]:
    return [k for k in changed if apply_mode(k) != "hot"]


def groups() -> list[dict[str, str]]:
    return [{"id": g, "label": label} for g, label in GROUPS]


def schema() -> dict[str, Any]:
    """给网页前端的完整字段表（JSON 可序列化）。"""
    return {"groups": groups(), "fields": [f.to_dict() for f in FIELDS], "llm_blocks": list(LLM_BLOCK_KEYS)}
