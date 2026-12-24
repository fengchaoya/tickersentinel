/* 灵敏度页（/tune）：总表点一行 → 调整面板；按日波动建议、预览改动、回放对比（后台任务，轮询进度）、确认写入、撤销。
   写请求走 tsen.fetch（自动带 X-Tsen-Token）。写入 / 撤销成功后刷新页面（“现在的标准”和来源都变了），结果先记在 sessionStorage。 */
(function () {
  "use strict";
  var MSG_KEY = "tsen.tune.msg";

  function ss(k, v) {
    try { if (v === undefined) return sessionStorage.getItem(k); if (v === null) sessionStorage.removeItem(k); else sessionStorage.setItem(k, v); }
    catch (e) { return null; }
    return null;
  }

  // 接口出错时取出 {"detail": "..."} 里的中文说明
  function api(url, opts) {
    return tsen.fetch(url, opts).then(function (r) {
      return r.text().then(function (t) {
        var data = null;
        try { data = t ? JSON.parse(t) : null; } catch (e) { data = null; }
        if (!r.ok) {
          var err = new Error((data && data.detail) || t || ("HTTP " + r.status));
          err.status = r.status; err.data = data;
          throw err;
        }
        return data;
      });
    });
  }

  function post(url, body) {
    return api(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  }

  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; });
  }

  function lines(msg, items, cls) {
    var h = '<div class="' + (cls || "ok") + '">' + esc(msg) + "</div>";
    if (items && items.length) h += "<ul>" + items.map(function (x) { return "<li>" + esc(x) + "</li>"; }).join("") + "</ul>";
    return h;
  }

  // 左边的列表自己滚动：打开页面、被 htmx 换掉之后，把选中的那只滚进可见范围（只动这一列，不动整页）
  function showCurrent() {
    var side = document.getElementById("tn-side"), on = side && side.querySelector("a.on");
    if (!on) return;
    var a = side.getBoundingClientRect(), b = on.getBoundingClientRect();
    if (b.top < a.top || b.bottom > a.bottom) side.scrollTop += b.top - a.top - (side.clientHeight - on.offsetHeight) / 2;
  }
  showCurrent();
  document.body.addEventListener("htmx:afterSettle", function (e) { if (e.target && e.target.id === "tn-side") showCurrent(); });
  // 刷新左列表时这一只已经不在监控范围里了：返回的页面没有列表，换进来会只剩右边半页。整页刷新（显示“不在监控范围里”和总表）
  var refused = null;
  document.body.addEventListener("htmx:beforeSwap", function (e) {
    if (!e.target || e.target.id !== "tn-side" || /id="tn-side"/.test(e.detail.serverResponse || "")) return;
    e.detail.shouldSwap = false;
    if (e.detail.xhr && e.detail.xhr.status !== 200) return;
    if (refused) ss(MSG_KEY, JSON.stringify({ msg: refused }));
    window.location.reload();
  });

  // 发现配置在别处改过：总表、左列表、撤销卡片和右边“现在的标准”都换成现在的
  function changed() { if (window.htmx) htmx.trigger(document.body, "tune:changed"); }

  // 总表：点一行打开它的调整面板（表格是 htmx 换进来的，用事件委托）
  document.addEventListener("click", function (e) {
    var tr = e.target.closest("tr.clickable[data-href]");
    if (tr && !e.target.closest("a, button, input")) window.location.href = tr.getAttribute("data-href");
  });

  // 撤销（撤销卡片也是 htmx 换进来的）
  document.addEventListener("click", function (e) {
    var b = e.target.closest('[data-tune="undo"]');
    if (!b) return;
    if (!window.confirm(tsen.t("撤销最近一次改动：{s}？", { s: b.getAttribute("data-summary") || "" }))) return;
    b.disabled = true;
    // expect：确认框里写的是哪一次；服务器发现最近一次已经换了（别处又改过）就 409，不撤
    post("/api/tune/undo", { expect: b.getAttribute("data-id") }).then(function (res) {
      ss(MSG_KEY, JSON.stringify({ msg: res.message, lines: res.lines }));
      window.location.reload();
    }).catch(function (err) {
      b.disabled = false;
      refused = tsen.t("没有撤销：") + err.message;
      tsen.toast(refused);
      if (err.status === 409) changed();
    });
  });

  var saved = ss(MSG_KEY);
  ss(MSG_KEY, null);

  var root = document.getElementById("detail");
  if (!root) {
    if (saved) { try { tsen.toast(JSON.parse(saved).msg); } catch (e) { /* 忽略 */ } }
    return;
  }
  var code = root.getAttribute("data-code");
  var readonly = root.getAttribute("data-readonly") === "1";
  var hasPrices = root.getAttribute("data-has-prices") === "1";
  var form = document.getElementById("tn-form");
  var dayIn = form.querySelector('input[name="day"]');
  var rapidIn = form.querySelector('input[name="rapid"]');
  var planEl = document.getElementById("tn-plan");
  var noteEl = document.getElementById("tn-suggest-note");
  var destEl = document.getElementById("tn-dest");
  var applyBtn = root.querySelector('[data-tune="apply"]');
  var replayBtn = root.querySelector('[data-tune="replay"]');
  var resultEl = document.getElementById("tn-result");
  var replayEl = document.getElementById("tn-replay");
  var progEl = document.getElementById("tn-progress");
  var phaseEl = document.getElementById("tn-phase");
  var daysIn = document.getElementById("tn-days");
  var suggestion = null;
  var seq = 0;
  var lastPlan = null;

  if (saved) {
    try { var m = JSON.parse(saved); resultEl.innerHTML = lines(m.msg, m.lines); } catch (e) { /* 忽略 */ }
  }

  function inputs() { return { code: code, day: dayIn.value.trim(), rapid: rapidIn.value.trim() }; }
  // 输入框还是“现在的标准”（读者没动过）：只有这时才把按日波动的建议自动填进去，不覆盖读者已经写的数字
  function untouched() {
    return dayIn.value.trim() === (dayIn.getAttribute("data-current") || "").trim() &&
           rapidIn.value.trim() === (rapidIn.getAttribute("data-current") || "").trim();
  }

  // “现在的标准”在别处改过：输入框下面那句和“恢复现在的”用的数跟着换；读者没动过的输入框也换成新的（返回 true，要重新预览）
  function syncNow(p) {
    if (p.old.day === dayIn.getAttribute("data-current") && p.old.rapid === rapidIn.getAttribute("data-current")) return false;
    var clean = untouched();
    dayIn.setAttribute("data-current", p.old.day);
    rapidIn.setAttribute("data-current", p.old.rapid);
    document.getElementById("tn-day-h").textContent = p.now.day;
    document.getElementById("tn-rapid-h").textContent = p.now.rapid;
    suggestion = null;
    loadSuggestion(false);
    if (clean) { dayIn.value = p.old.day; rapidIn.value = p.old.rapid; }
    return clean;
  }

  function preview() {
    var my = ++seq;
    var q = inputs();
    var url = "/api/tune/plan?code=" + encodeURIComponent(code) + "&day=" + encodeURIComponent(q.day) + "&rapid=" + encodeURIComponent(q.rapid);
    applyBtn.disabled = true;
    lastPlan = null;
    markReplay(null);
    return api(url).then(function (p) {
      if (my !== seq) return;
      if (syncNow(p)) return preview();
      p.sent = { day: q.day, rapid: q.rapid };  // 这份预览是按哪两个数算的：确认写入时原样提交这两个（不读点击那一刻的输入框）
      lastPlan = p;
      planEl.innerHTML = p.html;
      destEl.textContent = p.unchanged ? tsen.t("没有要写的改动") : p.destination || "—";
      applyBtn.disabled = !p.can_write;
      markReplay(p);
    }).catch(function (err) {
      if (my !== seq) return;
      lastPlan = null;
      destEl.textContent = "—";
      planEl.innerHTML = '<span class="tn-err">' + esc(err.message) + "</span>";
    });
  }

  // 下面的回放对比是按哪组数字跑的（结果里的 data-day / data-rapid）：和现在这份预览的“改后”不一样（或者输入刚改、
  // 新的预览还没回来）就灰掉并写明，别把旧数字的对比当成新预览的依据
  function markReplay(p) {
    var r = replayEl.querySelector(".tn-replay");
    var old = replayEl.querySelector(".tn-stale-note");
    if (old) old.remove();
    if (!r) { replayEl.classList.remove("tn-replay-stale"); return; }
    var same = p && p.new && p.new.day === r.getAttribute("data-day") && p.new.rapid === r.getAttribute("data-rapid");
    replayEl.classList.toggle("tn-replay-stale", !same);
    if (!same) {
      var n = document.createElement("div");
      n.className = "note tn-stale-note";
      n.textContent = tsen.t("输入已改：下面是按 全天 {d}；急涨急跌 {r} 回放的结果，不是现在这组数字。要看现在的，重新点“开始回放”。",
                             { d: r.getAttribute("data-day"), r: r.getAttribute("data-rapid") });
      replayEl.insertBefore(n, replayEl.firstChild);
    }
  }

  var timer = null;
  // 一改输入框就作废上一份预览（包括还没回来的那次）：按钮要等新的预览回来才能点，确认框里写的就是会写进去的
  function schedule() {
    clearTimeout(timer);
    ++seq;
    lastPlan = null;
    applyBtn.disabled = true;
    markReplay(null);
    timer = setTimeout(preview, 350);
  }
  document.body.addEventListener("tune:changed", function () { clearTimeout(timer); preview(); });
  dayIn.addEventListener("input", schedule);
  rapidIn.addEventListener("input", schedule);

  // 建议值写进输入框：建议里没有、现在却有的窗口写成 “w:0”（tsen scope tune 的建议是整组替换，输入框只改写出来的窗口）
  function suggestionText(p) {
    var now = {};
    p.old.rapid.split(/\s+/).forEach(function (x) { var w = x.split(":")[0]; if (w) now[w] = true; });
    var sug = {};
    p.new.rapid.split(/\s+/).forEach(function (x) { var w = x.split(":")[0]; if (w) sug[w] = true; });
    var extra = Object.keys(now).filter(function (w) { return !sug[w]; }).map(function (w) { return w + ":0"; });
    return { day: p.new.day, rapid: [p.new.rapid].concat(extra).join(" ") };
  }

  function loadSuggestion(fill) {
    if (!hasPrices) {
      noteEl.textContent = tsen.t("没有行情数据源：算不了日波动，可以直接改数字。");
      return Promise.resolve();
    }
    noteEl.innerHTML = '<span class="spinner"></span> ' + esc(tsen.t("正在按日波动算建议…"));
    return api("/api/tune/plan?suggest=1&code=" + encodeURIComponent(code)).then(function (p) {
      suggestion = suggestionText(p);
      noteEl.textContent = p.unchanged ? tsen.t("{b}：和现在的一样，不用改。", { b: p.basis })
                                       : tsen.t("{b}：全天 {d}；急涨急跌 {r}。", { b: p.basis, d: p.new.day, r: p.new.rapid });
      if (fill && !p.unchanged && untouched()) { dayIn.value = suggestion.day; rapidIn.value = suggestion.rapid; }
    }).catch(function (err) {
      suggestion = null;
      noteEl.textContent = err.message;
    });
  }

  form.addEventListener("click", function (e) {
    var b = e.target.closest("[data-tune]");
    if (!b) return;
    var act = b.getAttribute("data-tune");
    if (act === "reset") {
      clearTimeout(timer);
      dayIn.value = dayIn.getAttribute("data-current");
      rapidIn.value = rapidIn.getAttribute("data-current");
      preview();
    } else if (act === "suggest") {
      (suggestion ? Promise.resolve() : loadSuggestion(false)).then(function () {
        clearTimeout(timer);
        if (suggestion) { dayIn.value = suggestion.day; rapidIn.value = suggestion.rapid; }
        preview();
      });
    }
  });

  // 回放对比：开任务 → 每秒问一次进度
  var polling = null;
  function poll(id) {
    clearTimeout(polling);
    api("/api/tune/jobs/" + id).then(function (j) {
      progEl.classList.remove("hidden");
      progEl.querySelector("i").style.width = Math.round((j.progress || 0) * 100) + "%";
      phaseEl.textContent = j.phase + tsen.t("（{s} 秒）", { s: Math.round(j.elapsed) });
      if (j.status === "running") { polling = setTimeout(function () { poll(id); }, 1000); return; }
      replayBtn.disabled = false;
      progEl.classList.add("hidden");
      if (j.status === "done") { replayEl.innerHTML = j.html || ""; markReplay(lastPlan); }
      else replayEl.innerHTML = '<div class="tn-err">' + esc(tsen.t("回放没做成：") + j.error) + "</div>";
    }).catch(function (err) {
      replayBtn.disabled = false;
      progEl.classList.add("hidden");
      replayEl.innerHTML = '<div class="tn-err">' + esc(err.message) + "</div>";
    });
  }

  replayBtn.addEventListener("click", function () {
    var body = inputs();
    body.days = parseInt(daysIn.value, 10) || 10;
    replayBtn.disabled = true;
    replayEl.innerHTML = "";
    post("/api/tune/replay", body).then(function (j) { poll(j.id); }).catch(function (err) {
      if (err.status === 409 && err.data && err.data.job && err.data.job.code === code) {
        // 已经有一个这只资产的在跑（别的标签页点的）：接着看它，数字不一样时 markReplay 会标出来
        replayEl.innerHTML = '<div class="note">' + esc(err.message) + "</div>";
        poll(err.data.job.id);
        return;
      }
      replayBtn.disabled = false;
      replayEl.innerHTML = '<div class="tn-err">' + esc(err.message) + "</div>";
    });
  });

  applyBtn.addEventListener("click", function () {
    if (readonly || !lastPlan || !lastPlan.sent) return;
    var plan = lastPlan;
    // 提交的是确认框里那份预览用的数字；expect 让服务器核对它重新算出来的和确认框里的一样（中间配置被别处改了就不写）
    var q = { code: code, day: plan.sent.day, rapid: plan.sent.rapid, expect: { day: plan.new.day, rapid: plan.new.rapid } };
    if (!window.confirm(tsen.t("写入 {s} 的警报标准？", { s: plan.label }) + "\n" +
                        tsen.t("全天 {d}；急涨急跌 {r}", { d: plan.new.day, r: plan.new.rapid }) + "\n" +
                        tsen.t("写到：{p}", { p: plan.destination }))) return;
    applyBtn.disabled = true;
    post("/api/tune/apply", q).then(function (res) {
      if (!res.ok) { resultEl.innerHTML = lines(res.message, [], "muted"); return; }
      ss(MSG_KEY, JSON.stringify({ msg: res.message, lines: res.lines }));
      window.location.reload();
    }).catch(function (err) {
      applyBtn.disabled = false;
      resultEl.innerHTML = lines(tsen.t("没有写入：") + err.message, [], "err");
      if (err.status === 409) changed();  // 预览之后标准变了：按现在的配置重新预览，读者再确认一次
    });
  });

  // 打开面板：先显示现在的标准，再按日波动算建议填进输入框（和 tsen scope tune 不给数字时一样）
  preview().then(function () { return saved ? loadSuggestion(false) : loadSuggestion(true); }).then(preview);
})();
