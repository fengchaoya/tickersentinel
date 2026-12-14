/* 设置页（/settings）：页面上的一切都从 JSON 接口来（GET /api/settings 等，见 web/pages/settings.py），这里只渲染和收集输入。
   - 左侧分组（#general、#llm……、#checks 体检；#pending = 第一个有待重启项的组），右侧是这一组的内容；分组旁的小圆点：未保存的改动 / 待重启。
   - 改动先记在 S（edits / secrets / contact / prov / tasks）里，底部保存条显示条数；保存 = plan（模态框列“改前 → 改后”）→ save。
   - 密钥只在保存请求里发出：输入框是 password、不回显已有的值（只有“已填 · 末 4 位”）；保存后整页数据重新载入，输入框清空。
   - 组件类来自 css/ui.css；文字一律 L("中文")（= tsen.t，英文在 i18n.en.js）。 */
(function () {
  "use strict";
  var root = document.getElementById("settings-root");
  if (!root || !window.tsen) return;
  var T = window.tsen;
  function L(s, v) { return T.t(s, v); }

  var RESET = { reset: true };  // “恢复默认”：保存时这一项发 null（从配置文件里删掉）
  var TASKS = ["brief", "attribution", "events", "chat"];
  var EXTRA_TASK = "scope";
  var SECRET_PAGE = { contact: "sources", llm: "llm", sources: "sources", notify: "notify" };
  var REFLOW = { "notify.provider": true };  // 改了要重画这一组（决定别的项显不显示）
  var POLL_MS = 1500;

  var S = {
    data: null, byKey: {}, edits: {}, secrets: {}, editing: {}, contact: undefined, prov: null, tasks: null,
    group: "general", errors: {}, tests: {}, checks: null, more: {}, rows: {}, drag: null, loading: false
  };

  var navEl = document.getElementById("st-nav");
  var topEl = document.getElementById("st-top");
  var bodyEl = document.getElementById("st-body");
  var saveBar = document.getElementById("st-savebar");
  var saveText = document.getElementById("st-savebar-text");
  var modalRoot = document.getElementById("st-modal-root");

  // ───────── 小工具 ─────────

  // h("div", {class: "x", text: "…", onclick: fn, "data-a": 1}, [子节点 / 文字])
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
  function same(a, b) { return JSON.stringify(a === undefined ? null : a) === JSON.stringify(b === undefined ? null : b); }
  function trunc(s, n) { s = String(s); return s.length > n ? s.slice(0, n - 1) + "…" : s; }
  function hasOwn(o, k) { return Object.prototype.hasOwnProperty.call(o, k); }

  function api(method, url, body) {
    var opts = { method: method, headers: {} };
    if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
    return T.fetch(url, opts).then(function (r) {
      return r.text().then(function (txt) {
        var data = null;
        try { data = txt ? JSON.parse(txt) : null; } catch (e) { data = null; }
        return { ok: r.ok, status: r.status, data: data, text: txt };
      });
    }, function (err) {
      return { ok: false, status: 0, data: null, text: String((err && err.message) || err) };
    });
  }
  function errText(res) {
    if (res.data && typeof res.data.detail === "string" && res.data.detail) return res.data.detail;
    return res.status ? L("请求失败（{s}）", { s: res.status }) : L("连不上网页服务");
  }

  function readonly() { return !S.data || !!S.data.readonly; }

  // ───────── 字段的值 ─────────

  function toList(v) {
    if (Array.isArray(v)) return v.map(function (x) { return String(x).trim(); }).filter(Boolean);
    if (v === null || v === undefined) return [];
    return String(v).split(/[,\uFF0C\s]+/).map(function (x) { return x.trim(); }).filter(Boolean);
  }
  // 比较用：按字段类型整理成一样的形状
  function norm(f, v) {
    if (v === RESET) return v;
    switch (f.kind) {
      case "bool": return !!v;
      case "int": case "float": {
        if (v === null || v === undefined) return null;
        if (typeof v === "number") return v;
        var s = String(v).trim();
        if (s === "") return f.nullable ? null : "";
        var n = Number(s);
        return isFinite(n) ? n : s;
      }
      case "list_str": return toList(v);
      default: return v === null || v === undefined ? "" : String(v);
    }
  }
  function current(f) {
    if (!hasOwn(S.edits, f.key)) return f.value;
    return S.edits[f.key] === RESET ? f.default : S.edits[f.key];
  }
  function toSend(f, v) {
    if (v === RESET) return null;
    switch (f.kind) {
      case "bool": return !!v;
      case "int": case "float": {
        var s = v === null || v === undefined ? "" : String(v).trim();
        return s === "" && f.nullable ? null : s;
      }
      case "list_str": return toList(v);
      default: return v;
    }
  }
  function fmtVal(v, f) {
    if (v === null || v === undefined || v === "") return "—";
    if (v === true) return L("开");
    if (v === false) return L("关");
    if (f && f.choices && f.choices.length) {
      for (var i = 0; i < f.choices.length; i++) if (f.choices[i].value === v) return f.choices[i].label;
    }
    if (Array.isArray(v)) return v.length ? v.join(", ") : "—";
    if (typeof v === "object") {
      if (typeof v.model === "string") return v.model;
      return trunc(Object.keys(v).join(", ") || "—", 80);
    }
    return trunc(v, 80);
  }
  function fmtPlanVal(key, v) {
    if (Array.isArray(v) && key.indexOf("llm.tasks") === 0) return v.length ? v.join(" → ") : L("不用大模型");
    return fmtVal(v, S.byKey[key]);
  }

  function setEdit(f, raw) {
    if (same(norm(f, raw), norm(f, f.value))) delete S.edits[f.key];
    else S.edits[f.key] = raw;
    delete S.errors[f.key];
    if (REFLOW[f.key]) rerender();
    else { refreshRow(f.key); changed(); }
  }

  // ───────── 改动计数 ─────────

  function origProv() {
    return ((S.data && S.data.llm && S.data.llm.providers) || []).map(function (r) {
      return { name: r.name, type: r.type, cfg: clone(r.config || {}), key: null, isNew: false, builtin: !!r.builtin, orig: r };
    });
  }
  function curProv() { return S.prov || origProv(); }
  function ensureProv() { if (!S.prov) S.prov = origProv(); return S.prov; }
  function findProv(name) {
    var list = curProv();
    for (var i = 0; i < list.length; i++) if (list[i].name === name) return list[i];
    return null;
  }
  function provChanges() {
    if (!S.prov) return 0;
    var before = {}, after = {}, n = 0;
    origProv().forEach(function (p) { before[p.name] = JSON.stringify([p.cfg, null]); });
    S.prov.forEach(function (p) { after[p.name] = JSON.stringify([p.cfg, p.key || null]); });
    Object.keys(after).forEach(function (k) { if (before[k] !== after[k]) n++; });
    Object.keys(before).forEach(function (k) { if (!hasOwn(after, k)) n++; });
    return n;
  }
  function baseTasks() { return (S.data && S.data.llm && S.data.llm.tasks) || {}; }
  function curTasks() {
    var out = {}, base = baseTasks();
    TASKS.concat([EXTRA_TASK]).forEach(function (k) {
      out[k] = (S.tasks && S.tasks[k] ? S.tasks[k] : (base[k] || [])).slice();
    });
    return out;
  }
  function ensureTasks() { if (!S.tasks) S.tasks = curTasks(); return S.tasks; }
  function changedTasks() {
    if (!S.tasks) return [];
    var base = baseTasks();
    return Object.keys(S.tasks).filter(function (k) { return !same(S.tasks[k], base[k] || []); });
  }
  var CONTACT_NAMES = ["SEC_EDGAR_USER_AGENT", "BLS_USER_AGENT"];  // 这两个变量在联系邮箱那一行里一起改
  // 某个键（字段 / 变量名 / 档案）在页面上对应的那一行
  function rowSelector(key) {
    if (key === "contact_email" || CONTACT_NAMES.indexOf(key) >= 0) return "[data-contact]";
    var p = providerOfKey(key);
    if (p) return '[data-provider="' + cssEsc(p.name) + '"]';
    return '[data-field="' + cssEsc(key) + '"], [data-secret="' + cssEsc(key) + '"], [data-task="' + cssEsc(key.replace("llm.tasks.", "")) + '"]';
  }
  function cssEsc(v) { return window.CSS && CSS.escape ? CSS.escape(String(v)) : String(v).replace(/["\\]/g, "\\$&"); }
  // llm.providers.<名> 或某个档案的密钥变量名 → 那个档案（没有为 null）
  function providerOfKey(key) {
    if (!key || !S.data || !S.data.llm) return null;
    var list = curProv();
    for (var i = 0; i < list.length; i++) {
      if (key === "llm.providers." + list[i].name) return list[i];
    }
    if (secretRow(key) && secretRow(key).group !== "llm") return null;
    for (var j = 0; j < list.length; j++) if (provNeedsKey(list[j]) && provKeyEnv(list[j]) === key) return list[j];
    return null;
  }
  function provError(p) {
    var env = provNeedsKey(p) ? provKeyEnv(p) : null;
    return S.errors["llm.providers." + p.name] || (env ? S.errors[env] : null) || null;
  }
  function contactError() {
    return S.errors.contact_email || S.errors.SEC_EDGAR_USER_AGENT || S.errors.BLS_USER_AGENT || null;
  }
  function secretRow(name) {
    var rows = (S.data && S.data.secrets) || [];
    for (var i = 0; i < rows.length; i++) if (rows[i].name === name) return rows[i];
    return null;
  }
  function secretChanges() {
    return Object.keys(S.secrets).filter(function (n) {
      var v = S.secrets[n], row = secretRow(n);
      if (v === null) return !!(row && row.set);
      return typeof v === "string" && v !== "" && !(row && !row.secret && v === (row.value || ""));
    });
  }
  function contactChanged() {
    return S.contact !== undefined && S.contact.trim() !== ((S.data && S.data.contact_email) || "");
  }
  function fieldChanges() {
    return Object.keys(S.edits).filter(function (k) { return S.byKey[k]; });
  }
  function dirtyCount() {
    return fieldChanges().length + secretChanges().length + (contactChanged() ? 1 : 0) + provChanges() + changedTasks().length;
  }
  function dirtyGroups() {
    var g = {};
    fieldChanges().forEach(function (k) { g[S.byKey[k].group] = true; });
    secretChanges().forEach(function (n) { var r = secretRow(n); g[SECRET_PAGE[r ? r.group : "llm"] || "llm"] = true; });
    if (contactChanged()) g.sources = true;
    if (provChanges() || changedTasks().length) g.llm = true;
    return g;
  }

  function groupOfKey(k) {
    if (k.indexOf("env:") === 0) { var r = secretRow(k.slice(4)); return r ? SECRET_PAGE[r.group] || "sources" : null; }
    if (k === "llm" || k.indexOf("llm.providers") === 0 || k.indexOf("llm.tasks") === 0) return "llm";
    var fields = (S.data && S.data.fields) || [];
    for (var i = 0; i < fields.length; i++) {
      var f = fields[i];
      if (f.key === k || k.indexOf(f.key + ".") === 0 || f.key.indexOf(k + ".") === 0) return f.group;
    }
    return null;
  }
  function pendingKeys() { return (S.data && S.data.pending_restart) || []; }
  function pendingGroups() {
    var g = {};
    pendingKeys().forEach(function (k) { var x = groupOfKey(String(k)); if (x) g[x] = true; });
    return g;
  }
  function isPending(f) {
    if (f.running !== null && f.running !== undefined && !f.overridden && !same(norm(f, f.running), norm(f, f.value))) return true;
    return pendingKeys().some(function (k) { k = String(k); return k === f.key || k.indexOf(f.key + ".") === 0; });
  }

  function changed() { renderNavMarks(); updateSaveBar(); }

  function updateSaveBar() {
    var n = readonly() ? 0 : dirtyCount();
    saveBar.hidden = n === 0;
    root.classList.toggle("st-has-savebar", n > 0);
    if (n) saveText.textContent = L("有 {n} 项改动没保存", { n: n });
  }

  // ───────── 导航 ─────────

  function groupList() {
    return ((S.data && S.data.groups) || []).map(function (g) { return { key: g.key, label: g.label }; });
  }
  function validGroup(k) {
    return k === "checks" || groupList().some(function (g) { return g.key === k; });
  }
  function firstPendingGroup() {
    var pg = pendingGroups(), list = groupList();
    for (var i = 0; i < list.length; i++) if (pg[list[i].key]) return list[i].key;
    return "general";
  }

  function renderNav() {
    navEl.textContent = "";
    groupList().forEach(function (g) { navEl.appendChild(navItem(g.key, g.label)); });
    navEl.appendChild(h("div", { class: "ui-sidenav-sep", role: "presentation" }));
    navEl.appendChild(navItem("checks", L("体检")));
    renderNavMarks();
  }
  function navItem(key, label) {
    return h("a", { class: "ui-sidenav-item" + (S.group === key ? " is-active" : ""), href: "#" + key, "data-group": key,
                    "aria-current": S.group === key ? "page" : null }, [
      h("span", { class: "ui-sidenav-label", text: label }),
      h("span", { class: "ui-sidenav-marks" })
    ]);
  }
  function renderNavMarks() {
    var dg = dirtyGroups(), pg = pendingGroups();
    Array.prototype.forEach.call(navEl.querySelectorAll("[data-group]"), function (a) {
      var k = a.getAttribute("data-group"), box = a.querySelector(".ui-sidenav-marks");
      if (!box) return;
      box.textContent = "";
      if (dg[k]) box.appendChild(h("span", { class: "ui-dot ui-dot-accent", title: L("有没保存的改动") }));
      if (pg[k]) box.appendChild(h("span", { class: "ui-dot ui-dot-warn", title: L("有要重启盯盘才生效的改动") }));
      a.classList.toggle("is-active", k === S.group);
      if (k === S.group) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    });
  }

  function setGroup(key, focusSecret) {
    if (key === "pending") key = firstPendingGroup();
    if (!validGroup(key)) key = "general";
    var changedGroup = key !== S.group;
    S.group = key;
    renderNavMarks();
    renderGroup();
    if (changedGroup && !focusSecret) {
      var top = root.getBoundingClientRect().top + window.scrollY - 70;
      if (window.scrollY > top) window.scrollTo(0, Math.max(0, top));
    }
    if (focusSecret) {
      var el = bodyEl.querySelector(rowSelector(focusSecret));
      if (el) {
        el.scrollIntoView({ block: "center", behavior: "smooth" });
        el.classList.add("st-flash");
        setTimeout(function () { el.classList.remove("st-flash"); }, 1600);
        var inp = el.querySelector("input:not([disabled]), button:not([disabled])");
        if (inp) inp.focus({ preventScroll: true });
      }
    }
  }
  function goSecret(name) {
    var r = secretRow(name);
    var g = r ? SECRET_PAGE[r.group] || "sources" : "sources";
    if (location.hash !== "#" + g) history.replaceState(null, "", "#" + g);
    setGroup(g, name);
  }

  window.addEventListener("hashchange", function () { setGroup(location.hash.slice(1)); });
  var viewBtn = document.getElementById("restart-banner-view");
  if (viewBtn) viewBtn.addEventListener("click", function (e) {
    e.preventDefault();
    var g = firstPendingGroup();
    history.replaceState(null, "", "#" + g);
    setGroup(g);
  });

  // ───────── 顶部：当前状态、最近一次修改 ─────────

  function renderTop() {
    topEl.textContent = "";
    var d = S.data;
    if (!d) return;
    var hb = d.heartbeat;
    var state, cls;
    if (d.mode === "preview") { state = L("预览模式（只读）"); cls = "muted"; }
    else if (d.mode === "embedded") { state = L("运行中"); cls = "ok"; }
    else if (hb && hb.running) { state = L("在运行（看心跳）"); cls = "ok"; }
    else { state = L("没在运行"); cls = "muted"; }
    var provider = S.byKey["notify.provider"];
    var channel = (hb && hb.channel) || (provider ? (provider.running !== null && provider.running !== undefined ? provider.running : provider.value) : null);
    var items = [
      [L("盯盘"), h("span", { class: "ui-badge ui-badge-" + cls }, [h("span", { class: "ui-dot ui-dot-" + (cls === "ok" ? "ok" : "muted") }), state])],
      [L("推送渠道"), fmtVal(channel, provider)],
      [L("行情源"), (hb && hb.price_source) || "—"],
      [L("配置文件"), h("code", { class: "st-path", text: d.settings_path || "—", title: d.settings_path || "" })]
    ];
    var card = h("div", { class: "ui-card st-status" }, h("div", { class: "st-status-grid" }, items.map(function (it) {
      return h("div", { class: "st-status-item" }, [h("div", { class: "st-status-k", text: it[0] }), h("div", { class: "st-status-v" }, it[1])]);
    })));
    if (d.mode === "standalone" && hb && hb.running && typeof hb.age_seconds === "number") {
      card.appendChild(h("div", { class: "st-status-note", text: L("单独运行的网页：改动写进文件后，正在运行的盯盘一分钟内读到（心跳 {n} 秒前）", { n: Math.round(hb.age_seconds) }) }));
    }
    topEl.appendChild(card);
    var lc = d.last_change;
    if (lc && lc.items && lc.items.length) topEl.appendChild(lastChangeCard(lc));
  }

  function fmtTime(iso) {
    if (!iso) return "";
    var dt = new Date(iso);
    if (isNaN(dt)) return String(iso);
    try {
      return dt.toLocaleString(T.lang === "en" ? "en-US" : "zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
    } catch (e) { return dt.toISOString().slice(5, 16).replace("T", " "); }
  }

  function lastChangeCard(lc) {
    var names = lc.items.map(function (it) { return it.label; });
    var list = h("ul", { class: "ui-diff" }, lc.items.map(function (it) {
      return h("li", null, [
        h("span", { class: "ui-diff-label", text: it.label }),
        h("span", { class: "ui-diff-vals" }, [
          h("span", { class: "ui-diff-old", text: fmtPlanVal(it.key, it.old) }), h("span", { class: "ui-diff-arrow", text: "→" }),
          h("span", { class: "ui-diff-new", text: fmtPlanVal(it.key, it.new) })
        ])
      ]);
    }));
    var undo = h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("撤销"), disabled: !lc.can_undo || readonly(),
                             title: lc.blocked || null, onclick: function (e) { e.preventDefault(); undoLast(lc); } });
    return h("div", { class: "ui-card st-last" }, [
      h("details", { class: "ui-details" }, [
        h("summary", null, [
          h("span", { class: "st-last-title" }, [
            h("span", { class: "muted", text: L("最近一次修改") + " · " + fmtTime(lc.at) + T.t("：") }),
            h("span", { text: trunc(names.join(T.t("、")), 80) })
          ]),
          h("span", { class: "st-last-actions" }, undo)
        ]),
        h("div", { class: "ui-card-b" }, [
          list,
          lc.blocked ? h("div", { class: "ui-row-help", text: lc.blocked }) : null,
          h("div", { class: "ui-row-help", text: L("撤销只恢复配置文件里的改动；密钥没有修改历史。") })
        ])
      ])
    ]);
  }

  // ───────── 内容区 ─────────

  function rerender() {
    // 换内容时先撑住高度，避免页面跳动
    var hgt = bodyEl.offsetHeight;
    bodyEl.style.minHeight = hgt + "px";
    renderGroup();
    requestAnimationFrame(function () { bodyEl.style.minHeight = ""; });
  }

  function renderGroup() {
    if (!S.data) return;
    S.rows = {};
    bodyEl.textContent = "";
    var g = S.group;
    var parts;
    if (g === "checks") parts = renderChecks();
    else if (g === "llm") parts = renderLLM();
    else if (g === "notify") parts = renderNotify();
    else if (g === "sources") parts = renderSources();
    else parts = renderPlainGroup(g);
    add(bodyEl, parts);
    changed();
  }

  function groupLabel(key) {
    var list = groupList();
    for (var i = 0; i < list.length; i++) if (list[i].key === key) return list[i].label;
    return key === "checks" ? L("体检") : key;
  }

  function fieldsOf(group, filter) {
    return (S.data.fields || []).filter(function (f) { return f.group === group && (!filter || filter(f)) && visible(f); });
  }
  function visible(f) {
    if (f.key === "attribution.use_web_search") return usesClaude() || hasOwn(S.edits, f.key);
    if (f.key === "sources.prices.korea") return S.data.has_korea !== false || current(f) === "naver";
    return true;
  }
  function usesClaude() {
    var tasks = curTasks();
    return Object.keys(tasks).some(function (t) {
      return tasks[t].some(function (n) { var p = findProv(n); return p && provType(p) === "claude"; });
    });
  }

  // 一组普通字段：常用的先显示，高级的收在“更多选项”里（整组都是高级的就直接显示）
  function fieldsCard(group, fields, opts) {
    opts = opts || {};
    var common = fields.filter(function (f) { return f.tier !== "advanced"; });
    var adv = fields.filter(function (f) { return f.tier === "advanced"; });
    if (!common.length) { common = adv; adv = []; }
    var card = h("div", { class: "ui-card" });
    if (opts.title) {
      card.appendChild(h("div", { class: "ui-card-h" }, h("div", null, [
        h("h2", { class: "ui-card-title", text: opts.title }), opts.sub ? h("div", { class: "ui-card-sub", text: opts.sub }) : null
      ])));
    }
    if (common.length) card.appendChild(h("div", { class: "ui-rows" }, common.map(fieldRow)));
    if (adv.length) {
      var moreKey = group + ":" + (opts.title || "");
      var det = h("details", { class: "ui-details", open: !!S.more[moreKey] || adv.some(function (f) { return hasOwn(S.edits, f.key) || S.errors[f.key]; }) }, [
        h("summary", { text: L("更多选项（{n}）", { n: adv.length }) }),
        h("div", { class: "ui-rows" }, adv.map(fieldRow))
      ]);
      det.addEventListener("toggle", function () { S.more[moreKey] = det.open; });
      card.appendChild(det);
    }
    if (!common.length && !adv.length) card.appendChild(h("div", { class: "ui-empty", text: L("这一组没有可以改的项") }));
    return card;
  }

  function groupIntro(group) {
    if (group === "monitor") {
      return h("div", { class: "ui-banner ui-banner-info st-intro" }, [
        h("span", { class: "ui-banner-text", text: L("警报阈值（急涨急跌、全天累计）在“灵敏度”页按资产调；这里是盯盘本身的节奏。") }),
        h("a", { class: "ui-btn ui-btn-sm", href: "/tune", text: L("去灵敏度页") })
      ]);
    }
    if (group === "advanced") {
      return h("div", { class: "ui-banner ui-banner-info st-intro" }, h("span", { class: "ui-banner-text", text: L("一般不用改。也可以直接编辑配置文件：{p}", { p: S.data.settings_path || "" }) }));
    }
    return null;
  }

  function renderPlainGroup(group) {
    return [groupIntro(group), fieldsCard(group, fieldsOf(group), { title: groupLabel(group) })];
  }

  // ───────── 字段行 ─────────

  function applyBadge(f) {
    return f.apply === "hot"
      ? h("span", { class: "ui-badge ui-badge-ok", text: L("立即生效") })
      : h("span", { class: "ui-badge ui-badge-muted", text: L("重启后生效") });
  }

  function fieldRow(f) {
    var id = "f-" + f.key.replace(/[^\w-]/g, "-");
    var stack = f.kind === "text";
    var meta = h("div", { class: "ui-row-meta" });
    var status = h("div", { class: "ui-row-status", "aria-live": "polite" });
    var row = h("div", { class: "ui-row" + (stack ? " ui-row-stack" : ""), "data-field": f.key }, [
      h("div", { class: "ui-row-text" }, [
        h("label", { class: "ui-row-label", for: id }, [h("span", { text: f.label }), applyBadge(f)]),
        f.help ? h("div", { class: "ui-row-help", text: f.help }) : null,
        meta, status
      ]),
      h("div", { class: "ui-row-control" }, control(f, id))
    ]);
    S.rows[f.key] = { row: row, meta: meta, status: status, f: f };
    refreshRow(f.key);
    return row;
  }

  function refreshRow(key) {
    var r = S.rows[key];
    if (!r) return;
    var f = r.f, edited = hasOwn(S.edits, key), reset = S.edits[key] === RESET;
    r.row.classList.toggle("is-dirty", edited);
    r.row.classList.toggle("is-error", !!S.errors[key]);
    r.meta.textContent = "";
    if (reset) {
      add(r.meta, [h("span", { text: L("将恢复默认：{v}", { v: fmtVal(f.default, f) }) }), h("span", { text: "·" }),
        h("button", { type: "button", class: "ui-link", text: L("撤销"), onclick: function () { delete S.edits[key]; rerender(); } })]);
    } else {
      add(r.meta, h("span", { text: L("默认值：{v}", { v: fmtVal(f.default, f) }) }));
      if (f.in_file && !same(norm(f, f.value), norm(f, f.default)) && !readonly()) {
        add(r.meta, [h("span", { text: "·" }), h("button", {
          type: "button", class: "ui-link", text: L("恢复默认"),
          title: L("从配置文件里删掉这一项，用程序的默认值"),
          onclick: function () { S.edits[key] = RESET; delete S.errors[key]; rerender(); }
        })]);
      }
    }
    r.status.textContent = "";
    if (S.errors[key]) add(r.status, h("div", { class: "ui-status-err", role: "alert", text: S.errors[key] }));
    if (!edited && isPending(f)) add(r.status, h("div", { class: "ui-status-warn", text: L("已保存，重启盯盘后生效") }));
    if (f.overridden && f.running !== null && f.running !== undefined && !same(f.running, f.value)) {
      add(r.status, h("div", { class: "ui-status-muted", text: L("这次运行临时用的是“{v}”（例如开发沙盒），以配置文件为准", { v: fmtVal(f.running, f) }) }));
    }
    if (f.missing && f.missing.length) {
      var labels = f.missing.map(function (n) { var s = secretRow(n); return s ? s.label : n; });
      add(r.status, h("div", { class: "ui-status-warn st-missing" }, [
        h("span", { text: L("要先填：{names}", { names: labels.join(T.t("、")) }) }),
        h("button", { type: "button", class: "ui-link", text: L("去填写"), onclick: function () { goSecret(f.missing[0]); } })
      ]));
    }
  }

  var tzList = null;
  function timezoneList() {
    if (tzList) return tzList;
    var names = [];
    try { if (Intl.supportedValuesOf) names = Intl.supportedValuesOf("timeZone"); } catch (e) { names = []; }
    tzList = h("datalist", { id: "st-tz-list" }, names.map(function (n) { return h("option", { value: n }); }));
    document.body.appendChild(tzList);
    return tzList;
  }

  function control(f, id) {
    var v = current(f), ro = readonly();
    var invalid = S.errors[f.key] ? " is-invalid" : "";
    switch (f.kind) {
      case "bool": {
        var cb = h("input", { type: "checkbox", id: id, checked: !!v, disabled: ro, role: "switch",
                              onchange: function () { setEdit(f, cb.checked); } });
        return h("label", { class: "ui-switch" }, [cb, h("span", { class: "ui-switch-track", "aria-hidden": "true" })]);
      }
      case "choice": case "weekday": {
        var choices = f.choices || [];
        if (f.kind === "choice" && choices.length <= 3) {
          var seg = h("div", { class: "ui-seg", role: "radiogroup", id: id, "aria-label": f.label });
          choices.forEach(function (c) {
            seg.appendChild(h("button", { type: "button", role: "radio", "aria-checked": c.value === v ? "true" : "false",
                                          disabled: ro, text: c.label, onclick: function () {
                                            Array.prototype.forEach.call(seg.children, function (b) { b.setAttribute("aria-checked", "false"); });
                                            this.setAttribute("aria-checked", "true");
                                            setEdit(f, c.value);
                                          } }));
          });
          return seg;
        }
        var sel = h("select", { class: "ui-select" + invalid, id: id, disabled: ro, onchange: function () { setEdit(f, sel.value); } },
          choices.map(function (c) { return h("option", { value: c.value, text: c.label, selected: c.value === v }); }));
        if (!choices.some(function (c) { return c.value === v; }) && v !== null && v !== undefined) {
          sel.insertBefore(h("option", { value: String(v), text: String(v), selected: true }), sel.firstChild);
        }
        return sel;
      }
      case "text": {
        var ta = h("textarea", { class: "ui-textarea" + invalid, id: id, rows: 3, disabled: ro, value: v === null || v === undefined ? "" : String(v),
                                 oninput: function () { setEdit(f, ta.value); } });
        return ta;
      }
      case "int": case "float": {
        var num = h("input", { class: "ui-input ui-input-num" + invalid, id: id, type: "number", inputmode: f.kind === "int" ? "numeric" : "decimal",
                               step: f.kind === "int" ? "1" : "any", min: f.min, max: f.max, disabled: ro,
                               placeholder: f.nullable ? L("留空 = 默认") : null,
                               value: v === null || v === undefined ? "" : String(v), oninput: function () { setEdit(f, num.value); } });
        return num;
      }
      case "time": {
        var s = v === null || v === undefined ? "" : String(v);
        var tm = h("input", { class: "ui-input ui-input-time" + invalid, id: id, type: /^\d{2}:\d{2}$/.test(s) || !s ? "time" : "text",
                              step: "60", disabled: ro, value: s, placeholder: "HH:MM", oninput: function () { setEdit(f, tm.value); } });
        return tm;
      }
      case "list_str": {
        var ls = h("input", { class: "ui-input ui-input-mono" + invalid, id: id, type: "text", disabled: ro, autocomplete: "off",
                              spellcheck: "false", value: toList(v).join(", "), placeholder: L("用逗号分开，例如 QQQ, SPY"),
                              oninput: function () { setEdit(f, ls.value); } });
        return ls;
      }
      case "timezone": {
        timezoneList();
        var tz = h("input", { class: "ui-input" + invalid, id: id, type: "text", list: "st-tz-list", disabled: ro, autocomplete: "off",
                              spellcheck: "false", value: v === null || v === undefined ? "" : String(v), placeholder: "America/Chicago",
                              oninput: function () { setEdit(f, tz.value.trim()); } });
        return tz;
      }
      default: {
        var tx = h("input", { class: "ui-input" + invalid, id: id, type: "text", disabled: ro, autocomplete: "off",
                              value: v === null || v === undefined ? "" : String(v), oninput: function () { setEdit(f, tx.value); } });
        return tx;
      }
    }
  }

  // ───────── 密钥 / .env 的一项 ─────────

  function secretBlock(name, opts) {
    opts = opts || {};
    var row = secretRow(name);
    if (!row) return null;
    var ro = readonly();
    var box = h("div", { class: "st-secret", "data-secret": name });
    var head = h("div", { class: "st-secret-head" }, [
      h("span", { class: "st-secret-label", text: row.label }),
      h("code", { class: "st-secret-name", text: name }),
      row.link && !opts.noLink ? h("a", { class: "st-secret-link", href: row.link, target: "_blank", rel: "noopener noreferrer", text: L("打开网站 ↗") }) : null
    ]);
    box.appendChild(head);
    if (row.help && !opts.noHelp) box.appendChild(h("div", { class: "ui-row-help", text: row.help }));
    var ctl = h("div", { class: "st-secret-ctl" });
    box.appendChild(ctl);
    if (S.errors[name]) box.appendChild(h("div", { class: "ui-status-err st-secret-err", role: "alert", text: S.errors[name] }));
    var pend = hasOwn(S.secrets, name) ? S.secrets[name] : undefined;

    if (!row.secret) {
      var inp = h("input", { class: "ui-input ui-input-mono", type: "text", autocomplete: "off", spellcheck: "false", disabled: ro,
                             placeholder: opts.placeholder || "", value: pend === undefined ? row.value || "" : pend || "",
                             "aria-label": row.label,
                             oninput: function () {
                               delete S.errors[name];
                               var val = inp.value.trim();
                               if (val === (row.value || "")) delete S.secrets[name];
                               else S.secrets[name] = val === "" ? null : val;
                               box.classList.toggle("is-dirty", hasOwn(S.secrets, name));
                               changed();
                             } });
      ctl.appendChild(inp);
      box.classList.toggle("is-dirty", pend !== undefined);
      return box;
    }

    function redraw() { var nb = secretBlock(name, opts); box.parentNode.replaceChild(nb, box); changed(); return nb; }

    if (pend === null) {
      add(ctl, [h("span", { class: "ui-badge ui-badge-warn", text: L("保存后清空") }),
        h("button", { type: "button", class: "ui-btn ui-btn-sm ui-btn-ghost", text: L("撤销"),
                      onclick: function () { delete S.secrets[name]; redraw(); } })]);
      box.classList.add("is-dirty");
    } else if (row.set && !S.editing[name]) {
      add(ctl, [
        h("span", { class: "ui-badge ui-badge-ok", text: L("已填") }),
        row.tail ? h("span", { class: "st-secret-tail", text: L("末 4 位 {t}", { t: row.tail }) }) : null,
        ro ? null : h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("修改"),
                                  onclick: function () { S.editing[name] = true; var nb = redraw(); var i = nb.querySelector("input"); if (i) i.focus(); } }),
        ro ? null : h("button", { type: "button", class: "ui-btn ui-btn-sm ui-btn-danger", text: L("清空"), onclick: function () {
          confirmModal({ title: L("清空 {name}？", { name: row.label }), danger: true, ok: L("清空"),
                         body: L("保存后 .env 里的这一项会被删掉，用到它的功能会停用。密钥没有修改历史，清空后要重新填写。") })
            .then(function (yes) { if (yes) { S.secrets[name] = null; redraw(); } });
        } })
      ]);
    } else {
      var pw = h("input", { class: "ui-input ui-input-mono", type: "password", autocomplete: "off", spellcheck: "false",
                            "data-1p-ignore": "true", "data-lpignore": "true", disabled: ro, "aria-label": row.label,
                            placeholder: row.set ? L("输入新的值（留空 = 不改）") : L("还没填"),
                            value: typeof pend === "string" ? pend : "",
                            oninput: function () {
                              delete S.errors[name];
                              var val = pw.value.trim();
                              if (val) S.secrets[name] = val; else delete S.secrets[name];
                              box.classList.toggle("is-dirty", !!val);
                              changed();
                            } });
      add(ctl, [pw, row.set ? h("button", { type: "button", class: "ui-btn ui-btn-sm ui-btn-ghost", text: L("取消"),
                                            onclick: function () { delete S.editing[name]; delete S.secrets[name]; redraw(); } }) : null,
                row.set ? null : h("span", { class: "ui-badge ui-badge-muted", text: L("未填") })]);
      box.classList.toggle("is-dirty", typeof pend === "string" && pend !== "");
    }
    return box;
  }

  // ───────── 测试连接（不写任何东西） ─────────

  var STATUS_LABEL = null;
  function statusLabel(st) {
    if (!STATUS_LABEL) STATUS_LABEL = { ok: L("正常"), warn: L("注意"), bad: L("有问题"), skip: L("跳过") };
    return STATUS_LABEL[st] || st;
  }
  function statusClass(st) { return st === "ok" ? "ok" : st === "warn" ? "warn" : st === "bad" ? "bad" : "muted"; }

  function checkView(c) {
    if (!c) return null;
    return h("div", { class: "st-check st-check-" + statusClass(c.status) }, [
      h("span", { class: "ui-badge ui-badge-" + statusClass(c.status), text: statusLabel(c.status) }),
      h("div", { class: "st-check-text" }, [
        h("div", { class: "st-check-title", text: c.title || "" }),
        c.detail ? h("div", { class: "st-check-detail", text: c.detail }) : null,
        c.hint && c.status !== "ok" ? h("div", { class: "st-check-hint", text: c.hint }) : null
      ])
    ]);
  }

  function testView(id) {
    var t = S.tests[id];
    if (!t) return null;
    if (t.running) {
      return h("div", { class: "st-check st-check-muted" }, [h("span", { class: "ui-spinner" }),
        h("div", { class: "st-check-text" }, h("div", { class: "st-check-detail", text: t.elapsed
          ? L("测试中… {s} 秒（本机模型第一次要先加载，可能要一两分钟）", { s: Math.round(t.elapsed) }) : L("测试中…") }))]);
    }
    if (t.error) return h("div", { class: "st-check st-check-bad" }, [h("span", { class: "ui-badge ui-badge-bad", text: L("出错了") }),
      h("div", { class: "st-check-text" }, h("div", { class: "st-check-detail", text: t.error }))]);
    return checkView(t.check);
  }

  // 结果写进 S.tests[id]；slot 是显示结果的容器（重画整组时按 id 找回）
  function setTest(id, val) {
    S.tests[id] = val;
    var slot = document.querySelector('[data-test-slot="' + id + '"]');
    if (slot) { slot.textContent = ""; add(slot, testView(id)); }
    var btn = document.querySelector('[data-test-btn="' + id + '"]');
    if (btn) btn.disabled = !!(val && val.running);
  }
  function testSlot(id) { return h("div", { class: "st-test-slot", "data-test-slot": id }, testView(id)); }
  function testButton(id, label, run) {
    return h("button", { type: "button", class: "ui-btn ui-btn-sm", "data-test-btn": id, text: label,
                         disabled: !!(S.tests[id] && S.tests[id].running), onclick: run });
  }

  function quickTest(id, body) {
    setTest(id, { running: true });
    api("POST", "/api/settings/test", body).then(function (res) {
      if (res.ok && res.data) setTest(id, { check: res.data });
      else setTest(id, { error: errText(res) });
    });
  }
  function pendingSecret(name) { var v = S.secrets[name]; return typeof v === "string" && v ? v : undefined; }

  function llmTest(id, name, cfg, key, onUpdate) {
    var report = function (v) { setTest(id, v); if (onUpdate) onUpdate(v); };
    report({ running: true });
    var body = { target: "llm", name: name, provider: cfg };
    if (key) body.key = key;
    api("POST", "/api/settings/test", body).then(function (res) {
      if (!res.ok || !res.data || !res.data.job) { report({ error: errText(res) }); return; }
      var job = res.data.job;
      (function poll() {
        api("GET", "/api/settings/test/" + encodeURIComponent(job.id)).then(function (r) {
          if (!r.ok || !r.data) { report({ error: errText(r) }); return; }
          if (r.data.status === "running") { report({ running: true, elapsed: r.data.elapsed }); setTimeout(poll, POLL_MS); return; }
          report(r.data.check ? { check: r.data.check } : { error: L("测试没有结果") });
        });
      })();
    });
  }

  // ───────── 推送 ─────────

  function renderNotify() {
    var fProvider = S.byKey["notify.provider"];
    var out = [fieldsCard("notify", fProvider ? [fProvider] : [], { title: groupLabel("notify") })];
    var feishu = fProvider && current(fProvider) === "feishu";
    if (!feishu) {
      out.push(h("div", { class: "ui-card" }, h("div", { class: "ui-empty" }, [
        h("div", { class: "ui-empty-title", text: L("推送只在 app 的窗口里显示") }),
        h("div", { text: L("在“总览”的消息流里看推送、提问。选“飞书”后可以在手机上收到推送、直接回复提问。") })
      ])));
      return out;
    }
    var sync = fieldsOf("notify", function (f) { return f.key !== "notify.provider"; });
    var card = h("div", { class: "ui-card" }, [
      h("div", { class: "ui-card-h" }, h("div", null, [
        h("h2", { class: "ui-card-title", text: L("飞书") }),
        h("div", { class: "ui-card-sub", text: L("在飞书开放平台建一个企业自建应用、开启机器人能力，把 App ID 和 App Secret 填在这里。") })
      ])),
      h("div", { class: "ui-card-b st-secrets" }, [
        secretBlock("FEISHU_APP_ID", { noLink: false }),
        secretBlock("FEISHU_APP_SECRET", { noLink: true }),
        h("div", { class: "st-test-row" }, [
          testButton("feishu", L("测试连接"), function () {
            var body = { target: "feishu" };
            var dom = S.byKey["notify.feishu_domain"];
            if (pendingSecret("FEISHU_APP_ID")) body.app_id = pendingSecret("FEISHU_APP_ID");
            if (pendingSecret("FEISHU_APP_SECRET")) body.app_secret = pendingSecret("FEISHU_APP_SECRET");
            if (dom) body.domain = current(dom);
            quickTest("feishu", body);
          }),
          h("span", { class: "ui-row-help", text: L("用上面的 App ID / Secret 连一次飞书，取机器人的名字；不发消息、不保存。") })
        ]),
        testSlot("feishu"),
        h("div", { class: "st-sep" }),
        secretBlock("FEISHU_CHAT_ID", { noLink: true, placeholder: "oc_…" }),
        h("div", { class: "st-test-row" }, [
          h("button", { type: "button", class: "ui-btn ui-btn-sm ui-btn-primary", "data-feishu-bind": "1", text: L("绑定会话"),
                        disabled: readonly() || !window.TsenFeishuBind, onclick: bindModal }),
          testButton("feishu-send", L("发测试消息"), function () {
            setTest("feishu-send", { running: true });
            window.TsenFeishuBind.sendTest().then(function (t) {
              setTest("feishu-send", { check: { status: t.ok ? "ok" : "bad", title: t.ok ? L("已发送") : L("没发出去"), detail: t.text } });
            });
          }),
          h("span", { class: "ui-row-help", text: L("绑定：连上飞书、给机器人发一句话，就自动记下会话 ID（单聊时连同你的 open_id）。发测试消息用已保存的设置。") })
        ]),
        testSlot("feishu-send"),
        secretBlock("FEISHU_OWNER_OPEN_ID", { noLink: true, placeholder: "ou_…" })
      ])
    ]);
    out.push(card);
    if (sync.length) out.push(fieldsCard("notify", sync.map(function (f) { return Object.assign({}, f, { tier: "common" }); }), { title: L("飞书的其他选项") }));
    return out;
  }

  // 绑定飞书会话（static/js/feishu-bind.js，和首次向导共用）：页面上填了还没保存的 App ID / Secret 带过去；
  // 开始连接时它们已写进 .env，从“待保存”里拿掉；绑定完成（写了会话 ID、可能切了推送渠道）关窗口时重新载入
  function bindModal() {
    if (!window.TsenFeishuBind || readonly()) return;
    var box = h("div", { class: "st-bind" });
    var bound = false, provider = S.byKey["notify.provider"];
    var comp = window.TsenFeishuBind.mount(box, {
      appId: pendingSecret("FEISHU_APP_ID"), appSecret: pendingSecret("FEISHU_APP_SECRET"),
      askProvider: !!(provider && provider.value !== "feishu"),
      onSecretsSaved: function (names) { names.forEach(function (n) { delete S.secrets[n]; delete S.editing[n]; }); changed(); },
      onBound: function () { bound = true; }
    });
    var m = openModal({
      title: L("绑定飞书会话"), wide: true, body: box,
      note: L("密钥和会话 ID 写进数据文件夹的 .env，不回显。"),
      actions: [{ label: L("关闭"), onclick: function () { m.close(); } }],
      onClose: function () {
        comp.destroy();
        load(true).then(function () { if (bound && T.refreshStatus) T.refreshStatus(); });
      }
    });
    var dlg = m.el.querySelector(".ui-modal-dialog");
    if (dlg) dlg.classList.add("fb-modal");
  }

  // ───────── 数据源 ─────────

  function keyCard(title, names, more, test) {
    return h("div", { class: "ui-card st-keycard" }, [
      h("div", { class: "ui-card-h" }, [
        h("div", null, [h("h2", { class: "ui-card-title", text: title }), more ? h("div", { class: "ui-card-sub", text: more }) : null]),
        h("div", { class: "ui-card-actions" }, test ? testButton(test.id, L("测试"), test.run) : null)
      ]),
      h("div", { class: "ui-card-b st-secrets" }, names.map(function (n, i) { return secretBlock(n, { noLink: i > 0 }); }).concat([test ? testSlot(test.id) : null]))
    ]);
  }

  function renderSources() {
    var d = S.data, out = [];
    var sec = secretRow("SEC_EDGAR_USER_AGENT"), bls = secretRow("BLS_USER_AGENT");
    var original = d.contact_email || "";
    var inp = h("input", { class: "ui-input", type: "email", autocomplete: "email", disabled: readonly(), placeholder: "you@example.com",
                           value: S.contact !== undefined ? S.contact : original, "aria-label": L("联系邮箱"),
                           oninput: function () {
                             S.contact = inp.value.trim() === original ? undefined : inp.value;
                             contactBox.classList.toggle("is-dirty", contactChanged());
                             delete S.errors.contact_email;
                             CONTACT_NAMES.forEach(function (n) { delete S.errors[n]; });
                             changed();
                           } });
    var mixed = !d.contact_email && ((sec && sec.value) || (bls && bls.value));
    var cErr = contactError();
    var contactBox = h("div", { class: "ui-row" + (contactChanged() ? " is-dirty" : "") + (cErr ? " is-error" : ""), "data-contact": "1" }, [
      h("div", { class: "ui-row-text" }, [
        h("div", { class: "ui-row-label", text: L("联系邮箱") }),
        h("div", { class: "ui-row-help", text: L("美国证监会（SEC，美股公告）和劳工统计局（BLS，CPI / 非农等发布日程）要求请求里带联系邮箱：不填可能被限流，事件日历也会缺这些日程。只写进发给这两个官方网站的请求头。") }),
        h("div", { class: "ui-row-meta" }, [
          h("span", { class: "ui-badge " + (sec && sec.set ? "ui-badge-ok" : "ui-badge-muted"), text: "SEC " + (sec && sec.set ? L("已填") : L("未填")) }),
          h("span", { class: "ui-badge " + (bls && bls.set ? "ui-badge-ok" : "ui-badge-muted"), text: "BLS " + (bls && bls.set ? L("已填") : L("未填")) }),
          mixed ? h("span", { text: L("两项现在写的不一样；保存会统一成这个邮箱。") }) : null
        ]),
        h("div", { class: "ui-row-status" }, cErr ? h("div", { class: "ui-status-err", role: "alert", text: cErr }) : null)
      ]),
      h("div", { class: "ui-row-control" }, inp)
    ]);
    out.push(h("div", { class: "ui-card" }, [
      h("div", { class: "ui-card-h" }, h("h2", { class: "ui-card-title", text: L("联系方式") })),
      h("div", { class: "ui-rows" }, contactBox)
    ]));

    out.push(keyCard("Finnhub", ["FINNHUB_API_KEY"], L("填了：多一个公司新闻源和财报日历。不填：少一个新闻源，其余照常。"),
      { id: "finnhub", run: function () { var b = { target: "finnhub" }; var k = pendingSecret("FINNHUB_API_KEY"); if (k) b.key = k; quickTest("finnhub", b); } }));
    out.push(keyCard("Alpaca", ["ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY"],
      L("填了：行情兜底、日线换成官方收盘价、美股成交量修补。不填：只用 Yahoo。免费账户即可。"),
      { id: "alpaca", run: function () {
        var b = { target: "alpaca" }, a = pendingSecret("ALPACA_API_KEY_ID"), s = pendingSecret("ALPACA_API_SECRET_KEY");
        if (a) b.key_id = a; if (s) b.secret = s; quickTest("alpaca", b);
      } }));
    out.push(keyCard("OpenDART", ["OPENDART_API_KEY"], L("填了：首尔代码（.KS / .KQ）的公告、业绩说明会时间、内部人交易计划。不填：没有这些。"),
      { id: "dart", run: function () { var b = { target: "dart" }; var k = pendingSecret("OPENDART_API_KEY"); if (k) b.key = k; quickTest("dart", b); } }));

    out.push(fieldsCard("sources", fieldsOf("sources"), { title: L("数据来源"), sub: L("各来源的开关。要 key 的来源没填 key 时自动跳过。") }));
    return out;
  }

  // ───────── 大模型 ─────────

  function provType(p) { return p.orig ? p.orig.type : p.type; }
  function provKeyEnv(p) {
    if (p.cfg && p.cfg.api_key_env) return p.cfg.api_key_env;
    var t = provType(p);
    if (t === "claude") return "ANTHROPIC_API_KEY";
    if (t === "openai") return "OPENAI_API_KEY";
    return p.orig ? p.orig.api_key_env : null;
  }
  function provNeedsKey(p) {
    var t = provType(p);
    if (t === "claude" || t === "openai") return true;
    if (t === "lmstudio") return false;
    return p.orig ? !!p.orig.needs_key : !!p.key;
  }
  function typeLabel(t) { return (S.data.llm.types && S.data.llm.types[t]) || t; }
  function taskLabel(t) { return (S.data.llm.task_labels && S.data.llm.task_labels[t]) || t; }
  function usedBy(name) {
    var tasks = curTasks();
    return Object.keys(tasks).filter(function (t) { return tasks[t].indexOf(name) >= 0; });
  }

  function keyState(p) {
    if (!provNeedsKey(p)) return h("span", { class: "ui-badge ui-badge-muted", text: L("本机服务，不需要 key") });
    var env = provKeyEnv(p), pend = env ? S.secrets[env] : undefined;
    if (p.key || (typeof pend === "string" && pend)) return h("span", { class: "ui-badge ui-badge-accent", text: L("保存后填入新 key") });
    if (pend === null) return h("span", { class: "ui-badge ui-badge-warn", text: L("保存后清空 key") });
    var row = env ? secretRow(env) : null;
    var set = row ? row.set : p.orig && p.orig.key_set;
    var tail = row ? row.tail : p.orig && p.orig.key_tail;
    if (set) return h("span", { class: "ui-badge ui-badge-ok", text: tail ? L("key 已填 · 末 4 位 {t}", { t: tail }) : L("key 已填") });
    return h("span", { class: "ui-badge ui-badge-warn", text: env ? L("还没填 key（{env}）", { env: env }) : L("还没填 key") });
  }

  function providerItem(p) {
    var ro = readonly(), users = usedBy(p.name), t = provType(p);
    var del = !ro ? h("button", {
      type: "button", class: "ui-btn ui-btn-sm ui-btn-ghost", text: L("删除"),
      disabled: p.builtin || users.length > 0,
      title: p.builtin ? L("内置的档案不能删") : users.length ? L("还在被「{tasks}」使用：先从下面的任务里拿掉", { tasks: users.map(taskLabel).join(T.t("、")) }) : null,
      onclick: function () {
        confirmModal({ title: L("删除模型 {name}？", { name: p.name }), ok: L("删除"), danger: true,
                       body: L("保存后从配置文件里删掉这个档案（可以在“最近一次修改”里撤销）。") }).then(function (yes) {
          if (!yes) return;
          var list = ensureProv();
          for (var i = 0; i < list.length; i++) if (list[i].name === p.name) { list.splice(i, 1); break; }
          delete S.tests["llm:" + p.name];
          rerender();
        });
      }
    }) : null;
    var base = !p.orig || !p.orig.is_local ? p.cfg.base_url : null;
    var err = provError(p);
    return h("div", { class: "st-prov" + (p.isNew ? " is-new" : "") + (err ? " is-error" : ""), "data-provider": p.name }, [
      h("div", { class: "st-prov-main" }, [
        h("div", { class: "st-prov-title" }, [
          h("span", { class: "st-prov-name", text: p.name }),
          h("span", { class: "ui-badge ui-badge-outline", text: typeLabel(t) }),
          p.builtin ? h("span", { class: "ui-badge ui-badge-muted", text: L("内置") }) : null,
          p.isNew ? h("span", { class: "ui-badge ui-badge-accent", text: L("新添加，未保存") }) : null
        ]),
        h("div", { class: "st-prov-model" }, [h("code", { text: p.cfg.model || "—" }), base && t !== "lmstudio" ? h("span", { class: "muted", text: " · " + base }) : null]),
        h("div", { class: "st-prov-meta" }, [
          keyState(p),
          h("span", { class: "muted", text: users.length ? L("用于：{tasks}", { tasks: users.map(taskLabel).join(T.t("、")) }) : L("没有任务在用") })
        ]),
        err ? h("div", { class: "ui-status-err", role: "alert", text: err }) : null,
        testSlot("llm:" + p.name)
      ]),
      h("div", { class: "st-prov-actions" }, [
        testButton("llm:" + p.name, L("测试"), function () {
          var env = provKeyEnv(p);
          llmTest("llm:" + p.name, p.name, p.cfg, p.key || (env ? pendingSecret(env) : undefined));
        }),
        ro ? null : h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("编辑"), onclick: function () { providerModal(p); } }),
        del
      ])
    ]);
  }

  var DEGRADE = null;
  function degradeText(task) {
    if (!DEGRADE) {
      DEGRADE = {
        brief: L("不用大模型：简报只列新闻标题。"),
        attribution: L("不用大模型：归因只按时间列出相关新闻、拆分板块，不写分析。"),
        events: L("不用大模型：事件汇总只发列表。"),
        chat: L("不用大模型：对话里只能用 /macro、/scope 这类命令。"),
        scope: L("不用大模型：在 Claude Code 里用项目技能 add-holding 准备候选，不花 API 的钱。")
      };
    }
    return DEGRADE[task] || "";
  }

  function moveTask(task, from, to) {
    var tasks = ensureTasks(), list = tasks[task];
    if (to < 0 || to >= list.length || from === to) return;
    var x = list.splice(from, 1)[0];
    list.splice(to, 0, x);
    rerender();
  }

  function taskRow(task) {
    var ro = readonly(), chain = curTasks()[task], running = S.data.llm.running && S.data.llm.running[task];
    var chips = h("div", { class: "ui-chips" });
    chain.forEach(function (name, i) {
      var p = findProv(name);
      var chip = h("span", { class: "ui-chip" + (i === 0 ? " is-first" : ""), draggable: ro ? null : "true", "data-idx": i,
                             title: p ? typeLabel(provType(p)) + " · " + (p.cfg.model || "") : L("没有这个档案") }, [
        h("span", { class: "ui-chip-n", text: String(i + 1) }),
        h("span", { text: name }),
        ro ? null : h("button", { type: "button", class: "ui-chip-btn", text: "‹", title: L("往前挪"), "aria-label": L("往前挪"), disabled: i === 0,
                                  onclick: function () { moveTask(task, i, i - 1); } }),
        ro ? null : h("button", { type: "button", class: "ui-chip-btn", text: "›", title: L("往后挪"), "aria-label": L("往后挪"), disabled: i === chain.length - 1,
                                  onclick: function () { moveTask(task, i, i + 1); } }),
        ro ? null : h("button", { type: "button", class: "ui-chip-btn", text: "×", title: L("去掉"), "aria-label": L("去掉"),
                                  onclick: function () { ensureTasks()[task].splice(i, 1); rerender(); } })
      ]);
      if (!ro) {
        chip.addEventListener("dragstart", function (e) {
          S.drag = { task: task, idx: i };
          chip.classList.add("is-dragging");
          try { e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", name); } catch (err) { /* 老浏览器 */ }
        });
        chip.addEventListener("dragend", function () { S.drag = null; chip.classList.remove("is-dragging"); });
        chip.addEventListener("dragover", function (e) {
          if (!S.drag || S.drag.task !== task) return;
          e.preventDefault();
          chip.classList.add("is-drop");
        });
        chip.addEventListener("dragleave", function () { chip.classList.remove("is-drop"); });
        chip.addEventListener("drop", function (e) {
          if (!S.drag || S.drag.task !== task) return;
          e.preventDefault();
          var from = S.drag.idx;
          S.drag = null;
          moveTask(task, from, i);
        });
      }
      chips.appendChild(chip);
    });
    if (!chain.length) chips.appendChild(h("span", { class: "ui-badge ui-badge-muted", text: L("不用大模型（降级）") }));
    var others = curProv().filter(function (p) { return chain.indexOf(p.name) < 0; });
    if (!ro && others.length) {
      var sel = h("select", { class: "ui-select st-add-chip", "aria-label": L("添加模型"), onchange: function () {
        if (!sel.value) return;
        ensureTasks()[task].push(sel.value);
        rerender();
      } }, [h("option", { value: "", text: L("＋ 添加") })].concat(others.map(function (p) { return h("option", { value: p.name, text: p.name }); })));
      chips.appendChild(sel);
    }
    var dirty = changedTasks().indexOf(task) >= 0;
    var help = chain.length ? (running ? L("运行中：{chain}", { chain: running }) : "") : degradeText(task);
    return h("div", { class: "ui-row ui-row-stack" + (dirty ? " is-dirty" : "") + (S.errors["llm.tasks." + task] ? " is-error" : ""), "data-task": task }, [
      h("div", { class: "ui-row-text" }, [
        h("div", { class: "ui-row-label", text: taskLabel(task) }),
        help ? h("div", { class: "ui-row-help", text: help }) : null,
        S.errors["llm.tasks." + task] ? h("div", { class: "ui-row-status" }, h("div", { class: "ui-status-err", text: S.errors["llm.tasks." + task] })) : null
      ]),
      h("div", { class: "ui-row-control" }, chips)
    ]);
  }

  function renderLLM() {
    var ro = readonly(), list = curProv();
    var provCard = h("div", { class: "ui-card" }, [
      h("div", { class: "ui-card-h" }, [
        h("div", null, [h("h2", { class: "ui-card-title", text: L("已添加的模型") }),
          h("div", { class: "ui-card-sub", text: L("本机 LM Studio 免费、不出电脑；Claude / OpenAI 按用量计费。哪个任务用哪个，在下面排顺序。") })]),
        h("div", { class: "ui-card-actions" }, ro ? null : h("button", { type: "button", class: "ui-btn ui-btn-sm ui-btn-primary", text: L("＋ 添加模型"),
                                                                         onclick: function () { providerModal(null); } }))
      ]),
      S.errors["llm.providers"] ? h("div", { class: "ui-card-b ui-status-err", text: S.errors["llm.providers"] }) : null,
      list.length ? h("div", { class: "st-provs" }, list.map(providerItem))
        : h("div", { class: "ui-empty" }, [h("div", { class: "ui-empty-title", text: L("还没有模型") }),
          h("div", { text: L("不加也能用：简报、归因都会降级成列表。") })])
    ]);
    var scopeDet = h("details", { class: "ui-details", open: !!S.more["llm:scope"] || changedTasks().indexOf(EXTRA_TASK) >= 0 }, [
      h("summary", { text: L("联动候选（scope）") }),
      h("div", { class: "ui-row-help st-pad", text: L("给新持仓找同业、海外对应公司、大客户时用（tsen scope add）。用 Claude 联网检索会按次计费；留空就在 Claude Code 里准备候选。") }),
      h("div", { class: "ui-rows" }, taskRow(EXTRA_TASK))
    ]);
    scopeDet.addEventListener("toggle", function () { S.more["llm:scope"] = scopeDet.open; });
    var taskCard = h("div", { class: "ui-card" }, [
      h("div", { class: "ui-card-h" }, h("div", null, [h("h2", { class: "ui-card-title", text: L("每个任务用哪个模型") }),
        h("div", { class: "ui-card-sub", text: L("从左到右依次尝试：第一个是首选，出错或没开时换下一个。可以拖动排序。") })])),
      h("div", { class: "ui-rows" }, TASKS.map(taskRow)),
      scopeDet
    ]);
    return [provCard, taskCard, fieldsCard("llm", fieldsOf("llm"), { title: L("选项") })];
  }

  // 添加 / 编辑一个模型档案（模态框）
  function providerModal(p) {
    var adding = !p;
    var st = {
      type: p ? provType(p) : "lmstudio",
      name: p ? p.name : "",
      model: p ? p.cfg.model || "" : "",
      base_url: p ? p.cfg.base_url || "" : "",
      effort: p ? p.cfg.effort || "" : "",
      key: "",
      first: false,
      lm: null
    };
    var DEFAULTS = {
      lmstudio: { name: "local", base_url: "http://127.0.0.1:1234/v1", model: "" },
      claude: { name: "claude", base_url: "", model: "claude-sonnet-5-5" },
      openai: { name: "openai", base_url: "https://api.openai.com/v1", model: "" },
      compat: { name: "custom", base_url: "", model: "" }
    };
    function uniqueName(base) {
      var n = base, i = 2;
      while (findProv(n)) n = base + i++;
      return n;
    }
    function applyDefaults() {
      var d = DEFAULTS[st.type];
      st.name = uniqueName(d.name);
      st.base_url = d.base_url;
      st.model = d.model;
      st.effort = "";
      st.lm = null;
    }
    if (adding) applyDefaults();
    var form = h("div", { class: "st-pform" });
    delete S.tests.modal;
    draw();
    var m = openModal({
      title: adding ? L("添加模型") : L("编辑模型 {name}", { name: p.name }),
      wide: true,
      body: form,
      actions: [
        { label: L("测试"), id: "test", onclick: function () { doTest(); } },
        { label: L("取消"), onclick: function () { m.close(); } },
        { label: adding ? L("添加") : L("完成"), kind: "primary", onclick: function () { submit(); } }
      ],
      note: L("改动要点底部的“保存”才写入。")
    });

    function envName() {
      if (st.type === "claude") return (p && p.cfg.api_key_env) || "ANTHROPIC_API_KEY";
      if (st.type === "openai") return (p && p.cfg.api_key_env) || "OPENAI_API_KEY";
      if (p) return provKeyEnv(p);
      return null;
    }

    function field(label, input, help, plain) {
      return h(plain ? "div" : "label", { class: "ui-field" }, [h("span", { class: "ui-field-label", text: label }), input,
        help ? h("span", { class: "ui-field-help", text: help }) : null]);
    }
    // 整个表单重画（异步的 LM Studio 探针回来时）：记下焦点在哪个输入框、光标在哪，画完放回去，正在打的字不丢
    function redrawKeepFocus() {
      var a = document.activeElement;
      var prop = a && form.contains(a) ? a.getAttribute("data-prop") : null;
      var s0 = prop ? a.selectionStart : null, s1 = prop ? a.selectionEnd : null;
      draw();
      if (!prop) return;
      var el = form.querySelector('[data-prop="' + prop + '"]');
      if (!el) return;
      el.focus({ preventScroll: true });
      try { if (s0 !== null) el.setSelectionRange(s0, s1); } catch (e) { /* type=password 之类不支持 */ }
    }
    function textInput(prop, ph, mono) {
      var i = h("input", { class: "ui-input" + (mono ? " ui-input-mono" : ""), type: "text", autocomplete: "off", spellcheck: "false", "data-prop": prop,
                           value: st[prop], placeholder: ph || "", oninput: function () { st[prop] = i.value; } });
      return i;
    }

    function draw() {
      form.textContent = "";
      if (adding) {
        var seg = h("div", { class: "ui-seg st-type-seg", role: "radiogroup", "aria-label": L("类型") });
        ["lmstudio", "claude", "openai", "compat"].forEach(function (t) {
          seg.appendChild(h("button", { type: "button", role: "radio", "aria-checked": st.type === t ? "true" : "false", text: typeLabel(t),
                                        onclick: function () { if (st.type !== t) { st.type = t; applyDefaults(); draw(); } } }));
        });
        add(form, field(L("类型"), seg, null, true));
        add(form, field(L("名字"), textInput("name", "", true), L("任务里按这个名字引用；只用字母、数字和下划线。")));
      }
      if (st.type === "lmstudio") drawLMStudio();
      else if (st.type === "claude") {
        add(form, field(L("模型"), textInput("model", "claude-sonnet-5-5", true)));
        var eff = h("select", { class: "ui-select", onchange: function () { st.effort = eff.value; } },
          [["", L("默认")], ["low", L("低")], ["medium", L("中")], ["high", L("高")]].map(function (o) {
            return h("option", { value: o[0], text: o[1], selected: st.effort === o[0] });
          }));
        add(form, field(L("思考力度"), eff, L("越高越仔细，也越慢、越贵。")));
        add(form, keyField());
      } else if (st.type === "openai") {
        add(form, field(L("模型"), textInput("model", "gpt-5", true)));
        add(form, keyField());
      } else {
        add(form, field(L("地址"), textInput("base_url", "https://…/v1", true), L("OpenAI 兼容接口的地址（一般以 /v1 结尾）。")));
        add(form, field(L("模型"), textInput("model", "", true)));
        add(form, keyField(true));
      }
      if (adding) {
        var cb = h("input", { type: "checkbox", checked: st.first, onchange: function () { st.first = cb.checked; } });
        add(form, h("label", { class: "st-check-line" }, [cb, h("span", { text: L("设为简报、归因、事件汇总、对话的首选") })]));
      }
      add(form, testSlot("modal"));
    }

    function keyField(optional) {
      var env = envName();
      var row = env ? secretRow(env) : null;
      var has = row && row.set;
      var i = h("input", { class: "ui-input ui-input-mono", type: "password", autocomplete: "off", "data-1p-ignore": "true", "data-lpignore": "true",
                           spellcheck: "false", value: st.key, "data-prop": "key",
                           placeholder: has ? L("已填 · 末 4 位 {t}（留空 = 不改）", { t: row.tail || "" }) : optional ? L("这个服务不需要 key 就留空") : L("还没填"),
                           oninput: function () { st.key = i.value.trim(); } });
      var help = env ? L("保存在数据文件夹的 .env（{env}），不进配置文件、不回显。", { env: env }) : L("保存在数据文件夹的 .env，不进配置文件、不回显。");
      return field(L("API key"), i, help);
    }

    function drawLMStudio() {
      add(form, field(L("地址"), textInput("base_url", "http://127.0.0.1:1234/v1", true), L("LM Studio 本机服务的地址，一般不用改。")));
      var box = h("div", { class: "st-lm" });
      add(form, box);
      if (!st.lm) {
        box.appendChild(h("div", { class: "st-check st-check-muted" }, [h("span", { class: "ui-spinner" }), h("span", { text: L("正在查看 LM Studio…") })]));
        var url = "/api/settings/lmstudio" + (st.base_url ? "?base_url=" + encodeURIComponent(st.base_url) : "");
        var forType = st.type;
        api("GET", url).then(function (res) {
          if (st.type !== forType || st.lm) return;  // 已经换了类型 / 点了重新检测：这次的结果不要了
          st.lm = res;
          if (document.body.contains(form)) redrawKeepFocus();
        });
        add(form, field(L("模型"), textInput("model", "qwen/…", true)));
        return;
      }
      var res = st.lm, d = res.data || {};
      var retry = h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("重新检测"), onclick: function () { st.lm = null; draw(); } });
      if (!res.ok) {
        add(box, [h("div", { class: "ui-banner ui-banner-warn" }, [h("span", { class: "ui-banner-text", text: errText(res) }), retry])]);
        add(form, field(L("模型"), textInput("model", "", true)));
        return;
      }
      // running 才是“能不能用”：lms 不在默认位置、或地址指向局域网里另一台电脑时 installed 为 false，但服务照样开着
      if (d.running) {
        /* 服务开着：下面直接列模型 */
      } else if (d.installed === false) {
        add(box, h("div", { class: "ui-banner ui-banner-warn" }, [
          h("span", { class: "ui-banner-text", text: L("这台电脑上没找到 LM Studio。它免费、在本机运行模型，不用 key。") }),
          h("a", { class: "ui-btn ui-btn-sm ui-btn-primary", href: d.download_url || "https://lmstudio.ai", target: "_blank", rel: "noopener noreferrer", text: L("去 lmstudio.ai 下载") }),
          retry
        ]));
      } else if (d.installed) {
        add(box, h("div", { class: "ui-banner ui-banner-info" }, [
          h("span", { class: "ui-banner-text" }, [
            h("span", { text: L("LM Studio 装好了，但本机服务没开：打开 LM Studio 启动服务；不开也行，盯盘要用时会自动启动它（lms 命令行）。") }),
            d.error ? h("span", { class: "muted st-lm-err", text: " " + d.error }) : null
          ]),
          retry
        ]));
      } else {  // 查的时候超时、出错（installed 不确定）：照实说，不说“没装”
        add(box, h("div", { class: "ui-banner ui-banner-warn" }, [
          h("span", { class: "ui-banner-text", text: L("没查到 LM Studio 的状态") + (d.error ? L("：") + d.error : "") }),
          retry
        ]));
      }
      var models = (d.models || []).filter(function (x) { return !x.type || x.type === "llm" || x.type === "vlm"; });
      if (models.length) {
        if (!st.model) st.model = (models.filter(function (x) { return x.state === "loaded"; })[0] || models[0]).id;
        var minCtx = d.min_context || 32768;
        var sel = h("select", { class: "ui-select st-wide", onchange: function () { st.model = sel.value; warnCtx(); } }, models.map(function (x) {
          var parts = [x.id];
          if (x.state === "loaded") parts.push(L("已加载"));
          if (x.max_context_length) parts.push(L("最长上下文 {n}", { n: fmtCtx(x.max_context_length) }));
          return h("option", { value: x.id, text: parts.join(" · "), selected: x.id === st.model });
        }));
        if (!models.some(function (x) { return x.id === st.model; })) sel.insertBefore(h("option", { value: st.model, text: st.model, selected: true }), sel.firstChild);
        var warn = h("div", { class: "ui-field-help ui-status-warn" });
        var warnCtx = function () {
          var cur = models.filter(function (x) { return x.id === st.model; })[0];
          warn.textContent = cur && cur.max_context_length && cur.max_context_length < minCtx
            ? L("这个模型最长上下文只有 {n}，建议 ≥ {m}（简报的提示词比较长）。", { n: fmtCtx(cur.max_context_length), m: fmtCtx(minCtx) }) : "";
        };
        warnCtx();
        add(form, field(L("模型"), sel, L("建议上下文 ≥ {m}；第一次用到时会自动加载。", { m: fmtCtx(minCtx) })));
        add(form, warn);
      } else {
        if (d.running) add(box, h("div", { class: "ui-banner ui-banner-info" }, [h("span", { class: "ui-banner-text", text: L("LM Studio 里还没有下载模型：在 LM Studio 里搜索、下载一个（例如 Qwen 27B）。") }), retry]));
        add(form, field(L("模型"), textInput("model", "qwen/…", true), L("模型 ID，和 LM Studio 里显示的一样。")));
      }
    }

    function candidate() {
      var base = p ? clone(p.cfg) : {};
      if (st.type === "lmstudio") {
        base.kind = "openai_compat";
        base.base_url = st.base_url.trim();
        if (!base.lmstudio || typeof base.lmstudio !== "object") base.lmstudio = {};
      } else if (st.type === "claude") {
        base.kind = "anthropic";
        if (st.effort) base.effort = st.effort; else delete base.effort;
      } else if (st.type === "openai") {
        base.kind = "openai_compat";
        base.base_url = (p && p.cfg.base_url) || DEFAULTS.openai.base_url;
      } else {
        base.kind = "openai_compat";
        base.base_url = st.base_url.trim();
      }
      base.model = st.model.trim();
      return base;
    }

    function validate() {
      if (adding) {
        if (!/^[A-Za-z][A-Za-z0-9_]*$/.test(st.name.trim())) return L("名字只能用字母、数字和下划线，并以字母开头");
        if (findProv(st.name.trim())) return L("已经有叫 {name} 的模型了", { name: st.name.trim() });
      }
      if (!st.model.trim()) return L("请填写模型");
      if ((st.type === "lmstudio" || st.type === "compat") && !/^https?:\/\/\S+$/.test(st.base_url.trim())) return L("地址要以 http:// 或 https:// 开头");
      return null;
    }

    function doTest() {
      var err = validate();
      if (err) { m.error(err); return; }
      m.error("");
      var name = adding ? st.name.trim() : p.name;
      var env = envName();
      llmTest("modal", name, candidate(), st.key || (env ? pendingSecret(env) : undefined) || (p ? p.key : undefined));
    }

    function submit() {
      var err = validate();
      if (err) { m.error(err); return; }
      var list = ensureProv(), cfg = candidate(), env = envName();
      if (adding) {
        var np = { name: st.name.trim(), type: st.type, cfg: cfg, key: null, isNew: true, builtin: false, orig: null };
        if (st.key) {
          if (env) S.secrets[env] = st.key; else np.key = st.key;
        }
        list.push(np);
        if (st.first) {
          var tasks = ensureTasks();
          TASKS.forEach(function (t) {
            tasks[t] = [np.name].concat(tasks[t].filter(function (n) { return n !== np.name; }));
          });
        }
        if (S.tests.modal && !S.tests.modal.running) S.tests["llm:" + np.name] = S.tests.modal;
      } else {
        for (var i = 0; i < list.length; i++) {
          if (list[i].name === p.name) {
            list[i].cfg = cfg;
            if (st.key) { if (env) S.secrets[env] = st.key; else list[i].key = st.key; }
            break;
          }
        }
        if (S.tests.modal && !S.tests.modal.running) S.tests["llm:" + p.name] = S.tests.modal;
      }
      delete S.tests.modal;
      delete S.errors["llm.providers"];
      if (p) {  // 改过这个档案：它上一次保存报的错（档案本身、它的密钥变量）先拿掉，下次保存再看
        delete S.errors["llm.providers." + p.name];
        if (provKeyEnv(p)) delete S.errors[provKeyEnv(p)];
      }
      m.close();
      rerender();
    }

  }

  function fmtCtx(n) { return n >= 1024 ? Math.round(n / 1024) + "k" : String(n); }

  // ───────── 体检 ─────────

  function renderChecks() {
    var head = h("div", { class: "ui-card" }, h("div", { class: "ui-card-h" }, [
      h("div", null, [h("h2", { class: "ui-card-title", text: L("体检") }),
        h("div", { class: "ui-card-sub", text: L("逐组检查配置、密钥和各个数据源能不能用（不改配置；事件日历那组会真的刷新一次日历）。") })]),
      h("div", { class: "ui-card-actions" }, h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("重新检查"),
                                                         onclick: function () { S.checks = null; rerender(); } }))
    ]));
    var list = h("div", { class: "st-checks", id: "st-checks" });
    if (!S.checks) loadChecks();
    drawChecks(list);
    return [head, list];
  }

  function loadChecks() {
    S.checks = { loading: true, groups: [], results: {}, available: true };
    api("GET", "/api/settings/checks/groups").then(function (res) {
      if (!res.ok || !res.data) { S.checks = { error: errText(res), groups: [], results: {} }; redrawChecks(); return; }
      S.checks = { groups: res.data.groups || [], results: {}, available: res.data.available !== false };
      redrawChecks();
      if (!S.checks.available) return;
      var mine = S.checks;
      S.checks.groups.forEach(function (g) {
        mine.results[g.key] = { loading: true };
        api("POST", "/api/settings/checks/" + encodeURIComponent(g.key), {}).then(function (r) {
          if (S.checks !== mine) return;  // 点了“重新检查”：这一轮作废
          mine.results[g.key] = r.ok && r.data ? { checks: r.data.checks || [] } : { error: errText(r) };
          redrawChecks(g.key);
        });
      });
      redrawChecks();
    });
  }

  function redrawChecks(only) {
    var list = document.getElementById("st-checks");
    if (!list || S.group !== "checks") return;
    if (only) {
      var old = list.querySelector('[data-check-group="' + only + '"]');
      var g = S.checks.groups.filter(function (x) { return x.key === only; })[0];
      if (old && g) { old.parentNode.replaceChild(checkGroupCard(g), old); return; }
    }
    drawChecks(list);
  }

  function drawChecks(list) {
    list.textContent = "";
    var c = S.checks;
    if (!c) return;
    if (c.error) { list.appendChild(h("div", { class: "ui-card" }, h("div", { class: "ui-empty", text: c.error }))); return; }
    if (c.loading) { list.appendChild(h("div", { class: "ui-card" }, h("div", { class: "ui-card-b" }, [h("span", { class: "ui-skeleton", style: "width: 50%" }), h("span", { class: "ui-skeleton", style: "width: 80%" })]))); return; }
    if (!c.available) { list.appendChild(h("div", { class: "ui-card" }, h("div", { class: "ui-empty", text: L("这个网页没有在跑的内核，没法体检。") }))); return; }
    c.groups.forEach(function (g) { list.appendChild(checkGroupCard(g)); });
  }

  function checkGroupCard(g) {
    var r = S.checks.results[g.key] || { loading: true };
    var summary = null, body;
    if (r.loading) {
      summary = h("span", { class: "ui-spinner" });
      body = h("div", { class: "ui-card-b" }, [h("span", { class: "ui-skeleton", style: "width: 60%" }), h("span", { class: "ui-skeleton", style: "width: 40%" })]);
    } else if (r.error) {
      summary = h("span", { class: "ui-badge ui-badge-bad", text: L("出错了") });
      body = h("div", { class: "ui-card-b ui-status-err", text: r.error });
    } else {
      var bad = r.checks.filter(function (x) { return x.status === "bad"; }).length;
      var warn = r.checks.filter(function (x) { return x.status === "warn"; }).length;
      summary = bad ? h("span", { class: "ui-badge ui-badge-bad", text: L("{n} 项有问题", { n: bad }) })
        : warn ? h("span", { class: "ui-badge ui-badge-warn", text: L("{n} 项要注意", { n: warn }) })
          : h("span", { class: "ui-badge ui-badge-ok", text: L("正常") });
      body = r.checks.length ? h("div", { class: "st-check-list" }, r.checks.map(checkView)) : h("div", { class: "ui-empty", text: L("这一组没有要检查的") });
    }
    return h("div", { class: "ui-card", "data-check-group": g.key }, [
      h("div", { class: "ui-card-h" }, [h("h2", { class: "ui-card-title", text: g.label }), h("div", { class: "ui-card-actions" }, summary)]),
      body
    ]);
  }

  // ───────── 模态框 ─────────

  var modalSeq = 0;
  function openModal(o) {
    var prev = document.activeElement;
    var id = "st-modal-t" + (++modalSeq);
    var err = h("div", { class: "ui-modal-error", role: "alert" });
    var foot = h("div", { class: "ui-modal-f" }, o.note ? h("span", { class: "ui-modal-note", text: o.note }) : null);
    var btns = {};
    (o.actions || []).forEach(function (a, i) {
      var b = h("button", { type: "button", class: "ui-btn" + (a.kind === "primary" ? " ui-btn-primary" : a.kind === "danger" ? " ui-btn-danger ui-btn-solid" : ""),
                            text: a.label, onclick: a.onclick });
      btns[a.id || ("b" + i)] = b;
      foot.appendChild(b);
    });
    var dialog = h("div", { class: "ui-modal-dialog" + (o.wide ? " ui-modal-wide" : "") }, [
      h("div", { class: "ui-modal-h" }, [h("h2", { class: "ui-modal-title", id: id, text: o.title }), o.sub ? h("div", { class: "ui-modal-sub", text: o.sub }) : null]),
      h("div", { class: "ui-modal-b" }, [o.body, err]),
      foot
    ]);
    var overlay = h("div", { class: "ui-modal", role: "dialog", "aria-modal": "true", "aria-labelledby": id }, dialog);
    var closed = false;
    function close(v) {
      if (closed) return;
      closed = true;
      document.removeEventListener("keydown", onKey, true);
      overlay.remove();
      if (!modalRoot.children.length) document.body.classList.remove("ui-modal-open");
      if (o.onClose) o.onClose(v);
      if (prev && prev.focus && document.body.contains(prev)) prev.focus({ preventScroll: true });
    }
    function onKey(e) {
      if (e.key === "Escape") { e.stopPropagation(); close(false); }
      else if (e.key === "Tab") {  // 焦点留在对话框里
        var f = dialog.querySelectorAll("button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href]");
        if (!f.length) return;
        var first = f[0], last = f[f.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
      }
    }
    overlay.addEventListener("mousedown", function (e) { if (e.target === overlay) close(false); });
    document.addEventListener("keydown", onKey, true);
    modalRoot.appendChild(overlay);
    document.body.classList.add("ui-modal-open");
    var focusEl = dialog.querySelector("input:not([disabled]), select:not([disabled]), textarea:not([disabled])") ||
      dialog.querySelector(".ui-modal-f .ui-btn-primary, .ui-modal-f .ui-btn-solid") || dialog.querySelector("button");
    if (focusEl) focusEl.focus({ preventScroll: true });
    return {
      close: close, el: overlay, buttons: btns,
      error: function (msg) { err.textContent = msg || ""; },
      busy: function (on) { Object.keys(btns).forEach(function (k) { btns[k].disabled = !!on; }); }
    };
  }

  function confirmModal(o) {
    return new Promise(function (resolve) {
      var done = false;
      var m = openModal({
        title: o.title, sub: o.sub, wide: o.wide,
        body: typeof o.body === "string" ? h("p", { class: "st-modal-p", text: o.body }) : o.body,
        onClose: function () { if (!done) { done = true; resolve(false); } },
        actions: [
          { label: o.cancel || L("取消"), onclick: function () { m.close(); } },
          { label: o.ok || L("确定"), kind: o.danger ? "danger" : "primary", onclick: function () { done = true; resolve(true); m.close(); } }
        ]
      });
    });
  }

  // ───────── 保存 / 放弃 / 撤销 ─────────

  function buildBody() {
    var body = { expect_base: S.data.base };
    var keys = fieldChanges();
    if (keys.length) {
      body.patch = {};
      keys.forEach(function (k) { body.patch[k] = toSend(S.byKey[k], S.edits[k]); });
    }
    var sc = secretChanges();
    if (sc.length) {
      body.secrets = {};
      sc.forEach(function (n) { body.secrets[n] = S.secrets[n]; });
    }
    if (contactChanged()) body.contact_email = S.contact.trim();
    var llm = {};
    if (provChanges()) {
      llm.providers = {};
      S.prov.forEach(function (p) {
        var cfg = clone(p.cfg);
        if (p.key) cfg.key = p.key;
        llm.providers[p.name] = cfg;
      });
    }
    // 有任务改了就发全部任务的链（plan 里 llm.tasks 是整块替换；没改的照原样发，不会变）
    if (changedTasks().length) { llm.tasks = {}; Object.keys(S.tasks).forEach(function (t) { llm.tasks[t] = S.tasks[t].slice(); }); }
    if (llm.providers || llm.tasks) body.llm = llm;
    return body;
  }

  function resetEdits() {
    S.edits = {}; S.secrets = {}; S.editing = {}; S.contact = undefined; S.prov = null; S.tasks = null; S.errors = {};
  }

  function showError(res) {
    var d = res.data || {};
    if (res.status === 409 && d.reload) {
      confirmModal({ title: L("配置文件在别处被改过"), body: (d.detail ? d.detail + "\n\n" : "") + L("重新载入会丢掉这里还没保存的改动。"),
                     ok: L("重新载入"), cancel: L("先不") }).then(function (yes) {
        if (!yes) return;
        resetEdits();
        load().then(function () { T.toast(L("已重新载入：没保存的改动已丢掉")); });
      });
      return;
    }
    if (d.secrets_saved && d.secrets_saved.length) {  // .env 写好了、settings.yaml 没写成：已保存的密钥从待保存里拿掉
      d.secrets_saved.forEach(function (n) { delete S.secrets[n]; delete S.editing[n]; });
      if (S.contact !== undefined && d.secrets_saved.some(function (n) { return n === "SEC_EDGAR_USER_AGENT" || n === "BLS_USER_AGENT"; })) S.contact = undefined;
    }
    var key = d.key;
    if (key) {
      S.errors[key] = d.detail || errText(res);
      var g = groupOfKey(key) || (key.indexOf("llm") === 0 ? "llm" : null) || (providerOfKey(key) ? "llm" : null) ||
        (secretRow(key) ? SECRET_PAGE[secretRow(key).group] : null) ||
        (key === "contact_email" || CONTACT_NAMES.indexOf(key) >= 0 ? "sources" : null);
      if (secretRow(key)) S.errors[key] = d.detail;
      if (g && g !== S.group) { history.replaceState(null, "", "#" + g); setGroup(g); }
    }
    var after = d.secrets_saved && d.secrets_saved.length ? load(true) : Promise.resolve();
    after.then(function () {
      rerender();
      var row = key ? bodyEl.querySelector(rowSelector(key)) : null;
      if (row) row.scrollIntoView({ block: "center", behavior: "smooth" });
    });
    T.toast(d.detail || errText(res));
  }

  function diffList(plan) {
    var items = (plan.items || []).map(function (it) {
      return h("li", null, [
        h("span", { class: "ui-diff-label", text: it.label }),
        it.apply === "hot" ? h("span", { class: "ui-badge ui-badge-ok", text: L("立即生效") }) : h("span", { class: "ui-badge ui-badge-muted", text: L("重启后生效") }),
        h("span", { class: "ui-diff-vals" }, [
          h("span", { class: "ui-diff-old", text: fmtPlanVal(it.key, it.old) }), h("span", { class: "ui-diff-arrow", text: "→" }),
          h("span", { class: "ui-diff-new", text: fmtPlanVal(it.key, it.new) })
        ])
      ]);
    });
    (plan.secrets || []).forEach(function (s) {
      var vals = hasOwn(s, "new") || hasOwn(s, "old")
        ? h("span", { class: "ui-diff-vals" }, [h("span", { class: "ui-diff-old", text: fmtVal(s.old) }), h("span", { class: "ui-diff-arrow", text: "→" }),
          h("span", { class: "ui-diff-new", text: fmtVal(s.new) })])
        : h("span", { class: "ui-diff-vals" }, h("span", { class: "ui-diff-new", text: s.action === "clear" ? L("清空") : L("填入新的值（不显示）") }));
      items.push(h("li", null, [h("span", { class: "ui-diff-label", text: s.label }), h("span", { class: "ui-badge ui-badge-muted", text: ".env" }), vals]));
    });
    return h("ul", { class: "ui-diff" }, items);
  }

  function save() {
    if (readonly() || !dirtyCount()) return;
    var body = buildBody();
    var btn = document.getElementById("st-save");
    btn.disabled = true;
    api("POST", "/api/settings/plan", body).then(function (res) {
      btn.disabled = false;
      if (!res.ok) { showError(res); return; }
      var plan = res.data || {};
      var n = (plan.items || []).length + (plan.secrets || []).length;
      if (!n) {
        resetEdits(); rerender(); renderTop();
        T.toast(L("和现在的配置一样，没有要保存的"));
        return;
      }
      var hot = (plan.items || []).filter(function (x) { return x.apply === "hot"; }).length;
      var later = (plan.items || []).length - hot;
      // 盯盘没在跑（设置模式、单独运行的网页）：没有“重启”，写进文件、启动盯盘时整份读进去
      var idle = S.data && S.data.service_running === false;
      var notes = [];
      if (later && !idle) notes.push(L("{n} 项要重启盯盘才生效。", { n: later }));
      if ((plan.secrets || []).length) notes.push(L("密钥不进修改历史：撤销只能恢复配置文件里的改动。"));
      var m = openModal({
        title: L("保存这 {n} 项改动？", { n: n }), wide: true,
        sub: idle ? L("盯盘没在运行：保存后，启动盯盘时生效")
          : later ? L("{a} 项立即生效，{b} 项重启后生效", { a: hot + (plan.secrets || []).length, b: later }) : L("保存后立即生效"),
        body: h("div", null, [diffList(plan), notes.length ? h("p", { class: "ui-row-help st-modal-p", text: notes.join(" ") }) : null]),
        actions: [
          { label: L("取消"), onclick: function () { m.close(); } },
          { label: L("保存"), kind: "primary", id: "ok", onclick: function () {
            m.busy(true); m.error("");
            api("POST", "/api/settings/save", body).then(function (r) {
              if (!r.ok) { m.close(); showError(r); return; }
              m.close();
              afterWrite(r.data || {});
            });
          } }
        ]
      });
    });
  }

  function afterWrite(d) {
    resetEdits();
    S.tests = {};
    T.toast(d.note || L("已保存"));
    load().then(function () { if (T.refreshStatus) T.refreshStatus(); });
  }

  function undoLast(lc) {
    if (readonly() || !lc || !lc.can_undo) return;
    var body = h("div", null, [
      h("p", { class: "st-modal-p", text: L("下面这些会改回去：") }),
      h("ul", { class: "ui-diff" }, lc.items.map(function (it) {
        return h("li", null, [h("span", { class: "ui-diff-label", text: it.label }), h("span", { class: "ui-diff-vals" }, [
          h("span", { class: "ui-diff-old", text: fmtPlanVal(it.key, it.new) }), h("span", { class: "ui-diff-arrow", text: "→" }),
          h("span", { class: "ui-diff-new", text: fmtPlanVal(it.key, it.old) })])]);
      })),
      dirtyCount() ? h("p", { class: "ui-row-help st-modal-p", text: L("这里还没保存的改动会被丢掉。") }) : null
    ]);
    confirmModal({ title: L("撤销最近一次修改？"), body: body, ok: L("撤销"), wide: true }).then(function (yes) {
      if (!yes) return;
      api("POST", "/api/settings/undo", { expect_id: lc.id }).then(function (r) {
        if (!r.ok) { showError(r); return; }
        afterWrite(r.data || {});
      });
    });
  }

  document.getElementById("st-save").addEventListener("click", save);
  document.getElementById("st-discard").addEventListener("click", function () {
    var n = dirtyCount();
    if (!n) return;
    confirmModal({ title: L("放弃 {n} 项改动？", { n: n }), body: L("页面上的改动都会还原成现在的配置。"), ok: L("放弃"), danger: true }).then(function (yes) {
      if (!yes) return;
      resetEdits();
      rerender();
      renderTop();
    });
  });

  window.addEventListener("beforeunload", function (e) {
    if (!readonly() && dirtyCount()) { e.preventDefault(); e.returnValue = ""; return ""; }
  });

  // 顶部横幅的轮询带来最新的待重启项：只更新小圆点和字段的提示（不打断输入）
  document.addEventListener("tsen:status", function (e) {
    var st = e.detail || {};
    if (!S.data || !Array.isArray(st.restart_required) || same(st.restart_required, S.data.pending_restart)) return;
    S.data.pending_restart = st.restart_required;
    S.data.pending_restart_labels = st.restart_required_labels || [];
    renderNavMarks();
    Object.keys(S.rows).forEach(refreshRow);
  });
  // 重启完成：重新载入（运行中的值、心跳都变了），保留还没保存的输入
  document.addEventListener("tsen:restarted", function () { load(true); });

  // ───────── 载入 ─────────

  function load(keep) {
    S.loading = true;
    return api("GET", "/api/settings").then(function (res) {
      S.loading = false;
      if (!res.ok || !res.data) {
        bodyEl.textContent = "";
        add(bodyEl, h("div", { class: "ui-card" }, h("div", { class: "ui-empty" }, [
          h("div", { class: "ui-empty-title", text: L("设置没有载入") }),
          h("div", { text: errText(res) }),
          h("button", { type: "button", class: "ui-btn ui-btn-sm st-retry", text: L("重试"), onclick: function () { load(keep); } })
        ])));
        return;
      }
      S.data = res.data;
      S.byKey = {};
      (S.data.fields || []).forEach(function (f) { S.byKey[f.key] = f; });
      if (!keep) resetEdits();
      else {  // 保留输入：去掉已经不存在的字段，和已经等于新值的（例如飞书绑定顺带把推送渠道写成了飞书：不再算“没保存的改动”）
        Object.keys(S.edits).forEach(function (k) {
          var f = S.byKey[k];
          if (!f || (S.edits[k] !== RESET && same(norm(f, S.edits[k]), norm(f, f.value)))) delete S.edits[k];
        });
      }
      root.classList.toggle("st-readonly", !!S.data.readonly);
      var want = location.hash.slice(1);
      if (want === "pending") { want = firstPendingGroup(); history.replaceState(null, "", "#" + want); }
      S.group = validGroup(want) ? want : validGroup(S.group) ? S.group : "general";
      renderNav();
      renderTop();
      renderGroup();
    });
  }

  load();
})();
