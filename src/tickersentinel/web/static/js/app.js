/* tickersentinel 网页的公共脚本（不需要构建）：
   - 写请求自动带上页面里的 token（X-Tsen-Token；htmx 和 tsen.fetch 都会带）；服务重启、token 换了时自动换新的
   - 涨跌配色（红涨 / 绿涨）、浅色 / 深色的切换，记在浏览器里（读写失败也能正常显示）
   - window.tsen：fetch / json / colors() / toast() / fmtPct() 供各页面脚本使用；配色变了会派发 "tsen:colors" 事件 */
(function () {
  "use strict";
  var html = document.documentElement;
  var meta = document.querySelector('meta[name="tsen-token"]');
  var token = meta ? meta.content : "";

  var store = {
    get: function (k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set: function (k, v) { try { if (v === null) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch (e) { /* 隐私模式等 */ } }
  };

  function withToken(opts) {
    opts = opts || {};
    var headers = Object.assign({}, opts.headers || {});
    headers["X-Tsen-Token"] = token;
    return Object.assign({}, opts, { headers: headers, credentials: "same-origin" });
  }

  // tsen run / tsen web 重启后 token 换了：开着的页面看上去一切正常（SSE 自动重连），写请求却一律 403。
  // 认出这种 403（响应头 X-Tsen-Stale-Token）就去 /api/token 换新的；被拒的请求服务器没有执行，换完重发一次是安全的
  function refreshToken() {
    return fetch("/api/token", { credentials: "same-origin", cache: "no-store" }).then(function (r) {
      return r.ok ? r.json() : null;
    }).then(function (d) {
      if (d && d.token) { token = d.token; if (meta) meta.content = token; if (window.tsen) window.tsen.token = token; }
      return token;
    }).catch(function () { return token; });
  }

  function tfetch(url, opts) {
    return fetch(url, withToken(opts)).then(function (r) {
      if (r.status !== 403 || !r.headers.get("X-Tsen-Stale-Token")) return r;
      var old = token;
      return refreshToken().then(function (t) { return t && t !== old ? fetch(url, withToken(opts)) : r; });
    });
  }

  function json(url, opts) {
    return tfetch(url, opts).then(function (r) {
      if (!r.ok) {
        return r.text().then(function (t) { throw new Error(t || ("HTTP " + r.status)); });
      }
      return r.json();
    });
  }

  function cssVar(name) { return getComputedStyle(html).getPropertyValue(name).trim(); }

  function colors() {
    return {
      up: cssVar("--up"), down: cssVar("--down"), text: cssVar("--text"), muted: cssVar("--muted"),
      border: cssVar("--border"), panel: cssVar("--panel"), bg: cssVar("--bg"), accent: cssVar("--accent"),
      amber: cssVar("--amber"), purple: cssVar("--purple"), teal: cssVar("--teal"),
      series: [1, 2, 3, 4, 5, 6, 7, 8].map(function (i) { return cssVar("--series-" + i); })
    };
  }

  var toastEl = null, toastTimer = null;
  function toast(text) {
    if (!toastEl) {
      toastEl = document.createElement("div");
      toastEl.className = "toast";
      toastEl.setAttribute("role", "status");
      document.body.appendChild(toastEl);
    }
    toastEl.textContent = text;
    toastEl.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toastEl.classList.remove("show"); }, 2600);
  }

  function fmtPct(x, digits) {
    if (x === null || x === undefined || isNaN(x)) return "—";
    var d = digits === undefined ? 1 : digits;
    return (x > 0 ? "+" : "") + Number(x).toFixed(d) + "%";
  }

  function emitColors() { document.dispatchEvent(new CustomEvent("tsen:colors", { detail: colors() })); }

  // 涨跌配色
  document.addEventListener("click", function (e) {
    var b = e.target.closest("[data-action]");
    if (!b) return;
    var act = b.getAttribute("data-action");
    if (act === "toggle-up") {
      var next = html.dataset.up === "red" ? "green" : "red";
      html.dataset.up = next;
      store.set("tsen.up", next === html.dataset.upDefault ? null : next);
      emitColors();
      toast(next === "red" ? "红涨绿跌" : "绿涨红跌");
    } else if (act === "toggle-theme") {
      var cur = html.dataset.theme || "";
      var nxt = cur === "" ? "light" : cur === "light" ? "dark" : "";
      if (nxt) html.dataset.theme = nxt; else delete html.dataset.theme;
      store.set("tsen.theme", nxt || null);
      emitColors();
      toast(nxt === "light" ? "浅色" : nxt === "dark" ? "深色" : "跟随系统");
    }
  });

  if (window.matchMedia) {
    var mq = window.matchMedia("(prefers-color-scheme: dark)");
    if (mq.addEventListener) mq.addEventListener("change", emitColors);
  }

  // htmx 的请求也带上 token
  document.addEventListener("htmx:configRequest", function (e) { e.detail.headers["X-Tsen-Token"] = token; });

  // 顶栏运行状态（#status-dot，每 30 秒轮询）取不到时：连不上不 swap，绿点“运行中”会一直留着（审查 frontother-7）。
  // 换成红点“网页服务连不上”（DOM 接口写），下一次成功的轮询自然覆盖回来；连不上的提示只在第一次弹，不是每 30 秒一次
  var statusDown = false;
  function inStatusDot(elt) { return !!(elt && elt.closest && elt.closest("#status-dot")); }
  function markStatusDown(why) {
    var box = document.getElementById("status-dot");
    if (!box) return;
    var pill = document.createElement("span");
    pill.className = "status-pill";
    pill.title = why + "：已打开的页面不会再更新；tsen run 内嵌网页时，多半是 tsen run 停了";
    var dot = document.createElement("span");
    dot.className = "dot dot-bad";
    pill.appendChild(dot);
    pill.appendChild(document.createTextNode("网页服务连不上"));
    box.textContent = "";
    box.appendChild(pill);
  }
  document.addEventListener("htmx:afterRequest", function (e) {
    if (inStatusDot(e.detail.elt) && e.detail.successful) statusDown = false;
  });

  // 请求失败的统一提示：只显示状态码和简短的中文说明（返回的可能是整页 HTML）；
  // 自己处理错误的区域加 data-own-errors，这里就不再弹提示
  document.addEventListener("htmx:responseError", function (e) {
    var elt = e.detail.elt;
    if (inStatusDot(elt)) {  // 运行状态的轮询出错：顶栏自己显示，不弹提示
      var st = e.detail.xhr ? e.detail.xhr.status : 0;
      if (st >= 500 || st === 0) { markStatusDown("网页服务出错（" + (st || "网络") + "）"); }
      return;
    }
    if (elt && elt.closest && elt.closest("[data-own-errors]")) return;
    var xhr = e.detail.xhr;
    var status = xhr ? xhr.status : 0;
    var text = xhr && xhr.responseText ? xhr.responseText : "";
    var plain = /^\s*</.test(text) ? "" : text.slice(0, 60);
    if (status === 403 && xhr && xhr.getResponseHeader("X-Tsen-Stale-Token")) {  // 服务重启过：换上新 token，读者再点一次
      refreshToken().then(function () { toast("网页服务重启过，已重新连上：请再点一次"); });
      return;
    }
    var why = status === 403 ? "页面已过期，请刷新" : status === 404 ? "内容不存在" : status >= 500 ? "服务器出错" : "";
    toast("请求失败（" + (status || "网络") + "）" + (plain || why ? "：" + (plain || why) : ""));
  });
  document.addEventListener("htmx:sendError", function (e) {
    if (inStatusDot(e.detail && e.detail.elt)) {
      markStatusDown("连不上网页服务");
      if (statusDown) return;  // 已经提示过：等它恢复（afterRequest 成功时复位）
      statusDown = true;
    }
    toast("连不上网页服务：tsen run / tsen web 还在运行吗？");
  });

  window.tsen = { token: token, fetch: tfetch, json: json, colors: colors, toast: toast, fmtPct: fmtPct, store: store,
                  refreshToken: refreshToken };
})();
