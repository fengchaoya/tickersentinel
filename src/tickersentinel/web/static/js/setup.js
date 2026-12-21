/* 首次向导（/setup）：六步——基本、我的股票、大模型、推送、数据源（可选）、检查并启动。页面上的一切都从接口来：
   - GET /api/setup（进度 + 每一步现在的情况，全部从磁盘配置推出来）、GET /api/settings（字段、密钥状态、大模型档案、base 指纹）；
   - 每一步的“下一步”先保存这一步的改动：POST /api/settings/save（和设置页同一个接口；409 = 配置在别处被改过，提示重新载入）；
     “跳过这一步”不写任何东西；走到哪一步记进 setup.json（POST /api/setup/step；“基本”这一步点了保存另记 confirmed）。
   - 我的股票：页面里嵌着持仓页的那一套（#holdings-root + holdings.js，/api/holdings 的 lookup / 方案 / 确认）。
   - 大模型：四张卡片（本机 LM Studio / Claude / OpenAI / 先不用；配过的多一张“保持不变”），LM Studio 走 /api/settings/lmstudio 列模型，
     测试走 /api/settings/test 的后台任务；确认后把简报、归因、事件汇总、对话四个任务都设成这一个档案（先不用 = 都设成空）。
   - 推送：只在 app 里看 / 飞书（飞书绑定是 feishu-bind.js，设置页共用）。
   - 检查并启动：逐组体检（/api/settings/checks/*），红的给“回到这一步”；“启动盯盘”= POST /api/setup/complete → tsen.native.call("start")
     （外壳停掉设置模式网页、启动服务、窗口切到总览）；不在 app 里显示“运行 tsen run”。
   组件类来自 css/ui.css，布局在 css/setup.css；文字一律 L("中文")（= tsen.t，英文在 i18n.en.js）。 */
(function () {
  "use strict";
  var root = document.getElementById("setup-root");
  if (!root || !window.tsen) return;
  var T = window.tsen;
  function L(s, v) { return T.t(s, v); }

  var STEPS = ["basics", "holdings", "llm", "notify", "sources", "finish"];
  var TASKS = ["brief", "attribution", "events", "chat"];
  var POLL_MS = 1500;
  var START_WAIT = 120000;
  // 体检分组 → 出问题时回到哪一步
  var CHECK_STEP = { basics: "basics", secrets: "sources", prices: "sources", news: "sources", events: "sources", llm: "llm", notify: "notify" };
  var COMMON_TZ = ["Asia/Shanghai", "Asia/Hong_Kong", "Asia/Seoul", "Asia/Tokyo", "America/New_York", "America/Chicago",
                   "America/Los_Angeles", "Europe/London"];

  var S = {
    setup: null, cfg: null, byKey: {}, step: null, loadError: null,
    draft: {}, errors: {}, busy: false, tests: {}, lm: null, checks: null, bind: null, bindEl: null, rebind: false, done: null
  };

  var stepsEl = document.getElementById("sw-steps");
  var noticeEl = document.getElementById("sw-notice");
  var bodyEl = document.getElementById("setup-body");
  var holdingsEl = document.getElementById("sw-holdings");
  var prevBtn = document.getElementById("sw-prev");
  var nextBtn = document.getElementById("sw-next");
  var skipBtn = document.getElementById("sw-skip");
  var footMsg = document.getElementById("sw-foot-msg");
  var skipAllBtn = document.getElementById("sw-skip-all");
  var modalRoot = document.getElementById("sw-modal-root");
  var scroller = root.querySelector(".sw-main-scroll");

  // ───────── 小工具 ─────────

  function h(tag, props, kids) {
    var e = document.createElement(tag);
    if (props) {
      Object.keys(props).forEach(function (k) {
        var v = props[k];
        if (v === null || v === undefined || v === false) return;
        if (k === "class") e.className = v;
        else if (k === "text") e.textContent = v;
        else if (k.slice(0, 2) === "on" && typeof v === "function") e.addEventListener(k.slice(2), v);
        else if (k === "value") e.value = v;
        else if (k === "checked" || k === "disabled" || k === "hidden" || k === "selected" || k === "open") e[k] = !!v;
        else e.setAttribute(k, v === true ? "" : String(v));
      });
    }
    add(e, kids);
    return e;
  }
  function add(e, kids) {
    if (kids === null || kids === undefined || kids === false) return e;
    if (!Array.isArray(kids)) kids = [kids];
    kids.forEach(function (k) {
      if (k === null || k === undefined || k === false) return;
      if (Array.isArray(k)) add(e, k);
      else e.appendChild(typeof k === "string" || typeof k === "number" ? document.createTextNode(String(k)) : k);
    });
    return e;
  }
  function clone(x) { return x === undefined ? undefined : JSON.parse(JSON.stringify(x)); }
  function api(method, url, body) {
    var opts = { method: method, headers: {} };
    if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
    return T.fetch(url, opts).then(function (r) {
      return r.text().then(function (txt) {
        var data = null;
        try { data = txt ? JSON.parse(txt) : null; } catch (e) { data = null; }
        // 设置模式里配置读不通了（向导开着时手改了文件）：闸门对接口一律回 409 + repair，整页去修复页
        if (r.status === 409 && data && data.repair === true && typeof data.redirect === "string" && data.redirect.charAt(0) === "/") {
          window.location.href = data.redirect;
        }
        return { ok: r.ok, status: r.status, data: data };
      });
    }, function () { return { ok: false, status: 0, data: null }; });
  }
  function errText(res) {
    if (res.data && typeof res.data.detail === "string" && res.data.detail) return res.data.detail;
    if (res.status === 403) return L("页面已过期，请刷新");
    return res.status ? L("请求失败（{s}）", { s: res.status }) : L("连不上网页服务");
  }
  function readonly() { return S.setup ? !!S.setup.readonly : root.getAttribute("data-readonly") === "1"; }
  function setupMode() { return (S.setup ? S.setup.mode : root.getAttribute("data-mode")) === "setup"; }
  function info(step) { return (S.setup && S.setup.steps && S.setup.steps[step]) || {}; }
  function label(step) { return (S.setup && S.setup.step_labels && S.setup.step_labels[step]) || step; }
  function field(key) { return S.byKey[key] || null; }
  function secretRow(name) {
    var rows = (S.cfg && S.cfg.secrets) || [];
    for (var i = 0; i < rows.length; i++) if (rows[i].name === name) return rows[i];
    return null;
  }
  function providers() { return (S.cfg && S.cfg.llm && S.cfg.llm.providers) || []; }
  function firstProvider(type) {
    var list = providers();
    for (var i = 0; i < list.length; i++) if (list[i].type === type && !list[i].builtin) return list[i];
    for (var j = 0; j < list.length; j++) if (list[j].type === type) return list[j];
    return null;
  }
  // 向导里的云端档案：只用读者自己的档案，不用内置的（Claude 的内置档案 claude_research 是 Opus + 深度思考 + 联网，给提名联动用的，
  // 拿来写简报、归因很贵）；没有就新建一个
  function cloudProvider(type) {
    var list = providers();
    for (var i = 0; i < list.length; i++) if (list[i].type === type && !list[i].builtin) return list[i];
    return null;
  }
  function uniqueName(base) {
    var names = providers().map(function (p) { return p.name; });
    var n = base, i = 2;
    while (names.indexOf(n) >= 0) n = base + i++;
    return n;
  }
  function fmtCtx(n) { return n >= 1024 ? Math.round(n / 1024) + "k" : String(n); }
  function badge(text, kind) { return h("span", { class: "ui-badge" + (kind ? " ui-badge-" + kind : ""), text: text }); }

  // ───────── 模态框 ─────────

  var modalSeq = 0;
  function openModal(o) {
    var prev = document.activeElement;
    var id = "sw-modal-t" + (++modalSeq);
    var foot = h("div", { class: "ui-modal-f" });
    (o.actions || []).forEach(function (a) {
      foot.appendChild(h("button", { type: "button", class: "ui-btn" + (a.kind === "primary" ? " ui-btn-primary" : a.kind === "danger" ? " ui-btn-danger ui-btn-solid" : ""),
                                     text: a.label, onclick: a.onclick }));
    });
    var dialog = h("div", { class: "ui-modal-dialog" }, [
      h("div", { class: "ui-modal-h" }, h("h2", { class: "ui-modal-title", id: id, text: o.title })),
      h("div", { class: "ui-modal-b" }, typeof o.body === "string" ? h("p", { class: "sw-p", text: o.body }) : o.body),
      foot
    ]);
    var overlay = h("div", { class: "ui-modal", role: "dialog", "aria-modal": "true", "aria-labelledby": id }, dialog);
    var closed = false;
    function close() {
      if (closed) return;
      closed = true;
      document.removeEventListener("keydown", onKey, true);
      overlay.remove();
      if (!modalRoot.children.length) document.body.classList.remove("ui-modal-open");
      if (o.onClose) o.onClose();
      if (prev && prev.focus && document.body.contains(prev)) prev.focus({ preventScroll: true });
    }
    function onKey(e) {
      if (modalRoot.lastElementChild !== overlay) return;
      if (e.key === "Escape") { e.stopImmediatePropagation(); close(); }
    }
    overlay.addEventListener("mousedown", function (e) { if (e.target === overlay) close(); });
    document.addEventListener("keydown", onKey, true);
    modalRoot.appendChild(overlay);
    document.body.classList.add("ui-modal-open");
    var f = dialog.querySelector(".ui-modal-f .ui-btn-primary") || dialog.querySelector(".ui-modal-f button");
    if (f) f.focus({ preventScroll: true });
    return { close: close };
  }
  function confirmModal(o) {
    return new Promise(function (resolve) {
      var done = false;
      var m = openModal({
        title: o.title, body: o.body,
        onClose: function () { if (!done) { done = true; resolve(false); } },
        actions: [
          { label: o.cancel || L("取消"), onclick: function () { m.close(); } },
          { label: o.ok || L("确定"), kind: o.danger ? "danger" : "primary", onclick: function () { done = true; resolve(true); m.close(); } }
        ]
      });
    });
  }

  // ───────── 测试 / 体检的一条结果 ─────────

  var STATUS_LABEL = null;
  function statusLabel(st) {
    if (!STATUS_LABEL) STATUS_LABEL = { ok: L("正常"), warn: L("注意"), bad: L("有问题"), skip: L("跳过") };
    return STATUS_LABEL[st] || st;
  }
  function statusClass(st) { return st === "ok" ? "ok" : st === "warn" ? "warn" : st === "bad" ? "bad" : "muted"; }
  function checkView(c, extra) {
    if (!c) return null;
    return h("div", { class: "sw-check sw-check-" + statusClass(c.status), "data-check": c.id || null }, [
      h("span", { class: "ui-badge ui-badge-" + statusClass(c.status), text: statusLabel(c.status) }),
      h("div", { class: "sw-check-text" }, [
        h("div", { class: "sw-check-title", text: c.title || "" }),
        c.detail ? h("div", { class: "sw-check-detail", text: c.detail }) : null,
        c.hint && c.status !== "ok" ? h("div", { class: "sw-check-hint", text: c.hint }) : null
      ]),
      extra || null
    ]);
  }
  function testView(id) {
    var t = S.tests[id];
    if (!t) return null;
    if (t.running) {
      return h("div", { class: "sw-check sw-check-muted" }, [h("span", { class: "ui-spinner" }),
        h("div", { class: "sw-check-text" }, h("div", { class: "sw-check-detail", text: t.elapsed
          ? L("测试中… {s} 秒（本机模型第一次要先加载，可能要一两分钟）", { s: Math.round(t.elapsed) }) : L("测试中…") }))]);
    }
    if (t.error) {
      return h("div", { class: "sw-check sw-check-bad" }, [badge(L("出错了"), "bad"),
        h("div", { class: "sw-check-text" }, h("div", { class: "sw-check-detail", text: t.error }))]);
    }
    return checkView(t.check);
  }
  function setTest(id, val) {
    S.tests[id] = val;
    var slot = root.querySelector('[data-test-slot="' + id + '"]');
    if (slot) { slot.textContent = ""; add(slot, testView(id)); }
    var btn = root.querySelector('[data-test-btn="' + id + '"]');
    if (btn) btn.disabled = !!(val && val.running);
  }
  function testSlot(id) { return h("div", { class: "sw-test-slot", "data-test-slot": id }, testView(id)); }
  function testButton(id, run) {
    return h("button", { type: "button", class: "ui-btn ui-btn-sm", "data-test-btn": id, text: L("测试"),
                         disabled: !!(S.tests[id] && S.tests[id].running), onclick: run });
  }
  function quickTest(id, body) {
    setTest(id, { running: true });
    api("POST", "/api/settings/test", body).then(function (res) {
      if (res.ok && res.data) setTest(id, { check: res.data });
      else setTest(id, { error: errText(res) });
    });
  }
  function llmTest(id, name, cfg, key) {
    setTest(id, { running: true });
    var body = { target: "llm", name: name, provider: cfg };
    if (key) body.key = key;
    api("POST", "/api/settings/test", body).then(function (res) {
      if (!res.ok || !res.data || !res.data.job) { setTest(id, { error: errText(res) }); return; }
      var job = res.data.job;
      (function poll() {
        api("GET", "/api/settings/test/" + encodeURIComponent(job.id)).then(function (r) {
          if (!r.ok || !r.data) { setTest(id, { error: errText(r) }); return; }
          if (r.data.status === "running") { setTest(id, { running: true, elapsed: r.data.elapsed }); setTimeout(poll, POLL_MS); return; }
          setTest(id, r.data.check ? { check: r.data.check } : { error: L("测试没有结果") });
        });
      })();
    });
  }

  // ───────── 载入 ─────────

  function load() {
    return Promise.all([api("GET", "/api/setup"), api("GET", "/api/settings")]).then(function (rs) {
      if (!rs[0].ok || !rs[0].data) { S.loadError = errText(rs[0]); return; }
      if (!rs[1].ok || !rs[1].data) { S.loadError = errText(rs[1]); return; }
      S.loadError = null;
      S.setup = rs[0].data;
      S.cfg = rs[1].data;
      S.byKey = {};
      (S.cfg.fields || []).forEach(function (f) { S.byKey[f.key] = f; });
    });
  }

  // 别的组件写过配置（飞书绑定）：重读 /api/setup 和 /api/settings（拿新的 base），不重画正文（草稿在 S.draft 里）
  function refreshCfg() {
    if (S.busy) return reloadSetup();
    return load().then(function () { if (!S.loadError) renderSteps(); });
  }

  function reloadSetup() {
    return api("GET", "/api/setup").then(function (r) {
      if (r.ok && r.data) { S.setup = r.data; renderSteps(); }
    });
  }

  // ───────── 步骤条 ─────────

  function stepDone(step) {
    if (step === "finish") return !!(S.setup && S.setup.completed && S.setup.exists);
    return !!info(step).configured;
  }
  function stepSummary(step) {
    var d = info(step);
    if (step === "basics") return d.timezone ? (d.timezone_is_example ? L("示例时区") : d.timezone) : "";
    if (step === "holdings") {
      if (!d.count) return L("还没有持仓");
      var syms = (d.symbols || []).slice(0, 3).join(", ") + (d.count > 3 ? " …" : "");
      return d.only_example ? L("{s}（示例）", { s: syms }) : syms;
    }
    if (step === "llm") return choiceLabel(d.choice);
    if (step === "notify") return d.provider === "feishu" ? (d.feishu_ready ? L("飞书") : L("飞书（还没绑定好）")) : L("只在 app 里看");
    if (step === "sources") {
      var n = (d.contact_email_set ? 1 : 0) + Object.keys(d.keys || {}).filter(function (k) { return d.keys[k]; }).length;
      return n ? L("已填 {n} 项", { n: n }) : L("都没填（可选）");
    }
    if (step === "finish") return stepDone("finish") ? L("已完成") : "";
    return "";
  }
  function choiceLabel(c) {
    return c === "none" ? L("不用大模型") : c === "lmstudio" ? L("本机 LM Studio") : c === "claude" ? "Claude" : c === "openai" ? "OpenAI"
      : c === "compat" ? L("其他兼容服务") : c === "mixed" ? L("几个模型混用") : "";
  }

  function renderSteps() {
    stepsEl.textContent = "";
    STEPS.forEach(function (step, i) {
      var cur = step === S.step, done = stepDone(step);
      stepsEl.appendChild(h("li", null, h("button", {
        type: "button", class: "sw-step" + (cur ? " is-current" : "") + (done ? " is-done" : ""), "data-step": step,
        "aria-current": cur ? "step" : null, onclick: function () { if (step !== S.step) leave(step); }
      }, [
        h("span", { class: "sw-step-num", "aria-hidden": "true", text: done && !cur ? "✓" : String(i + 1) }),
        h("span", { class: "sw-step-text" }, [
          h("span", { class: "sw-step-label", text: label(step) }),
          h("span", { class: "sw-step-sub", text: stepSummary(step) })
        ])
      ])));
    });
  }

  // ───────── 页面骨架 ─────────

  function stepHead(step, desc) {
    var i = STEPS.indexOf(step);
    return h("div", { class: "sw-step-head" }, [
      h("div", { class: "sw-kicker", text: L("第 {n} 步，共 {m} 步", { n: i + 1, m: STEPS.length }) }),
      h("h2", { class: "sw-title", id: "sw-title", text: label(step) }),
      desc ? h("p", { class: "sw-desc", text: desc }) : null
    ]);
  }

  function renderNotice() {
    noticeEl.textContent = "";
    if (readonly()) {
      noticeEl.appendChild(h("div", { class: "ui-banner ui-banner-warn" }, h("span", { class: "ui-banner-text",
        text: L("预览模式（tsen web --preview）：可以看每一步，但不写配置。") })));
    } else if (S.setup && S.setup.exists && S.setup.completed && S.step !== "finish" && !S.done) {
      noticeEl.appendChild(h("div", { class: "ui-banner ui-banner-info" }, h("span", { class: "ui-banner-text",
        text: L("向导已经走完过：可以再走一遍，每一步的改动照常保存。") })));
    } else if (!S.setup || !S.setup.exists) {
      noticeEl.appendChild(h("div", { class: "ui-banner ui-banner-info" }, h("span", { class: "ui-banner-text",
        text: L("重新走一遍向导：每一步的改动照常保存，跳过的步骤不改。") })));
    }
  }

  function render() {
    renderSteps();
    renderNotice();
    if (S.loadError) {
      bodyEl.textContent = "";
      holdingsEl.hidden = true;
      bodyEl.appendChild(h("div", { class: "ui-banner ui-banner-warn" }, [
        h("span", { class: "ui-banner-text", text: L("向导没有载入：{e}", { e: S.loadError }) }),
        h("span", { class: "ui-banner-actions" }, h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("重试"),
          onclick: function () { load().then(render); } }))
      ]));
      renderFoot();
      return;
    }
    renderBody();
    renderFoot();
  }

  function renderBody() {
    var step = S.step;
    holdingsEl.hidden = step !== "holdings";
    bodyEl.textContent = "";
    var parts = step === "basics" ? renderBasics() : step === "holdings" ? renderHoldings() : step === "llm" ? renderLLM()
      : step === "notify" ? renderNotify() : step === "sources" ? renderSources() : renderFinish();
    add(bodyEl, parts);
    root.setAttribute("data-current", step);
  }

  function renderFoot() {
    var i = STEPS.indexOf(S.step);
    prevBtn.hidden = i <= 0;
    skipBtn.hidden = S.step === "finish" || S.step === "holdings";
    var last = S.step === "finish";
    nextBtn.disabled = S.busy || !!S.loadError || (last && (!!S.done || readonly()));
    nextBtn.textContent = "";
    if (S.busy) nextBtn.appendChild(h("span", { class: "ui-spinner" }));
    nextBtn.appendChild(document.createTextNode(last ? finishLabel() : S.step === "holdings" ? L("下一步") : L("保存，下一步")));
    if (readonly() && !last) nextBtn.textContent = L("下一步");
    prevBtn.disabled = S.busy;
    skipBtn.disabled = S.busy;
    skipAllBtn.hidden = readonly() || last || (S.setup && S.setup.completed && S.setup.exists);
  }
  function finishLabel() {
    if (setupMode() && T.native.available) return L("启动盯盘");
    return L("完成向导");
  }
  function footError(msg) {
    footMsg.textContent = msg || "";
    footMsg.className = "sw-foot-msg" + (msg ? " ui-status-err" : "");
  }

  // ───────── 切换步骤 ─────────

  function enter(step, opts) {
    if (STEPS.indexOf(step) < 0) step = "basics";
    var from = S.step;
    if (from === "notify" && step !== "notify") dropBind();
    if (from === "basics" && step !== "basics") restoreUpColor();
    S.step = step;
    S.errors = {};
    footError("");
    if (!(opts && opts.keepDraft)) delete S.draft[step];
    if (step === "llm") S.lm = null;
    if (step === "finish" && !(opts && opts.keepChecks)) S.checks = null;
    if (location.hash.slice(1) !== step) history.replaceState(null, "", "#" + step);
    if (!readonly() && S.setup && S.setup.step !== step && step !== "finish") {
      api("POST", "/api/setup/step", { step: step }).then(function (r) {
        if (r.ok && r.data && S.setup) { S.setup.step = r.data.step; S.setup.exists = r.data.exists; }
      });
    }
    render();
    if (scroller) scroller.scrollTop = 0;
    var t = document.getElementById("sw-title");
    if (t && opts && opts.focus) { t.setAttribute("tabindex", "-1"); t.focus({ preventScroll: true }); }
  }
  // 换步骤前重读一次（持仓页写过配置、飞书绑定写过 .env……），这一步没保存的输入丢掉
  function leave(step) {
    if (S.busy) return;
    S.busy = true;
    renderFoot();
    load().then(function () {
      S.busy = false;
      enter(step, { focus: true });
    });
  }
  function nextStep() { return STEPS[Math.min(STEPS.indexOf(S.step) + 1, STEPS.length - 1)]; }
  function prevStep() { return STEPS[Math.max(STEPS.indexOf(S.step) - 1, 0)]; }

  // 保存这一步：body 为 null 时直接去下一步
  // 这一步点了“保存，下一步”：记进 setup.json 的 confirmed（值和示例一样也算设置过，例如时区本来就是 America/New_York）
  function confirmThenLeave(step, to) {
    if (readonly()) { leave(to); return; }
    S.busy = true;
    renderFoot();
    var done = function () { S.busy = false; leave(to); };
    api("POST", "/api/setup/step", { step: step, confirmed: [step] }).then(done, done);
  }

  function saveThen(body, after, confirm) {
    var go = function (to) { if (confirm) confirmThenLeave(S.step, to); else leave(to); };
    if (!body || readonly()) { go(after || nextStep()); return; }
    S.busy = true; S.errors = {};
    footError("");
    renderFoot();
    body.expect_base = S.cfg.base;
    api("POST", "/api/settings/save", body).then(function (r) {
      S.busy = false;
      if (r.ok && r.data && r.data.ok !== false) {
        if (r.data.note) T.toast(r.data.note);
        if (T.refreshStatus) T.refreshStatus();
        if (body.patch && body.patch["web.up_color"]) commitUpColor(body.patch["web.up_color"]);
        go(after || nextStep());
        return;
      }
      var d = r.data || {};
      if (r.status === 409 && d.reload) {
        renderFoot();
        confirmModal({ title: L("配置文件在别处被改过"), body: L("从别的地方（另一个窗口、手工编辑）改过配置。重新载入后再改这一步。"),
                       ok: L("重新载入"), cancel: L("先不") }).then(function (yes) {
          if (yes) load().then(function () { enter(S.step); });
        });
        return;
      }
      if (d.key) S.errors[d.key] = errText(r);
      if (d.secrets_saved && d.secrets_saved.length) {  // 密钥写好了、别的没写：重读，输入框里已保存的那几个不用再填
        load().then(function () { renderSteps(); });
      }
      footError(errText(r));
      renderBody();
      renderFoot();
    });
  }

  function onNext() {
    if (S.busy) return;
    var step = S.step;
    if (step === "finish") { finish(); return; }
    var body;
    try {
      body = step === "basics" ? basicsBody() : step === "llm" ? llmBody() : step === "notify" ? notifyBody()
        : step === "sources" ? sourcesBody() : null;
    } catch (err) {
      footError(err.message);
      renderBody();
      renderFoot();
      return;
    }
    saveThen(body, null, step === "basics");
  }

  // ───────── 1. 基本 ─────────

  function browserTz() {
    try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (e) { return ""; }
  }
  function tzKnown(tz) {
    try { new Intl.DateTimeFormat("en", { timeZone: tz }); return true; } catch (e) { return false; }
  }
  var tzNames = null;
  function allTz() {
    if (tzNames) return tzNames;
    try { tzNames = Intl.supportedValuesOf ? Intl.supportedValuesOf("timeZone") : []; } catch (e) { tzNames = []; }
    return tzNames;
  }
  function basicsDraft() {
    if (!S.draft.basics) {
      var d = info("basics"), bt = browserTz();
      var tz = d.timezone || "";
      if (d.timezone_is_example && bt) tz = bt;  // 配置里还是示例的时区：先填这台电脑的
      var up = (field("web.up_color") || {}).value || d.up_color || "red";
      S.draft.basics = { tz: tz, up: up };
    }
    return S.draft.basics;
  }
  function setLang(to) {
    if (to === T.lang) return;
    document.cookie = "tsen_lang=" + to + "; path=/; max-age=" + (400 * 86400) + "; samesite=lax";
    var url = new URL(location.href);
    url.searchParams.delete("lang");
    location.replace(url.toString());
  }
  function previewUp(v) { document.documentElement.dataset.up = v; }
  function restoreUpColor() {
    var html = document.documentElement, saved = null;
    try { saved = localStorage.getItem("tsen.up"); } catch (e) { saved = null; }
    html.dataset.up = saved || html.dataset.upDefault || "red";
  }
  function commitUpColor(v) {
    var html = document.documentElement;
    html.dataset.up = v;
    html.dataset.upDefault = v;
    if (T.store) T.store.set("tsen.up", null);  // 网页导航栏里临时切换的记录让位给刚保存的设置
  }

  function renderBasics() {
    var d = basicsDraft(), ro = readonly(), bt = browserTz();
    var langSeg = h("div", { class: "ui-seg", role: "radiogroup", "aria-label": L("界面语言") });
    // 语言名用它自己的文字（两种界面下都一样）
    [["zh", "\u4e2d\u6587"], ["en", "English"]].forEach(function (o) {
      langSeg.appendChild(h("button", { type: "button", role: "radio", "aria-checked": T.lang === o[0] ? "true" : "false", lang: o[0] === "zh" ? "zh-CN" : "en",
                                        text: o[1], onclick: function () { setLang(o[0]); } }));
    });
    var list = allTz();
    var dl = h("datalist", { id: "sw-tz-list" }, COMMON_TZ.concat(list.filter(function (n) { return COMMON_TZ.indexOf(n) < 0; })).map(function (n) {
      return h("option", { value: n });
    }));
    var tzErr = S.errors.timezone;
    var tzInput = h("input", { class: "ui-input ui-input-mono" + (tzErr ? " is-invalid" : ""), id: "sw-tz", list: "sw-tz-list", autocomplete: "off",
                               spellcheck: "false", value: d.tz, disabled: ro, placeholder: "Asia/Shanghai", "aria-label": L("时区"),
                               oninput: function () { d.tz = tzInput.value.trim(); delete S.errors.timezone; tzMsg.textContent = ""; } });
    var tzMsg = h("div", { class: "ui-row-status" }, tzErr ? h("div", { class: "ui-status-err", role: "alert", text: tzErr }) : null);
    var cfgTz = info("basics").timezone;
    var tzMeta = h("div", { class: "ui-row-meta" }, [
      bt ? h("span", { text: L("这台电脑：{tz}", { tz: bt }) }) : null,
      bt && bt !== d.tz && !ro ? h("button", { type: "button", class: "ui-link", text: L("用它"), onclick: function () { d.tz = bt; tzInput.value = bt; } }) : null,
      info("basics").timezone_is_example ? badge(L("配置里是示例的 {tz}", { tz: cfgTz }), "warn") : null
    ]);

    var upField = field("web.up_color");
    var upChoices = (upField && upField.choices && upField.choices.length) ? upField.choices
      : [{ value: "red", label: L("红涨绿跌") }, { value: "green", label: L("绿涨红跌") }];
    var upBox = h("div", { class: "sw-tiles sw-tiles-2", role: "radiogroup", "aria-label": L("涨跌颜色") }, upChoices.map(function (c) {
      return h("button", { type: "button", role: "radio", class: "sw-tile sw-up-tile", "data-up": c.value, "aria-checked": d.up === c.value ? "true" : "false",
                           disabled: ro, onclick: function () {
                             d.up = c.value;
                             previewUp(c.value);
                             Array.prototype.forEach.call(upBox.children, function (b) { b.setAttribute("aria-checked", b.getAttribute("data-up") === c.value ? "true" : "false"); });
                           } }, [
        h("span", { class: "sw-tile-title", text: c.label }),
        h("span", { class: "sw-up-sample" }, [h("span", { class: "sw-up-pos sw-up-" + c.value, text: "+2.4%" }), h("span", { class: "sw-up-neg sw-up-" + c.value, text: "−1.8%" })])
      ]);
    }));

    return [
      stepHead("basics", L("界面语言、时区和涨跌颜色。")),
      h("div", { class: "ui-card" }, h("div", { class: "ui-rows" }, [
        h("div", { class: "ui-row" }, [
          h("div", { class: "ui-row-text" }, [h("div", { class: "ui-row-label", text: L("界面语言") }),
            h("div", { class: "ui-row-help", text: L("网页上的文字。推送、简报、归因的正文是中文。切换后页面会刷新，和导航栏里的“中 / EN”是同一个开关。") })]),
          h("div", { class: "ui-row-control" }, langSeg)
        ]),
        h("div", { class: "ui-row" + (tzErr ? " is-error" : ""), "data-field": "timezone" }, [
          h("div", { class: "ui-row-text" }, [h("label", { class: "ui-row-label", for: "sw-tz", text: L("时区") }),
            h("div", { class: "ui-row-help", text: L("推送里的时间、定时简报和事件汇总都按这个时区。一般和这台电脑的一样；可以输入搜索，例如 Shanghai、Chicago。") }),
            tzMeta, tzMsg]),
          h("div", { class: "ui-row-control" }, [tzInput, dl])
        ]),
        h("div", { class: "ui-row ui-row-stack", "data-field": "web.up_color" }, [
          h("div", { class: "ui-row-text" }, [h("div", { class: "ui-row-label", text: L("涨跌颜色") }),
            h("div", { class: "ui-row-help", text: L("红涨绿跌是 A 股、港股的习惯，绿涨红跌是美股的习惯。") })]),
          h("div", { class: "ui-row-control" }, upBox)
        ])
      ]))
    ];
  }

  function basicsBody() {
    var d = basicsDraft(), patch = {};
    var tzf = field("timezone"), upf = field("web.up_color");
    if (!d.tz) { S.errors.timezone = L("请填写时区"); throw new Error(S.errors.timezone); }
    // 没改就不查；改了只要浏览器认得（各家的 supportedValuesOf 只列一种写法：Chrome 没有 Asia/Kolkata、WebKit 没有 Asia/Calcutta），
    // 最终以后端为准（不认识时 400、key = timezone，照样显示在这一行）
    if (!(tzf && d.tz === tzf.value) && !tzKnown(d.tz)) {
      S.errors.timezone = L("不认识的时区 {tz}：从下拉里选一个（IANA 名称，例如 Asia/Shanghai）", { tz: d.tz });
      throw new Error(S.errors.timezone);
    }
    if (tzf && d.tz !== tzf.value) patch.timezone = d.tz;
    if (upf && d.up !== upf.value) patch["web.up_color"] = d.up;
    return Object.keys(patch).length ? { patch: patch } : null;
  }

  // ───────── 2. 我的股票（持仓页嵌在 #sw-holdings 里） ─────────

  function renderHoldings() {
    var d = info("holdings");
    return [
      stepHead("holdings", L("要盯的股票。输入代码查一下，可以让它自动找联动（同业、基准、夜间信号），出方案、你确认后才写入；也可以直接添加，以后在“持仓”页再找联动。")),
      h("div", { class: "ui-banner ui-banner-info sw-tight" }, [
        h("span", { class: "ui-banner-text" }, [
          d.only_example ? h("div", { text: L("现在的 {s} 是示例：不想盯它就删掉（卡片右下角的“删除”）。", { s: (d.examples || []).join(", ") }) }) : null,
          h("div", { text: d.empty_note || L("一只都不加也能用：只剩宏观快照和宏观日程。") })
        ])
      ])
    ];
  }

  // ───────── 3. 大模型 ─────────

  function llmDraft() {
    if (!S.draft.llm) {
      var d = info("llm");
      var choice = d.configured ? "keep" : (["lmstudio", "claude", "openai", "none"].indexOf(d.choice) >= 0 ? d.choice : "lmstudio");
      var lm = firstProvider("lmstudio"), cl = cloudProvider("claude"), oa = cloudProvider("openai");
      S.draft.llm = {
        choice: choice, lmModel: lm ? lm.model || "" : "", lmTouched: false,
        claudeModel: cl && cl.model ? cl.model : "claude-sonnet-5-5", claudeKey: "",
        openaiModel: oa && oa.model ? oa.model : "gpt-5-mini", openaiKey: "",
        webSearch: !!d.web_search
      };
    }
    return S.draft.llm;
  }

  function renderLLM() {
    var d = info("llm"), st = llmDraft(), ro = readonly();
    var cards = [];
    if (d.configured) cards.push(["keep", L("保持不变"), L("沿用现在的设置（下面列着每个任务用的模型）。"), null]);
    cards.push(["lmstudio", L("本机 LM Studio"), L("免费，不出电脑。要一台内存够大的 Mac（27B 的模型约 20 GB）。"), [L("免费"), "ok"]]);
    cards.push(["claude", "Claude", L("Anthropic 的云端模型，写得最好；按用量计费。"), [L("按量计费"), "warn"]]);
    cards.push(["openai", "OpenAI", L("OpenAI 的云端模型；按用量计费。"), [L("按量计费"), "warn"]]);
    cards.push(["none", L("先不用"), L("简报只列标题、归因只列新闻；以后随时能在设置里加。"), null]);
    var grid = h("div", { class: "sw-tiles sw-tiles-llm", role: "radiogroup", "aria-label": L("大模型") }, cards.map(function (c) {
      return h("button", { type: "button", role: "radio", class: "sw-tile", "data-choice": c[0], "aria-checked": st.choice === c[0] ? "true" : "false",
                           disabled: ro && st.choice !== c[0], onclick: function () {
                             if (st.choice === c[0]) return;
                             st.choice = c[0]; footError(""); S.errors = {};
                             renderBody();
                           } }, [
        h("span", { class: "sw-tile-top" }, [h("span", { class: "sw-tile-title", text: c[1] }), c[3] ? badge(c[3][0], c[3][1]) : null]),
        h("span", { class: "sw-tile-sub", text: c[2] })
      ]);
    }));
    var panel = st.choice === "keep" ? keepPanel() : st.choice === "lmstudio" ? lmPanel() : st.choice === "claude" ? cloudPanel("claude")
      : st.choice === "openai" ? cloudPanel("openai") : nonePanel();
    return [stepHead("llm", L("写简报、分析异动原因、汇总事件、回答提问用哪个模型。")), grid, panel];
  }

  function runningList() {
    var d = info("llm");
    var rt = d.running_text || {}, labels = d.task_labels || {};
    return h("dl", { class: "sw-facts" }, TASKS.map(function (t) {
      return [h("dt", { text: labels[t] || t }), h("dd", { text: rt[t] || "—" })];
    }));
  }
  function keepPanel() {
    return h("div", { class: "ui-card sw-panel" }, [
      h("div", { class: "ui-card-h" }, h("div", null, [h("h3", { class: "ui-card-title", text: L("现在的设置") }),
        h("div", { class: "ui-card-sub", text: L("要调整顺序、加备用模型，到“设置 → 大模型”。") })])),
      h("div", { class: "ui-card-b" }, runningList())
    ]);
  }
  function nonePanel() {
    return h("div", { class: "ui-card sw-panel" }, [
      h("div", { class: "ui-card-h" }, h("h3", { class: "ui-card-title", text: L("不用大模型时") })),
      h("div", { class: "ui-card-b" }, h("ul", { class: "sw-bullets" }, [
        h("li", { text: L("简报：只列新闻标题和行情。") }),
        h("li", { text: L("异动归因：按离异动的远近列新闻，加上板块拆分。") }),
        h("li", { text: L("事件汇总：只发列表。") }),
        h("li", { text: L("对话：不能提问。") })
      ]))
    ]);
  }

  function lmProvider() {
    var p = firstProvider("lmstudio");
    if (p) return { name: p.name, cfg: clone(p.config || {}) };
    return { name: uniqueName("local"), cfg: { kind: "openai_compat", base_url: "http://127.0.0.1:1234/v1", lmstudio: {} }, isNew: true };
  }
  function lmPanel() {
    var st = llmDraft(), ro = readonly();
    var box = h("div", { class: "ui-card-b sw-lm" });
    var retry = h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("重新检测"), onclick: function () { S.lm = null; renderBody(); } });
    var card = h("div", { class: "ui-card sw-panel", "data-panel": "lmstudio" }, [
      h("div", { class: "ui-card-h" }, [h("div", null, [h("h3", { class: "ui-card-title", text: L("本机 LM Studio") }),
        h("div", { class: "ui-card-sub", text: L("模型在这台电脑上运行：不要 key、不出电脑。推荐上下文 ≥ 32k 的指令模型（例如 Qwen 27B）。") })]),
        h("div", { class: "ui-card-actions" }, retry)]),
      box
    ]);
    if (!S.lm) {
      box.appendChild(h("div", { class: "sw-check sw-check-muted" }, [h("span", { class: "ui-spinner" }), h("span", { text: L("正在查看 LM Studio…") })]));
      var lp = lmProvider();
      var url = "/api/settings/lmstudio" + (lp.cfg.base_url ? "?base_url=" + encodeURIComponent(lp.cfg.base_url) : "");
      var mine = S.lm = { pending: true };  // 只认这一次的结果：中途点了“重新检测”、离开又回来时旧的作废
      api("GET", url).then(function (res) {
        if (S.step !== "llm" || S.lm !== mine) return;
        S.lm = res;
        if (llmDraft().choice === "lmstudio") renderBody();
      });
      return card;
    }
    if (S.lm.pending) {
      box.appendChild(h("div", { class: "sw-check sw-check-muted" }, [h("span", { class: "ui-spinner" }), h("span", { text: L("正在查看 LM Studio…") })]));
      return card;
    }
    var res = S.lm, d = res.data || {};
    if (!res.ok) {
      box.appendChild(h("div", { class: "ui-banner ui-banner-warn" }, h("span", { class: "ui-banner-text", text: errText(res) })));
      return card;
    }
    if (!d.running) {
      if (d.installed === false) {
        box.appendChild(h("div", { class: "ui-banner ui-banner-warn" }, [
          h("span", { class: "ui-banner-text", text: L("这台电脑上没找到 LM Studio。它免费、在本机运行模型，不用 key。装好、下载一个模型后点“重新检测”。") }),
          h("span", { class: "ui-banner-actions" }, h("a", { class: "ui-btn ui-btn-sm ui-btn-primary", href: d.download_url || "https://lmstudio.ai",
                                                            target: "_blank", rel: "noopener noreferrer", text: L("去 lmstudio.ai 下载") }))
        ]));
      } else if (d.installed) {
        box.appendChild(h("div", { class: "ui-banner ui-banner-info" }, h("span", { class: "ui-banner-text",
          text: L("LM Studio 装好了，但本机服务没开：打开 LM Studio；不开也行，盯盘要用时会自动启动它。") })));
      } else {
        box.appendChild(h("div", { class: "ui-banner ui-banner-warn" }, h("span", { class: "ui-banner-text",
          text: L("没查到 LM Studio 的状态") + (d.error ? L("：") + d.error : "") })));
      }
    }
    var models = (d.models || []).filter(function (x) { return !x.type || x.type === "llm" || x.type === "vlm"; });
    var minCtx = d.min_context || 32768;
    if (models.length) {
      var ids = models.map(function (x) { return x.id; });
      if (!st.lmTouched && ids.indexOf(st.lmModel) < 0) {
        var loaded = models.filter(function (x) { return x.state === "loaded"; })[0];
        st.lmModel = (loaded || models[0]).id;
      }
      var listEl = h("div", { class: "sw-models", role: "radiogroup", "aria-label": L("模型") }, models.map(function (x) {
        var short = x.max_context_length && x.max_context_length < minCtx;
        var inp = h("input", { type: "radio", name: "sw-lm-model", value: x.id, checked: x.id === st.lmModel, disabled: ro,
                               onchange: function () { st.lmModel = x.id; st.lmTouched = true; delete S.errors.lm; } });
        return h("label", { class: "sw-model" + (x.id === st.lmModel ? " is-on" : ""), "data-model": x.id }, [inp,
          h("span", { class: "sw-model-text" }, [
            h("span", { class: "sw-model-id", text: x.id }),
            h("span", { class: "sw-model-meta" }, [
              x.state === "loaded" ? badge(L("已加载"), "ok") : null,
              x.max_context_length ? badge(L("最长上下文 {n}", { n: fmtCtx(x.max_context_length) }), short ? "warn" : "muted") : null,
              x.quantization ? badge(x.quantization, "outline") : null,
              short ? h("span", { class: "ui-status-warn", text: L("上下文偏短：简报的提示词比较长") }) : null
            ])
          ])
        ]);
      }));
      listEl.addEventListener("change", function () {
        Array.prototype.forEach.call(listEl.querySelectorAll(".sw-model"), function (el) {
          el.classList.toggle("is-on", el.getAttribute("data-model") === st.lmModel);
        });
      });
      box.appendChild(listEl);
    } else {
      if (d.running) box.appendChild(h("div", { class: "ui-banner ui-banner-info" }, h("span", { class: "ui-banner-text",
        text: L("LM Studio 里还没有下载模型：在 LM Studio 里搜索、下载一个（例如 Qwen 27B），再点“重新检测”。") })));
      var mi = h("input", { class: "ui-input ui-input-mono", type: "text", value: st.lmModel, disabled: ro, placeholder: "qwen/…", spellcheck: "false",
                            "aria-label": L("模型"), oninput: function () { st.lmModel = mi.value.trim(); st.lmTouched = true; } });
      box.appendChild(h("label", { class: "ui-field" }, [h("span", { class: "ui-field-label", text: L("模型 ID") }), mi,
        h("span", { class: "ui-field-help", text: L("和 LM Studio 里显示的一样；第一次用到时会自动加载。") })]));
    }
    if (S.errors.lm) box.appendChild(h("div", { class: "ui-status-err", role: "alert", text: S.errors.lm }));
    box.appendChild(h("div", { class: "sw-test-row" }, [
      testButton("lm", function () {
        if (!st.lmModel) { setTest("lm", { error: L("先选一个模型") }); return; }
        var lp = lmProvider();
        lp.cfg.model = st.lmModel;
        llmTest("lm", lp.name, lp.cfg);
      }),
      h("span", { class: "sw-hint", text: L("真的加载这个模型、让它回一句话：第一次可能要一两分钟。") })
    ]));
    box.appendChild(testSlot("lm"));
    return card;
  }

  function cloudPanel(type) {
    var st = llmDraft(), ro = readonly();
    var claude = type === "claude";
    var p = cloudProvider(type);
    var env = (p && p.api_key_env) || (claude ? "ANTHROPIC_API_KEY" : "OPENAI_API_KEY");
    var row = secretRow(env) || {};
    var keyProp = claude ? "claudeKey" : "openaiKey", modelProp = claude ? "claudeModel" : "openaiModel";
    var keyErr = S.errors[env] || S.errors["key:" + type];
    var keyInput = h("input", { class: "ui-input ui-input-mono" + (keyErr ? " is-invalid" : ""), type: "password", autocomplete: "off", spellcheck: "false",
                                "data-1p-ignore": "true", "data-lpignore": "true", value: st[keyProp], disabled: ro, "data-secret": env,
                                placeholder: row.set ? (row.tail ? L("已填 · 末 4 位 {t}（留空 = 不改）", { t: row.tail }) : L("已填（留空 = 不改）")) : L("还没填"),
                                oninput: function () { st[keyProp] = keyInput.value.trim(); } });
    var modelInput = h("input", { class: "ui-input ui-input-mono", type: "text", value: st[modelProp], disabled: ro, spellcheck: "false",
                                  oninput: function () { st[modelProp] = modelInput.value.trim(); } });
    var link = row.link || (claude ? "https://console.anthropic.com" : "https://platform.openai.com");
    var kids = [
      h("div", { class: "sw-form" }, [
        h("label", { class: "ui-field" }, [
          h("span", { class: "ui-field-label" }, ["API key", row.set ? h("span", { class: "ui-badge ui-badge-ok sw-inline-badge", text: L("已填") }) : null]),
          keyInput,
          h("span", { class: "ui-field-help" }, [L("保存在数据文件夹的 .env（{env}），不进配置文件、不回显。", { env: env }) + " ",
            h("a", { class: "ui-link", href: link, target: "_blank", rel: "noopener noreferrer", text: L("去申请 ↗") })]),
          keyErr ? h("span", { class: "ui-status-err", role: "alert", text: keyErr }) : null
        ]),
        h("label", { class: "ui-field" }, [h("span", { class: "ui-field-label", text: L("模型") }), modelInput,
          h("span", { class: "ui-field-help", text: claude ? L("默认 claude-sonnet-5-5；想更仔细（也更贵）可以换 Opus。") : L("模型 ID，例如 gpt-5-mini。") })])
      ])
    ];
    if (claude) {
      var ws = h("input", { type: "checkbox", checked: st.webSearch, disabled: ro, onchange: function () { st.webSearch = ws.checked; } });
      kids.push(h("div", { class: "sw-switch-row" }, [
        h("label", { class: "ui-switch" }, [ws, h("span", { class: "ui-switch-track" })]),
        h("div", null, [h("div", { class: "sw-switch-label", text: L("归因时联网检索") }),
          h("div", { class: "ui-row-help", text: L("让 Claude 在分析异动原因时用服务器端检索补充新闻：更容易找到原因，但每次检索另外计费。关掉只用程序收集的新闻。") })])
      ]));
    }
    kids.push(h("div", { class: "sw-test-row" }, [
      testButton(type, function () {
        var name = p ? p.name : type;
        var cfg = cloudCfg(type);
        var key = st[keyProp] || undefined;
        if (!key && !row.set) { setTest(type, { error: L("先填 API key") }); return; }
        llmTest(type, name, cfg, key);
      }),
      h("span", { class: "sw-hint", text: L("用这个 key 和模型发一句话试试（会产生一点点费用）。") })
    ]));
    kids.push(testSlot(type));
    return h("div", { class: "ui-card sw-panel", "data-panel": type }, [
      h("div", { class: "ui-card-h" }, h("div", null, [h("h3", { class: "ui-card-title", text: claude ? "Claude" : "OpenAI" }),
        h("div", { class: "ui-card-sub", text: claude ? L("在 console.anthropic.com 建一个 API key；按用量计费。") : L("在 platform.openai.com 建一个 API key；按用量计费。") })])),
      h("div", { class: "ui-card-b sw-stack" }, kids)
    ]);
  }
  function cloudCfg(type) {
    var st = llmDraft(), p = cloudProvider(type);
    var cfg = p ? clone(p.config || {}) : {};
    if (type === "claude") {
      if (!p) {  // 新建：和示例配置的 anthropic 档案一样（Sonnet、思考深度 low、可以联网检索）
        cfg.api_key_env = "ANTHROPIC_API_KEY";
        cfg.effort = "low";
        cfg.web_search_tool = "web_search_20260209";
      }
      cfg.kind = "anthropic";
      cfg.model = st.claudeModel || "claude-sonnet-5-5";
    } else {
      cfg.kind = "openai_compat";
      cfg.base_url = cfg.base_url || "https://api.openai.com/v1";
      cfg.model = st.openaiModel;
    }
    return cfg;
  }

  function llmBody() {
    var st = llmDraft();
    if (st.choice === "keep") return null;
    var provs = {};
    providers().forEach(function (p) { provs[p.name] = clone(p.config || {}); });
    var tasks = {}, body = { llm: {} };
    var use = null;
    if (st.choice === "lmstudio") {
      if (!st.lmModel) { S.errors.lm = L("先选一个模型（或者选“先不用”）"); throw new Error(S.errors.lm); }
      var lp = lmProvider();
      lp.cfg.model = st.lmModel;
      provs[lp.name] = lp.cfg;
      use = lp.name;
    } else if (st.choice === "claude" || st.choice === "openai") {
      var type = st.choice, p = cloudProvider(type);
      var name = p ? p.name : uniqueName(type === "claude" ? "anthropic" : type);
      var env = (p && p.api_key_env) || (type === "claude" ? "ANTHROPIC_API_KEY" : "OPENAI_API_KEY");
      var key = type === "claude" ? st.claudeKey : st.openaiKey;
      var row = secretRow(env);
      if (!key && !(row && row.set)) { S.errors["key:" + type] = L("先填 API key（或者选“先不用”）"); throw new Error(S.errors["key:" + type]); }
      var cfg = cloudCfg(type);
      if (!cfg.model) { throw new Error(L("请填写模型")); }
      provs[name] = cfg;
      if (key) { body.secrets = {}; body.secrets[env] = key; }
      use = name;
      if (type === "claude") {
        var wf = field("attribution.use_web_search");
        if (wf && !!wf.value !== st.webSearch) body.patch = { "attribution.use_web_search": st.webSearch };
      }
    }
    TASKS.forEach(function (t) { tasks[t] = use ? [use] : []; });
    if (use) body.llm.providers = provs;
    body.llm.tasks = tasks;
    return body;
  }

  // ───────── 4. 推送 ─────────

  function notifyDraft() {
    if (!S.draft.notify) S.draft.notify = { choice: info("notify").provider === "feishu" ? "feishu" : "console" };
    return S.draft.notify;
  }
  function dropBind() {
    if (S.bind) S.bind.destroy();
    S.bind = null; S.bindEl = null; S.rebind = false;
  }
  function renderNotify() {
    var st = notifyDraft(), d = info("notify"), ro = readonly();
    var opts = [
      ["console", L("只在 app 里看"), L("窗口的消息流就是收件箱：在这里看推送、提问。不用配置。")],
      ["feishu", L("飞书"), L("推到手机上，能直接回复提问。要在飞书开放平台建一个应用（十分钟左右）。")]
    ];
    var grid = h("div", { class: "sw-tiles sw-tiles-2", role: "radiogroup", "aria-label": L("推送渠道") }, opts.map(function (o) {
      return h("button", { type: "button", role: "radio", class: "sw-tile", "data-choice": o[0], "aria-checked": st.choice === o[0] ? "true" : "false",
                           disabled: ro && st.choice !== o[0], onclick: function () {
                             if (st.choice === o[0]) return;
                             st.choice = o[0]; footError("");
                             if (o[0] !== "feishu") dropBind();
                             renderBody();
                           } }, [
        h("span", { class: "sw-tile-top" }, h("span", { class: "sw-tile-title", text: o[1] })),
        h("span", { class: "sw-tile-sub", text: o[2] })
      ]);
    }));
    var out = [stepHead("notify", L("异动快讯、简报、事件汇总推到哪里。")), grid];
    if (st.choice !== "feishu") return out;
    if (d.feishu_ready && !S.rebind) {
      var testRes = S.tests.feishuSend;
      out.push(h("div", { class: "ui-card sw-panel", "data-panel": "feishu-ready" }, [
        h("div", { class: "ui-card-h" }, [h("div", null, [h("h3", { class: "ui-card-title", text: L("飞书已经配好") }),
          h("div", { class: "ui-card-sub", text: L("App ID、App Secret 和会话都填好了。") })]),
          h("div", { class: "ui-card-actions" }, [
            h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("发测试消息"), disabled: !!(testRes && testRes.running) || !!d.feishu_blocked,
                          onclick: function () {
                            S.tests.feishuSend = { running: true }; renderBody();
                            window.TsenFeishuBind.sendTest().then(function (t) { S.tests.feishuSend = t; if (S.step === "notify") renderBody(); });
                          } }),
            h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("重新绑定"), disabled: ro,
                          onclick: function () { S.rebind = true; renderBody(); } })
          ])]),
        testRes && !testRes.running ? h("div", { class: "ui-card-b" }, h("div", { class: testRes.ok ? "ui-status-ok" : "ui-status-err", role: "status", text: testRes.text })) : null,
        d.provider !== "feishu" ? h("div", { class: "ui-card-b sw-muted", text: L("点“保存，下一步”把推送渠道切到飞书。") }) : null
      ]));
      return out;
    }
    if (!S.bindEl) {
      S.bindEl = h("div", { class: "sw-bind" });
      if (window.TsenFeishuBind) {
        // 绑定组件会写 .env / settings.yaml（notify.feishu_domain、确认后的 notify.provider）：重读，下一步保存时的 base 才对得上
        S.bind = window.TsenFeishuBind.mount(S.bindEl, {
          readonly: ro, askProvider: false, setProvider: true,
          onWrite: function () { refreshCfg(); },
          onBound: function () { footError(""); refreshCfg(); }
        });
      }
    }
    out.push(h("div", { class: "ui-card sw-panel", "data-panel": "feishu" }, [
      h("div", { class: "ui-card-h" }, [h("div", null, [h("h3", { class: "ui-card-title", text: L("绑定飞书") }),
        h("div", { class: "ui-card-sub", text: L("照左边的清单在飞书后台建好应用，填 App ID / Secret、点“连接”，再在飞书里给机器人发一句话：会话自动记下，不用手抄。") })]),
        h("div", { class: "ui-card-actions" }, h("button", { type: "button", class: "ui-btn ui-btn-ghost ui-btn-sm", text: L("稍后在设置里配置"), disabled: ro,
                                                           onclick: later }))]),
      h("div", { class: "ui-card-b" }, S.bindEl)
    ]));
    return out;
  }
  function later() {
    if (S.busy) return;
    notifyDraft().choice = "console";
    dropBind();
    var d = info("notify");
    saveThen(d.provider !== "console" ? { patch: { "notify.provider": "console" } } : null);
  }
  function notifyBody() {
    var st = notifyDraft(), d = info("notify");
    if (st.choice === "console") return d.provider !== "console" ? { patch: { "notify.provider": "console" } } : null;
    if (d.provider === "feishu" && d.feishu_ready) return null;
    if (d.feishu_ready) return { patch: { "notify.provider": "feishu" } };
    throw new Error(L("飞书还没绑定好：先完成“连接”和“确认绑定”，或者点“稍后在设置里配置”。"));
  }

  // ───────── 5. 数据源 ─────────

  function sourcesDraft() {
    if (!S.draft.sources) S.draft.sources = { email: (S.cfg && S.cfg.contact_email) || "", keys: {} };
    return S.draft.sources;
  }
  function keyInput(name, placeholderNew) {
    var st = sourcesDraft(), row = secretRow(name) || {}, ro = readonly();
    var err = S.errors[name];
    var i = h("input", { class: "ui-input ui-input-mono" + (err ? " is-invalid" : ""), type: "password", autocomplete: "off", spellcheck: "false",
                         "data-1p-ignore": "true", "data-lpignore": "true", "data-secret": name, value: st.keys[name] || "", disabled: ro,
                         placeholder: row.set ? (row.tail ? L("已填 · 末 4 位 {t}（留空 = 不改）", { t: row.tail }) : L("已填（留空 = 不改）")) : (placeholderNew || L("还没填")),
                         oninput: function () { st.keys[name] = i.value.trim(); } });
    return h("label", { class: "ui-field" }, [
      h("span", { class: "ui-field-label" }, [row.label || name, row.set ? h("span", { class: "ui-badge ui-badge-ok sw-inline-badge", text: L("已填") }) : null]),
      i,
      err ? h("span", { class: "ui-status-err", role: "alert", text: err }) : null
    ]);
  }
  function sourceCard(id, title, what, names, link, run) {
    return h("div", { class: "ui-card sw-source", "data-source": id }, [
      h("div", { class: "ui-card-h" }, [
        h("div", null, [h("h3", { class: "ui-card-title", text: title }), h("div", { class: "ui-card-sub", text: what })]),
        h("div", { class: "ui-card-actions" }, [
          link ? h("a", { class: "ui-btn ui-btn-sm ui-btn-ghost", href: link, target: "_blank", rel: "noopener noreferrer", text: L("去申请 ↗") }) : null,
          testButton(id, run)
        ])
      ]),
      h("div", { class: "ui-card-b sw-stack" }, [h("div", { class: "sw-form" }, names.map(function (n) { return keyInput(n); })), testSlot(id)])
    ]);
  }
  function renderSources() {
    var st = sourcesDraft(), d = info("sources"), ro = readonly();
    var sec = secretRow("SEC_EDGAR_USER_AGENT") || {}, bls = secretRow("BLS_USER_AGENT") || {};
    var cErr = S.errors.contact_email || S.errors.SEC_EDGAR_USER_AGENT || S.errors.BLS_USER_AGENT;
    var email = h("input", { class: "ui-input" + (cErr ? " is-invalid" : ""), type: "email", autocomplete: "email", value: st.email, disabled: ro,
                             placeholder: "you@example.com", "aria-label": L("联系邮箱"), "data-contact": "1",
                             oninput: function () { st.email = email.value.trim(); } });
    function val(name) { return sourcesDraft().keys[name] || undefined; }
    var out = [
      stepHead("sources", L("这几项都可以不填：不填的来源自动跳过，其余照常。以后在“设置 → 数据源”里也能填。")),
      h("div", { class: "ui-card sw-source", "data-source": "contact" }, [
        h("div", { class: "ui-card-h" }, h("div", null, [h("h3", { class: "ui-card-title", text: L("联系邮箱") }),
          h("div", { class: "ui-card-sub", text: L("美国证监会（SEC，美股公告）和劳工统计局（BLS，CPI / 非农等发布日程）要求请求里带联系邮箱：不填可能被限流，事件日历也会缺这些日程。只写进发给这两个官方网站的请求头。") })])),
        h("div", { class: "ui-card-b sw-stack" }, [
          h("div", { class: "sw-form" }, h("label", { class: "ui-field" }, [h("span", { class: "ui-field-label", text: L("邮箱") }), email,
            cErr ? h("span", { class: "ui-status-err", role: "alert", text: cErr }) : null])),
          h("div", { class: "ui-row-meta" }, [badge("SEC " + (sec.set ? L("已填") : L("未填")), sec.set ? "ok" : "muted"),
                                               badge("BLS " + (bls.set ? L("已填") : L("未填")), bls.set ? "ok" : "muted")])
        ])
      ]),
      sourceCard("finnhub", "Finnhub", L("填了：多一个公司新闻源和财报日历。不填：少一个新闻源，其余照常。"), ["FINNHUB_API_KEY"],
        (secretRow("FINNHUB_API_KEY") || {}).link || "https://finnhub.io", function () {
          var b = { target: "finnhub" }; if (val("FINNHUB_API_KEY")) b.key = val("FINNHUB_API_KEY"); quickTest("finnhub", b);
        }),
      sourceCard("alpaca", "Alpaca", L("填了：行情兜底、日线换成官方收盘价、美股成交量修补。不填：只用 Yahoo。免费账户即可。"),
        ["ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY"], (secretRow("ALPACA_API_KEY_ID") || {}).link || "https://alpaca.markets", function () {
          var b = { target: "alpaca" };
          if (val("ALPACA_API_KEY_ID")) b.key_id = val("ALPACA_API_KEY_ID");
          if (val("ALPACA_API_SECRET_KEY")) b.secret = val("ALPACA_API_SECRET_KEY");
          quickTest("alpaca", b);
        })
    ];
    if (d.has_korea) {
      out.push(sourceCard("dart", "OpenDART", L("填了：首尔代码（.KS / .KQ）的公告、业绩说明会时间、内部人交易计划。不填：没有这些。"), ["OPENDART_API_KEY"],
        (secretRow("OPENDART_API_KEY") || {}).link || "https://opendart.fss.or.kr", function () {
          var b = { target: "dart" }; if (val("OPENDART_API_KEY")) b.key = val("OPENDART_API_KEY"); quickTest("dart", b);
        }));
    }
    return out;
  }
  function sourcesBody() {
    var st = sourcesDraft(), body = {};
    var names = Object.keys(st.keys).filter(function (n) { return st.keys[n]; });
    if (names.length) { body.secrets = {}; names.forEach(function (n) { body.secrets[n] = st.keys[n]; }); }
    var before = (S.cfg && S.cfg.contact_email) || "";
    if (st.email !== before) body.contact_email = st.email;
    if (names.some(function (n) { return n.indexOf("ALPACA_") === 0; })) {
      var other = names.indexOf("ALPACA_API_KEY_ID") >= 0 ? "ALPACA_API_SECRET_KEY" : "ALPACA_API_KEY_ID";
      var row = secretRow(other);
      if (!st.keys[other] && !(row && row.set)) {
        S.errors[other] = L("Alpaca 的 Key ID 和 Secret 两项都要");
        throw new Error(S.errors[other]);
      }
    }
    return Object.keys(body).length ? body : null;
  }

  // ───────── 6. 检查并启动 ─────────

  function renderFinish() {
    if (!S.checks) loadChecks();
    var out = [stepHead("finish", L("逐组检查配置、密钥和数据源（不改配置）。有问题的可以回到那一步改，也可以先启动、以后在设置里修。"))];
    if (S.done) out.push(doneCard());
    out.push(summaryCard());
    out.push(checksCard());
    if (!S.done) out.push(startCard());
    return out;
  }
  function summaryCard() {
    var rows = ["basics", "holdings", "llm", "notify", "sources"].map(function (step) {
      return h("li", { class: "sw-sum-row" }, [
        h("span", { class: "sw-sum-k", text: label(step) }),
        h("span", { class: "sw-sum-v", text: stepSummary(step) || "—" }),
        h("button", { type: "button", class: "ui-link sw-sum-edit", text: L("修改"), onclick: function () { leave(step); } })
      ]);
    });
    return h("div", { class: "ui-card" }, [
      h("div", { class: "ui-card-h" }, h("h3", { class: "ui-card-title", text: L("你的设置") })),
      h("ul", { class: "sw-sum" }, rows)
    ]);
  }

  function loadChecks() {
    S.checks = { loading: true, groups: [], results: {}, available: true, seq: (S.checks && S.checks.seq || 0) + 1 };
    var my = S.checks;
    api("GET", "/api/settings/checks/groups").then(function (r) {
      if (S.checks !== my) return;
      my.loading = false;
      if (!r.ok || !r.data) { my.error = errText(r); redrawChecks(); return; }
      my.available = !!r.data.available;
      my.groups = r.data.groups || [];
      redrawChecks();
      if (!my.available) return;
      my.groups.forEach(function (g) {
        my.results[g.key] = { running: true };
        api("POST", "/api/settings/checks/" + encodeURIComponent(g.key), {}).then(function (res) {
          if (S.checks !== my) return;
          my.results[g.key] = res.ok && res.data ? { checks: res.data.checks || [] } : { error: errText(res) };
          redrawChecks();
        });
      });
      redrawChecks();
    });
  }
  function redrawChecks() {
    var box = root.querySelector("[data-checks]");
    if (!box) return;
    var nb = checksCard();
    box.parentNode.replaceChild(nb, box);
    var sc = root.querySelector("[data-start-note]");
    if (sc) { var fresh = startNote(); sc.parentNode.replaceChild(fresh, sc); }
  }
  function checkCounts() {
    var c = { bad: 0, warn: 0, running: 0 };
    if (!S.checks) return c;
    Object.keys(S.checks.results).forEach(function (k) {
      var r = S.checks.results[k];
      if (r.running) { c.running++; return; }
      if (r.error) { c.bad++; return; }
      (r.checks || []).forEach(function (x) { if (x.status === "bad") c.bad++; else if (x.status === "warn") c.warn++; });
    });
    return c;
  }
  function checksCard() {
    var c = S.checks || { loading: true, groups: [], results: {} };
    var counts = checkCounts();
    var summary = c.loading || counts.running ? h("span", { class: "sw-check-sum" }, [h("span", { class: "ui-spinner" }), L("检查中…")])
      : c.error || !c.available ? null
      : counts.bad ? badge(L("{n} 项有问题", { n: counts.bad }), "bad")
      : counts.warn ? badge(L("{n} 项要注意", { n: counts.warn }), "warn") : badge(L("都正常"), "ok");
    var body = h("div", { class: "sw-checks" });
    if (c.error) body.appendChild(h("div", { class: "ui-banner ui-banner-warn" }, h("span", { class: "ui-banner-text", text: c.error })));
    else if (!c.loading && !c.available) body.appendChild(h("div", { class: "ui-empty" }, L("这里跑不了体检：在设置模式（app 的设置窗口、tsen web --setup）或盯盘运行时的网页里才能跑。")));
    c.groups.forEach(function (g) {
      var r = c.results[g.key] || { running: true };
      var back = CHECK_STEP[g.key];
      var items = [];
      if (r.running) items.push(h("div", { class: "sw-check sw-check-muted" }, [h("span", { class: "ui-spinner" }), h("span", { class: "sw-check-detail", text: L("检查中…") })]));
      else if (r.error) items.push(h("div", { class: "sw-check sw-check-bad" }, [badge(L("出错了"), "bad"), h("div", { class: "sw-check-text" }, h("div", { class: "sw-check-detail", text: r.error }))]));
      else (r.checks || []).forEach(function (x) {
        var link = x.status === "bad" && back && back !== "finish" ? h("button", { type: "button", class: "ui-btn ui-btn-sm sw-check-back", "data-back": back,
          text: L("回到第 {n} 步", { n: STEPS.indexOf(back) + 1 }), title: label(back), onclick: function () { leave(back); } }) : null;
        items.push(checkView(x, link));
      });
      var worst = r.running ? "muted" : r.error ? "bad" : (r.checks || []).some(function (x) { return x.status === "bad"; }) ? "bad"
        : (r.checks || []).some(function (x) { return x.status === "warn"; }) ? "warn" : "ok";
      body.appendChild(h("details", { class: "ui-details sw-check-group", "data-check-group": g.key, open: worst === "bad" }, [
        h("summary", null, [h("span", { class: "ui-dot ui-dot-" + (worst === "muted" ? "accent" : worst) }), h("span", { class: "sw-group-label", text: g.label }),
          h("span", { class: "sw-group-count", text: r.running ? L("检查中…") : r.checks ? L("{n} 项", { n: r.checks.length }) : "" })]),
        h("div", { class: "sw-check-list" }, items)
      ]));
    });
    return h("div", { class: "ui-card", "data-checks": "1" }, [
      h("div", { class: "ui-card-h" }, [h("div", null, [h("h3", { class: "ui-card-title", text: L("体检") }),
        h("div", { class: "ui-card-sub", text: L("事件日历那一组会真的取一次数据（不写进正式库）；行情、新闻要联网，可能要十几秒。") })]),
        h("div", { class: "ui-card-actions" }, [summary,
          h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("重新检查"), disabled: !!(c.loading || counts.running),
                        onclick: function () { S.checks = null; loadChecks(); redrawChecks(); } })])]),
      body
    ]);
  }
  function startNote() {
    var counts = checkCounts();
    var txt = counts.bad && !counts.running ? L("有 {n} 项有问题：可以先启动，以后在“设置”里修；也可以回到那一步改。", { n: counts.bad }) : "";
    return h("div", { class: "sw-start-note ui-status-warn", "data-start-note": "1", text: txt });
  }
  function startCard() {
    var app = setupMode() && T.native.available;
    var body;
    if (app) {
      body = [h("p", { class: "sw-p", text: L("点下面的“启动盯盘”：app 会在后台启动盯盘服务（关掉窗口也照常盯盘），窗口切到总览。") })];
    } else if (setupMode()) {
      body = [h("p", { class: "sw-p", text: L("点“完成向导”记下向导走完了，然后启动盯盘：") }),
        h("pre", { class: "sw-cmd" }, h("code", { text: "tsen run" })),
        h("p", { class: "sw-p sw-muted", text: L("用 app 的话，在 app 的窗口或菜单栏里点“启动盯盘”。") })];
    } else {
      body = [h("p", { class: "sw-p", text: L("盯盘已经在运行：改过的设置能立即生效的已经生效，要重启才生效的会在页面顶部提示。") })];
    }
    return h("div", { class: "ui-card sw-start" }, [
      h("div", { class: "ui-card-h" }, h("h3", { class: "ui-card-title", text: app ? L("启动盯盘") : L("完成") })),
      h("div", { class: "ui-card-b" }, body.concat([startNote()]))
    ]);
  }
  function doneCard() {
    var embedded = !setupMode();
    return h("div", { class: "ui-banner ui-banner-ok sw-done", role: "status" }, [
      h("span", { class: "ui-dot ui-dot-ok" }),
      h("div", { class: "ui-banner-text" }, [
        h("div", { class: "sw-done-title", text: L("向导完成了") }),
        h("div", { text: embedded ? L("设置都已保存。") : L("现在运行 tsen run 启动盯盘（或者在 app 里点“启动盯盘”）。") })
      ]),
      h("span", { class: "ui-banner-actions" }, embedded ? h("a", { class: "ui-btn ui-btn-sm ui-btn-primary", href: "/", text: L("去总览") })
        : h("a", { class: "ui-btn ui-btn-sm", href: "/settings", text: L("打开设置") }))
    ]);
  }

  function overlay(on, title, sub, failed) {
    var box = document.getElementById("restart-overlay");
    if (!box) return;
    box.hidden = !on;
    document.body.classList.toggle("ui-modal-open", !!on);
    if (!on) return;
    document.getElementById("restart-overlay-title").textContent = title;
    document.getElementById("restart-overlay-sub").textContent = sub || "";
    document.getElementById("restart-overlay-spin").hidden = !!failed;
    var close = document.getElementById("restart-overlay-close");
    close.hidden = !failed;
    if (failed) close.focus();
  }

  function finish() {
    if (readonly() || S.done) return;
    S.busy = true;
    footError("");
    renderFoot();
    api("POST", "/api/setup/complete", {}).then(function (r) {
      if (!r.ok) { S.busy = false; footError(errText(r)); renderFoot(); return; }
      if (S.setup && r.data) { S.setup.completed = r.data.completed; S.setup.exists = r.data.exists; S.setup.step = r.data.step; }
      if (setupMode() && T.native.available) {
        overlay(true, L("正在启动盯盘…"), L("启动好以后窗口会切到总览"));
        T.native.call("start", {}, { timeout: START_WAIT }).then(function () {
          /* 外壳会停掉这个设置模式的网页、窗口换成总览：这里什么都不用做 */
        }, function (err) {
          S.busy = false;
          renderFoot();
          if (err && err.timeout) overlay(true, L("app 没有回应"), L("看一下菜单栏里的状态；盯盘可能已经在启动了。"), true);
          else overlay(true, L("没能启动盯盘"), (err && err.message) || "", true);
        });
        return;
      }
      S.busy = false;
      S.done = true;
      renderSteps();
      renderNotice();
      renderBody();
      renderFoot();
      if (scroller) scroller.scrollTop = 0;
    });
  }

  function skipAll() {
    if (readonly()) return;
    confirmModal({
      title: L("跳过向导？"),
      body: L("现在的设置照用（包括示例的持仓、只在 app 里看推送）。以后都能在“设置”和“持仓”里改。"),
      ok: L("跳过向导")
    }).then(function (yes) {
      if (!yes) return;
      api("POST", "/api/setup/skip", {}).then(function (r) {
        if (!r.ok) { T.toast(errText(r)); return; }
        leave("finish");
      });
    });
  }

  // ───────── 入口 ─────────

  prevBtn.addEventListener("click", function () { if (!S.busy) leave(prevStep()); });
  skipBtn.addEventListener("click", function () { if (!S.busy) { if (S.step === "basics") restoreUpColor(); leave(nextStep()); } });
  nextBtn.addEventListener("click", onNext);
  skipAllBtn.addEventListener("click", skipAll);
  window.addEventListener("hashchange", function () {
    var want = location.hash.slice(1);
    if (STEPS.indexOf(want) >= 0 && want !== S.step) leave(want);
  });
  // 持仓页写过配置（加 / 删 / 撤销）：步骤条上的摘要跟着变
  document.addEventListener("tsen:status", function () { if (S.step === "holdings") reloadSetup(); });

  load().then(function () {
    var want = location.hash.slice(1);
    var saved = root.getAttribute("data-step");
    enter(STEPS.indexOf(want) >= 0 ? want : STEPS.indexOf(saved) >= 0 ? saved : "basics");
  });
})();
