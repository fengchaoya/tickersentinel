/* tickersentinel 网页的公共脚本（不需要构建）：
   - 写请求自动带上页面里的 token（X-Tsen-Token；htmx 和 tsen.fetch 都会带）；服务重启、token 换了时自动换新的
   - 涨跌配色（红涨 / 绿涨）、浅色 / 深色的切换，记在浏览器里（读写失败也能正常显示）
   - 界面语言（中 / EN）：写 cookie tsen_lang 再刷新，服务器按它渲染；脚本里的文案用 tsen.t("中文", {变量})，
     英文时查 static/js/i18n.en.js 的词表（window.TSEN_I18N，只在英文页面加载），查不到原样
   - window.tsen：fetch / json / colors() / toast() / fmtPct() / t() 供各页面脚本使用；配色变了会派发 "tsen:colors" 事件
   - 在 macOS app 的窗口里（<html data-shell="app">）：tsen.inApp = true；tsen.native 是和外壳通信的桥
     （available：window.webkit.messageHandlers.tsen 在不在；call(action, payload) → Promise，postMessage {id, action, payload}，
     外壳回调 window.tsenNativeReply(id, result)，result.error 是字符串时 reject；15 秒没回应 reject）。
     约定的 action：restart、start、openDataFolder、chooseFolder、showMenu、dragWindow、syncWindow（Swift 侧 SetupMode.swift 的 NativeAction）
   - app 的窗口没有标题栏（<html data-chrome="inline">，外壳写上）：侧栏空白处、页面标题行、页面最上面一条按下鼠标 = 拖窗口；
     侧栏左下角的“⋯”请外壳弹出原生菜单
   - 全局“要重启才生效”横幅（base.html 的 #restart-banner）：每 30 秒、每次写请求之后读 /api/status 的 restart_required；
     有外壳的桥时“现在重启”调 tsen.native.call("restart")，显示遮罩直到 /api/status 换了进程（pid）或待重启项清空。
     每次读到状态派发 "tsen:status"（detail = /api/status 的 JSON），重启完成派发 "tsen:restarted" */
(function () {
  "use strict";
  var html = document.documentElement;
  var meta = document.querySelector('meta[name="tsen-token"]');
  var token = meta ? meta.content : "";

  var lang = html.lang === "en" ? "en" : "zh";
  var dict = lang === "en" ? (window.TSEN_I18N || {}) : {};
  function t(s, vars) {
    var out = Object.prototype.hasOwnProperty.call(dict, s) ? dict[s] : s;
    if (vars) out = out.replace(/\{(\w+)\}/g, function (m, k) { return k in vars ? String(vars[k]) : m; });
    return out;
  }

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
    var method = String((opts && opts.method) || "GET").toUpperCase();
    if (method !== "GET" && method !== "HEAD") scheduleStatus();  // 写请求之后马上看一眼要不要重启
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
      toast(next === "red" ? t("红涨绿跌") : t("绿涨红跌"));
    } else if (act === "toggle-theme") {
      var cur = html.dataset.theme || "";
      var nxt = cur === "" ? "light" : cur === "light" ? "dark" : "";
      if (nxt) html.dataset.theme = nxt; else delete html.dataset.theme;
      store.set("tsen.theme", nxt || null);
      syncWindow();
      emitColors();
      toast(nxt === "light" ? t("浅色") : nxt === "dark" ? t("深色") : t("跟随系统"));
    } else if (act === "restart-monitor") {
      restartMonitor();
    } else if (act === "restart-overlay-close") {
      showOverlay(false);
      restarting = false;
      restartSeq++;  // 不再等这一次重启（waitBack 停下）
      refreshStatus();
    } else if (act === "toggle-lang") {
      var to = b.getAttribute("data-lang") === "en" ? "en" : "zh";
      document.cookie = "tsen_lang=" + to + "; path=/; max-age=" + (400 * 86400) + "; samesite=lax";
      // 地址里带着 ?lang= 时去掉它，不然刷新后又被它切回去
      var url = new URL(location.href);
      if (url.searchParams.has("lang")) { url.searchParams.delete("lang"); location.replace(url.toString()); }
      else location.reload();
    }
  });

  if (window.matchMedia) {
    var mq = window.matchMedia("(prefers-color-scheme: dark)");
    if (mq.addEventListener) mq.addEventListener("change", emitColors);
  }

  // htmx 的请求也带上 token
  document.addEventListener("htmx:configRequest", function (e) { e.detail.headers["X-Tsen-Token"] = token; });

  // 导航栏里的运行状态（#status-dot，每 30 秒轮询）取不到时：连不上不 swap，绿点“运行中”会一直留着（审查 frontother-7）。
  // 换成红点“网页服务连不上”（DOM 接口写），下一次成功的轮询自然覆盖回来；连不上的提示只在第一次弹，不是每 30 秒一次
  var statusDown = false;
  function inStatusDot(elt) { return !!(elt && elt.closest && elt.closest("#status-dot")); }
  function markStatusDown(why) {
    var box = document.getElementById("status-dot");
    if (!box) return;
    var pill = document.createElement("span");
    pill.className = "status-pill";
    pill.title = t("{why}：已打开的页面不会再更新；tsen run 内嵌网页时，多半是 tsen run 停了", { why: why });
    var dot = document.createElement("span");
    dot.className = "dot dot-bad";
    pill.appendChild(dot);
    // 同 partials/status_dot.html：整句给宽的侧栏，短的给窄屏
    [["st", t("网页服务连不上")], ["st-s", t("断开")]].forEach(function (x) {
      var s = document.createElement("span");
      s.className = x[0];
      s.textContent = x[1];
      pill.appendChild(s);
    });
    pill.setAttribute("role", "img");
    pill.setAttribute("aria-label", t("网页服务连不上"));
    box.textContent = "";
    box.appendChild(pill);
  }
  document.addEventListener("htmx:afterRequest", function (e) {
    if (inStatusDot(e.detail.elt) && e.detail.successful) statusDown = false;
  });

  // 请求失败的统一提示：只显示状态码和简短的说明（返回的可能是整页 HTML）；
  // 自己处理错误的区域加 data-own-errors，这里就不再弹提示
  document.addEventListener("htmx:responseError", function (e) {
    var elt = e.detail.elt;
    if (inStatusDot(elt)) {  // 运行状态的轮询出错：小标自己显示，不弹提示
      var st = e.detail.xhr ? e.detail.xhr.status : 0;
      if (st >= 500 || st === 0) { markStatusDown(t("网页服务出错（{s}）", { s: st || t("网络") })); }
      return;
    }
    if (elt && elt.closest && elt.closest("[data-own-errors]")) return;
    var xhr = e.detail.xhr;
    var status = xhr ? xhr.status : 0;
    var text = xhr && xhr.responseText ? xhr.responseText : "";
    var plain = /^\s*</.test(text) ? "" : text.slice(0, 60);
    if (status === 403 && xhr && xhr.getResponseHeader("X-Tsen-Stale-Token")) {  // 服务重启过：换上新 token，读者再点一次
      refreshToken().then(function () { toast(t("网页服务重启过，已重新连上：请再点一次")); });
      return;
    }
    var why = status === 403 ? t("页面已过期，请刷新") : status === 404 ? t("内容不存在") : status >= 500 ? t("服务器出错") : "";
    toast(t("请求失败（{s}）", { s: status || t("网络") }) + (plain || why ? t("：") + (plain || why) : ""));
  });
  document.addEventListener("htmx:sendError", function (e) {
    if (inStatusDot(e.detail && e.detail.elt)) {
      markStatusDown(t("连不上网页服务"));
      if (statusDown) return;  // 已经提示过：等它恢复（afterRequest 成功时复位）
      statusDown = true;
    }
    toast(t("连不上网页服务：tsen run / tsen web 还在运行吗？"));
  });

  // ───── 在 app 的窗口里：外壳的桥 ─────
  var inApp = html.getAttribute("data-shell") === "app";
  var NATIVE_TIMEOUT = 15000;
  var nativeSeq = 0, nativeWaiting = {};
  function nativeHandler() {
    var w = window.webkit;
    return w && w.messageHandlers && w.messageHandlers.tsen ? w.messageHandlers.tsen : null;
  }
  // 外壳执行完一个 action 后调它：result.error 是字符串时算失败
  window.tsenNativeReply = function (id, result) {
    var p = nativeWaiting[id];
    if (!p) return;
    delete nativeWaiting[id];
    clearTimeout(p.timer);
    if (result && typeof result.error === "string" && result.error) p.reject(new Error(result.error));
    else p.resolve(result);
  };
  var native = {
    available: !!nativeHandler(),
    // opts.timeout：等外壳回复的毫秒数（默认 15 秒）；超时的 Error 带 timeout = true（和外壳明确回复的 error 分开）
    call: function (action, payload, opts) {
      var wait = (opts && opts.timeout) || NATIVE_TIMEOUT;
      return new Promise(function (resolve, reject) {
        var h = nativeHandler();
        if (!h) { reject(new Error(t("不在 app 的窗口里，没法让外壳执行"))); return; }
        var id = "n" + (++nativeSeq);
        var timer = setTimeout(function () {
          delete nativeWaiting[id];
          var err = new Error(t("app 没有回应（{s} 秒）", { s: Math.round(wait / 1000) }));
          err.timeout = true;
          reject(err);
        }, wait);
        nativeWaiting[id] = { resolve: resolve, reject: reject, timer: timer };
        try {
          h.postMessage({ id: id, action: String(action), payload: payload || {} });
        } catch (err) {
          clearTimeout(timer);
          delete nativeWaiting[id];
          reject(err);
        }
      });
    }
  };

  // app 自己画的滚动条、菜单、提示条跟着网页用同一种外观（空 = 跟随系统），并拿到现在的标题栏尺寸
  // （pageshow：后退 / 前进从缓存里拿出来的页面留着离开时的尺寸，比如那时是全屏）
  function syncWindow() {
    if (native.available) native.call("syncWindow", { theme: html.dataset.theme || "" }).catch(function () { });
  }
  window.addEventListener("pageshow", syncWindow);

  // ───── 没有标题栏的 app 窗口：拖动、左下角的菜单 ─────
  var NO_DRAG = "a, button, input, select, textarea, label, summary, canvas, [data-no-drag], [role=button], [role=tab], [role=menuitem], [tabindex], [contenteditable], [draggable=true], dialog";
  function dragZone(e) {
    var el = e.target;
    if (!el || !el.closest || el.closest(NO_DRAG) || getComputedStyle(el).cursor === "pointer") return false;
    // 整页的滚动条（覆盖式的不占宽度，从右边缘算 16px）
    if (html.scrollHeight > html.clientHeight && e.clientX >= Math.min(html.clientWidth, window.innerWidth - 16)) return false;
    if (el.closest(".side, .page-head, [data-drag]")) return true;
    return e.clientY < (parseFloat(html.style.getPropertyValue("--titlebar-h")) || 0);
  }
  document.addEventListener("mousedown", function (e) {
    if (html.dataset.chrome !== "inline" || !native.available || e.button !== 0 || e.ctrlKey || e.defaultPrevented || !dragZone(e)) return;
    e.preventDefault();  // 不选中文字
    native.call("dragWindow").catch(function () { /* 拖不动就算了 */ });
  });
  document.addEventListener("click", function (e) {
    var btn = e.target.closest && e.target.closest('[data-action="shell-menu"]');
    if (!btn) return;
    var r = btn.getBoundingClientRect(), v = window.visualViewport || { offsetLeft: 0, offsetTop: 0, scale: 1 };  // 双指放大过时换成窗口里的位置
    native.call("showMenu", { left: String((r.left - v.offsetLeft) * v.scale), top: String((r.top - v.offsetTop) * v.scale) }, { timeout: 600000 }).catch(function () { /* 菜单没弹出来：应用菜单里还有 */ });
  });

  // ───── 要重启才生效：全局横幅 + 重启遮罩 ─────
  var STATUS_EVERY = 30000;
  var lastStatus = null, statusTimer = null, statusSoon = null, restarting = false;
  var RESTART_WAIT = 120000, restartSeq = 0;  // restartSeq：每次重启 / 关闭遮罩加一，旧的 waitBack 看到对不上就停
  function byId(id) { return document.getElementById(id); }

  function renderBanner(st) {
    var box = byId("restart-banner");
    if (!box) return;
    var keys = (st && st.restart_required) || [];
    var labels = (st && st.restart_required_labels) || [];
    var live = !!(st && (st.running || st.mode === "embedded"));  // 盯盘没在跑：下次启动自然生效，不用提示重启
    var show = !restarting && box.getAttribute("data-readonly") !== "1" && keys.length > 0 && live;
    box.hidden = !show;
    if (!show) return;
    var names = labels.slice(0, 3).join(t("、")) + (labels.length > 3 ? t("等") : "");
    byId("restart-banner-text").textContent = t("有 {n} 项设置要重启盯盘才生效", { n: keys.length }) + (names ? t("：") + names : "");
    box.title = labels.join("\n");
    var btn = byId("restart-banner-btn"), hint = byId("restart-banner-hint");
    if (btn) btn.hidden = !native.available;
    if (hint) hint.hidden = native.available;
  }

  function refreshStatus() {
    return fetch("/api/status", { credentials: "same-origin", cache: "no-store" }).then(function (r) {
      return r.ok ? r.json() : null;
    }).then(function (st) {
      if (!st) return lastStatus;
      lastStatus = st;
      renderBanner(st);
      document.dispatchEvent(new CustomEvent("tsen:status", { detail: st }));
      return st;
    }).catch(function () { return lastStatus; });
  }

  function scheduleStatus() {
    clearTimeout(statusSoon);
    statusSoon = setTimeout(refreshStatus, 600);  // 等写请求在服务器上做完
  }

  function showOverlay(on, title, sub, failed) {
    var box = byId("restart-overlay");
    if (!box) return;
    box.hidden = !on;
    document.body.classList.toggle("ui-modal-open", !!on);
    if (!on) return;
    byId("restart-overlay-title").textContent = title || t("正在重启盯盘…");
    byId("restart-overlay-sub").textContent = sub || t("重启完成后这个提示会自动消失");
    byId("restart-overlay-spin").hidden = !!failed;
    byId("restart-overlay-close").hidden = !failed;
    if (failed) byId("restart-overlay-close").focus();
  }

  // 等服务回来：换了进程（嵌入模式网页跟着重启）或盯盘在跑、待重启项清空（单独运行的网页）
  function waitBack(beforePid, t0, seq) {
    function again() {
      if (seq !== restartSeq) return;  // 这一次已经放弃（外壳明确报错、点了关闭）
      if (Date.now() - t0 > RESTART_WAIT) {
        showOverlay(true, t("等了 2 分钟还没重启好"), t("看一下 app 菜单栏里的状态，或者刷新页面"), true);
        return;
      }
      setTimeout(poll, 1500);
    }
    function poll() {
      if (seq !== restartSeq) return;
      fetch("/api/status", { credentials: "same-origin", cache: "no-store" }).then(function (r) {
        return r.ok ? r.json() : null;
      }).then(function (st) {
        if (seq !== restartSeq) return;
        var back = st && ((beforePid !== null && st.pid !== beforePid) ||
                          (st.running && !(st.restart_required || []).length));
        if (!back) { again(); return; }
        restartSeq++;  // 好了：外壳晚到的回复（哪怕是 error）不再改遮罩
        return refreshToken().then(function () {  // 嵌入模式重启后 token 换了
          restarting = false;
          showOverlay(false);
          lastStatus = st;
          renderBanner(st);
          toast(t("盯盘已重启"));
          if (window.htmx && byId("status-dot")) {
            try { window.htmx.ajax("GET", "/partials/status-dot", { target: "#status-dot", swap: "innerHTML" }); } catch (e) { /* 下一次轮询会更新 */ }
          }
          document.dispatchEvent(new CustomEvent("tsen:status", { detail: st }));
          document.dispatchEvent(new CustomEvent("tsen:restarted", { detail: st }));
        });
      }).catch(again);  // 连不上：正在重启，接着等
    }
    setTimeout(poll, 1200);
  }

  function restartMonitor() {
    if (restarting) return Promise.resolve(false);
    if (!native.available) {
      toast(t("在终端里重启 tsen run"));
      return Promise.resolve(false);
    }
    restarting = true;
    renderBanner(lastStatus);
    showOverlay(true);
    var t0 = Date.now();
    var before = lastStatus && lastStatus.pid !== undefined ? lastStatus.pid : null;
    var ready = before === null ? refreshStatus().then(function (st) { before = st ? st.pid : null; }) : Promise.resolve();
    // 外壳什么时候回复都行（ServiceManager.restart 要等 bootout 卸载完，常常超过 15 秒）：发出请求就开始等服务回来，
    // 只看 /api/status；外壳明确回复 error 才算失败，没回复（超时）交给 waitBack 的 2 分钟上限
    return ready.then(function () {
      var seq = ++restartSeq;
      var call = native.call("restart", null, { timeout: RESTART_WAIT });
      waitBack(before, t0, seq);
      return call.then(function () { return true; }, function (err) {
        if (seq !== restartSeq) return !restarting;  // 已经重启好了（或点了关闭）：晚到的回复不算数
        if (err && err.timeout) return true;  // 外壳没回复：接着等 /api/status
        restartSeq++;  // 停掉这一次的 waitBack
        showOverlay(true, t("没能重启盯盘"), (err && err.message) || "", true);
        return false;
      });
    });
  }

  if (byId("restart-banner")) {
    refreshStatus();
    statusTimer = setInterval(function () { if (!document.hidden && !restarting) refreshStatus(); }, STATUS_EVERY);
    document.addEventListener("visibilitychange", function () { if (!document.hidden && !restarting) refreshStatus(); });
  }

  // 弹出框（<details data-pop>，如宏观页的“自定义”）：点外面、按 Esc 收起，Esc 后焦点回到按钮
  document.addEventListener("click", function (e) {
    document.querySelectorAll("details[data-pop][open]").forEach(function (d) { if (!d.contains(e.target)) d.removeAttribute("open"); });
  });
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    document.querySelectorAll("details[data-pop][open]").forEach(function (d) {
      d.removeAttribute("open");
      var s = d.querySelector("summary");
      if (s && d.contains(document.activeElement)) s.focus();
    });
  });

  window.tsen = { token: token, fetch: tfetch, json: json, colors: colors, toast: toast, fmtPct: fmtPct, store: store,
                  refreshToken: refreshToken, t: t, lang: lang, inApp: inApp, native: native,
                  refreshStatus: refreshStatus, status: function () { return lastStatus; }, restartMonitor: restartMonitor };
})();
