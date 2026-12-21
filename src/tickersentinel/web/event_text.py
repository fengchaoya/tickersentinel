"""事件标题的界面文案：标题是各事件来源按固定模板生成的中文（sources/events_*.py），入库、飞书日历、事件汇总都用它，
所以不改来源；英文界面在显示时按同样的模板认出来、换成英文，认不出的原样显示。来源的标题模板改了，这里跟着改
（tests/test_web_i18n.py 对每种模板各有一个例子）。"""

from __future__ import annotations

import re
from typing import Callable

from tickersentinel.models import Event
from tickersentinel.web import i18n

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
QUARTERS = {"一": 1, "二": 2, "三": 3, "四": 4}

# 宏观数据的名称（events_macro.BLS_RELEASES / CENSUS_RELEASES，去掉“美国”）
RELEASES = {"CPI": "CPI", "PPI": "PPI", "非农就业与失业率": "Nonfarm payrolls & unemployment",
            "JOLTS 职位空缺": "JOLTS job openings", "就业成本指数": "Employment Cost Index", "零售销售": "Retail sales",
            "耐用品订单": "Durable goods orders", "PCE 物价与个人收支": "PCE prices & personal income"}
GDP_STAGES = {"初值": "advance", "修正值": "second estimate", "终值": "third estimate"}
HOLIDAYS = {"元旦": "New Year's Day", "马丁·路德·金纪念日": "Martin Luther King Jr. Day", "总统日": "Presidents' Day",
            "耶稣受难日": "Good Friday", "阵亡将士纪念日": "Memorial Day", "六月节": "Juneteenth", "独立日": "Independence Day",
            "劳动节": "Labor Day", "感恩节": "Thanksgiving", "圣诞节": "Christmas", "临时休市": "unscheduled closure"}
CHAIR_VERBS = {"讲话": "speaks", "对话": "in conversation", "国会作证": "testifies to Congress", "致辞": "gives remarks",
               "座谈": "on a panel"}
RELATIONSHIPS = {"高管": "officer", "董事": "director", "10% 股东": "10% owner", "内部人": "insider",
                 "持股 10% 以上股东": "10% owner", "上述人员的直系亲属": "immediate family", "其他关联人": "other affiliate"}


PERIODS = {"一季度": "Q1", "二季度": "Q2", "三季度": "Q3", "四季度": "Q4", "第一季度": "Q1", "第二季度": "Q2",
           "第三季度": "Q3", "第四季度": "Q4", "上半年": "H1", "下半年": "H2", "全年": "FY"}


def _period(p: str) -> str:
    """“2026 财年三季度” / “2026 年三季度” / “三季度” → “FY2026 Q3” / “2026 Q3” / “Q3”。"""
    p = re.sub(r"(\d{4}) ?财年", r"FY\1 ", p)
    for zh, en in sorted(PERIODS.items(), key=lambda kv: -len(kv[0])):
        p = p.replace(zh, f" {en} ")
    return " ".join(p.replace("年", " ").split())


def _month(m: str) -> str:
    return MONTHS[int(m) - 1] if m.isdigit() and 1 <= int(m) <= 12 else m


def _num(text: str) -> float | None:
    try:
        return float(text.replace(",", ""))
    except ValueError:
        return None


def _shares(text: str) -> str:
    """“约 1.2 万股” / “3,500 股” → “~12,000 shares” / “3,500 shares”。认不出原样。"""
    m = re.fullmatch(r"(约 )?([\d.,]+) ?(万股|股)", text.strip())
    if not m or (n := _num(m.group(2))) is None:
        return text
    n *= 1e4 if m.group(3) == "万股" else 1
    return f"{'~' if m.group(1) else ''}{n:,.0f} shares"


def _usd(text: str) -> str:
    """“$1,234 万” / “$56.7 万” / “$800” → “$12.3M” / “$567K” / “$800”。"""
    m = re.fullmatch(r"\$([\d.,]+) ?(万|亿)?", text.strip())
    if not m or (n := _num(m.group(1))) is None:
        return text
    n *= {"万": 1e4, "亿": 1e8}.get(m.group(2) or "", 1)
    return f"${n / 1e9:,.2f}B" if n >= 1e9 else f"${n / 1e6:,.1f}M" if n >= 1e6 else f"${n / 1e3:,.0f}K" if n >= 1e4 else f"${n:,.0f}"


def _insider(m: re.Match) -> str:
    name, amended, person, rest = m.group("name"), m.group("amended"), m.group("person"), m.group("rest")
    rel = ""
    if pm := re.match(r"^(.*?)（([^（）]+)）(.*)$", person + rest):
        person, rel, rest = pm.group(1), pm.group(2), pm.group(3)
    value = ""
    if vm := re.search(r"（约 ([^）]+)）", rest):
        value = f" (~{_usd(vm.group(1))})" if vm.group(1).startswith("$") else f" (~{vm.group(1)})"
        rest = rest[:vm.start()] + rest[vm.end():]
    span = ""
    if sm := re.search(r"，(\d{4}-\d{2}-\d{2}.*)$", rest):
        span, rest = f", {sm.group(1)}", rest[:sm.start()]
    rel_en = ", ".join(RELATIONSHIPS.get(x, x) for x in re.split("[兼、]", rel)) if rel else ""
    who = i18n.t(person) if person == "内部人" else person
    return (f"{i18n.t(name)} insider planned sale{' (amended)' if amended else ''}: {who}"
            f"{f' ({rel_en})' if rel_en else ''} {_shares(rest)}{value}{span}")


# 解禁的股数、日期规则（sources/events_lockup.py 的 amount_cn / rule_cn / 各条说明）：按片段换，长的在前
_LOCKUP: list[tuple[re.Pattern, str | Callable[[re.Match], str]]] = [(re.compile(p), f) for p, f in [
    (r"最多约 ([\d,.]+) ?(亿股|万股|股)", lambda m: "up to ~" + _big_shares(m[1], m[2])),
    (r"其余全部锁定股份", "all remaining locked-up shares"),
    (r"股数见招股书", "share count in prospectus"),
    (r"招股书写明的日期", "date stated in the prospectus"),
    (r"与招股书日期后第 (\d+) 天取早", r"or \1 days after the prospectus date, whichever is earlier"),
    (r"与招股书日期后第 (\d+) 天取晚", r"or \1 days after the prospectus date, whichever is later"),
    (r"招股书日期后第 (\d+) 天", r"\1 days after the prospectus date"),
    (r"上市后第 (\d+) 个交易日", r"trading day \1 after listing"),
    (r"上市后第 (\d+) 份季报发布后第 (\d+) 个交易日", r"trading day \2 after quarterly report #\1 since listing"),
    (r"上市后第 (\d+) 份季报发布后第 (\d+) 天", r"\2 days after quarterly report #\1 since listing"),
    (r"截至 (\d{4}-\d\d-\d\d) 的财报发布后第 (\d+) 个交易日", r"trading day \2 after results for the period ended \1"),
    (r"截至 (\d{4}-\d\d-\d\d) 的财报发布后第 (\d+) 天", r"\2 days after results for the period ended \1"),
    (r"要满足招股书里的股价条件", "subject to the price condition in the prospectus"),
    (r"招股书没有列出分批时间，只写了锁定期长度", "the prospectus gives only the length of the lock-up, no release schedule"),
    (r"招股书有分批解禁的表，但一行日期都没认出来；这里只按正文里的锁定期长度推算",
     "the prospectus has a release schedule but none of its dates could be parsed; this date only uses the lock-up length in the text"),
    (r"，并且可能提前解除（例如财报发布后）", "; it may end earlier (e.g. after earnings)"),
    (r"(\d+) 家媒体的标题提到；日期按指数的定期调仓规则推算，以指数公司公告为准",
     r"Reported in headlines from \1 outlets; the date follows the index's regular rebalance rule, check the index provider"),
    (r"没解析出日期：", "Date not parsed: "),
    (r"（可能提前）", " (may be earlier)"), (r"（有条件）", " (conditional)"), (r"（预计）", " (est.)"),
    (r"：", ": "), (r"，", ", "), (r"；", "; "),
]]
INDEXES = {"标普 500": "the S&P 500", "标普中盘 400": "the S&P MidCap 400", "标普小盘 600": "the S&P SmallCap 600",
           "标普 100": "the S&P 100", "道琼斯工业平均": "the Dow Jones Industrial Average", "纳斯达克 100": "the Nasdaq-100",
           "罗素 1000": "the Russell 1000"}


def _big_shares(num: str, unit: str) -> str:
    n = (_num(num) or 0.0) * {"亿股": 1e8, "万股": 1e4}.get(unit, 1)
    return f"{n / 1e9:g}B shares" if n >= 1e9 else f"{n / 1e6:g}M shares" if n >= 1e6 else f"{n:,.0f} shares"


def lockup_en(text: str) -> str:
    for pat, rep in _LOCKUP:
        text = pat.sub(rep, text)
    return text


def lockup_text(text: str) -> str:
    """解禁 / 指数调整详情里的说明文字：中文时原样，英文时按片段换。"""
    return lockup_en(text) if i18n.is_en() else text


def _indexes(text: str) -> str:
    return " and ".join(INDEXES.get(x, x) for x in text.split("、"))


def _plan(m: re.Match) -> str:
    bits = [f"{m['n']} tranches"]
    if m["p"]:
        bits.append(f"{m['p']} awaiting earnings dates")
    if m["u"]:
        bits.append(f"{m['u']} without a parsed date")
    return f"{i18n.t(m['x'])} lock-up schedule: {', '.join(bits)}"


Rule = tuple[re.Pattern, Callable[[re.Match], str]]
RULES: list[Rule] = [(re.compile(p), f) for p, f in [
    (r"^(?P<n>.+?) 财报（(?P<x>.+)）$", lambda m: f"{i18n.t(m['n'])} earnings ({i18n.t(m['x'])})"),
    (r"^(?P<n>.+?) 财报$", lambda m: f"{i18n.t(m['n'])} earnings"),
    (r"^(?P<n>.+?) (?P<p>(?:\d{4} ?(?:财年|年))?\S*?)业绩发布$", lambda m: f"{i18n.t(m['n'])} {(_period(m['p']) + ' ') if m['p'] else ''}results"),
    (r"^(?P<w>已撤回：)?(?P<name>.+?) 内部人拟减持(?P<amended>（修订）)?：(?P<person>[^（）\d约]+?)(?P<rest>（.*|\s*约?\s*[\d,.]+.*|数量不详.*|股数未知.*)$",
     lambda m: ("Withdrawn: " if m["w"] else "") + _insider(m)),
    (r"^美国 GDP（(?P<y>\d{4}) 年(?P<q>[一二三四])季度(?P<s>初值|修正值|终值)）$",
     lambda m: f"US GDP (Q{QUARTERS[m['q']]} {m['y']}, {GDP_STAGES[m['s']]})"),
    (r"^美国 ?(?P<r>.+?)（(?P<m>\d{1,2}) 月）$",
     lambda m: f"US {RELEASES.get(m['r'], i18n.t(m['r']))} ({_month(m['m'])})"),
    (r"^美国 ?(?P<r>.+?)（(?P<y>\d{4}) 年(?P<q>[一二三四])季度）$",
     lambda m: f"US {RELEASES.get(m['r'], i18n.t(m['r']))} (Q{QUARTERS[m['q']]} {m['y']})"),
    (r"^美国 (?P<n>\d+) 年期国债拍卖(?:（(?P<b>.+)）)?$", lambda m: _auction(m)),
    (r"^美联储议息决议 \+ 记者会(?P<sep>（含点阵图与经济预测）)?$",
     lambda m: "FOMC decision + press conference" + (" (with dot plot & projections)" if m["sep"] else "")),
    (r"^美联储会议纪要（(?P<m>\d{1,2}) 月会议）$", lambda m: f"FOMC minutes ({_month(m['m'])} meeting)"),
    (r"^美联储主席 (?P<n>.+?) (?P<v>讲话|对话|国会作证|致辞|座谈)(?P<d>：.*)?$",
     lambda m: f"Fed Chair {m['n']} {CHAIR_VERBS[m['v']]}" + (f": {m['d'][1:]}" if m["d"] else "")),
    (r"^日本央行议息决议（(?P<o>含展望报告；)?时间不固定，约为东京中午）$",
     lambda m: "BOJ policy decision" + (" (with Outlook Report; " if m["o"] else " (") + "time varies, around noon Tokyo)"),
    (r"^美股季度期权到期（四巫日）$", lambda m: "US quarterly options expiration (quad witching)"),
    (r"^美股月度期权到期$", lambda m: "US monthly options expiration"),
    (r"^美股休市（(?P<h>.+)）$", lambda m: f"US market closed ({HOLIDAYS.get(m['h'], m['h'])})"),
    (r"^美股提前收盘（美东 (?P<t>\d{1,2}:\d{2}) 收盘，盘后交易也提前结束）$",
     lambda m: f"US early close ({m['t']} ET; after-hours also ends early)"),
    (r"^(?P<x>.+?) 解禁(?P<c>（有条件）)?：(?P<a>最多约.+|其余全部锁定股份|股数见招股书)$",
     lambda m: f"{i18n.t(m['x'])} lock-up release{' (conditional)' if m['c'] else ''}: {lockup_en(m['a'])}"),
    (r"^(?P<x>.+?) 锁定期到期（(?P<n>\d+) 天）$", lambda m: f"{i18n.t(m['x'])} lock-up expires ({m['n']} days)"),
    (r"^(?P<x>.+?) 解禁安排：共 (?P<n>\d+) 批(?:，(?P<p>\d+) 批要等财报日确定)?(?:，(?P<u>\d+) 批没解析出日期)?$", lambda m: _plan(m)),
    (r"^(?P<x>.+?) 解禁安排：招股书里没有解析出来，请打开原文核对$",
     lambda m: f"{i18n.t(m['x'])} lock-up schedule: could not be parsed, please check the prospectus"),
    (r"^标普指数季度调仓、纳斯达克 100 (?P<k>年度调整|季度调仓)$",
     lambda m: "S&P quarterly rebalance & Nasdaq-100 " + ("annual reconstitution" if m["k"] == "年度调整" else "quarterly rebalance")),
    (r"^罗素指数半年度重组$", lambda m: "Russell semi-annual reconstitution"),
    (r"^MSCI 指数季度调整$", lambda m: "MSCI quarterly index review"),
    (r"^(?P<x>.+?) 纳入(?P<i>.+)$", lambda m: f"{i18n.t(m['x'])} joins {_indexes(m['i'])}"),
    (r"^(?P<x>.+?) 被移出(?P<i>.+)$", lambda m: f"{i18n.t(m['x'])} removed from {_indexes(m['i'])}"),
    (r"^(?P<x>.+?) 从(?P<f>.+?) 调入(?P<i>.+)$", lambda m: f"{i18n.t(m['x'])} moves from {_indexes(m['f'])} to {_indexes(m['i'])}"),
    (r"^韩国 (?P<m>\d{1,2}) 月进出口$", lambda m: f"Korea trade data ({_month(m['m'])})"),
    (r"^韩国 (?P<m>\d{1,2}) 月前 20 天出口（关税厅）$", lambda m: f"Korea exports, first 20 days of {_month(m['m'])} (KCS)"),
]]


def _auction(m: re.Match) -> str:
    bits = []
    for b in (m["b"] or "").split("，"):
        if b == "续发":
            bits.append("reopening")
        elif am := re.fullmatch(r"([\d.]+) 亿美元", b):
            bits.append(f"${float(am.group(1)) / 10:g}B")
    return f"US {m['n']}-year Treasury auction" + (f" ({', '.join(bits)})" if bits else "")


def title_en(title: str) -> str:
    """一条事件标题的英文；认不出的模板原样返回。"""
    for pat, fn in RULES:
        if m := pat.match(title):
            try:
                return fn(m)
            except (KeyError, ValueError, IndexError):
                return title
    return i18n.t(title)


def event_title(e: Event | str) -> str:
    """界面上显示的事件标题：中文时原样；英文时按模板换。"""
    title = e if isinstance(e, str) else (e.title or "")
    return title_en(title) if i18n.is_en() and title else title
