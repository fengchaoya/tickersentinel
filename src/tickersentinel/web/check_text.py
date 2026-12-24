"""体检、“测试连接”结果的界面文案：checks.py 和各数据源的报错都是拼好的中文句子（tsen check、日志、推送提醒共用），所以不改来源；
英文界面在显示时按短语换成英文。句子是一段段拼起来的（异常套异常、一行里列好几个代码），所以不按整句匹配，而是长的短语先换、
一句里能换几处换几处，剩下的单词（主题名、交易所名）查 i18n 词表，最后把全角标点换成半角。认不出的原样留着。

来源里加了新的中文句子，这里跟着加：tests/test_web_check_text.py 会扫描 checks.py 和 sources/ llm/ notify/ 里抛出的每一句，漏翻的会失败。"""

from __future__ import annotations

import re
from typing import Any

from tickersentinel.web import event_text, i18n

CJK = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")
_HAN = re.compile(r"[\u4e00-\u9fff]+")

# {n} 数字，{w} 不含空白和标点的一个词（代码、名称），{x} 一小段（到下一个分隔符为止）。替换后留下的内容还会被后面的短语接着换
_SLOTS = {"n": r"[\d,.]+", "w": r"[^\s，；：、（）｜「」]+", "x": r"[^｜；\n]+?"}

PHRASES: dict[str, str] = {
    # ── checks.py：基本、密钥 ──
    "体检分组 {w}": "Check group {w}",
    "数据目录": "Data folder",
    "（源码检出）": " (source checkout)",
    "（基准 ": " (benchmark ",
    "，同业 ": ", peers ",
    "｜标的：": " | Symbols: ",
    "｜主题：": " | Themes: ",
    "（tsen scope 看完整范围）": " (run tsen scope for the full list)",
    "兜底 {w}": "fallback {w}",
    "兜底 yfinance": "fallback yfinance",
    "（缺 key，未启用）": " (no key, not in use)",
    "日线收盘价用 Alpaca SIP": "daily closes from Alpaca SIP",
    "首尔股票分钟线 Naver": "Seoul minute bars from Naver",
    "行情源": "Price sources",
    "｜推送渠道：": " | Notifications: ",
    "交易日历只收录到 ": "trading calendar only runs to ",
    "只收录到 ": "only runs to ",
    "（还剩 {n} 天）": " ({n} days left)",
    "交易日历{w} 已经到期": "trading calendar ended on {w}",
    "{w} 已经到期": "ended on {w}",
    "交易日历只收录到 {w}～{w2}，查不了 {w3}": "trading calendar only covers {w} to {w2}, so {w3} can't be looked up",
    "请升级 exchange_calendars": "upgrade exchange_calendars",
    "后重启": ", then restart",
    "，之后 {x} 不再检测": "; after that {x} will no longer be monitored",
    "exchange_calendars 出了收录更晚日期的版本后升级": "upgrade exchange_calendars once a release covers later dates",
    "）并重启": ") and restart",
    "交易日历": "Trading calendar",
    # ── 行情 ──
    "日线没有返回任何数据": "no daily bars returned",
    "日线 {w}": "Daily bars {w}",
    "分钟线 {w}": "Minute bars {w}",
    "夜盘 {w}": "Overnight {w}",
    "无数据": "no data",
    "最新收盘 {n}": "last close {n}",
    "最近 4 天 {n} 根": "{n} bars in the last 4 days",
    "最近 4 天 ": "last 4 days: ",
    "{n} 根": "{n} bars",
    "，最新 {n}": ", latest {n}",
    "实时兜底": "live fallback",
    "历史兜底 / 官方收盘": "history fallback / official closes",
    "夜盘行情": "Overnight prices",
    "sources.night.provider 是 none，24x5 的资产只盯到美东 20:00":
        "sources.night.provider is none, so 24x5 assets are only monitored until 20:00 ET",
    "Hyperliquid 上可能没有这只的合约：sources.night.aliases 可以指定合约名":
        "Hyperliquid may not list a contract for this symbol; set the contract name in sources.night.aliases",
    "首尔分钟线（Naver）": "Seoul minute bars (Naver) ",
    "取不到时整段退回 yfinance": "falls back to yfinance when unavailable",
    "首尔盘前盘后": "Seoul extended hours",
    "hours: extended 的资产要 sources.prices.korea: naver 才有数据（yfinance 没有 NXT）":
        "assets with hours: extended need sources.prices.korea: naver (yfinance has no NXT data)",
    # ── 新闻 ──
    "新闻源 {w}": "News source {w}",
    "48 小时内 {n} 条": "{n} items in the last 48 hours",
    "｜最新：": " | Latest: ",
    "没有启用任何新闻源": "No news source is enabled",
    "｜首尔代码：": " | Seoul symbols: ",
    "未配置 OPENDART_API_KEY，{x} 的公告、业绩说明会、内部人交易计划没有收集":
        "OPENDART_API_KEY is not set: filings, earnings calls and insider trading plans for {x} are not collected",
    "opendart.fss.or.kr 免费申请，见 docs/zh/configuration.md「密钥」": "free to apply at opendart.fss.or.kr, see docs/en/configuration.md",
    "sources.filings.dart.enabled 是 false：填了 OPENDART_API_KEY 也不会收集 DART 公告、业绩说明会、内部人交易计划":
        "sources.filings.dart.enabled is false: even with OPENDART_API_KEY set, DART filings, earnings calls and insider trading plans "
        "are not collected",
    "（旧版示例配置里那一行是“TODO 尚未实现”的占位，改成 true）": " (it was a placeholder in older example configs; change it to true)",
    "代码表 ": "company code table: ",
    "还没下载": "not downloaded yet",
    "{n} 家，{x} 下载": "{n} companies, downloaded {x}",
    "日期未知": "on an unknown date",
    "（已过期，会在后台重下）": " (out of date, will be downloaded again in the background)",
    "；正在后台下载": "; downloading in the background",
    "；上次下载失败：": "; last download failed: ",
    "（预览模式不下载；tsen run 会在需要时下载）": " (not downloaded in preview mode; monitoring downloads it when needed)",
    "超出每日调用额度，停到 ": "daily API quota exceeded, paused until ",
    # ── 事件、议息 ──
    "事件日历": "Event calendar",
    "没有启用任何来源": "No source is enabled",
    "事件来源 {w}": "Event source {w}",
    "{n} 条": "{n} items",
    "未配置 BLS_USER_AGENT，CPI / PPI / 非农 / JOLTS 的发布日程没有收集":
        "BLS_USER_AGENT is not set: CPI / PPI / nonfarm payrolls / JOLTS release dates are not collected",
    "BLS 要求请求头带联系邮箱，见 docs/zh/configuration.md「密钥」": "BLS requires a contact email in requests, see docs/en/configuration.md",
    "未来 14 天": "Next 14 days",
    "目标区间 ": "Target range ",
    "期货 {n} 次会议": "futures: {n} meetings",
    "Kalshi {n} 次": "Kalshi: {n} meetings",
    "Kalshi 关闭": "Kalshi off",
    "；取不到：": "; unavailable: ",
    "下一次会议": "Next meeting",
    "议息预期 ": "Fed odds ",
    "加息 ": "hike ",
    "降息 ": "cut ",
    "（ZQ 期货": " (ZQ futures",
    "期货还停在 {w} 决议之前": "futures still reflect prices before the {w} decision",
    # ── 大模型 ──
    "大模型路由": "LLM routing",
    "大模型 {w}": "LLM {w}",
    "未配置（降级模式）": "not configured (running without an LLM)",
    "用到它的任务会换下一个供应商或降级": "tasks that use it move to the next provider or run without an LLM",
    "缺少密钥 {w}": "missing key {w}",
    "，用到它的任务会跳过": "; tasks that use it skip it",
    "档案不对：": "invalid provider settings: ",
    "这个档案没有 api_key_env，填了密钥也用不上": "this provider has no api_key_env, so the key would not be used",
    # ── 推送 ──
    "推送 {w}": "Notifications {w}",
    "拿不到机器人信息": "can't read the bot's info",
    "检查 App ID / Secret，以及是否开通了机器人能力并发布版本":
        "check the App ID / Secret, and that the bot capability is enabled and a version is published",
    "机器人「": "bot “",
    "」，发往 ": "”, sending to ",
    "（未返回名称）": "(no name returned)",
    "用 tsen feishu test 发一条测试消息": "send a test message with tsen feishu test",
    "密钥已配置，但该渠道尚未实现（推送会失败，请改用 feishu 或 console）":
        "keys are set, but this channel is not implemented yet (sending will fail; use feishu or console)",
    "console（打印到终端，并写入 {x}）": "console (printed to the terminal and written to {x})",
    "飞书同步": "Feishu sync",
    "已打开（{x}）": "on ({x})",
    "多维表格": "Bitable",
    "权限与资源用 tsen feishu sync 检查": "check permissions and resources with tsen feishu sync",
    "打开了（{x}），但 .env 缺 FEISHU_APP_ID / FEISHU_APP_SECRET，运行时不会同步":
        "on ({x}), but FEISHU_APP_ID / FEISHU_APP_SECRET are missing from .env, so nothing will be synced",
    "关闭（notify.feishu_sync）": "off (notify.feishu_sync)",
    "飞书机器人": "Feishu bot",
    # ── “测试连接” ──
    "连不上 {w}": "can't connect to {w}",
    "返回的不是 JSON": "did not return JSON",
    "缺 {w} 或 {w2}": "{w} or {w2} is missing",
    "没有填 {w}": "{w} is empty",
    "key 可用：": "the key works: ",
    "{w} 最近 3 天 {n} 条新闻": "{n} news items for {w} in the last 3 days",
    "（没有数据：长假或接口异常）": " (no data: a long holiday or an API problem)",
    "今天（首尔）全市场 {n} 份公告": "{n} filings market-wide today (Seoul)",
    "key 无效或没有权限：核对一遍再试": "the key is invalid or lacks permission: check it and try again",
    "请求太频繁（限流），稍后再试": "too many requests (rate limited), try again later",
    # ── 各处报错共用 ──
    "超时（{n} 秒）": "timed out ({n} s)",
    "超时": "timed out",
    "网络错误": "network error",
    "网络或限流": "network problem or rate limit",
    "取数失败": "fetch failed",
    "下载失败": "download failed",
    "解析失败": "parsing failed",
    "发送失败": "sending failed",
    "调用失败": "call failed",
    "格式不对": "unexpected format",
    "返回格式不对": "unexpected response format",
    "（格式变了？）": " (did the format change?)",
    "文件格式变了？": "did the file format change?",
    "（页面改版？）": " (was the page redesigned?)",
    "，例如 ": ", e.g. ",
    "，如 {w}）": ", e.g. {w})",
    "{n} 个代码": "{n} symbols",
    "全部 {n} 个代码都失败": "all {n} symbols failed",
    "全部代码都失败": "all symbols failed",
    "全部 {n} 个检索均失败": "all {n} searches failed",
    "全部 {n} 个检索都失败": "all {n} searches failed",
    "JSON 结构不符合预期": "unexpected JSON structure",
    "的 JSON 结构不符合预期": " returned an unexpected JSON structure",
    "不是 JSON": " is not JSON",
    "重定向到 ": "redirected to ",
    "，不跟随": ", not followed",
    "{n} 秒内没有返回": "no response within {n} s",
    "（{n} 分钟内不再重试）": " (no retry for {n} minutes)",
    # ── 行情源 ──
    "行情各路都没有取到": "no price source returned data",
    "没有返回任何数据": "no data returned",
    "行情主源 {w} 失败，兜底 {w2} 也没有数据": "primary price source {w} failed and fallback {w2} has no data",
    "行情主源 {w} 没有数据，兜底也失败": "primary price source {w} has no data and the fallback failed",
    "行情主源与兜底都失败": "primary price source and fallback both failed",
    "分钟线取数失败": "fetching minute bars failed",
    "分钟线没有返回任何数据": "no minute bars returned",
    "分钟线请求失败": "minute bar request failed",
    "分钟线格式变了": "minute bar format changed",
    "逐笔分页超过上限": "too many pages of trades",
    "休市或时间范围超出最近 30 天": "market closed, or the range goes back more than 30 days",
    "查拆股失败": "split lookup failed",
    "报价格式不对": "unexpected quote format",
    "不提供日线（Naver 的日线收盘是 20:00 盘后价，不是官方收盘），日线用 yfinance":
        "no daily bars (Naver's daily close is the 20:00 after-hours price, not the official close); use yfinance for daily bars",
    "这段时间首尔不开市": "Seoul is closed in this period",
    "休市，或超出 Naver 保留的约 6 个交易日": "market closed, or older than the roughly 6 trading days Naver keeps",
    "首尔行情没有数据": "no Seoul prices",
    "首尔行情 {w} 与 {w2} 都没取到": "Seoul prices unavailable from both {w} and {w2}",
    "首尔行情 {w} 失败": "Seoul prices from {w} failed",
    "（连不上，暂停取数，{n} 秒后再试）": " (can't connect; paused, retrying in {n} s)",
    "夜盘 K 线全部取数失败": "fetching all overnight bars failed",
    "K 线格式不对": "unexpected bar format",
    "合约列表格式不对": "unexpected contract list format",
    "使用 Alpaca 需要在 .env 中填写 {w} 和 {w2}": "Alpaca needs {w} and {w2} in .env",
    "批量报价失败": "batch quotes failed",
    "{w} 公司资料取不到": "company profile for {w} unavailable",
    "相似股票取不到": "similar stocks unavailable",
    "相似股票 ": "similar stocks ",
    "行业 {w} 的龙头取不到": "top companies of industry {w} unavailable",
    # ── 新闻、公告 ──
    "公司新闻全部 {n} 个代码都失败": "company news failed for all {n} symbols",
    "财报日历全部 {n} 个代码都失败": "earnings calendar failed for all {n} symbols",
    "key 不能用（": "the key can't be used (",
    "），已停用": "), DART is turned off for this run",
    "未登记的 key": "unregistered key",
    "key 已停用": "key disabled",
    "不允许的 IP": "IP not allowed",
    "key 的个人信息保存期已过": "the key's personal-data retention period has expired",
    "缺合约：": "missing contracts: ",
    "{n} 年的日程页没有解析出条目": "no entries found on the {n} schedule page",
    "{w} 没有数据": "{w} has no data",
    "没有数据": "no data",
    "没有返回": "returned nothing",
    "{n} 秒没有返回": "no response within {n} s",
    "失败（{w}: ": "failed ({w}: ",
    "Naver 熔断中，没有试": "Naver is paused after failures, not tried",
    "代码表 zip 里没有 XML": "no XML in the company code zip",
    "代码表不是 zip": "company code table is not a zip",
    "代码表 XML 解析失败": "parsing the company code XML failed",
    "代码表里没有任何上市公司": "no listed companies in the company code table",
    "代码表下载失败": "downloading the company code table failed",
    "代码表格式不对": "unexpected ticker table format",
    "原文 zip 是空的": "the filing zip is empty",
    "原文不是 zip": "the filing is not a zip",
    "没有原文": "no original filing",
    "DART 需要 {w}": "DART needs {w}",
    "超出每日调用额度": "daily API quota exceeded",
    "不是有效的 ": "not a valid ",
    "公司 RSS 解析失败": "parsing the company RSS failed",
    "所有代码的公告目录都获取失败": "filing lists failed for all symbols",
    "所有代码的公告列表都获取失败": "filing lists failed for all symbols",
    "Form 144 XML 不应包含 DOCTYPE/ENTITY": "Form 144 XML must not contain DOCTYPE/ENTITY",
    "根元素不是 ": "the root element is not ",
    "不是 Form 144": "not a Form 144",
    "{w} 没有可用的日期": "{w} has no usable date",
    # ── 事件来源 ──
    "找不到表头（決算発表予定日 / コード）": "table header not found",
    "财报日程接口报错": "earnings calendar API error",
    "财报日程的格式变了": "earnings calendar format changed",
    "财报日程与日历全部获取失败": "fetching all earnings dates failed",
    "xlsx 部件过大": "xlsx part too large",
    "无法识别的单元格引用": "unrecognized cell reference",
    "页面上没有找到 .xlsx 链接": "no .xlsx link found on the page",
    "{n} 个 .xlsx 全部下载或解析失败": "all {n} .xlsx files failed to download or parse",
    "新闻稿列表里一条成分调整都没有": "no index changes in the press release list",
    "{n} 篇新闻稿全部读取失败": "all {n} press releases failed to load",
    "{w} 的招股书读到的不是招股书（维护页？），下次再试": "the page for {w}'s prospectus is not a prospectus (maintenance page?); will retry next time",
    "发布日程推算出重复的 key": "duplicate keys in the release schedule",
    "议息会议页面里没有解析出会议": "no meetings found on the FOMC page",
    "议息会议日程页面没有解析出会议": "no meetings found on the policy meeting schedule page",
    "发布日程 ics 里没有条目": "no entries in the release schedule ics",
    "经济指标日程没有取到": "economic indicator schedule unavailable",
    "（不是列表）": " (not a list)",
    "没有解析出指数调整日期": "no index review dates found",
    "这次一条日程都没有解析出来": "no schedule entries found this time",
    "日程解析失败": "parsing the schedule failed",
    "返回里没有 EFFR": "no EFFR in the response",
    "没有议息会议日期（事件表和美联储日程页都没有）": "no FOMC meeting dates (neither in the event table nor on the Fed page)",
    "没有解析出议息市场": "no Fed markets found",
    "议息概率算不出来": "can't compute Fed odds",
    "议息概率超时": "Fed odds timed out",
    "议息概率": "Fed odds",
    "宏观数据全部取不到": "no macro data available",
    "财政部收益率曲线没有数据": "no Treasury yield curve data",
    # ── 大模型、飞书报错 ──
    "模型拒绝回答": "the model refused to answer",
    "未说明类别": "no category given",
    "未配置密钥": "key not set",
    "返回了空内容": "empty response",
    "，第 {n} 次调用）": ", call {n})",
    "，第 {n} 轮）": ", round {n})",
    "输出在工具调用中被 max_tokens 截断": "output was cut off by max_tokens during a tool call",
    "任务 {w} 没有可用的大模型（检查 llm.tasks.{w2} 与密钥）": "no LLM available for task {w} (check llm.tasks.{w2} and the keys)",
    "工具调用轮数用完仍未作答": "no answer after the maximum number of tool-call rounds",
    "连接 {w} 失败": "connecting to {w} failed",
    "message 不是对象": "message is not an object",
    "服务上没有模型 {w}；可用：": "the server has no model {w}; available: ",
    "未知的推送渠道": "unknown notification channel",
    "{n} 秒内没有连上飞书（后台继续重连）": "could not connect to Feishu within {n} s (still retrying in the background)",
    "{n} 秒内没有连上飞书": "could not connect to Feishu within {n} s",
    "这个进程里已经有一条飞书长连接（SDK 只支持一个进程一条）：先停掉它，或者重启程序":
        "this process already has a Feishu connection (the SDK allows one per process): stop it first, or restart the program",
    "使用飞书推送需要安装 SDK": "Feishu notifications need the SDK",
    "App ID / Secret 不对": "wrong App ID / Secret",
    "使用飞书推送需要在 .env 中填写 {w}、{w2} 和 {w3}": "Feishu notifications need {w}, {w2} and {w3} in .env",
    "（chat_id 可以用 tsen feishu setup 查出来）": " (tsen feishu setup shows the chat_id)",
    "飞书发送失败": "sending to Feishu failed",
    "取 tenant token 失败": "getting the tenant token failed",
    "Telegram 推送尚未实现（按计划放在后面）。目前请把 notify.provider 设为 feishu 或 console。":
        "Telegram notifications are not implemented yet. Set notify.provider to feishu or console for now.",
    "使用 Telegram 推送需要在 .env 中填写 {w} 和 {w2}": "Telegram notifications need {w} and {w2} in .env",
    # ── 篮子名（Universe.label） ──
    "上海 / 深圳": "Shanghai / Shenzhen",
    "夜间信号": " overnight signal",
    "同业篮子": " peer basket",
    "篮子": " basket",
    "（不含 ": " (ex ",
}

# 太短、容易撞上别的内容的：只在前后都不是汉字时才换（i18n 词表里的主题名、交易所名也这样查）
WORDS = {"日线": "Daily bars", "分钟线": "Minute bars", "推送": "Notifications", "日历": "calendar", "档案": "provider", "无": "none",
         "加息": "hike", "降息": "cut", "不变": "hold", "收盘": "close", "盘前": "pre-market", "盘中": "regular hours", "盘后": "after-hours"}

_PUNCT = {"（": " (", "）": ") ", "，": ", ", "；": "; ", "：": ": ", "、": ", ", "｜": " | ", "。": ". ", "～": "–", "？": "? ",
          "「": "“", "」": "”"}


def _compile(zh: str, en: str) -> tuple[re.Pattern, str]:
    parts = re.split(r"\{(\w+)\}", zh)
    pat = "".join(re.escape(p) if i % 2 == 0 else f"(?P<{p}>{_SLOTS[p[0]]})" for i, p in enumerate(parts))
    return re.compile(pat), re.sub(r"\{(\w+)\}", r"\\g<\1>", en)


def _literal_len(zh: str) -> int:
    return len(re.sub(r"\{\w+\}", "", zh))


_RULES = [_compile(zh, en) for zh, en in sorted(PHRASES.items(), key=lambda kv: -_literal_len(kv[0]))]

# 别人写的内容（新闻标题、机器人名字）：原样留着
_KEEP = re.compile(r"(?<=｜最新：).*|(?<=机器人「)(?!（未返回名称）)[^」]*")
# 未来 14 天的日程：一行一条，标题按 event_text 的模板翻
_EVENT = re.compile(r"^- (?P<d>\d\d-\d\d) 周(?P<w>[一二三四五六日])(?: (?P<t>[^｜]*))?｜(?:\[(?P<link>.*)\]\((?P<url>[^()\s]*)\)|(?P<title>.*?))"
                    r"(?P<est>（预计）)?$")


def _event_line(m: re.Match) -> str:
    title = event_text.title_en(m["link"] if m["link"] is not None else m["title"])
    day = i18n.WEEKDAYS["en"]["一二三四五六日".index(m["w"])]
    when = " ".join(x for x in (day, m["d"], WORDS.get(m["t"] or "", m["t"])) if x)
    return f"- {when} | " + (f"[{title}]({m['url']})" if m["link"] is not None else title) + (" (est.)" if m["est"] else "")


def _line(text: str) -> str:
    if m := _EVENT.match(text):
        return _event_line(m)
    kept: list[str] = []

    def keep(m: re.Match) -> str:
        kept.append(m.group(0))
        return f"\x00{len(kept) - 1}\x00"

    s = _KEEP.sub(keep, text)
    for pat, en in _RULES:
        s = pat.sub(en, s)
    s = _HAN.sub(lambda m: WORDS.get(m.group(0)) or i18n.t(m.group(0)), s)
    for zh, en in _PUNCT.items():
        s = s.replace(zh, en)
    s = re.sub(r" +([,;:).?])(?=[\s,;:).]|$)", r"\1", re.sub(r"\( +", "(", s))
    s = re.sub(r" {2,}", " ", s).strip()
    return re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], s)


def text(msg: Any) -> str:
    """一段体检文案：中文界面原样；英文界面先整句查词表，查不到再逐行按短语换。"""
    s = "" if msg is None else str(msg)
    if not i18n.is_en() or not CJK.search(s):
        return s
    whole = i18n.t(s)
    return whole if whole != s else "\n".join(_line(ln) if CJK.search(ln) else ln for ln in s.split("\n"))


def check(d: dict[str, Any]) -> dict[str, Any]:
    """Check.to_dict() → 换好标题、说明、提示的一份。"""
    return {**d, **{k: text(d.get(k)) for k in ("title", "detail", "hint")}}


__all__ = ["check", "text"]
