"""网页底座：只限本机的安全检查、推送正文的 Markdown、推送记录、心跳与运行状态、页面骨架。全部离线。"""

import json
import os
import re
import sys
from datetime import timedelta
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

import tickersentinel.web as web_pkg  # noqa: E402
from tickersentinel.config import WebCfg  # noqa: E402
from tickersentinel.models import Message  # noqa: E402
from tickersentinel.notify.console import ConsoleNotifier  # noqa: E402
from tickersentinel.notify.recording import RecordingNotifier  # noqa: E402
from tickersentinel.storage import Storage  # noqa: E402
from tickersentinel.web.common import NAV  # noqa: E402
from tickersentinel.web.context import HEARTBEAT_KEY  # noqa: E402
from tickersentinel.web.markdown import md_to_html, strip_md  # noqa: E402
from tickersentinel.web.security import host_of  # noqa: E402

from conftest import utc  # noqa: E402
from web_support import client, make_ctx, write_headers  # noqa: E402

NOW = utc(2026, 10, 9, 15, 0)


# ───────── 安全 ─────────


def test_host_of():
    assert host_of("127.0.0.1:8765") == "127.0.0.1"
    assert host_of("localhost") == "localhost"
    assert host_of("[::1]:8765") == "::1"
    assert host_of("http://localhost:8765") == "localhost"
    assert host_of("evil.example:8765") == "evil.example"


async def test_rejects_foreign_host_and_unauthenticated_writes(settings):
    ctx = make_ctx(settings, now=NOW)
    async with client(ctx) as c:
        assert (await c.get("/api/ping")).json() == {"app": "tickersentinel", "mode": "standalone"}
        # DNS 重绑定：Host 是别的域名
        r = await c.get("/api/ping", headers={"Host": "evil.example:8765"})
        assert r.status_code == 400
        # 写请求没带 token / token 不对 / 来自别的网站
        assert (await c.post("/api/ping")).status_code == 403
        assert (await c.post("/api/ping", headers={"X-Tsen-Token": "wrong"})).status_code == 403
        r = await c.post("/api/ping", headers={"X-Tsen-Token": ctx.token, "Origin": "https://evil.example"})
        assert r.status_code == 403
        # 带对了 token：通过安全检查（这个地址本来就不收 POST → 405）
        assert (await c.post("/api/ping", headers=write_headers(ctx))).status_code == 405
    async with client(ctx, base_url="http://localhost:8765") as c:
        assert (await c.get("/api/ping")).status_code == 200


async def test_every_response_forbids_framing(settings):
    """防点击劫持：页面、接口、静态文件、被拒的请求都带 X-Frame-Options: DENY 和 CSP frame-ancestors 'none'。"""
    ctx = make_ctx(settings, now=NOW)
    async with client(ctx) as c:
        for r in [await c.get("/"), await c.get("/settings"), await c.get("/api/ping"), await c.get("/api/status"),
                  await c.post("/api/ping"), await c.get("/api/ping", headers={"Host": "evil.example"})]:
            assert r.headers.get("x-frame-options") == "DENY", r.url
            assert r.headers.get("content-security-policy") == "frame-ancestors 'none'", r.url
            assert len(r.headers.get_list("x-frame-options")) == 1


def test_web_host_must_be_loopback():
    assert WebCfg(host="localhost").host == "localhost"
    with pytest.raises(ValueError, match="只能是本机地址"):
        WebCfg(host="0.0.0.0")


# ───────── Markdown ─────────


def test_markdown_escapes_and_converts():
    out = str(md_to_html("**MU 急跌**\n- 现价 <b>97</b>\n  - 子项\n- [新闻](https://x.example/a?b=1&c=2)\n\n第二段"))
    assert "<strong>MU 急跌</strong>" in out
    assert "&lt;b&gt;97&lt;/b&gt;" in out and "<b>" not in out
    assert '<li class="sub">子项</li>' in out
    assert '<a href="https://x.example/a?b=1&amp;c=2" target="_blank" rel="noopener noreferrer">新闻</a>' in out
    assert out.endswith("<p>第二段</p>")


def test_markdown_rejects_script_and_js_links():
    out = str(md_to_html('<script>alert(1)</script> [点我](javascript:alert(1)) [x](https://a.example/" onclick="y)'))
    assert "<script>" not in out and "&lt;script&gt;" in out
    assert "javascript:" in out and 'href="javascript' not in out
    assert 'onclick="' not in out
    assert strip_md("**粗** [链接](https://a.example)\n- 项") == "粗 链接\n项"


# ───────── 推送记录 ─────────


class Boom(ConsoleNotifier):
    async def send(self, msg):
        raise RuntimeError("网络断了")


async def test_recording_notifier_records_success_and_failure():
    st = Storage(":memory:")
    ok = RecordingNotifier(ConsoleNotifier(None, echo=False), st)
    mid = await ok.send(Message(title="🔻 MU 急跌", body="- 现价 97", kind="alert", alert_ids=(3, 4)))
    assert mid and ok.name == "console" and ok.sent  # 内层渠道的属性照样能读
    bad = RecordingNotifier(Boom(None, echo=False), st)
    with pytest.raises(RuntimeError):
        await bad.send(Message(title="归因", body="x", kind="attribution", reply_to=mid))
    rows = st.recent_messages(10)
    assert [r["kind"] for r in rows] == ["attribution", "alert"]
    assert rows[1]["alert_ids"] == "3,4" and rows[1]["ok"] == 1 and rows[1]["message_id"] == mid
    assert rows[0]["ok"] == 0 and "网络断了" in rows[0]["error"] and rows[0]["reply_to"] == mid
    assert [r["id"] for r in st.messages_after(rows[1]["id"])] == [rows[0]["id"]]
    assert st.last_message_id() == rows[0]["id"]
    assert [r["id"] for r in st.recent_messages(10, before_id=rows[0]["id"])] == [rows[1]["id"]]


def test_messages_table_added_to_old_database(tmp_path):
    import sqlite3

    path = tmp_path / "old.sqlite3"
    sqlite3.connect(path).execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)").connection.commit()
    st = Storage.in_memory_copy(path)
    st.record_message(Message(title="t", body="b"), channel="console", message_id="console-1")
    assert st.last_message_id() == 1


# ───────── 心跳与运行状态 ─────────


async def test_runtime_status_from_heartbeat(settings, tmp_path):
    st = Storage(":memory:")
    ctx = make_ctx(settings, storage=st, now=NOW)
    assert ctx.runtime()["running"] is False
    async with client(ctx) as c:
        assert "未运行" in (await c.get("/partials/status-dot")).text
    hb = {"at": (NOW - timedelta(seconds=50)).isoformat(), "last_tick_at": (NOW - timedelta(seconds=50)).isoformat(),
          "last_tick_ok": True}
    st.kv_set(HEARTBEAT_KEY, json.dumps(hb))
    assert ctx.runtime()["running"] is True
    async with client(ctx) as c:
        dot = (await c.get("/partials/status-dot")).text
        assert "运行中" in dot and "dot-ok" in dot and "st-s" not in dot  # 正常时窄屏只有圆点
        data = (await c.get("/api/status")).json()
        assert data["running"] is True and {s["key"] for s in data["segments"]} >= {"us"}
        # macOS app 的外壳靠这几项认出端口上的网页是不是这个数据文件夹、这个进程的，后台服务是不是旧版本
        from tickersentinel import __version__, paths
        from tickersentinel.web.factory import EXECUTABLE_ID, executable_id

        assert data["pid"] == os.getpid() and data["home"] == str(paths.HOME) and data["version"] == __version__
        assert data["executable"] == EXECUTABLE_ID == executable_id(sys.executable)
        exe = os.stat(os.path.realpath(sys.executable))
        assert EXECUTABLE_ID == f"{exe.st_dev}:{exe.st_ino}"
        assert executable_id(str(tmp_path / "no-such-python")) is None
    hb["at"] = (NOW - timedelta(minutes=10)).isoformat()  # 心跳停了
    st.kv_set(HEARTBEAT_KEY, json.dumps(hb))
    async with client(ctx) as c:
        dot = (await c.get("/partials/status-dot")).text
        assert "tsen run 未运行" in dot and '<span class="st-s">没运行</span>' in dot  # 窄屏显示短的
        assert 'role="img"' in dot and 'aria-label="tsen run 未运行：' in dot
    st.kv_set(HEARTBEAT_KEY, "{bad json")
    assert ctx.heartbeat() is None


async def test_heartbeat_written_by_app(settings, tmp_path):
    from tickersentinel.app import App

    app = App(settings)
    try:
        app.last_tick_at, app.last_tick_ok = utc(2026, 10, 9, 14, 59), True
        app.write_heartbeat()
        hb = json.loads(app.storage.kv_get(HEARTBEAT_KEY))
        assert hb["last_tick_ok"] is True and hb["channel"] == "console" and hb["pid"] > 0
        assert app.web_context().storage is app.storage and app.web_context().mode == "embedded"
    finally:
        await app.aclose()


def test_job_labels():
    from tickersentinel.app import job_label

    assert job_label("brief:premarket:2026-10-30") == "盘前简报"
    assert job_label("events:refresh:06:40") == "刷新事件日历"
    assert job_label("monitor:tick") is None and job_label("catch_up") is None


# ───────── 页面骨架 ─────────


async def test_pages_render_with_nav_token_and_static(settings):
    ctx = make_ctx(settings, now=NOW, mode="preview")
    async with client(ctx) as c:
        for path, title in (("/", "总览"), ("/alerts", "异动"), ("/briefs", "简报"), ("/calendar", "日历")):
            r = await c.get(path)
            assert r.status_code == 200, path
            assert f'content="{ctx.token}"' in r.text and title in r.text
            assert "预览模式" in r.text  # 预览模式的提示条
        missing = await c.get("/no-such-page")
        assert missing.status_code == 404 and "页面不存在" in missing.text
        assert (await c.get("/api/nope")).status_code == 404
        for path in ("/static/css/app.css", "/static/js/app.js", "/static/css/briefs.css", "/static/js/briefs.js", "/static/vendor/htmx.min.js",
                     "/static/vendor/lightweight-charts.standalone.production.js", "/static/manifest.webmanifest"):
            assert (await c.get(path)).status_code == 200, path


def sidebar(html: str) -> str:
    return html[html.index('<header class="side">'):html.index("</header>")]


async def test_sidebar_lists_every_page(settings):
    """左侧栏：八页都有图标和名称（收成图标条时靠 title / aria-label），当前页标出来，底部是运行状态和三个小按钮。"""
    async with client(make_ctx(settings, now=NOW)) as c:
        for path, name in (("/", "总览"), ("/alerts", "异动"), ("/calendar", "日历"), ("/tune", "灵敏度")):
            side = sidebar((await c.get(path)).text)
            links = re.findall(r'<a title="([^"]+)" aria-label="([^"]+)" href="([^"]+)" class="(tab[^"]*)"[^>]*>'
                               r'<svg class="ic"[^>]*><path d="([^"]+)"/></svg>([^<]+)</a>', side)
            assert [(x[0], x[2]) for x in links] == [(n, h) for _, n, h in NAV]
            assert all(x[0] == x[1] == x[5] for x in links) and len({x[4] for x in links}) == len(NAV)  # 图标各不相同
            assert [x[0] for x in links if x[3] == "tab active"] == [name] and side.count('aria-current="page"') == 1
            assert side.count('class="tab-gap"') == 1
            assert 'id="status-dot" hx-get="/partials/status-dot"' in side
            assert re.findall(r'data-action="([\w-]+)"', side) == ["shell-menu", "toggle-up", "toggle-theme", "toggle-lang"]
        en = sidebar((await c.get("/", headers={"Cookie": "tsen_lang=en"})).text)
        assert ">Alerts</a>" in en and ">Holdings</a>" in en and 'aria-label="Holdings"' in en
        assert re.search(r'data-action="shell-menu" aria-haspopup="menu" title="([^"]+)" aria-label="\1"', en)
        missing = sidebar((await c.get("/no-such-page")).text)
        assert "aria-current" not in missing and 'href="/alerts"' in missing  # 404 页也能导航


def test_titlebar_only_in_the_app_window():
    """app 的窗口没有标题栏（外壳写 html[data-chrome=inline]）：侧栏让出红黄绿按钮、“⋯”才显示、空白处才能拖窗口；普通浏览器里都没有。"""
    static = Path(web_pkg.__file__).parent / "static"
    css, js = (static / "css/app.css").read_text(), (static / "js/app.js").read_text()
    assert re.search(r"^\.icon-btn\.shell-menu \{ display: none;", css, re.M)
    assert 'html[data-chrome="inline"] .icon-btn.shell-menu { display: inline-flex; }' in css
    assert "--titlebar-h: 0px; --titlebar-w: 0px;" in css and "calc(var(--titlebar-h) + 16px)" in css
    assert 'if (html.dataset.chrome !== "inline" || !native.available' in js
    core = Path(__file__).parents[1] / "packaging/macos/Sources/TickerSentinelCore/SetupMode.swift"
    for action in re.findall(r'native\.call\("(\w+)"', js):  # 网页请外壳做的事，Swift 侧都要认得
        assert f"case {action}\n" in core.read_text() or f"case {action}," in core.read_text(), action


async def test_embedded_start_reports_why_not(settings, monkeypatch):
    import socket

    from tickersentinel.web import server

    ctx = make_ctx(settings, now=NOW, mode="embedded")
    settings.web.enabled = False
    assert "关闭" in await server.start_embedded(ctx)
    settings.web.enabled = True
    with socket.socket() as s:  # 占住一个端口
        s.bind(("127.0.0.1", 0))
        s.listen()
        settings.web.port = s.getsockname()[1]
        assert "被占用" in await server.start_embedded(ctx)


def test_probe_ignores_proxy_env(monkeypatch):
    """webcore-4：探测“端口上是不是自己的网页”不走 http_proxy（没配 no_proxy 时回环地址也会交给代理，代理没开就误判成被占用）。"""
    import http.server
    import socket
    import threading

    from tickersentinel.web import server
    from tickersentinel.web.factory import APP_ID

    class Ping(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"app": APP_ID, "mode": "embedded"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    with socket.socket() as s:  # 一个没人监听的端口当“代理”：请求交给它就连不上
        s.bind(("127.0.0.1", 0))
        dead = s.getsockname()[1]
    for var in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{dead}")
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{dead}")
    httpd = http.server.HTTPServer(("127.0.0.1", 0), Ping)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        assert server.probe("127.0.0.1", httpd.server_address[1]) == {"app": APP_ID, "mode": "embedded"}
    finally:
        httpd.shutdown()
        httpd.server_close()


async def test_embedded_server_starts_and_stops(settings):
    import socket

    import httpx

    from tickersentinel.web import server

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    settings.web.port = port
    handle = await server.start_embedded(make_ctx(settings, now=NOW, mode="embedded"))
    assert not isinstance(handle, str), handle
    try:
        async with httpx.AsyncClient() as c:
            r = await c.get(handle.url + "/api/ping")
            assert r.json()["mode"] == "embedded"
    finally:
        await handle.stop()
    assert handle.task.done()


# ───────── 前端：对比度、时钟、运行状态（没有浏览器测试：CSS 按变量算，JS 只核对关键写法） ─────────


def _static(rel: str) -> str:
    from pathlib import Path

    import tickersentinel.web as web

    return (Path(web.__file__).parent / "static" / rel).read_text(encoding="utf-8")


def _css_blocks(css: str) -> dict[str, dict[str, str]]:
    """app.css 里三处主题变量：浅色（:root）、跟随系统的深色、手动深色。"""
    def grab(start: str) -> dict[str, str]:
        body = css[css.index(start):]
        body = body[body.index("{") + 1:]
        if start.startswith("@media"):
            body = body[body.index("{") + 1:]
        return dict(re.findall(r"(--[\w-]+):\s*([^;]+);", body[:body.index("}")]))

    return {"light": grab(":root {"), "auto-dark": grab("@media (prefers-color-scheme: dark)"), "dark": grab(':root[data-theme="dark"] {')}


def _rgb(v: str) -> tuple[tuple[float, ...], float]:
    v = v.strip()
    if v.startswith("#"):
        h = v[1:]
        return tuple(float(int(h[i:i + 2], 16)) for i in (0, 2, 4)), 1.0
    m = re.fullmatch(r"rgba\((\d+),\s*(\d+),\s*(\d+),\s*([\d.]+)\)", v)
    assert m, v
    return (float(m[1]), float(m[2]), float(m[3])), float(m[4])


def _contrast(fg: str, bg: str, base: str) -> float:
    """WCAG 2.x 对比度；半透明的底色按 alpha 混到 base 上。"""
    def solid(v):
        c, a = _rgb(v)
        if a >= 1:
            return c
        b, _ = _rgb(base)
        return tuple(a * x + (1 - a) * y for x, y in zip(c, b))

    def lum(c):
        c = [x / 255 for x in c]
        c = [x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]

    hi, lo = sorted([lum(solid(fg)), lum(solid(bg))], reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_small_text_colors_meet_wcag_aa():
    """frontother-6：主按钮的字、琥珀色警示条、涨跌数字对它们的底色都 ≥ 4.5:1（浅色、跟随系统的深色、手动深色三套）。"""
    css = _static("css/app.css")
    blocks = _css_blocks(css)
    for theme, v in blocks.items():
        for fg, bg, base in [("--on-accent", "--accent", "--panel"),
                             ("--amber-text", "--amber-soft", "--panel"), ("--amber-text", "--amber-soft", "--bg"),
                             ("--green", "--panel", "--panel"), ("--green", "--panel-2", "--panel"),
                             ("--red", "--panel", "--panel"), ("--red", "--panel-2", "--panel")]:
            ratio = _contrast(v[fg], v[bg], v[base])
            assert ratio >= 4.5, (theme, fg, bg, round(ratio, 2))
    assert blocks["auto-dark"] == blocks["dark"]  # 两套深色一致
    # 用到这些变量的地方：不再写死白字、警示文字不再直接用 --amber
    assert ".btn-primary { background: var(--accent); border-color: var(--accent); color: var(--on-accent); }" in css
    assert ".banner-warn { background: var(--amber-soft); color: var(--amber-text);" in css
    assert ".ov-unread.alert { color: var(--on-accent);" in _static("css/overview.css")
    cal = _static("css/calendar.css")
    assert ".cal-alert { background: var(--amber-soft); color: var(--amber-text);" in cal
    assert "color: #fff" not in cal


def test_overview_clock_recomputes_tz_abbr_each_tick():
    """frontother-5：时钟的时区缩写每次按当前时刻用 Intl 重算（跨过夏令时切换后 CDT → CST），取不到大写缩写时才沿用服务器给的。"""
    js = _static("js/overview.js")
    clock = js[js.index("// ── 时钟"):js.index("// ── 选项卡")]
    assert 'timeZoneName: "short"' in clock
    tick = clock[clock.index("var tick = function"):]
    assert "abbrNow(now)" in tick and '(tzAbbr ? " " + tzAbbr' not in tick


def test_selected_holding_row_keeps_contrast():
    """总览选中那一行的底色用 --panel-2：涨跌数字对它 ≥ 4.5:1（上一条测试量过 --red / --green 对 --panel-2），更深的底色达不到。"""
    css = _static("css/overview.css")
    assert re.search(r"\.ov-row\.on \{ background: var\(--panel-2\);", css)
    for theme, v in _css_blocks(_static("css/app.css")).items():
        assert _contrast(v["--text-2"], v["--panel-2"], v["--panel"]) >= 4.5, theme  # 选中行的名称、盘后


def test_overview_reason_block_is_not_rebuilt_every_minute():
    """盘中窗口每分钟往前滚，异动的 x、price 跟着变：比“变了没有”的 key 里不能有它们，否则选中的文字、焦点每分钟都丢。"""
    js = _static("js/overview.js")
    key = js[js.index("JSON.stringify([d.symbol, a && a.id"):js.index("if (key === last")]
    assert "lead.summary" in key and "lead.state" in key and "x.time" in key
    assert not re.search(r"lead\.(x|price)\b|x\.(x|price)\b|stringify\(\[d,", key)


def test_asking_from_the_title_bar_leaves_the_draft_alone():
    """标题行的提问不动抽屉里没发出去的草稿，也不带“问一下”引用的那条；答完只在焦点还在对话框时才拿焦点。"""
    js = _static("js/overview.js")
    body = js[js.index("send = function (text, ref) {"):js.index("var wait = bubble(")]
    assert 'chatInput.value = ""' not in body and "askRef = null" not in body and "setAskRef(null)" not in body
    done = js[js.index("clearInterval(timer);"):]
    done = done[:done.index("});")]
    assert re.search(r"if \(.*chatForm\.contains\(at\)\) chatInput\.focus\(", done)


def test_status_dot_has_words_on_narrow_screens():
    """窄屏（图标条、顶部横条）放不下整句：隐藏整句时要显示短的那一份，不能只剩一个颜色不同的圆点。"""
    css = _static("css/app.css")
    narrow = css[css.index("@media (max-width: 1080px)"):css.index("@media (max-width: 640px)")]
    assert ".status-pill .st { display: none; }" in narrow and ".status-pill .st-s { display: block; }" in narrow
    assert "@media (max-height: 560px)" in css  # 矮窗口侧栏收紧


def test_status_dot_shows_server_down():
    """frontother-7：运行状态小标的轮询连不上 / 5xx 时换成红点“网页服务连不上”（用 DOM 接口写），提示不每 30 秒弹一次。"""
    js = _static("js/app.js")
    assert 'closest("#status-dot")' in js
    mark = js[js.index("function markStatusDown"):js.index('document.addEventListener("htmx:afterRequest"')]
    assert '"st-s"' in mark and '"aria-label"' in mark  # 窄屏也有字
    assert "dot dot-bad" in mark and "网页服务连不上" in mark and "innerHTML" not in mark
    send = js[js.index('document.addEventListener("htmx:sendError"'):]
    send = send[:send.index("});")]
    assert "markStatusDown(" in send and "if (statusDown) return;" in send
    resp = js[js.index('document.addEventListener("htmx:responseError"'):]
    assert resp.index("inStatusDot(elt)") < resp.index("toast(")
