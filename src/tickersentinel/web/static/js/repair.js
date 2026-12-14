/* 配置修复页（/setup/repair）：页面上的一切都从接口来（web/pages/setup.py + web/repair_data.py），配置读不通时也能用。
   - GET /api/repair：一行说明 + 完整报错、每个配置文件（哪个可能出错、YAML 的行号）、两种撤销、数据文件夹的路径。
   - ① 撤销最近一次修改：settings_history / scope_history 的最近一次（文件之后没被别处改过才能撤销）→ POST /api/repair/undo。
   - ② 直接编辑文件：GET /api/repair/file 取原文和指纹；[检查] POST /api/repair/validate（整套加载，不写）；
     [保存] 先验证，通过才 POST /api/repair/save（原子写、原文备份进 settings_history；指纹不对 409 → 重新载入）。
   - ③ 打开配置文件夹：在 app 里 tsen.native.call("openDataFolder", {sub: "config"})（外壳打开 settings.yaml 所在的文件夹）；不在 app 里显示路径（可复制）。
   - 修好以后：向导没走完 → 自动回到 /setup；否则提示“可以启动盯盘了”（在 app 的设置模式里给“启动盯盘”按钮和“打开设置”）。
     在别处（自己的编辑器）改好的：页面开着时每 3 秒重新诊断一次（没有没保存的输入时），读得通了照样显示这一步。
   组件类来自 css/ui.css，布局在 css/setup.css；文字一律 L("中文")（= tsen.t，英文在 i18n.en.js）。 */
(function () {
  "use strict";
  var root = document.getElementById("repair-root");
  if (!root || !window.tsen) return;
  var T = window.tsen;
  function L(s, v) { return T.t(s, v); }

  var S = { data: null, loadError: null, file: null, key: null, text: null, version: null, check: null, busy: false, redirecting: false };
  var bodyEl = document.getElementById("repair-body");
  var errorEl = document.getElementById("repair-error");
  var modalRoot = document.getElementById("rp-modal-root");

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
        else if (k === "checked" || k === "disabled" || k === "hidden" || k === "open") e[k] = !!v;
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
  function api(method, url, body) {
    var opts = { method: method, headers: {} };
    if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
    return T.fetch(url, opts).then(function (r) {
      return r.text().then(function (txt) {
        var data = null;
        try { data = txt ? JSON.parse(txt) : null; } catch (e) { data = null; }
        return { ok: r.ok, status: r.status, data: data };
      });
    }, function () { return { ok: false, status: 0, data: null }; });
  }
  function errText(res) {
    if (res.data && typeof res.data.detail === "string" && res.data.detail) return res.data.detail;
    if (res.status === 403) return L("页面已过期，请刷新");
    return res.status ? L("请求失败（{s}）", { s: res.status }) : L("连不上网页服务");
  }
  function readonly() { return S.data ? !!S.data.readonly : root.getAttribute("data-readonly") === "1"; }
  // 别的文件（validate / save 的 others：这一份改好了、错在它们身上）→ 文件名
  function otherNames(keys) {
    var files = (S.data && S.data.files) || [];
    return (keys || []).map(function (k) {
      var f = files.filter(function (x) { return x.key === k; })[0];
      return f ? f.name : k;
    }).join(L("、"));
  }

  function checkOf(d, title) {
    var partial = !d.ok && !!d.own_ok;
    return { ok: !!d.ok, partial: partial, others: partial ? otherNames(d.others) : "", error: d.error, detail: d.detail || [],
             title: d.ok || partial ? null : title };
  }

  function dirty() { return S.text !== null && S.file && S.text !== S.file.text; }
  function fmtTime(iso) {
    if (!iso) return "";
    var dt = new Date(iso);
    if (isNaN(dt)) return String(iso);
    try {
      return dt.toLocaleString(T.lang === "en" ? "en-US" : "zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
    } catch (e) { return dt.toISOString().slice(5, 16).replace("T", " "); }
  }
  // 报错里的“line 97”→ 行号（YAML 的报错带行列）
  function errorLines(list) {
    var out = {};
    (list || []).forEach(function (s) {
      String(s).replace(/line (\d+)/g, function (m, n) { out[Number(n)] = true; return m; });
    });
    return out;
  }

  // ───────── 模态框 ─────────

  function confirmModal(o) {
    return new Promise(function (resolve) {
      var prev = document.activeElement, done = false;
      var dialog = h("div", { class: "ui-modal-dialog" }, [
        h("div", { class: "ui-modal-h" }, h("h2", { class: "ui-modal-title", id: "rp-modal-t", text: o.title })),
        h("div", { class: "ui-modal-b" }, typeof o.body === "string" ? h("p", { class: "sw-p", text: o.body }) : o.body),
        h("div", { class: "ui-modal-f" }, [
          h("button", { type: "button", class: "ui-btn", text: o.cancel || L("取消"), onclick: function () { close(false); } }),
          h("button", { type: "button", class: "ui-btn " + (o.danger ? "ui-btn-danger ui-btn-solid" : "ui-btn-primary"), text: o.ok || L("确定"),
                        onclick: function () { close(true); } })
        ])
      ]);
      var overlay = h("div", { class: "ui-modal", role: "dialog", "aria-modal": "true", "aria-labelledby": "rp-modal-t" }, dialog);
      function onKey(e) { if (e.key === "Escape") { e.stopImmediatePropagation(); close(false); } }
      function close(v) {
        if (done) return;
        done = true;
        document.removeEventListener("keydown", onKey, true);
        overlay.remove();
        document.body.classList.remove("ui-modal-open");
        if (prev && prev.focus && document.body.contains(prev)) prev.focus({ preventScroll: true });
        resolve(v);
      }
      overlay.addEventListener("mousedown", function (e) { if (e.target === overlay) close(false); });
      document.addEventListener("keydown", onKey, true);
      modalRoot.appendChild(overlay);
      document.body.classList.add("ui-modal-open");
      dialog.querySelector(".ui-modal-f .ui-btn-primary, .ui-modal-f button").focus({ preventScroll: true });
    });
  }

  // ───────── 载入 ─────────

  function load(keepFile) {
    return api("GET", "/api/repair").then(function (r) {
      if (!r.ok || !r.data) { S.loadError = errText(r); render(); return; }
      S.loadError = null;
      S.data = r.data;
      if (errorEl) {  // 一份一份地修时报错会变：横幅跟着换
        errorEl.hidden = !!r.data.ok;
        var txt = errorEl.querySelector(".ui-banner-text");
        if (!r.data.ok && r.data.error && txt) {
          txt.textContent = "";
          txt.appendChild(h("strong", { text: L("配置读不通：") }));
          txt.appendChild(document.createTextNode(r.data.error));
        }
      }
      var files = r.data.files || [];
      var want = keepFile && S.key && files.some(function (f) { return f.key === S.key; }) ? S.key : null;
      if (!want) {
        var sus = files.filter(function (f) { return f.suspect; })[0];
        want = (sus || files[0] || {}).key || null;
      }
      render();
      if (want && (want !== S.key || !S.file)) openFile(want);
      if (r.data.ok && r.data.next && !S.redirecting) goNext(r.data.next);
    });
  }
  function goNext(url) {
    S.redirecting = true;
    render();
    setTimeout(function () { location.href = url; }, 1400);
  }

  function openFile(key) {
    if (dirty() && key !== S.key) {
      confirmModal({ title: L("放弃没保存的改动？"), body: L("{f} 里改过的内容还没保存。", { f: S.file.name }), ok: L("放弃"), danger: true }).then(function (yes) {
        if (yes) { S.text = null; openFile(key); }
      });
      return;
    }
    S.key = key; S.file = null; S.text = null; S.check = null;
    drawEditor();
    api("GET", "/api/repair/file?key=" + encodeURIComponent(key)).then(function (r) {
      if (S.key !== key) return;
      if (!r.ok || !r.data) { S.file = { error: errText(r), key: key, name: key, text: "" }; drawEditor(); return; }
      S.file = r.data;
      S.text = r.data.text || "";
      S.version = r.data.version;
      drawEditor();
    });
  }

  // ───────── 页面 ─────────

  function render() {
    var keep = captureEditor(), pageY = window.scrollY;  // 整页重画（保存后重新诊断）：编辑框和页面都留在原处
    bodyEl.textContent = "";
    if (S.loadError) {
      bodyEl.appendChild(h("div", { class: "ui-banner ui-banner-warn" }, [
        h("span", { class: "ui-banner-text", text: L("没有读到诊断：{e}", { e: S.loadError }) }),
        h("span", { class: "ui-banner-actions" }, h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("重试"), onclick: function () { load(true); } }))
      ]));
      return;
    }
    var d = S.data;
    if (!d) return;
    if (readonly()) {
      bodyEl.appendChild(h("div", { class: "ui-banner ui-banner-warn" }, h("span", { class: "ui-banner-text",
        text: L("预览模式（tsen web --preview）：可以看、可以检查，但不写配置。") })));
    }
    bodyEl.appendChild(d.ok ? okCard() : problemCard());
    bodyEl.appendChild(undoCard());
    bodyEl.appendChild(h("div", { class: "ui-card rp-editor-card", id: "rp-editor", "data-repair": "edit" }));
    bodyEl.appendChild(folderCard());
    drawEditor(keep);
    if (keep) window.scrollTo(window.scrollX, pageY);
  }

  function okCard() {
    var d = S.data;
    var inApp = T.native.available && d.mode === "setup";
    var actions = [];
    if (S.redirecting) actions.push(h("span", { class: "rp-redirect" }, [h("span", { class: "ui-spinner" }), L("正在回到首次向导…")]));
    else if (d.next) actions.push(h("a", { class: "ui-btn ui-btn-sm ui-btn-primary", href: d.next, text: L("继续首次向导") }));
    else if (inApp) {
      actions.push(h("button", { type: "button", class: "ui-btn ui-btn-sm ui-btn-primary", "data-native": "start", text: L("启动盯盘"), onclick: startMonitor }));
      actions.push(h("a", { class: "ui-btn ui-btn-sm", href: "/settings", text: L("打开设置") }));
    }
    else if (d.mode === "setup") actions.push(h("a", { class: "ui-btn ui-btn-sm", href: "/settings", text: L("打开设置") }));
    return h("div", { class: "ui-banner ui-banner-ok rp-status", role: "status", "data-repair": "ok" }, [
      h("span", { class: "ui-dot ui-dot-ok" }),
      h("div", { class: "ui-banner-text" }, [
        h("div", { class: "rp-status-title", text: d.note || L("配置读得通。") }),
        !d.next && !inApp && d.mode === "setup" ? h("div", { class: "rp-sub", text: L("现在运行 tsen run 启动盯盘（或者在 app 里点“启动盯盘”）。") }) : null
      ]),
      actions.length ? h("span", { class: "ui-banner-actions" }, actions) : null
    ]);
  }

  function problemCard() {
    var d = S.data;
    var sus = (d.files || []).filter(function (f) { return f.suspect; });
    return h("div", { class: "ui-card rp-problem", "data-repair": "problem" }, [
      h("div", { class: "ui-card-h" }, h("div", null, [
        h("h2", { class: "ui-card-title", text: L("哪里出错了") }),
        h("div", { class: "ui-card-sub", text: sus.length ? L("多半在 {f}。", { f: sus.map(function (f) { return f.path; }).join(L("、")) })
                                                        : L("没认出是哪个文件：看下面的完整报错。") })
      ])),
      h("div", { class: "ui-card-b rp-stack" }, [
        h("pre", { class: "rp-detail" }, (d.detail && d.detail.length ? d.detail : [d.error || ""]).join("\n\n")),
        h("div", { class: "ui-row-help", text: L("改法有三种：撤销最近一次修改、在下面直接编辑出错的文件，或者打开配置文件夹自己改。") })
      ])
    ]);
  }

  function undoItem(kind, u) {
    // settings_history 的 items 是改过的键（点路径；修复页的编辑是 file:<文件名>）
    var keys = (u.items || []).map(function (x) {
      x = String(x);
      return x.indexOf("file:") === 0 ? L("直接编辑 {f}", { f: x.slice(5) }) : x;
    });
    var title = kind === "settings" ? L("设置：{items}", { items: keys.join(", ") || u.file || "" })
      : L("监控范围：{s}", { s: u.summary || "" });
    return h("li", { class: "rp-undo", "data-undo": kind }, [
      h("div", { class: "rp-undo-text" }, [
        h("div", { class: "rp-undo-title", text: title }),
        h("div", { class: "rp-sub" }, [fmtTime(u.at), u.file ? " · " + u.file : "", u.files && u.files.length ? " · " + u.files.join(", ") : ""]),
        u.blocked ? h("div", { class: "rp-sub ui-status-warn", text: u.blocked }) : null
      ]),
      h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("撤销"), disabled: !u.can_undo || S.busy, title: u.blocked || null,
                    onclick: function () { undo(kind, u, title); } })
    ]);
  }
  function undoCard() {
    var d = S.data, items = [];
    if (d.settings_undo) items.push(undoItem("settings", d.settings_undo));
    if (d.scope_undo) items.push(undoItem("scope", d.scope_undo));
    return h("div", { class: "ui-card", "data-repair": "undo" }, [
      h("div", { class: "ui-card-h" }, h("div", null, [
        h("h2", { class: "ui-card-title" }, [h("span", { class: "rp-num", text: "1" }), L("撤销最近一次修改")]),
        h("div", { class: "ui-card-sub", text: L("在设置页、持仓页或这里改过之后读不通了：退回改之前的文件。") })
      ])),
      items.length ? h("ul", { class: "rp-undos" }, items)
        : h("div", { class: "ui-card-b rp-sub", text: L("没有可撤销的记录（手工改的文件没有备份）。") })
    ]);
  }
  function undo(kind, u, title) {
    confirmModal({ title: L("撤销这一次修改？"), body: title, ok: L("撤销") }).then(function (yes) {
      if (!yes) return;
      S.busy = true;
      api("POST", "/api/repair/undo", { kind: kind, expect_id: u.id }).then(function (r) {
        S.busy = false;
        if (!r.ok || !r.data) { T.toast(errText(r)); load(true); return; }
        T.toast(r.data.note || L("已撤销"));
        S.text = null; S.file = null;
        load(false);
      });
    });
  }

  function folderCard() {
    var d = S.data;
    var path = d.folder_abs || d.folder || "";
    var copy = h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("复制路径"), onclick: function () {
      var done = function () { T.toast(L("已复制")); };
      if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(path).then(done, function () { T.toast(path); });
      else T.toast(path);
    } });
    var open = T.native.available ? h("button", { type: "button", class: "ui-btn ui-btn-sm ui-btn-primary", "data-native": "openDataFolder", text: L("打开配置文件夹"),
      onclick: function () {
        T.native.call("openDataFolder", { sub: "config" }).then(null, function (err) { T.toast((err && err.message) || L("没能打开")); });
      } }) : null;
    return h("div", { class: "ui-card", "data-repair": "folder" }, [
      h("div", { class: "ui-card-h" }, [h("div", null, [
        h("h2", { class: "ui-card-title" }, [h("span", { class: "rp-num", text: "3" }), L("打开配置文件夹")]),
        h("div", { class: "ui-card-sub", text: open ? L("用自己的编辑器改；改好后回到这里，页面会重新检查。") : L("用自己的编辑器打开这个文件夹里的文件改；改好后刷新这一页。") })
      ]), h("div", { class: "ui-card-actions" }, [open, copy])]),
      h("div", { class: "ui-card-b" }, h("code", { class: "rp-path", text: path }))
    ]);
  }

  // ───────── ② 直接编辑 ─────────

  // 重画前记下编辑框的位置（滚动、光标、焦点）：检查 / 保存 / Cmd+S 之后接着在原处改，不跳回第一行
  function captureEditor() {
    var oldTa = document.querySelector("#rp-editor textarea.rp-text");
    if (!oldTa || !S.file || oldTa.getAttribute("data-repair-text") !== S.key) return null;
    return { top: oldTa.scrollTop, left: oldTa.scrollLeft, start: oldTa.selectionStart, end: oldTa.selectionEnd,
             focus: document.activeElement === oldTa };
  }

  function drawEditor(kept) {
    var box = document.getElementById("rp-editor");
    if (!box || !S.data) return;
    var keep = kept !== undefined ? kept : captureEditor();
    box.textContent = "";
    var files = S.data.files || [];
    var seg = h("div", { class: "ui-seg rp-files", role: "tablist", "aria-label": L("配置文件") }, files.map(function (f) {
      return h("button", { type: "button", role: "tab", "aria-selected": f.key === S.key ? "true" : "false", "aria-pressed": f.key === S.key ? "true" : "false",
                           "data-file": f.key, title: f.path, onclick: function () { if (f.key !== S.key) openFile(f.key); } }, [
        f.suspect ? h("span", { class: "ui-dot ui-dot-bad" }) : null, " ", f.name
      ]);
    }));
    add(box, h("div", { class: "ui-card-h" }, [h("div", null, [
      h("h2", { class: "ui-card-title" }, [h("span", { class: "rp-num", text: "2" }), L("直接编辑文件")]),
      h("div", { class: "ui-card-sub", text: L("保存前先把整套配置加载一遍：读得通才写入（原文备份进设置历史，能撤销）；读不通就不写，显示报错。") })
    ])]));
    var b = h("div", { class: "ui-card-b rp-stack" }, seg);
    box.appendChild(b);
    var f = S.file;
    if (!f) {
      b.appendChild(h("div", { class: "rp-editor-skel" }, [h("span", { class: "ui-skeleton" }), h("span", { class: "ui-skeleton", style: "width: 80%" }),
        h("span", { class: "ui-skeleton", style: "width: 60%" })]));
      return;
    }
    if (f.error) { b.appendChild(h("div", { class: "ui-banner ui-banner-warn" }, h("span", { class: "ui-banner-text", text: f.error }))); return; }
    var meta = files.filter(function (x) { return x.key === S.key; })[0] || {};
    var bad = S.check && S.check.partial ? {}  // 错在别的文件上：这份不标行
      : errorLines((S.check && !S.check.ok ? S.check.detail.concat([S.check.error || ""]) : meta.errors) || []);
    var ro = readonly();
    var gutter = h("pre", { class: "rp-gutter", "aria-hidden": "true" });
    // 检查 / 保存进行中不许改：保存成功后“已保存”的是发出去的那份文本
    var ta = h("textarea", { class: "rp-text", spellcheck: "false", autocapitalize: "off", autocomplete: "off", wrap: "off",
                             "aria-label": L("{f} 的内容", { f: f.name }), readonly: ro || S.busy ? true : null, "data-repair-text": f.key });
    ta.value = S.text;
    function numbers() {
      var n = ta.value.split("\n").length, frag = [];
      for (var i = 1; i <= n; i++) frag.push(bad[i] ? "● " + i : String(i));
      gutter.textContent = frag.join("\n");
    }
    ta.addEventListener("input", function () {
      S.text = ta.value;
      numbers();
      stateEl.textContent = dirty() ? L("有没保存的改动") : "";
      saveBtn.disabled = ro || !dirty() || S.busy;
      revertBtn.disabled = !dirty() || S.busy;
    });
    ta.addEventListener("scroll", function () { gutter.scrollTop = ta.scrollTop; });
    ta.addEventListener("keydown", function (e) {  // Tab 插两个空格（YAML 不认 tab）；Cmd/Ctrl+S 保存
      if (e.key === "Tab" && !e.shiftKey && !e.metaKey && !e.ctrlKey && !ro) {
        e.preventDefault();
        var s = ta.selectionStart, en = ta.selectionEnd;
        ta.setRangeText("  ", s, en, "end");
        ta.dispatchEvent(new Event("input"));
      } else if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
        e.preventDefault();
        save();
      }
    });
    numbers();
    b.appendChild(h("div", { class: "rp-file-meta" }, [h("code", { text: f.path }), meta.suspect ? h("span", { class: "ui-badge ui-badge-bad", text: L("可能出错") }) : null,
      !f.exists ? h("span", { class: "ui-badge ui-badge-warn", text: L("文件不存在") }) : null]));
    b.appendChild(h("div", { class: "rp-editor" }, [gutter, ta]));
    if (keep) {
      try { ta.setSelectionRange(keep.start, keep.end); } catch (e) { /* 文本变短了 */ }
      if (keep.focus) ta.focus({ preventScroll: true });
      ta.scrollTop = keep.top; ta.scrollLeft = keep.left;
      gutter.scrollTop = ta.scrollTop;
    }
    var result = h("div", { class: "rp-result", "aria-live": "polite" });
    if (S.check) {
      if (S.check.ok) {
        result.appendChild(h("div", { class: "ui-banner ui-banner-ok" }, [h("span", { class: "ui-dot ui-dot-ok" }),
          h("span", { class: "ui-banner-text", text: S.check.saved ? L("已保存：配置读得通了。") : L("检查通过：这样改之后整套配置读得通。") })]));
      } else if (S.check.partial) {  // 几个文件同时坏了：这份好了，可以先存、再去改下一份
        result.appendChild(h("div", { class: "ui-banner ui-banner-warn", role: "status" }, [h("span", { class: "ui-dot ui-dot-warn" }),
          h("div", { class: "ui-banner-text" }, [
            h("div", { class: "rp-status-title", text: S.check.saved
              ? L("已保存这一份；还有别的文件读不通：{f}。在上面切到它接着改。", { f: S.check.others })
              : L("这一份没问题了，可以保存；还有别的文件读不通：{f}。", { f: S.check.others }) }),
            h("pre", { class: "rp-detail rp-detail-sm", text: (S.check.detail && S.check.detail.length ? S.check.detail : [S.check.error || ""]).join("\n\n") })])]));
      } else {
        result.appendChild(h("div", { class: "ui-banner ui-banner-bad", role: "alert" }, [h("span", { class: "ui-dot ui-dot-bad" }),
          h("div", { class: "ui-banner-text" }, [h("div", { class: "rp-status-title", text: S.check.title || L("还是读不通") }),
            h("pre", { class: "rp-detail rp-detail-sm", text: (S.check.detail && S.check.detail.length ? S.check.detail : [S.check.error || ""]).join("\n\n") })])]));
      }
    } else if (meta.errors && meta.errors.length) {
      result.appendChild(h("div", { class: "rp-sub ui-status-err", text: meta.errors.join("\n") }));
    }
    var stateEl = h("span", { class: "rp-dirty", text: dirty() ? L("有没保存的改动") : "" });
    var checkBtn = h("button", { type: "button", class: "ui-btn", "data-repair-action": "validate", text: L("检查"), disabled: S.busy, onclick: validate });
    var revertBtn = h("button", { type: "button", class: "ui-btn ui-btn-ghost", "data-repair-action": "revert", text: L("放弃改动"), disabled: !dirty() || S.busy,
                                  onclick: function () { S.text = S.file.text; S.check = null; drawEditor(); } });
    var saveBtn = h("button", { type: "button", class: "ui-btn ui-btn-primary", "data-repair-action": "save", disabled: ro || !dirty() || S.busy, onclick: save },
      S.busy ? [h("span", { class: "ui-spinner" }), L("保存")] : L("保存"));
    b.appendChild(result);
    b.appendChild(h("div", { class: "rp-actions" }, [stateEl, h("span", { class: "rp-spacer" }), revertBtn, checkBtn, saveBtn]));
  }

  function validate() {
    if (!S.file || S.busy) return;
    S.busy = true;
    drawEditor();
    api("POST", "/api/repair/validate", { key: S.key, text: S.text }).then(function (r) {
      S.busy = false;
      if (!r.ok || !r.data) S.check = { ok: false, error: errText(r), detail: [] };
      else S.check = checkOf(r.data, L("还是读不通"));
      drawEditor();
    });
  }

  function save() {
    if (!S.file || S.busy || readonly() || !dirty()) return;
    S.busy = true;
    var sent = S.text;  // 验证和保存的都是这一份；成功后记成“已保存”的也是它
    drawEditor();
    api("POST", "/api/repair/validate", { key: S.key, text: sent }).then(function (v) {
      if (!v.ok || !v.data || !(v.data.ok || v.data.own_ok)) {
        S.busy = false;
        S.check = v.ok && v.data ? checkOf(v.data, L("没有保存：这样改之后配置还是读不通")) : { ok: false, error: errText(v), detail: [] };
        drawEditor();
        return;
      }
      api("POST", "/api/repair/save", { key: S.key, text: sent, expect: S.version }).then(function (r) {
        S.busy = false;
        var d = r.data || {};
        if (r.status === 409 && d.reload) {
          drawEditor();
          confirmModal({ title: L("文件在别处被改过"), body: L("打开这一页之后，{f} 又被别处改过。重新载入会丢掉这里的改动。", { f: S.file.name }),
                         ok: L("重新载入"), cancel: L("先不") }).then(function (yes) {
            if (yes) { S.text = null; var k = S.key; S.file = null; S.key = null; openFile(k); }
          });
          return;
        }
        if (!r.ok || d.ok === false) {
          S.check = { ok: false, error: d.error || errText(r), detail: d.detail || [], title: d.detail_text || L("没有保存") };
          drawEditor();
          return;
        }
        T.toast(d.note || L("已保存"));
        S.file.text = sent;
        S.version = d.version;
        S.check = d.config_ok === false ? { ok: false, partial: true, saved: true, others: otherNames(d.others), error: d.error, detail: d.detail || [] }
          : { ok: true, saved: true };
        if (d.next) goNext(d.next);
        load(true);
      });
    });
  }

  function startMonitor() {
    var ov = document.getElementById("restart-overlay");
    var show = function (title, sub, failed) {
      if (!ov) return;
      ov.hidden = false;
      document.body.classList.add("ui-modal-open");
      document.getElementById("restart-overlay-title").textContent = title;
      document.getElementById("restart-overlay-sub").textContent = sub || "";
      document.getElementById("restart-overlay-spin").hidden = !!failed;
      document.getElementById("restart-overlay-close").hidden = !failed;
    };
    show(L("正在启动盯盘…"), L("启动好以后窗口会切到总览"));
    T.native.call("start", {}, { timeout: 120000 }).then(null, function (err) {
      if (err && err.timeout) show(L("app 没有回应"), L("看一下菜单栏里的状态；盯盘可能已经在启动了。"), true);
      else show(L("没能启动盯盘"), (err && err.message) || "", true);
    });
  }

  window.addEventListener("beforeunload", function (e) {
    if (dirty() && !S.redirecting) { e.preventDefault(); e.returnValue = ""; return ""; }
  });
  // 在别处（自己的编辑器）改好了：回到这一页时重新检查；页面开着时也每隔几秒查一次（app 的窗口在编辑器旁边一直可见，
  // 不会触发 visibilitychange——外壳的状态早变成“已停止”，这一页却一直挂着旧的报错，2026-12-13 实测）。
  // 修好了：编辑框换成磁盘上的新文本，显示“配置读得通”和下一步（向导没走完 → 自动回向导；否则启动盯盘 / 打开设置）
  var POLL_MS = 3000;
  function recheck() {
    if (document.hidden || dirty() || S.busy || S.redirecting) return;
    if (!S.loadError && !(S.data && !S.data.ok)) return;
    var key = S.key;
    load(true).then(function () {
      if (S.data && S.data.ok && key && S.key === key && !dirty()) openFile(key);
    });
  }
  document.addEventListener("visibilitychange", recheck);
  setInterval(recheck, POLL_MS);

  load(false);
})();
