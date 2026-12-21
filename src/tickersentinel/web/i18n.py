"""网页界面的中英文切换（只管网页上的文字；推送正文、简报、归因、事件标题这些内容是生成时的语言，不翻译）。

- 当前语言放在 contextvar 里，每个请求由 LangMiddleware 定下：?lang= > cookie `tsen_lang` > 浏览器的 Accept-Language > 中文。
  带 ?lang= 的请求顺便写 cookie（分享一个 /?lang=en 的链接就能直接看英文）。导航栏里的“中 / EN”按钮写 cookie 再刷新页面（app.js）。
- 文案以中文原文为键：模板里 `{{ _("总览") }}`、Python 里 `t("总览")`；英文词表在 i18n_en.py。没有收进词表的原样返回，
  所以配置里的名字、数据源给的文字可以照样交给 `_()`：认得的翻，不认得的不动。带变量的用 str.format：`t("{n} 分钟前", n=3)`。
- 前端脚本的文案在 static/js/i18n.en.js（只在英文时加载），用 `tsen.t("中文", {变量})`。
- 词表齐不齐由 tests/test_web_i18n.py 检查：模板、Python、脚本里出现的中文都要有英文；英文页面上除了数据不能再有中文。
"""

from __future__ import annotations

import contextvars
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs

from tickersentinel.config import BASKET_PREFIX, EXCHANGE_NAMES, NIGHT_PREFIX, is_pseudo, split_basket_code
from tickersentinel.web.i18n_en import EN, EN_MANY, EN_ONE

LANGS = ("zh", "en")
DEFAULT = "zh"
COOKIE = "tsen_lang"
COOKIE_MAX_AGE = 400 * 86400  # 浏览器允许的上限（约 400 天）

_lang: contextvars.ContextVar[str] = contextvars.ContextVar("tsen_lang", default=DEFAULT)


def current() -> str:
    return _lang.get()


def is_en() -> bool:
    return _lang.get() == "en"


def set_lang(lang: str) -> contextvars.Token:
    """定下当前语言（测试、命令行渲染用；请求里由中间件负责）。返回的 token 交给 reset_lang 复原。"""
    return _lang.set(lang if lang in LANGS else DEFAULT)


def reset_lang(token: contextvars.Token) -> None:
    _lang.reset(token)


def t(msg: Any, /, **kw: Any) -> str:
    """界面文案：英文时查词表（查不到原样；n = 1 时先查单数的写法），有变量时再 format。msg 不是字符串（None、数字）时原样转成字符串。"""
    if msg is None:
        return ""
    s = str(msg)
    if _lang.get() == "en":
        s = (EN_ONE.get(s) if kw.get("n") == 1 else None) or EN.get(s, s)
    return s.format(**kw) if kw else s


def many(msg: str) -> str:
    """导航、页面和列表的标题：英文有单独的复数写法时用它（“持仓” → Holdings；徽标上的“持仓”是 Holding），没有时同 t()。"""
    return EN_MANY[msg] if _lang.get() == "en" and msg in EN_MANY else t(msg)


def pick(zh: str, en: str) -> str:
    """两种写法差别太大、不值得进词表的（例如带复数、语序全变的），就地给出两份。"""
    return en if _lang.get() == "en" else zh


WEEKDAYS = {"zh": ["周一", "周二", "周三", "周四", "周五", "周六", "周日"],
            "en": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]}


def weekday(i: int) -> str:
    """date.weekday() → “周一” / “Mon”。"""
    return WEEKDAYS["en" if is_en() else "zh"][i % 7]


def ui_label(u: Any, symbol: str) -> str:
    """Universe.label 的界面版：中文时原样；英文时篮子 / 夜间篮子换成英文写法，配置里的中文名过词表（认得的才换）。"""
    if not symbol:
        return ""
    if not is_en():
        return u.label(symbol)
    if symbol.startswith(BASKET_PREFIX):
        key, excluded = split_basket_code(symbol)
        th = u.themes.get(key)
        if th is None:
            return symbol
        return f"{t(th.name)} basket" + (f" (ex {ui_label(u, excluded)})" if excluded else "")
    parts = symbol.split(":")
    if symbol.startswith(NIGHT_PREFIX) and len(parts) == 3:
        th = u.themes.get(parts[1])
        return f"{t(th.name) if th else parts[1]} overnight ({t(EXCHANGE_NAMES.get(parts[2], parts[2]))} basket)"
    return t(u.label(symbol))


def ui_display(u: Any, symbol: str) -> str:
    """Universe.display 的界面版：伪代码换成名称（ui_label），其余照旧。"""
    if not symbol:
        return ""
    return ui_label(u, symbol) if is_pseudo(symbol) else symbol


def move_label(bp: int) -> str:
    """议息决议一档的叫法（fedwatch.move_label 的界面版）：“加息 25bp” / “Hike 25bp”。"""
    from tickersentinel.fedwatch import move_label as zh

    if not is_en():
        return zh(bp)
    return "Hold" if bp == 0 else f"{'Hike' if bp > 0 else 'Cut'} {abs(bp)}bp"


def kalshi_label(bp: int) -> str:
    """Kalshi 的档位（sources.fed_odds.kalshi_label 的界面版）：±50 记的是“>25bp”。"""
    from tickersentinel.fedwatch import STEP_BP
    from tickersentinel.sources.fed_odds import kalshi_label as zh

    if not is_en():
        return zh(bp)
    if abs(bp) > STEP_BP:
        return f"{'Hike' if bp > 0 else 'Cut'} >25bp"
    return move_label(bp)


_TITLE_PREFIXES = ("盘前简报", "收盘简报", "周报")
_WEEKDAY_ZH = {w: i for i, w in enumerate(WEEKDAYS["zh"])}


def brief_title(title: str) -> str:
    """简报的标题（“盘前简报 · 12-11 周四”，agents/brief.py 生成）：英文时换开头的种类和末尾的星期，其余不动。"""
    if not is_en() or not title:
        return title
    for p in _TITLE_PREFIXES:
        i = title.find(p)
        if 0 <= i <= 3:  # 前面可能还有 ☀️ 这类图标
            title = title[:i] + t(p) + title[i + len(p):]
            break
    head, sep, last = title.rpartition(" ")
    if sep and last in _WEEKDAY_ZH:
        title = f"{head} {WEEKDAYS['en'][_WEEKDAY_ZH[last]]}"
    return t(title)


def parse_lang(value: str | None) -> str | None:
    v = (value or "").strip().lower()
    if v.startswith("zh") or v == "cn":
        return "zh"
    if v.startswith("en"):
        return "en"
    return None


def _from_cookie(header: str) -> str | None:
    for part in header.split(";"):
        k, _, v = part.strip().partition("=")
        if k == COOKIE:
            return parse_lang(v)
    return None


def _from_accept(header: str) -> str | None:
    """Accept-Language 里排在最前、我们认得的那一种（按 q 值排序）。"""
    best: tuple[float, int, str] | None = None
    for i, part in enumerate(header.split(",")):
        tag, _, params = part.strip().partition(";")
        lang = parse_lang(tag)
        if lang is None:
            continue
        q = 1.0
        params = params.strip()
        if params.startswith("q="):
            try:
                q = float(params[2:])
            except ValueError:
                q = 0.0
        key = (-q, i, lang)
        if best is None or key < best:
            best = key
    return best[2] if best else None


def resolve(query: str, cookie: str, accept: str) -> tuple[str, bool]:
    """(语言, 要不要写 cookie)。?lang= 优先并写 cookie；其次 cookie、Accept-Language，都没有时中文。"""
    q = parse_qs(query).get("lang")
    if q:
        lang = parse_lang(q[0])
        if lang:
            return lang, True
    return _from_cookie(cookie) or _from_accept(accept) or DEFAULT, False


Scope = dict[str, Any]


class LangMiddleware:
    """纯 ASGI 中间件（不缓冲响应，SSE 照常流式输出）：定下这个请求的语言；?lang= 时在响应里写 cookie。"""

    def __init__(self, app: Callable[[Scope, Callable, Callable], Awaitable[None]]):
        self.app = app

    async def __call__(self, scope: Scope, receive: Callable, send: Callable) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        query = scope.get("query_string", b"").decode("latin-1")
        lang, set_cookie = resolve(query, headers.get("cookie", ""), headers.get("accept-language", ""))
        token = _lang.set(lang)

        async def send_with_cookie(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                cookie = f"{COOKIE}={lang}; Path=/; Max-Age={COOKIE_MAX_AGE}; SameSite=Lax".encode("latin-1")
                message = {**message, "headers": [*message.get("headers", []), (b"set-cookie", cookie)]}
            await send(message)

        try:
            await self.app(scope, receive, send_with_cookie if set_cookie else send)
        finally:
            _lang.reset(token)
