"""体检文案的英文版（web/check_text.py）：扫描源码里每一句会显示在体检里的中文，都要能换成英文；实际出现过的整句各举几个。全部离线。"""

import ast
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

import tickersentinel  # noqa: E402
from tickersentinel import checks  # noqa: E402
from tickersentinel.web import check_text, i18n  # noqa: E402
from tickersentinel.web.check_text import CJK, PHRASES  # noqa: E402

SRC = Path(tickersentinel.__file__).resolve().parent
# 不抛异常、但文字会进体检说明的函数
FUNCTIONS = {"sources/dart.py": {"status", "unavailable_reason"}, "sources/fed_odds.py": {"lag_note", "kalshi_label", "compact_line"},
             "fedwatch.py": {"move_label"}, "llm/client.py": {"describe"}, "jobs/monitor.py": {"calendar_warnings"}}
# 先存进变量 / 列表、之后才拼进异常的：这些名字的赋值，以及往 errors 里加的
VARIABLES = {"DART_DISABLED_HINT", "KEY_ERRORS", "_disabled", "why"}
NOT_SHOWN = ("未知的体检分组",  # 调用方写错代码才会有
             "预览模式不下载代码表", "代码表正在后台下载", "代码表里没有这个代码", "代码表还没下载")  # 只写日志


def _goes_into_errors(n: ast.AST) -> bool:
    if isinstance(n, ast.Assign):
        t = n.targets[0]
        return (getattr(t, "id", None) or getattr(t, "attr", None)) in VARIABLES
    if isinstance(n, ast.Call):
        if isinstance(n.func, ast.Attribute) and n.func.attr in ("append", "setdefault"):
            v = n.func.value
            return (getattr(v, "id", None) or getattr(v, "attr", None)) == "errors"
        return getattr(n.func, "id", "").endswith("Error")  # SourceError(...) 先建好、之后再抛
    return isinstance(n, ast.Raise)


@pytest.fixture(autouse=True)
def english():
    tok = i18n.set_lang("en")
    yield
    i18n.reset_lang(tok)


def _strings(root: ast.AST, skip: set[int]) -> list[str]:
    """root 下面的字符串：f-string 的变量填 7，变量里嵌着的字符串另算一条；跳过文档字符串、日志。"""
    out: list[str] = []

    def walk(n: ast.AST) -> None:
        if id(n) in skip:
            return
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and getattr(n.func.value, "id", "") == "log":
            return
        if isinstance(n, ast.Constant):
            if isinstance(n.value, str):
                out.append(n.value)
        elif isinstance(n, ast.JoinedStr):
            out.append("".join(v.value if isinstance(v, ast.Constant) else "7" for v in n.values))
            for v in n.values:
                if isinstance(v, ast.FormattedValue):
                    walk(v.value)
        else:
            for c in ast.iter_child_nodes(n):
                walk(c)

    walk(root)
    return [s for s in out if CJK.search(s)]


def _sources() -> list[tuple[str, str]]:
    files = [SRC / "checks.py", SRC / "market_calendar.py", SRC / "fedwatch.py", SRC / "jobs/monitor.py",
             *(p for d in ("sources", "llm", "notify") for p in sorted((SRC / d).rglob("*.py")))]
    out = []
    for p in files:
        rel = p.relative_to(SRC).as_posix()
        tree = ast.parse(p.read_text(encoding="utf-8"))
        doc = {id(n.body[0].value) for n in ast.walk(tree)
               if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.body and isinstance(n.body[0], ast.Expr)}
        wanted = FUNCTIONS.get(rel, set())
        if rel == "checks.py":
            roots: list[ast.AST] = [tree]
        else:
            roots = [n for n in ast.walk(tree) if (isinstance(n, ast.FunctionDef) and n.name in wanted)
                     or (rel not in ("jobs/monitor.py", "fedwatch.py") and _goes_into_errors(n))]
        found = {n.name for n in roots if isinstance(n, ast.FunctionDef)}
        assert found == wanted, f"{rel} 里找不到 {wanted - found}：改名了就改 FUNCTIONS"
        out += [(rel, s) for r in roots for s in _strings(r, doc)]
    return out


def test_every_message_in_the_sources_has_english():
    rows = _sources()
    assert len(rows) > 200  # 扫描本身没坏
    rows = [(rel, s) for rel, s in rows if not s.startswith(NOT_SHOWN)]
    left = sorted({f"{rel}: {s!r} → {en!r}" for rel, s in rows if CJK.search(en := check_text.text(s))})
    assert not left, "check_text.PHRASES 里缺：\n" + "\n".join(left)


def test_phrases_are_english_and_keep_slots():
    import re

    slots = re.compile(r"\{(\w+)\}")
    bad = [k for k, v in PHRASES.items() if CJK.search(v) or sorted(slots.findall(k)) != sorted(slots.findall(v))]
    assert not bad, bad


@pytest.mark.parametrize("zh, en", [
    ("America/New_York｜标的：LITE｜主题：光模块（基准 光模块篮子，同业 COHR, AAOI）（tsen scope 看完整范围）",
     "America/New_York | Symbols: LITE | Themes: Optical modules (benchmark Optical modules basket, peers COHR, AAOI) (run tsen scope for the full list)"),
    ("yfinance（兜底 alpaca（缺 key，未启用），日线收盘价用 Alpaca SIP（缺 key，未启用））｜推送渠道：console",
     "yfinance (fallback alpaca (no key, not in use), daily closes from Alpaca SIP (no key, not in use)) | Notifications: console"),
    ("XSHG 交易日历只收录到 2026-12-31（还剩 12 天），之后 300308.SZ、光模块夜间信号（上海 / 深圳篮子） 不再检测："
     "exchange_calendars 出了收录更晚日期的版本后升级（uv pip install -U exchange-calendars）并重启",
     "XSHG trading calendar only runs to 2026-12-31 (12 days left); after that 300308.SZ, Optical modules overnight signal "
     "(Shanghai / Shenzhen basket) will no longer be monitored: upgrade exchange_calendars once a release covers later dates "
     "(uv pip install -U exchange-calendars) and restart"),
    ("最近 4 天 1428 根，最新 673.88（12-18 03:59）", "1428 bars in the last 4 days, latest 673.88 (12-18 03:59)"),
    ("最新收盘 1,691.19（2026-12-18）", "last close 1,691.19 (2026-12-18)"),
    ("48 小时内 89 条（LITE 45、MU 3）｜最新：光模块板块大涨，网络错误？",
     "89 items in the last 48 hours (LITE 45, MU 3) | Latest: 光模块板块大涨，网络错误？"),
    ("机器人「盯盘超时」，发往 oc_1", "bot “盯盘超时”, sending to oc_1"),
    ("机器人「（未返回名称）」", "bot “(no name returned)”"),
    ("目标区间 4.00–4.25%｜期货 4 次会议（yfinance）｜Kalshi 4 次", "Target range 4.00–4.25% | futures: 4 meetings (yfinance) | Kalshi: 4 meetings"),
    ("🏛 议息预期 01-27：加息 25bp 83%（24h -2） · 不变 17%（ZQ 期货，期货还停在 12-09 决议之前）｜Kalshi 加息 >25bp 85%",
     "🏛 Fed odds 01-27: hike 25bp 83% (24h -2) · hold 17% (ZQ futures, futures still reflect prices before the 12-09 decision) "
     "| Kalshi hike >25bp 85%"),
    ("SourceError: 行情主源与兜底都失败：yfinance [yfinance] 分钟线取数失败（3/4 个代码，如 MU）：超时；"
     "alpaca [alpaca] 网络错误：https://x.y/z（ConnectTimeout: x）",
     "SourceError: primary price source and fallback both failed: yfinance [yfinance] fetching minute bars failed (3/4 symbols, e.g. MU): "
     "timed out; alpaca [alpaca] network error: https://x.y/z (ConnectTimeout: x)"),
    ("SourceError: [dart] list.json：key 不能用（010 未登记的 key），已停用",
     "SourceError: [dart] list.json: the key can't be used (010 unregistered key), DART is turned off for this run"),
    ("使用 Alpaca 需要在 .env 中填写 ALPACA_API_KEY_ID 和 ALPACA_API_SECRET_KEY", "Alpaca needs ALPACA_API_KEY_ID and ALPACA_API_SECRET_KEY in .env"),
    ("代码表 3,900 家，2026-12-01 10:00 下载｜首尔代码：000660.KS",
     "company code table: 3,900 companies, downloaded 2026-12-01 10:00 | Seoul symbols: 000660.KS"),
    ("- 12-22 周二 13:00 EST｜[美国 20 年期国债拍卖（续发，130 亿美元）](https://www.treasurydirect.gov/)（预计）\n- 12-18 周五 收盘｜看不懂的标题",
     "- Tue 12-22 13:00 EST | [US 20-year Treasury auction (reopening, $13B)](https://www.treasurydirect.gov/) (est.)\n- Fri 12-18 close | 看不懂的标题"),
])
def test_real_messages(zh, en):
    assert check_text.text(zh) == en


def test_chinese_ui_and_plain_text_untouched():
    assert check_text.text("HTTP 401  for , x") == "HTTP 401  for , x" and check_text.text(None) == ""
    tok = i18n.set_lang("zh")
    try:
        c = checks.Check("a", "prices", "bad", "日线 MU", "无数据").to_dict()
        assert check_text.check(c) == c
    finally:
        i18n.reset_lang(tok)
    assert check_text.check(c) == {**c, "title": "Daily bars MU", "detail": "no data"}
