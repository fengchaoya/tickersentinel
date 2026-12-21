/* 总览页：
   - 选中的持仓：走势图（/api/overview/chart → ov-chart.js）和“原因”块；列表是服务器渲染的片段，选中状态在这里标
   - 右侧抽屉（对话 / 消息流）的开合、标题行的提问框、页脚的时钟
   - 消息流的实时推送（SSE /api/stream），抽屉收着时照收
   新消息的 HTML 由服务器用同一个模板渲染（我们自己的模板，正文已转义），这里只负责放到合适的位置：
   归因 / 跟帖挂到页面上对应的那条异动下面，其余的放在最上面。 */
(function () {
  "use strict";
  var feed = document.getElementById("ov-feed");
  var live = document.getElementById("ov-live");
  var clock = document.getElementById("ov-clock");

  // ── 时钟：每 20 秒按设置的时区刷新一次 ──
  if (clock && window.Intl && Intl.DateTimeFormat) {
    var tz = clock.getAttribute("data-tz") || undefined;
    var fmt = null;
    try {
      fmt = new Intl.DateTimeFormat(window.tsen.lang === "en" ? "en-US" : "zh-CN", {
        timeZone: tz, year: "numeric", month: "2-digit", day: "2-digit", weekday: "short",
        hour: "2-digit", minute: "2-digit", hourCycle: "h23"
      });
    } catch (e) { fmt = null; }
    // 时区缩写：每次按当前时刻重算（常开的页面跨过夏令时切换后 CDT → CST，审查 frontother-5）；浏览器给的不是
    // 2–5 个大写字母（“GMT+9”这类）时沿用服务器渲染时给的
    var tzAbbr = (clock.textContent.trim().split(/\s+/).pop() || "");
    if (!/^[A-Z]{2,5}$/.test(tzAbbr)) tzAbbr = "";
    var abbrFmt = null;
    try { abbrFmt = new Intl.DateTimeFormat("en-US", { timeZone: tz, timeZoneName: "short" }); } catch (e) { abbrFmt = null; }
    var abbrNow = function (d) {
      if (!abbrFmt || !abbrFmt.formatToParts) return tzAbbr;
      var name = "";
      abbrFmt.formatToParts(d).forEach(function (x) { if (x.type === "timeZoneName") name = x.value; });
      return /^[A-Z]{2,5}$/.test(name) ? name : tzAbbr;
    };
    var tick = function () {
      if (!fmt || !fmt.formatToParts) return;
      var now = new Date(), p = {};
      fmt.formatToParts(now).forEach(function (x) { p[x.type] = x.value; });
      var ab = abbrNow(now);
      clock.textContent = p.year + "-" + p.month + "-" + p.day + " " + (p.weekday || "") + " " +
        p.hour + ":" + p.minute + (ab ? " " + ab : "");
    };
    setInterval(tick, 20000);
  }

  // ── 选项卡（在右侧抽屉里）：对话（默认）| 消息流，记住上次停在哪个；看不见消息流时新推送记成未读，
  //    显示在“消息流”选项卡和标题行的按钮上。窗口够宽时停靠，开合状态记住；窄窗口里抽屉会盖住走势，打开页面时不自动弹出 ──
  var T = window.tsen || {};
  var L = window.tsen.t;  // 界面文案（英文时查词表）
  function $(id) { return document.getElementById(id); }
  var panes = { chat: $("tab-chat"), feed: $("tab-feed") };
  var drawer = $("ov-drawer"), drawerBtn = $("ov-drawer-btn"), opener = null;
  var unread = 0;
  function drawerOpen() { return !!drawer && !drawer.hidden; }
  function feedVisible() { return drawerOpen() && panes.feed && !panes.feed.hidden; }
  function setUnread(n, alert) {
    unread = n;
    [$("ov-unread"), $("ov-unread-btn")].forEach(function (el) {
      if (!el) return;
      el.hidden = n <= 0;
      el.textContent = n > 99 ? "99+" : String(n);
      if (n <= 0) el.classList.remove("alert");
      else if (alert) el.classList.add("alert");  // 有异动：醒目的颜色
    });
    if (drawerBtn) drawerBtn.title = n > 0 ? L("{n} 条没看过的推送", { n: n }) : "";
  }
  function showTab(name, save) {
    if (!panes[name]) return;
    Object.keys(panes).forEach(function (k) { if (panes[k]) panes[k].hidden = k !== name; });
    document.querySelectorAll(".ov-tab").forEach(function (b) {
      var on = b.getAttribute("data-tab") === name;
      b.classList.toggle("on", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
      b.tabIndex = on ? 0 : -1;
    });
    if (feedVisible()) setUnread(0);
    if (save && T.store) T.store.set("tsen.ov.tab", name);
    if (name === "chat") {
      var log = $("chat-log");
      if (log) log.scrollTop = log.scrollHeight;
    }
  }
  // 打开抽屉；tab 不给时停在上次那个。from：关上以后焦点回到哪里
  function openDrawer(tab, from) {
    if (!drawer) return;
    if (from) opener = from;
    drawer.hidden = false;
    document.body.classList.add("ov-open");
    if (drawerBtn) drawerBtn.setAttribute("aria-expanded", "true");
    if (T.store) T.store.set("tsen.ov.drawer", "1");
    showTab(tab || (panes.feed && !panes.feed.hidden ? "feed" : "chat"), !!tab);
  }
  function closeDrawer() {
    if (!drawerOpen()) return;
    var inside = drawer.contains(document.activeElement) || document.activeElement === document.body;
    drawer.hidden = true;
    document.body.classList.remove("ov-open");
    if (drawerBtn) drawerBtn.setAttribute("aria-expanded", "false");
    if (T.store) T.store.set("tsen.ov.drawer", null);
    if (inside) (opener && opener.isConnected ? opener : drawerBtn).focus();
    opener = null;
  }
  document.querySelectorAll(".ov-tab").forEach(function (b) {
    b.addEventListener("click", function () { showTab(b.getAttribute("data-tab"), true); });
    b.addEventListener("keydown", function (e) {
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      e.preventDefault();
      var other = b.getAttribute("data-tab") === "chat" ? "feed" : "chat";
      showTab(other, true);
      $("tab-btn-" + other).focus();
    });
  });
  if (drawer && drawerBtn) {
    drawerBtn.addEventListener("click", function () {
      if (feedVisible()) closeDrawer(); else openDrawer("feed", drawerBtn);
    });
    $("ov-drawer-x").addEventListener("click", closeDrawer);
    document.addEventListener("keydown", function (e) {
      if (e.key !== "Escape" || e.isComposing || e.keyCode === 229 || e.defaultPrevented || !drawerOpen()) return;
      var over = $("restart-overlay");
      if (over && !over.hidden) return;
      closeDrawer();
    });
  }
  if (T.store && T.store.get("tsen.ov.tab") === "feed") showTab("feed", false);
  if (T.store && T.store.get("tsen.ov.drawer") && window.innerWidth >= 1360) openDrawer(null, null);

  // ── 问一下：消息流里某条推送 → 切到对话，带着这条推送提问（像在飞书里回复那条消息） ──
  var askRef = null;  // {title, text}
  var ctxBox = document.getElementById("chat-ctx");
  function setAskRef(ref) {
    askRef = ref;
    if (!ctxBox) return;
    ctxBox.hidden = !ref;
    var t = document.getElementById("chat-ctx-t");
    if (t) t.textContent = ref ? ref.title : "";
  }
  var ctxX = document.getElementById("chat-ctx-x");
  if (ctxX) ctxX.addEventListener("click", function () { setAskRef(null); });

  // 从简报存档点“问一下”过来（/?ask_brief=<key>）：取这份简报的正文，切到对话；网址里的参数随即去掉（刷新不再重复）
  (function () {
    var key = null;
    try { key = new URLSearchParams(window.location.search).get("ask_brief"); } catch (e) { key = null; }
    if (!key || !/^[bm]?\d{1,12}$/i.test(key) || !T.json) return;
    try {
      var u = new URL(window.location.href);
      u.searchParams.delete("ask_brief");
      history.replaceState(null, "", u.pathname + u.search + u.hash);
    } catch (e) { /* 老浏览器：参数留着也没关系 */ }
    T.json("/api/briefs/" + encodeURIComponent(key)).then(function (r) {
      setAskRef({ title: String(r.title || L("简报")).slice(0, 80), text: String(r.text || "").slice(0, 6000) });
      openDrawer("chat", drawerBtn);
      var input = document.getElementById("chat-input");
      if (input) input.focus();
    }).catch(function () { if (T.toast) T.toast(L("这份简报找不到了")); });
  })();

  // ── 网页提问（对话选项卡）：POST /api/chat（和飞书里同一套对话；本地模型约 20–50 秒，先显示“思考中”和已等的秒数） ──
  var chatForm = document.getElementById("chat-form");
  var chatInput = document.getElementById("chat-input");
  var chatLog = document.getElementById("chat-log");
  var chatSend = document.getElementById("chat-send");
  var send = null;  // send(文字, 引用的推送 | null) → 发出去了没有（上一句还没答完时不发）
  if (chatForm && chatInput && chatLog && window.tsen) {
    var busy = false;
    var bubble = function (role, text) {
      var d = document.createElement("div");
      d.className = "chat-msg chat-" + role;
      d.textContent = text;
      chatLog.appendChild(d);
      chatLog.scrollTop = chatLog.scrollHeight;
      return d;
    };
    var grow = function () {
      chatInput.style.height = "auto";
      chatInput.style.height = Math.min(chatInput.scrollHeight, 160) + "px";
      chatInput.style.overflowY = chatInput.scrollHeight > 160 ? "auto" : "hidden";
    };
    chatInput.addEventListener("input", grow);
    chatInput.addEventListener("keydown", function (e) {
      // 输入法选字时的 Enter 不发送（Safari 选字确认那一下 isComposing 是 false，只能靠 keyCode 229 认出来）
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
        e.preventDefault();
        chatForm.requestSubmit ? chatForm.requestSubmit() : chatForm.dispatchEvent(new Event("submit", { cancelable: true }));
      }
    });
    chatForm.addEventListener("submit", function (e) {
      e.preventDefault();
      var text = chatInput.value.trim(), ref = askRef;
      if (!text || busy) return;
      chatInput.value = "";
      grow();
      setAskRef(null);
      send(text, ref);
    });
    send = function (text, ref) {
      if (busy) return false;
      busy = true;
      chatSend.disabled = true;
      var ub = bubble("user", text);
      if (ref) {
        var q = document.createElement("div");
        q.className = "chat-quote";
        q.textContent = L("关于：") + ref.title;
        ub.insertBefore(q, ub.firstChild);
      }
      // 没答成：问题放回输入框（读者还没开始打下一个时）、“问一下”的那条也接回去，改一改或直接重发，不用重打
      var restore = function () {
        if (!chatInput.value) { chatInput.value = text; grow(); }
        if (ref && !askRef) setAskRef(ref);
      };
      var wait = bubble("assistant", L("思考中…"));
      wait.classList.add("chat-wait");
      var t0 = Date.now();
      var timer = setInterval(function () {
        wait.textContent = L("思考中… {s} 秒（本地模型一般 20–50 秒）", { s: Math.round((Date.now() - t0) / 1000) });
      }, 1000);
      window.tsen.json("/api/chat", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: text, reply_to_text: ref ? ref.text : null })
      }).then(function (r) {
        wait.classList.remove("chat-wait");
        if (r.ok) { wait.innerHTML = r.answer_html; }  // 服务器转好的 HTML（正文已转义，链接只认 http(s)）
        else { wait.classList.add("chat-err"); wait.textContent = r.error || L("出错了"); restore(); }
      }).catch(function (err) {
        wait.classList.remove("chat-wait");
        wait.classList.add("chat-err");
        var msg = String((err && err.message) || err);
        try { msg = JSON.parse(msg).error || msg; } catch (x) { /* 不是 JSON */ }
        wait.textContent = msg;
        restore();
      }).then(function () {
        clearInterval(timer);
        busy = false;
        chatSend.disabled = false;
        chatLog.scrollTop = chatLog.scrollHeight;
        // 等的这几十秒里读者可能已经去标题行打下一句、看图了：焦点还在对话表单里（或哪儿都不在）时才放回输入框
        var at = document.activeElement;
        if (!at || at === document.body || chatForm.contains(at)) chatInput.focus({ preventScroll: true });
      });
      return true;
    };
    // htmx 填好历史（打开页面、每分钟刷新一次以带上飞书里的问答）后：原来就在最底下（或第一次）才滚到最新，往上翻着看时不打扰
    var atBottom = true;
    chatLog.addEventListener("htmx:beforeSwap", function () {
      atBottom = chatLog.scrollHeight - chatLog.scrollTop - chatLog.clientHeight < 40;
    });
    chatLog.addEventListener("htmx:afterSwap", function () { if (atBottom) chatLog.scrollTop = chatLog.scrollHeight; });
  }

  // 标题行的提问框：打开抽屉、切到对话，直接发出去——不动对话输入框里没发的草稿，也不带“问一下”引用的那条推送。
  // 上一句还没答完时先放进对话输入框（接在草稿后面），不丢
  var askForm = $("ov-ask"), askInput = $("ov-ask-input");
  if (askForm && askInput && chatForm && chatInput) {
    askForm.addEventListener("submit", function (e) {
      e.preventDefault();
      var text = askInput.value.trim();
      openDrawer("chat", askInput);
      if (!text) { chatInput.focus(); return; }
      askInput.value = "";
      if (!send(text, null)) {
        chatInput.value = chatInput.value ? chatInput.value + "\n" + text : text;
        chatInput.dispatchEvent(new Event("input"));
      }
      chatInput.focus();
    });
    // 输入法选字时的 Enter 不提交
    askInput.addEventListener("keydown", function (e) { if (e.key === "Enter" && (e.isComposing || e.keyCode === 229)) e.preventDefault(); });
  }

  // ── 持仓列表 + 选中那只的走势和原因 ──
  var listBox = $("ov-holdings"), det = $("ov-det"), whyBox = $("ov-why");
  var board = null;
  if (listBox && det && window.ovChart) board = (function () {
    var chart = window.ovChart.create($("ov-plot"), { onSelect: function (id) { pick(id); } });
    var cache = {};      // 代码 → 最近一次的 JSON：切回来先画旧的，再换成新取的
    var picked = {};     // 代码 → 读者点过的异动 id（刷新后保持；没点过时跟着最新的一条走）
    var cur = null, shown = null, seq = 0, loading = 0;

    function el(tag, cls, text) {
      var d = document.createElement(tag);
      if (cls) d.className = cls;
      if (text !== undefined && text !== null) d.textContent = text;
      return d;
    }
    function tone(v) { return v > 0.005 ? "up" : v < -0.005 ? "down" : "flat"; }
    function signed(v) { return (v > 0.05 ? "+" : v < -0.05 ? "-" : "") + Math.abs(v).toFixed(1) + "%"; }
    function rows() { return Array.prototype.slice.call(listBox.querySelectorAll(".ov-row")); }
    function rowOf(sym) { return rows().filter(function (r) { return r.getAttribute("data-sym") === sym; })[0] || null; }

    // 列表片段换好以后：标题行、“也动了”放到各自的位置，选中的那一行标出来
    function afterList() {
      var hb = listBox.querySelector(".ov-hb");
      if (!hb) return;
      if (hb.getAttribute("data-title")) $("ov-title").textContent = hb.getAttribute("data-title");
      $("ov-sub").textContent = hb.getAttribute("data-sub") || "";
      var tpl = hb.querySelector("template.ov-others-t"), others = $("ov-others");
      if (hb.hasAttribute("data-error")) return;  // 列表这一次读不到：走势和原因留着旧的，等下一次
      if (tpl && others) { others.textContent = ""; if (tpl.content.firstElementChild) others.appendChild(tpl.content.cloneNode(true)); }
      var has = rows().length > 0;
      det.classList.toggle("is-empty", !has);
      if (!has) { cur = null; return; }
      var want = [cur, T.store && T.store.get("tsen.ov.sym"), hb.getAttribute("data-selected")].filter(function (s) { return s && rowOf(s); })[0] ||
        rows()[0].getAttribute("data-sym");
      if (want !== cur) select(want, false); else mark();
    }
    function mark() {
      rows().forEach(function (r) {
        var on = r.getAttribute("data-sym") === cur;
        r.classList.toggle("on", on);
        if (on) r.setAttribute("aria-current", "true"); else r.removeAttribute("aria-current");
      });
    }

    function select(sym, save) {
      cur = sym;
      if (save && T.store) T.store.set("tsen.ov.sym", sym);
      mark();
      if (cache[sym]) render(cache[sym]); else placeholder(sym);
      load();
    }

    // 还没取过这一只：先用列表那一行的名称和价格，图和原因清掉——不能把上一只的数字挂在新代码下面
    function placeholder(sym) {
      var r = rowOf(sym), text = function (q) { var n = r && r.querySelector(q); return n ? n.textContent : ""; };
      shown = null;
      heading({ symbol: sym, name: text(".ov-nm"), price_text: text(".ov-rp b") });
      // 涨跌（颜色在 <i> 上）、时段（列表里涨跌前的 .ov-rl，完整说明在 title）、上一次收盘（小字的 title）
      var c = r && r.querySelector(".ov-rc i"), rc = r && r.querySelector(".ov-rc"), rx = r && r.querySelector(".ov-rx");
      if (c) { $("ov-dchg").textContent = c.textContent; $("ov-dchg").className = "ov-chg " + c.className; }
      $("ov-dlbl").textContent = rc && rc.title || "";
      if (rx) { $("ov-dext").textContent = rx.title || ""; }
      whyBox.hidden = true;
      chart.message(L("正在取走势…"));
    }

    // 请求乱序时只认最后一次发出的；取不到时留着旧的
    function load() {
      if (!cur) return;
      var sym = cur, n = ++seq;
      loading = Date.now();
      T.json("/api/overview/chart?symbol=" + encodeURIComponent(sym)).then(function (d) {
        cache[sym] = d;
        if (n === seq && sym === cur) render(d);
      }).catch(function () {
        if (n !== seq || sym !== cur) return;
        if (shown !== sym) { chart.message(L("走势暂时取不到，稍后会再试")); }
      });
    }

    function heading(d) {
      $("ov-dsym").textContent = d.symbol;
      $("ov-dname").textContent = d.name && d.name !== d.symbol ? d.name : "";
      $("ov-dpx").textContent = d.price_text || "";
      var c = $("ov-dchg");
      c.textContent = d.change_text || "";
      c.className = "ov-chg " + tone(d.change_pct);
      $("ov-dlbl").textContent = d.change_label || "";
      var x = $("ov-dext");
      x.textContent = "";
      if (d.ext) {
        // 大字是盘后 / 夜盘 / 盘前的最新价时，这里是最近一次收盘：“周五收盘 $155.07 +12.8%”
        x.appendChild(document.createTextNode(d.ext.label + " "));
        x.appendChild(el("b", "", d.ext.price_text));
        x.appendChild(document.createTextNode(" "));
        x.appendChild(el("span", tone(d.ext.change_pct), d.ext.change_text));
      }
      var note = function (text, title) {
        if (x.firstChild) x.appendChild(document.createTextNode(" · "));
        var s = el("span", "", text);
        if (title) s.title = title;
        x.appendChild(s);
      };
      if (d.approx) note(L("涨跌为近似值"), L("官方日线还没取到，参照价用的是分钟线"));
      if (d.stale && d.price_text && d.price_text !== "—") note(L("行情有一阵没更新了"));
    }

    function byId(d, id) { return (d.alerts || []).filter(function (a) { return a.id === id; })[0] || null; }
    // 跟帖显示它那一波第一条的归因；那一条不在窗口里时就用自己的（后端已经把归因带过来了）
    function leadOf(d, a) { return a && a.follow && byId(d, a.lead_id) || a; }
    function selectedOf(d) {
      var a = byId(d, picked[d.symbol]);
      if (a) return a;
      var leads = (d.alerts || []).filter(function (x) { return !x.follow; });
      return leads[leads.length - 1] || (d.alerts || [])[(d.alerts || []).length - 1] || null;
    }

    function render(d) {
      shown = d.symbol;
      heading(d);
      var a = selectedOf(d);
      if (d.available) chart.set(d, a ? a.id : null);
      else chart.message(d.reason || L("没有走势数据"));
      why(d, a);
    }

    function pick(id) {
      var d = cache[cur];
      if (!d) return;
      picked[cur] = id;
      if (d.available) chart.set(d, id);  // 没有线时只换下面的原因
      why(d, byId(d, id));
    }

    // 没有结论时的标题，按归因走到哪一步说（state 见 overview_holdings.attribution_of）
    function verdict(lead, causes) {
      if (lead.summary) return lead.summary;
      if (causes.length) return lead.why;
      return { pending: L("正在找原因…"), off: L("归因关着，没有去找原因"), missing: L("这条没有归因结果"),
               fallback: (lead.news || []).length ? L("没有大模型的归因，先列出相关新闻") : L("没有大模型的归因，也没有找到相关新闻") }[lead.state] || L("没有找到明确的原因。");
    }

    var last = "";
    // “原因”块：结论一句、最多 3 条原因（左边写把握）、主导与板块 / 个股拆分、这个窗口里的异动
    function why(d, a) {
      // 只比真正显示的字段：盘中窗口每分钟往前滚，异动的 x、price 跟着变，拿整份数据比会每分钟重建（选中的文字、焦点都丢，读屏重念）
      var lead = leadOf(d, a), key = JSON.stringify([d.symbol, a && a.id, d.available, d.total >= 1380,
        lead && [lead.id, lead.state, lead.summary, lead.why, lead.causes, lead.judgment, lead.news, lead.driver, lead.sector_pct, lead.idio_pct, lead.url],
        (d.alerts || []).map(function (x) { return [x.id, x.time, x.why, x.follow, x.lead_id]; })]);
      if (key === last && !whyBox.hidden) return;
      last = key;
      var focused = whyBox.contains(document.activeElement) ? document.activeElement.getAttribute("data-id") : null;
      whyBox.hidden = false;
      whyBox.textContent = "";
      if (!a) {
        if (!d.available && !(d.alerts || []).length) { whyBox.hidden = true; return; }
        whyBox.appendChild(el("h3", "", d.total >= 1380 ? L("这 24 小时没有异动。") : L("这个交易日没有异动。")));
        return;
      }
      var causes = (lead.causes || []).slice(0, 3);
      whyBox.appendChild(el("h3", "", verdict(lead, causes)));
      var news = lead.news || [];
      if (causes.length || news.length) {
        var ul = el("ul", "ov-causes");
        causes.forEach(function (c) {
          var li = el("li"), lv = c.confidence;
          if (lv) li.appendChild(el("span", "ov-conf" + (lv === L("高") ? " is-high" : ""), L("把握{c}", { c: lv })));
          li.appendChild(el("span", "tx", c.text));
          ul.appendChild(li);
        });
        news.forEach(function (n) {
          var li = el("li"), tx = el("span", "tx"), to = el("a", "", n.title);
          to.href = n.url;  // 后端只给 http(s)
          to.target = "_blank";
          to.rel = "noopener noreferrer";
          tx.appendChild(to);
          if (n.source) tx.appendChild(el("span", "muted", " " + n.source));
          if (n.at) {  // 只写时刻，“异动前几分钟”放进悬停说明
            var at = el("span", "ov-conf", n.at);
            at.title = n.when;
            li.appendChild(at);
          }
          li.appendChild(tx);
          ul.appendChild(li);
        });
        whyBox.appendChild(ul);
      }
      var line = el("div", "ov-split");
      [[L("主导"), lead.driver], [L("初步判断"), lead.judgment]].forEach(function (p) {
        if (!p[1]) return;
        var dr = el("span", "", p[0] + " ");
        dr.appendChild(el("b", "", p[1]));
        line.appendChild(dr);
      });
      [[L("板块"), lead.sector_pct], [L("个股"), lead.idio_pct]].forEach(function (p) {
        if (p[1] === null || p[1] === undefined) return;
        var s = el("span", "", p[0] + " ");
        s.appendChild(el("b", tone(p[1]), signed(p[1])));
        line.appendChild(s);
      });
      var link = el("a", "", L("详情 →"));
      link.href = lead.url || "/alerts/" + lead.id;
      line.appendChild(link);
      whyBox.appendChild(line);
      var chips = el("div", "ov-chips");
      chips.setAttribute("role", "group");
      chips.setAttribute("aria-label", L("这段时间的异动"));
      (d.alerts || []).filter(function (x) { return leadOf(d, x) === x; }).forEach(function (x) {
        var b = el("button", x.id === lead.id ? "on" : "");
        b.type = "button";
        b.setAttribute("data-id", x.id);
        b.setAttribute("aria-pressed", x.id === lead.id ? "true" : "false");
        b.appendChild(el("b", "num", x.time));
        b.appendChild(document.createTextNode(x.why || ""));
        b.addEventListener("click", function () { pick(x.id); });
        chips.appendChild(b);
      });
      whyBox.appendChild(chips);
      if (focused) { var f = chips.querySelector('[data-id="' + focused + '"]'); if (f) f.focus({ preventScroll: true }); }
    }

    var focusSym = null;
    listBox.addEventListener("click", function (e) {
      var r = e.target.closest ? e.target.closest(".ov-row") : null;
      if (r) select(r.getAttribute("data-sym"), true);
    });
    listBox.addEventListener("keydown", function (e) {
      var r = e.target.closest ? e.target.closest(".ov-row") : null;
      if (!r || (e.key !== "ArrowDown" && e.key !== "ArrowUp")) return;
      var all = rows(), to = all[all.indexOf(r) + (e.key === "ArrowDown" ? 1 : -1)];
      e.preventDefault();
      if (to) { to.focus(); select(to.getAttribute("data-sym"), true); }
    });
    listBox.addEventListener("htmx:beforeSwap", function () {
      var r = document.activeElement && document.activeElement.closest ? document.activeElement.closest(".ov-row") : null;
      focusSym = r ? r.getAttribute("data-sym") : null;
    });
    listBox.addEventListener("htmx:afterSwap", function () {
      afterList();
      var r = focusSym && rowOf(focusSym);
      if (r) r.focus({ preventScroll: true });
    });
    afterList();

    function refresh(list) {
      load();
      if (list && window.htmx) window.htmx.trigger(listBox, "ov:refresh");
    }
    setInterval(function () { if (!document.hidden) load(); }, 60000);
    document.body.addEventListener("tsen:alert", function () { load(); });  // 列表自己也听这个事件
    document.addEventListener("visibilitychange", function () {  // 回到这个页面时数据旧了：马上补一次
      if (!document.hidden && Date.now() - loading > 60000) refresh(true);
    });
    return { refresh: refresh };
  })();

  if (!feed) return;

  function setLive(state) {
    if (!live) return;
    live.classList.toggle("on", state === "on");
    live.classList.toggle("off", state === "off");
    live.title = state === "on" ? L("已连接：新消息会实时出现") : state === "off" ? L("连接断开，正在重连…") : L("正在连接实时推送");
  }

  function fromHTML(html) {
    var t = document.createElement("template");
    t.innerHTML = (html || "").trim();
    return t.content.firstElementChild;
  }

  function cssEscape(s) {
    return window.CSS && CSS.escape ? CSS.escape(s) : String(s).replace(/["\\]/g, "\\$&");
  }

  function seen(id) {
    return id !== null && id !== undefined && feed.querySelector('[data-id="' + cssEscape(String(id)) + '"]') !== null;
  }

  // 回复要挂到哪张卡片：先按 reply_to 找消息，再（归因）按异动 id 找异动卡片
  function parentCard(msg) {
    var el = null;
    if (msg.reply_to) {
      el = feed.querySelector('[data-mid="' + cssEscape(msg.reply_to) + '"]');
    }
    if (!el && msg.kind === "attribution" && msg.alert_ids && msg.alert_ids.length) {
      var cards = feed.querySelectorAll('article.fc-alert[data-alert-ids]');
      for (var i = 0; i < cards.length && !el; i++) {
        var ids = (cards[i].getAttribute("data-alert-ids") || "").split(",");
        for (var j = 0; j < msg.alert_ids.length; j++) {
          if (ids.indexOf(String(msg.alert_ids[j])) >= 0) { el = cards[i]; break; }
        }
      }
    }
    return el ? el.closest("article.fc") : null;
  }

  function flash(el) {
    if (!el) return;
    el.classList.add("fc-new");
    setTimeout(function () { el.classList.remove("fc-new"); }, 2600);
  }

  function place(msg) {
    if (!msg || seen(msg.id)) return;
    var parent = (msg.kind === "attribution" || msg.reply_to) ? parentCard(msg) : null;
    if (parent && msg.thread_html) {
      var thread = parent.querySelector(".fc-thread");
      if (!thread) {
        thread = document.createElement("div");
        thread.className = "fc-thread";
        parent.querySelector(".fc-main").appendChild(thread);
      }
      var reply = fromHTML(msg.thread_html);
      if (!reply) return;
      thread.appendChild(reply);
      // 正文里“正在检索可能原因…”那一行：归因到了就去掉
      if (msg.kind === "attribution") {
        parent.querySelectorAll(".fc-main > .fc-body li, .fc-main > .fc-body p").forEach(function (n) {
          if (/^\s*⏳/.test(n.textContent)) n.remove();
        });
      }
      flash(reply);
      flash(parent);
    } else {
      var card = fromHTML(msg.html);
      if (!card) return;
      var empty = feed.querySelector(".feed-empty");
      if (empty) empty.remove();
      feed.insertBefore(card, feed.firstElementChild);
      flash(card);
    }
    if (msg.kind === "alert") {
      document.body.dispatchEvent(new CustomEvent("tsen:alert"));  // 让持仓列表、走势刷新
    } else if (msg.kind === "attribution" && board) {
      board.refresh(true);  // 归因到了：“正在找原因…”换成结论
    }
    if (!feedVisible()) setUnread(unread + 1, msg.kind === "alert" || msg.kind === "error");
  }

  // “问一下”：取这条推送的标题和正文（含挂在下面的归因），切到对话
  feed.addEventListener("click", function (e) {
    var btn = e.target.closest ? e.target.closest("[data-ask]") : null;
    if (!btn) return;
    e.preventDefault();
    var card = btn.closest("article.fc");
    if (!card) return;
    var titleEl = card.querySelector(".fc-title");
    var main = card.querySelector(".fc-main");
    var title = (titleEl ? titleEl.innerText : "").trim() || (card.querySelector(".fc-kind") || {}).innerText || L("这条推送");
    // textContent：折起来的简报正文、宏观快照也要带上（innerText 不含没展开的部分）
    var box = (main || card).cloneNode(true);  // 去掉“问一下”按钮本身的文字
    Array.prototype.forEach.call(box.querySelectorAll("[data-ask]"), function (n) { n.remove(); });
    var text = box.textContent.replace(/[ \t]+/g, " ").replace(/\s*\n\s*/g, "\n").trim();
    setAskRef({ title: title.slice(0, 80), text: text.slice(0, 6000) });
    openDrawer("chat", null);
    var input = document.getElementById("chat-input");
    if (input) input.focus();
  });

  if (!window.EventSource) { setLive("off"); return; }
  // 已经收到的最大消息 id：从后退缓存恢复页面时从这里接着收
  var lastId = parseInt(feed.getAttribute("data-after") || "0", 10) || 0;
  var es = null;

  function connect() {
    setLive("");
    try {
      es = new EventSource("/api/stream?after=" + encodeURIComponent(String(lastId)));
    } catch (err) { es = null; setLive("off"); return; }
    var dropped = false;
    es.onopen = function () {
      setLive("on");
      if (dropped && window.tsen.refreshToken) window.tsen.refreshToken();  // 断开后重连上：服务可能重启过，先换上新 token
      dropped = false;
    };
    es.onerror = function () { dropped = true; setLive("off"); };  // EventSource 会自己重连（带上 Last-Event-ID）
    es.addEventListener("message", function (e) {
      setLive("on");
      var msg = null;
      try { msg = JSON.parse(e.data); } catch (err) { return; }
      var n = parseInt(e.lastEventId || (msg && msg.id) || "0", 10);
      if (n > lastId) lastId = n;
      try { place(msg); } catch (err) { /* 一条出错不影响后面的 */ }
    });
  }

  function disconnect() {
    if (es) { try { es.close(); } catch (e) { /* 忽略 */ } }
    es = null;
  }

  connect();
  window.addEventListener("pagehide", disconnect);
  // 从浏览器的后退 / 前进缓存恢复：连接在 pagehide 时关掉了，重新连上
  window.addEventListener("pageshow", function (e) {
    if (e.persisted) { disconnect(); connect(); }
  });
})();
