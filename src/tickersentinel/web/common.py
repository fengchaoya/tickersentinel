"""各页面共用：模板环境、过滤器、页面渲染、运行状态（tsen run 心跳 + 各组现在所处的时段）。

模板里能用的：
- 变量：ctx（WebContext）、settings、u（universe）、token、mode、mode_name、readonly、up_color、nav（当前导航项）、now、
  in_app（在 macOS app 的窗口里打开：in_app(request)；base.html 据此给 <html> 加 data-shell="app"）
- 过滤器：local(ts, fmt)（本地时间；接受 datetime 或 ISO 字符串）、tzabbr、pct(x, digits)（带正负号）、ud(x)（up / down / flat，
  配合 CSS 的 .up / .down 着色，红涨绿跌还是绿涨红跌由 html[data-up] 决定）、md（推送正文 → 安全 HTML）、plain（去掉 Markdown）、
  display(symbol)（代码 + 名称）、label(symbol)（名称）、ago(ts)（“3 分钟前”）、weekday(ts)、evtitle(event)（事件标题，英文界面按模板换）
- 界面文案：`_("中文")` / `_("{n} 条", n=3)`（i18n.py；英文时查词表）、变量 lang（"zh" / "en"）；
  `_h("…<strong>…</strong>…")` 用于带少量 HTML 标签的固定文案（原文和译文都是我们自己写的，不带变量）
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import Request
from markupsafe import Markup
from fastapi.templating import Jinja2Templates

from tickersentinel.timeutil import UTC, fmt_local, tz_abbr, weekday_cn
from tickersentinel.web import i18n
from tickersentinel.web.context import MODE_NAMES, WebContext
from tickersentinel.web.event_text import event_title
from tickersentinel.web.i18n import t, ui_display, ui_label  # noqa: F401 - ui_display / ui_label 供各页面从这里取
from tickersentinel.web.markdown import long_links, md_line, md_to_html, strip_md

HERE = Path(__file__).resolve().parent
TEMPLATES_DIR = HERE / "templates"
STATIC_DIR = HERE / "static"

NAV = [("overview", "总览", "/"), ("alerts", "异动", "/alerts"), ("briefs", "简报", "/briefs"),
       ("calendar", "日历", "/calendar"), ("macro", "宏观", "/macro"), ("holdings", "持仓", "/holdings"),
       ("tune", "灵敏度", "/tune"), ("settings", "设置", "/settings")]
# 设置模式（tsen web --setup / setup_server.py：盯盘没在运行）只有这三页，其余页面重定向到 /setup（web/setup_gate.py）
SETUP_NAV = [("settings", "设置", "/settings"), ("holdings", "持仓", "/holdings"), ("setup", "向导", "/setup")]
DEFAULT_UP_COLOR = "red"  # 配置读不通（settings 为 None）时的涨跌配色，同 config.WebCfg 的默认

# 在 macOS app 的窗口里打开（决策 25）：外壳给 WKWebView 设了 applicationNameForUserAgent = "TickerSentinelApp/<版本>"，
# 或者页面带着 cookie tsen_shell=1（外壳也可以写这个 cookie）。模板里的 in_app、/api/settings 的 in_app 都按它
SHELL_UA_MARK = "TickerSentinelApp/"
SHELL_COOKIE = "tsen_shell"

# 监控分组（jobs/monitor.build_groups 的 key）的中文名（显示时过 t()）
GROUP_NAMES = {"us": "美股", "cme": "期货", "utc": "加密货币", "XKRX": "首尔", "XTKS": "东京", "XHKG": "香港",
               "XTAI": "台湾", "XSHG": "上海 / 深圳"}


def to_dt(ts: Any) -> datetime | None:
    """datetime / ISO 字符串 → 带时区的 datetime（无时区的按 UTC）。"""
    if ts is None or ts == "":
        return None
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts)
        except ValueError:
            return None
    if not isinstance(ts, datetime):
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def fmt_pct(x: Any, digits: int = 1) -> str:
    if x is None:
        return "—"
    try:
        v = float(x)
    except (TypeError, ValueError):
        return "—"
    return f"{v:+.{digits}f}%"


def up_down(x: Any) -> str:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return "flat"
    return "up" if v > 0 else "down" if v < 0 else "flat"


def ago(ts: Any, now: datetime) -> str:
    ts_ = to_dt(ts)
    if ts_ is None:
        return "—"
    s = (now - ts_).total_seconds()
    future = s < 0
    s = abs(s)
    if s < 60:
        return i18n.t("马上") if future else i18n.t("刚刚")
    n, unit = ((int(s // 60), "分钟") if s < 3600 else (int(s // 3600), "小时") if s < 86400 else (int(s // 86400), "天"))
    if i18n.is_en():
        word = {"分钟": "min", "小时": "hr" if n == 1 else "hrs", "天": "day" if n == 1 else "days"}[unit]
        return f"in {n} {word}" if future else f"{n} {word} ago"
    return f"{n} {unit}{'后' if future else '前'}"


def day_head(ts: datetime | None, tz, now: datetime | None = None) -> dict[str, str]:
    """列表页按天分组的小标题：{date: 12-18（不是今年时带年份）, weekday, rel: 今天 / 昨天 / 空, title: 2026-12-18 周五}。"""
    if ts is None:
        return {"date": t("时间未知"), "weekday": "", "rel": "", "title": t("时间未知")}
    day = ts.astimezone(tz).date()
    wd = i18n.weekday(day.weekday()) if i18n.is_en() else weekday_cn(ts, tz)
    rel, same_year = "", False
    if now is not None:
        today = now.astimezone(tz).date()
        same_year = day.year == today.year
        rel = {0: t("今天"), 1: t("昨天")}.get((today - day).days, "")
    return {"date": f"{day:%m-%d}" if same_year else day.isoformat(), "weekday": wd, "rel": rel, "title": f"{day.isoformat()} {wd}"}


def facet(title: str, f: Any, name: str, options: list[tuple[str, str, int]], base: str, *, hints: dict[str, str] | None = None,
          limit: int = 0) -> dict[str, Any] | None:
    """右栏的一组筛选项（templates/partials/facets.html）：options = [(值, 显示, 条数)]；选中的再点一下就是取消。
    f 是页面的 Filters（query(**改哪几项) 给出带着其他筛选的网址）。超过 limit 个的收进“其余”，选中的总在外面。没有可选的时为 None。"""
    cur = getattr(f, name)
    items = [{"text": text, "count": n, "on": value == cur, "hint": (hints or {}).get(value, ""),
              "href": base + f.query(**{name: "" if value == cur else value})} for value, text, n in options]
    if not items:
        return None
    cut = limit if limit and len(items) > limit + 1 else len(items)  # 只多一个时不值得收起来
    shown, more = items[:cut] + [i for i in items[cut:] if i["on"]], [i for i in items[cut:] if not i["on"]]
    return {"title": title, "items": shown, "more": more, "clear": base + f.query(**{name: ""}) if cur else ""}


def static_url(path: str) -> str:
    """静态文件的网址带上版本号（文件修改时间）：改了 css / js 之后浏览器一定取新的。
    不带的话 Safari 会按 Last-Modified 自己判断“还新鲜”、继续用缓存里的旧脚本（2026-11-01：网页提问发不出去就是这个原因）。"""
    path = path.lstrip("/")
    try:
        v = int((STATIC_DIR / path).stat().st_mtime)
    except OSError:
        return f"/static/{path}"
    return f"/static/{path}?v={v}"


def build_templates(ctx: WebContext) -> Jinja2Templates:
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    env = templates.env
    # 时区、universe 每次现取：热更新会换掉 universe；设置模式下配置可能还读不通（settings 为 None，按 UTC 显示）、改了时区之后重读
    tz_of = lambda: ctx.settings.tz if ctx.settings is not None else UTC  # noqa: E731
    u = lambda: ctx.settings.universe if ctx.settings is not None else None  # noqa: E731

    def local(ts: Any, fmt: str = "%m-%d %H:%M") -> str:
        t = to_dt(ts)
        return fmt_local(t, tz_of(), fmt) if t else "—"

    env.filters.update({
        "local": local,
        "tzabbr": lambda ts: tz_abbr(to_dt(ts), tz_of()) if to_dt(ts) else "",
        "weekday": lambda ts: (i18n.weekday(to_dt(ts).astimezone(tz_of()).weekday()) if i18n.is_en()
                               else weekday_cn(to_dt(ts), tz_of())) if to_dt(ts) else "",
        "pct": fmt_pct,
        "ud": up_down,
        "md": md_to_html,
        "md_inline": md_line,
        "long_links": long_links,
        "plain": strip_md,
        "display": lambda s: ui_display(u(), s),
        "label": lambda s: ui_label(u(), s),
        "ago": lambda ts: ago(ts, ctx.clock()),
        "evtitle": event_title,
    })
    env.globals.update({"ctx": ctx, "nav_items": NAV, "group_names": GROUP_NAMES, "static": static_url,
                        "_": t, "_many": i18n.many, "_h": lambda msg: Markup(t(msg)), "wkday": i18n.weekday,
                        "prior_close_label": "较昨收"})  # 宏观快照里“较昨收”不另外标注：和数据里的原文比
    return templates


def in_app(request: Request) -> bool:
    """这个请求是不是从 macOS app 的窗口里来的（User-Agent 带 TickerSentinelApp/，或 cookie tsen_shell=1）。"""
    if SHELL_UA_MARK in request.headers.get("user-agent", ""):
        return True
    return request.cookies.get(SHELL_COOKIE) == "1"


def render(request: Request, name: str, nav: str = "", status_code: int = 200, **data: Any):
    """渲染一个页面（或片段）。页面模板继承 base.html；片段（partials/）不继承。"""
    ctx: WebContext = request.app.state.ctx
    templates: Jinja2Templates = request.app.state.templates
    s = ctx.settings  # 设置模式下配置读不通时为 None：页面照样渲染（修复页），用默认的配色
    base = {
        "settings": s, "u": s.universe if s is not None else None, "token": ctx.token, "mode": ctx.mode,
        "mode_name": t(MODE_NAMES.get(ctx.mode, ctx.mode)), "readonly": ctx.readonly, "lang": i18n.current(),
        "up_color": s.web.up_color if s is not None else DEFAULT_UP_COLOR, "nav": nav, "now": ctx.clock(),
        "in_app": in_app(request), "nav_items": SETUP_NAV if ctx.mode == "setup" else NAV,
        "setup_mode": ctx.mode == "setup", "config_error": ctx.config_error,
    }
    return templates.TemplateResponse(request, name, {**base, **data}, status_code=status_code)


def segments_now(ctx: WebContext, now: datetime | None = None) -> list[dict[str, Any]]:
    """各监控分组现在所处的时段：[{key, name, active, label, until, symbols}]。不依赖 tsen run，按交易日历现算。
    设置模式（没有交易日历）、配置读不通时为空。"""
    if ctx.settings is None or ctx.calendar is None:
        return []
    from tickersentinel.jobs.monitor import build_groups

    now = now or ctx.clock()
    out = []
    for g in build_groups(ctx.settings, ctx.calendar):
        try:
            seg = g.clock.segment_at(now)
        except Exception:  # 交易日历超出范围等
            seg = None
        active = seg is not None and bool(g.active(seg))
        out.append({
            "key": g.key, "name": t(GROUP_NAMES.get(g.key, g.key)), "active": active,
            "label": t(seg.label or "交易中") if active and seg is not None else t("休市"),
            "until": seg.close if active and seg is not None else None,
            "symbols": list(g.active(seg)) if active and seg is not None else list(g.symbols),
        })
    return out
