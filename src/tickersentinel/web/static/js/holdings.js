/* 持仓页（/holdings）：页面上的一切都从 JSON 接口来（GET /api/holdings 等，见 web/pages/holdings.py），这里只渲染和收集输入。
   - 持仓卡片（主题、基准、同业、警报标准；“更多”里是完整的同业 / 夜间信号 / 检索词）；每张卡：调阈值（/tune?code=）、删除（先出删除方案）。
   - 只盯盘的一节：assets.yaml 里的可以删，主题的夜间信号说明“来自主题 X”。
   - 添加持仓：查代码（lookup）→ 选“找联动 / 直接添加”（+ 可选并入已有主题）→ 出方案（后台任务，轮询进度）→ 方案（勾掉 / 加回候选）
     → 确认写入。方案存在服务器上，这里只回传 id 和 expect（指纹）。
   - 撤销卡：最近一次监控范围的改动（和灵敏度页同一条）。预览模式：能查、能出方案，不能写。
   - 组件类来自 css/ui.css，布局在 css/holdings.css；文字一律 L("中文")（= tsen.t，英文在 i18n.en.js）。
   - 页面地址带 ?add=代码 时直接查这个代码；#add 打开“添加持仓”。 */
(function () {
  "use strict";
  var root = document.getElementById("holdings-root");
  if (!root || !window.tsen) return;
  var T = window.tsen;
  function L(s, v) { return T.t(s, v); }

  var POLL_MS = 1000;
  var canLookupPrices = root.getAttribute("data-can-lookup") === "1";

  var S = {
    data: null, loadError: null, result: null,
    add: null  // 添加面板的状态：见 resetAdd()
  };

  var noticeEl = document.getElementById("hd-notice");
  var addEl = document.getElementById("hd-add");
  var bodyEl = document.getElementById("hd-body");
  var undoEl = document.getElementById("hd-undo");
  var openBtn = document.getElementById("hd-add-open");
  var modalRoot = document.getElementById("hd-modal-root");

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
  function sep() { return L("、"); }
  function num(v, d) { return typeof v === "number" && isFinite(v) ? v.toFixed(d === undefined ? 2 : d) : "—"; }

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
    if (res.status === 403) return L("页面已过期，请刷新");
    return res.status ? L("请求失败（{s}）", { s: res.status }) : L("连不上网页服务");
  }

  function readonly() { return S.data ? !!S.data.readonly : root.getAttribute("data-readonly") === "1"; }

  function fmtTime(iso) {
    if (!iso) return "";
    var dt = new Date(iso);
    if (isNaN(dt)) return String(iso);
    try {
      return dt.toLocaleString(T.lang === "en" ? "en-US" : "zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
    } catch (e) { return dt.toISOString().slice(5, 16).replace("T", " "); }
  }
  // {语言: [检索词]} → “en: a, b · zh: c”
  function fmtQueries(q) {
    if (!q) return "";
    return Object.keys(q).filter(function (k) { return q[k] && q[k].length; }).map(function (k) {
      return k + T.t("：") + q[k].join(", ");
    }).join(" · ");
  }
  function badge(text, kind, title) {
    return h("span", { class: "ui-badge" + (kind ? " ui-badge-" + kind : ""), text: text, title: title || null });
  }

  // ───────── 模态框 ─────────

  var modalSeq = 0;
  function openModal(o) {
    var prev = document.activeElement;
    var id = "hd-modal-t" + (++modalSeq);
    var err = h("div", { class: "ui-modal-error", role: "alert" });
    var foot = h("div", { class: "ui-modal-f" }, o.note ? h("span", { class: "ui-modal-note", text: o.note }) : null);
    var btns = {};
    (o.actions || []).forEach(function (a, i) {
      var b = h("button", { type: "button", class: "ui-btn" + (a.kind === "primary" ? " ui-btn-primary" : a.kind === "danger" ? " ui-btn-danger ui-btn-solid" : ""),
                            text: a.label, disabled: a.disabled, title: a.title || null, onclick: a.onclick });
      btns[a.id || ("b" + i)] = b;
      foot.appendChild(b);
    });
    var dialog = h("div", { class: "ui-modal-dialog" + (o.wide ? " ui-modal-wide" : "") + (o.cls ? " " + o.cls : "") }, [
      h("div", { class: "ui-modal-h" }, [h("h2", { class: "ui-modal-title", id: id, text: o.title }), o.sub ? h("div", { class: "ui-modal-sub", text: o.sub }) : null]),
      h("div", { class: "ui-modal-b" }, o.body),
      err,  // 在滚动区外面：内容再长也看得见
      foot
    ]);
    var overlay = h("div", { class: "ui-modal", role: "dialog", "aria-modal": "true", "aria-labelledby": id }, dialog);
    var closed = false, working = false;  // working：请求还没回来，这时不让关（回来的结果要有地方说）
    function mayClose() { return !working && (!o.canClose || o.canClose()); }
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
      if (modalRoot.lastElementChild !== overlay) return;  // 叠了几个框时只有最上面那个处理按键
      if (e.isComposing || e.keyCode === 229) return;  // 输入法选字时的 Esc 是取消候选词
      if (e.key === "Escape") { e.stopImmediatePropagation(); if (mayClose()) close(false); }
      else if (e.key === "Tab") {  // 焦点留在对话框里
        var f = dialog.querySelectorAll("button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href]");
        if (!f.length) return;
        var first = f[0], last = f[f.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
      }
    }
    overlay.addEventListener("mousedown", function (e) { if (e.target === overlay && mayClose()) close(false); });
    document.addEventListener("keydown", onKey, true);
    modalRoot.appendChild(overlay);
    document.body.classList.add("ui-modal-open");
    // 焦点：指定的按钮 > 主按钮 > 第一个不是危险操作的按钮（删除确认框落在“取消”上，免得一按回车就删）
    var focusEl = (o.focus && btns[o.focus] && !btns[o.focus].disabled ? btns[o.focus] : null) ||
      dialog.querySelector(".ui-modal-f .ui-btn-primary:not([disabled])") ||
      dialog.querySelector(".ui-modal-f button:not(.ui-btn-danger)");
    if (focusEl) focusEl.focus({ preventScroll: true });
    return {
      close: close, el: overlay, buttons: btns,
      error: function (msg) { err.textContent = msg || ""; },
      busy: function (on) { working = !!on; Object.keys(btns).forEach(function (k) { btns[k].disabled = !!on || !!btns[k].getAttribute("data-off"); }); }
    };
  }

  // ───────── 读数据 ─────────

  var loadSeq = 0;
  function load() {
    var my = ++loadSeq;
    return api("GET", "/api/holdings").then(function (r) {
      if (my !== loadSeq) return;
      if (!r.ok || !r.data) { S.loadError = errText(r); renderAll(); return; }
      S.loadError = null;
      S.data = r.data;
      if (!S.add && !S.data.holdings.length && !readonly()) openAdd();  // 没有持仓：直接打开“添加持仓”
      renderAll();
    });
  }

  function renderAll() {
    renderNotice();
    renderBody();
    renderUndo();
    renderAdd();
    openBtn.hidden = !S.data || !!S.add;
  }

  // ───────── 顶部提示：预览模式、刚写入的结果 ─────────

  function renderNotice() {
    noticeEl.textContent = "";
    if (S.data && S.data.readonly) {
      noticeEl.appendChild(h("div", { class: "ui-banner ui-banner-warn" }, h("span", { class: "ui-banner-text",
        text: L("预览模式（tsen web --preview）：可以查代码、出方案、看删除方案，但不写配置。要写入请用 tsen web 或 tsen run 打开的网页。") })));
    }
    var res = S.result;
    if (res) {
      var lines = (res.changes || []).filter(Boolean);
      noticeEl.appendChild(h("div", { class: "ui-banner ui-banner-info hd-result", role: "status" }, [
        h("span", { class: "ui-dot ui-dot-ok" }),
        h("div", { class: "ui-banner-text" }, [
          h("div", { class: "hd-result-title", text: res.message || L("已写入") }),
          lines.length ? h("ul", { class: "hd-bullets" }, lines.map(function (s) { return h("li", { text: s }); })) : null,
          res.note ? h("div", { class: "hd-result-note", text: res.note }) : null
        ]),
        h("span", { class: "ui-banner-actions" }, h("button", { type: "button", class: "ui-btn ui-btn-ghost ui-btn-sm", text: L("知道了"),
          onclick: function () { S.result = null; renderNotice(); } }))
      ]));
    }
  }

  // ───────── 持仓卡片、只盯盘 ─────────

  function renderBody() {
    bodyEl.textContent = "";
    if (S.loadError) {
      bodyEl.appendChild(h("div", { class: "ui-banner ui-banner-warn" }, [
        h("span", { class: "ui-banner-text", text: L("持仓读不出来：{e}", { e: S.loadError }) }),
        h("span", { class: "ui-banner-actions" }, h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("重试"), onclick: load }))
      ]));
      return;
    }
    var d = S.data;
    if (!d) return;
    var hs = d.holdings || [];
    var sec = h("section", { class: "hd-section", "aria-labelledby": "hd-h-holdings" }, [
      h("div", { class: "hd-section-head" }, [
        h("h2", { class: "hd-section-title", id: "hd-h-holdings" }, [L("持仓列表"), hs.length ? h("span", { class: "hd-count", text: String(hs.length) }) : null])
      ])
    ]);
    if (!hs.length) {
      sec.appendChild(h("div", { class: "ui-card hd-empty" }, h("div", { class: "ui-empty" }, [
        h("div", { class: "ui-empty-title", text: L("从一只持仓开始") }),
        h("div", { class: "hd-empty-text", text: d.empty_note || "" }),
        S.add || readonly() ? null : h("button", { type: "button", class: "ui-btn ui-btn-primary hd-empty-btn", text: L("＋ 添加持仓"),
                                                  onclick: function () { openAdd(); renderAll(); focusSymbol(); } })
      ])));
    } else {
      sec.appendChild(h("div", { class: "hd-grid" }, hs.map(holdingCard)));
    }
    bodyEl.appendChild(sec);
    var ws = d.watch || [];
    if (ws.length) bodyEl.appendChild(watchSection(ws));
  }

  function fact(label, value, title) {
    return [h("dt", { text: label }), h("dd", { title: title || null }, value === null || value === undefined || value === "" ? h("span", { class: "muted", text: "—" }) : value)];
  }

  function holdingCard(r) {
    var themes = (r.themes || []).map(function (t) { return badge(t.name, t.default ? "muted" : "accent"); });
    var peers = r.peers && r.peers.length ? r.peers.join(sep()) + (r.peers_more ? " " + L("等 {n} 只", { n: r.peers.length + r.peers_more }) : "") : null;
    var night = (r.overnight || []).map(function (o) { return o.label; });
    var nightText = night.length ? night.slice(0, 3).join(sep()) + (night.length > 3 ? " " + L("等 {n} 只", { n: night.length }) : "") : null;
    var benchTitle = r.benchmark_members && r.benchmark_members.length ? L("成分：{m}", { m: r.benchmark_members.join(", ") }) : null;
    var facts = h("dl", { class: "hd-facts" }, [
      fact(L("主题"), themes.length ? h("span", { class: "hd-badges" }, themes) : null),
      fact(L("基准"), r.benchmark || (r.class === "us_equity" ? null : h("span", { class: "muted", text: L("不做板块拆分") })), benchTitle),
      fact(L("同业"), peers, r.peers_full && r.peers_full.length ? r.peers_full.map(function (p) { return p.label + " " + p.symbol; }).join(", ") : null),
      night.length ? fact(L("夜间信号"), nightText) : null,
      fact(L("警报"), r.alert_summary),
      r.adr ? fact(L("ADR"), h("span", null, [h("code", { text: r.adr }), " ", h("span", { class: "muted", text: L("只盯盘，事件和新闻归到这里") })])) : null
    ]);
    var more = moreDetails(r);
    var tune = h("a", { class: "ui-btn ui-btn-sm", href: "/tune?code=" + encodeURIComponent(r.symbol), text: L("调阈值") });
    var edit = h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("编辑"), "data-edit": r.symbol, "aria-label": L("编辑 {s}", { s: r.symbol }),
                             onclick: function () { editor.open(r.symbol); } });
    var del = h("button", { type: "button", class: "ui-btn ui-btn-sm ui-btn-ghost hd-del", text: L("删除"), "data-remove": r.symbol,
                            onclick: function () { openRemove(r); } });
    return h("article", { class: "ui-card hd-card", "data-symbol": r.symbol }, [
      h("div", { class: "hd-card-top" }, [
        h("div", { class: "hd-card-id" }, [
          h("div", { class: "hd-sym", text: r.display || r.symbol }),
          h("div", { class: "hd-name", text: r.name || "", title: r.name || null })
        ]),
        h("div", { class: "hd-badges hd-card-badges" }, [
          badge(r.class_label, "muted"),
          r.example ? badge(L("示例"), "outline", L("和示例配置里的一样：是示例，不需要可以删掉")) : null,
          r.monitor ? null : badge(L("不检测异动"), "warn")
        ])
      ]),
      facts,
      more,
      h("div", { class: "hd-card-f" }, [edit, tune, h("span", { class: "hd-spacer" }), del])
    ]);
  }

  function moreDetails(r) {
    var parts = [];
    if (r.peers_full && r.peers_full.length) {
      parts.push(h("div", { class: "hd-more-block" }, [
        h("div", { class: "hd-more-k", text: L("同业（{n}）", { n: r.peers_full.length }) }),
        h("div", { class: "ui-chips" }, r.peers_full.map(function (p) {
          return h("span", { class: "hd-tag" }, [p.label, p.label !== p.symbol ? h("code", { class: "hd-tag-code", text: p.symbol }) : null]);
        }))
      ]));
    }
    if (r.benchmark_members && r.benchmark_members.length) {
      parts.push(h("div", { class: "hd-more-block" }, [
        h("div", { class: "hd-more-k", text: L("基准篮子的成分") }),
        h("div", { class: "hd-more-v mono", text: r.benchmark_members.join(", ") })
      ]));
    }
    if (r.overnight && r.overnight.length) {
      parts.push(h("div", { class: "hd-more-block" }, [
        h("div", { class: "hd-more-k", text: L("夜间信号（{n}）", { n: r.overnight.length }) }),
        h("ul", { class: "hd-list" }, r.overnight.map(function (o) {
          return h("li", null, [
            h("span", { text: o.label }), " ", h("code", { class: "hd-tag-code", text: o.symbol }),
            o.exchange ? h("span", { class: "muted", text: " · " + o.exchange.name }) : null,
            o.origin === "theme" ? h("span", { class: "muted", text: " · " + L("来自主题") }) : null
          ]);
        }))
      ]));
    }
    function tags(label, items) {
      if (!items || !items.length) return;
      parts.push(h("div", { class: "hd-more-block" }, [
        h("div", { class: "hd-more-k", text: label }),
        h("div", { class: "ui-chips" }, items.map(function (p) {
          return h("span", { class: "hd-tag" }, [p.label, p.label !== p.symbol ? h("code", { class: "hd-tag-code", text: p.symbol }) : null]);
        }))
      ]));
    }
    tags(L("相关公司（{n}）", { n: (r.catalysts || []).length }), r.catalysts);
    tags(L("板块指标"), r.indicators);
    var q = fmtQueries(r.queries), sq = fmtQueries(r.sector_queries);
    if (q) parts.push(h("div", { class: "hd-more-block" }, [h("div", { class: "hd-more-k", text: L("公司新闻检索词") }), h("div", { class: "hd-more-v", text: q })]));
    if (sq) parts.push(h("div", { class: "hd-more-block" }, [h("div", { class: "hd-more-k", text: L("板块新闻检索词") }), h("div", { class: "hd-more-v", text: sq })]));
    if (r.underlying) parts.push(h("div", { class: "hd-more-block" }, [h("div", { class: "hd-more-k", text: L("对应的主上市") }), h("code", { text: r.underlying })]));
    if (r.note) parts.push(h("div", { class: "hd-more-block" }, [h("div", { class: "hd-more-k", text: L("补充背景") }), h("div", { class: "hd-more-v hd-note", text: r.note })]));
    if (!parts.length) return null;
    return h("details", { class: "ui-details hd-more" }, [h("summary", { text: L("完整的同业、夜间信号、检索词") }), h("div", { class: "hd-more-b" }, parts)]);
  }

  function watchSection(ws) {
    var rows = ws.map(function (w) {
      var themeNames = (w.themes || []).map(function (t) { return t.name; }).join(sep());
      var meta = [];
      if (w.related_to && w.related_to.length) meta.push(h("span", { text: L("替 {s} 盯着", { s: w.related_to.join(sep()) }) }));
      if (w.basket) meta.push(h("span", { text: L("属于 {b}", { b: w.basket }) }));
      if (w.underlying) meta.push(h("span", { text: L("对应持仓 {s}", { s: w.underlying }) }));
      return h("div", { class: "ui-row hd-watch-row", "data-symbol": w.symbol }, [
        h("div", { class: "ui-row-text" }, [
          h("div", { class: "ui-row-label" }, [
            h("code", { class: "hd-watch-sym", text: w.display || w.symbol }),
            w.label && w.label !== w.symbol ? h("span", { text: w.label }) : null,
            badge(w.class_label, "muted"),
            w.exchange ? badge(w.exchange.name, "muted") : null,
            w.origin === "theme" ? badge(themeNames ? L("来自主题「{n}」", { n: themeNames }) : L("来自主题"), "outline", w.why_not) : null,
            w.example ? badge(L("示例"), "outline", L("和示例配置里的一样：是示例，不需要可以删掉")) : null
          ]),
          h("div", { class: "ui-row-help", text: w.alert_summary || "" }),
          meta.length ? h("div", { class: "ui-row-meta" }, meta) : null
        ]),
        h("div", { class: "ui-row-control" }, w.removable
          ? [h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("编辑"), "data-edit": w.symbol, "aria-label": L("编辑 {s}", { s: w.symbol }),
                           onclick: function () { editor.open(w.symbol); } }),
             h("button", { type: "button", class: "ui-btn ui-btn-sm ui-btn-ghost hd-del", text: L("删除"), "data-remove": w.symbol,
                           onclick: function () { openRemove(w); } })]
          : w.edit_in ? h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("在 {s} 里编辑", { s: w.edit_in }), "data-edit": w.symbol,
                                      onclick: function () { editor.open(w.edit_in, { at: [w.edit_theme, "overnight"] }); } }) : null)
      ]);
    });
    return h("section", { class: "hd-section", "aria-labelledby": "hd-h-watch" }, [
      h("div", { class: "hd-section-head" }, [
        h("h2", { class: "hd-section-title", id: "hd-h-watch" }, [L("只盯盘"), h("span", { class: "hd-count", text: String(ws.length) })]),
        h("div", { class: "hd-section-sub", text: L("不是持仓，替持仓盯着的：夜间信号、ADR、关注的期货等。来自主题的在对应持仓的“编辑”里改。") })
      ]),
      h("div", { class: "ui-card" }, h("div", { class: "ui-rows" }, rows))
    ]);
  }

  // ───────── 撤销卡 ─────────

  function renderUndo() {
    undoEl.textContent = "";
    var lc = S.data && S.data.last_change;
    if (!lc) return;
    var files = (lc.files || []).join(sep());
    var btn = h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("撤销"), id: null, "data-undo": lc.id,
                            disabled: !lc.can_undo, title: lc.reason || null, onclick: function () { undoLast(lc); } });
    undoEl.appendChild(h("div", { class: "ui-card hd-undo" }, [
      h("div", { class: "ui-card-h" }, [
        h("div", null, [
          h("div", { class: "hd-undo-k", text: (lc.label || L("最近一次监控范围的改动")) + (lc.at ? " · " + fmtTime(lc.at) : "") }),
          h("div", { class: "hd-undo-summary", text: lc.summary || "" }),
          files ? h("div", { class: "ui-card-sub", text: L("改过的文件：{f}", { f: files }) }) : null
        ]),
        h("div", { class: "ui-card-actions" }, btn)
      ]),
      lc.reason ? h("div", { class: "ui-card-b hd-undo-why" }, h("div", { class: "ui-row-help", text: lc.reason })) : null
    ]));
  }

  function undoLast(lc) {
    if (!lc || !lc.can_undo || readonly()) return;
    var m = openModal({
      title: L("撤销最近一次改动？"),
      body: h("div", { class: "hd-modal-body" }, [
        h("p", { class: "hd-p" }, [h("strong", { text: lc.summary || "" })]),
        h("p", { class: "hd-p muted", text: L("配置文件还原成这次改动之前的样子（{f}）。灵敏度页的撤销也是这同一条历史。", { f: (lc.files || []).join(sep()) || "—" }) })
      ]),
      note: S.data ? S.data.after_write : null,
      actions: [
        { label: L("取消"), onclick: function () { m.close(); } },
        { id: "ok", label: L("撤销"), kind: "primary", onclick: function () {
          m.busy(true);
          m.error("");
          api("POST", "/api/holdings/undo", { expect: lc.id }).then(function (r) {
            m.busy(false);
            if (!r.ok) { m.error(errText(r)); if (r.status === 409) load(); return; }
            m.close(true);
            wrote(r.data);
          });
        } }
      ]
    });
  }

  // 写入 / 删除 / 撤销成功：顶部显示结果，重读列表
  function wrote(d) {
    d = d || {};
    S.result = { message: d.message, changes: d.changes, note: d.note };
    T.toast(d.message || L("已写入"));
    if (T.refreshStatus) T.refreshStatus();
    return load().then(function () { window.scrollTo({ top: 0, behavior: "smooth" }); });
  }

  // ───────── 删除 ─────────

  var removePending = false;
  function openRemove(row) {
    // 删除方案在途、或已经开着一个框：不再叠一个（两个确认框会一起被 Esc 关掉，后确认的那个拿着旧的 expect）
    if (removePending || modalRoot.children.length) return;
    removePending = true;
    var sym = row.symbol;
    var btns = document.querySelectorAll("[data-remove]");
    Array.prototype.forEach.call(btns, function (b) { b.disabled = true; });
    api("POST", "/api/holdings/remove/plan", { symbol: sym }).then(function (r) {
      removePending = false;
      Array.prototype.forEach.call(btns, function (b) { b.disabled = false; });
      if (!r.ok || !r.data) {
        var m = openModal({ title: L("不能删除 {s}", { s: sym }), body: h("p", { class: "hd-p", text: errText(r) }),
                            actions: [{ label: L("知道了"), kind: "primary", onclick: function () { m.close(); } }] });
        return;
      }
      removeModal(row, r.data);
    });
  }
  function removeModal(row, p) {
    var warnings = p.warnings || [];
    var body = h("div", { class: "hd-modal-body" }, [
      h("p", { class: "hd-p" }, [h("strong", { text: p.summary || "" })]),
      warnings.length ? h("div", { class: "ui-banner ui-banner-warn hd-warn" }, h("ul", { class: "hd-bullets ui-banner-text" },
        warnings.map(function (w) { return h("li", { text: w }); }))) : null,
      changesBlock(p.changes),
      effectsBlock(p.effects)
    ]);
    var ro = readonly() || p.can_write === false;
    var m = openModal({
      title: row.holding ? L("删除持仓 {s}？", { s: p.symbol || row.symbol }) : L("删除只盯盘的 {s}？", { s: p.symbol || row.symbol }),
      wide: true, body: body, focus: "cancel",
      note: ro ? L("预览模式不写配置") : (S.data ? S.data.after_write : null),
      actions: [
        { id: "cancel", label: L("取消"), onclick: function () { m.close(); } },
        { id: "ok", label: L("删除"), kind: "danger", disabled: ro, title: ro ? L("预览模式不写配置") : null, onclick: function () {
          m.busy(true);
          m.error("");
          api("POST", "/api/holdings/remove", { symbol: p.symbol || row.symbol, expect: p.expect }).then(function (r) {
            m.busy(false);
            if (!r.ok) { m.error(errText(r)); if (r.status === 409) load(); return; }
            m.close(true);
            wrote(r.data);
          });
        } }
      ]
    });
    if (ro) m.buttons.ok.setAttribute("data-off", "1");
  }

  function changesBlock(changes) {
    if (!changes || !changes.length) return null;
    return h("div", { class: "hd-block" }, [
      h("div", { class: "hd-block-k", text: L("要改的文件") }),
      h("ul", { class: "hd-files" }, changes.map(function (c) {
        return h("li", null, [
          badge(c.action === "create" ? L("新建") : L("修改"), c.action === "create" ? "accent" : "muted"),
          h("code", { class: "hd-file", text: c.file }),
          h("span", { class: "hd-file-text", text: c.text || "" })
        ]);
      }))
    ]);
  }
  function effectsBlock(effects) {
    if (!effects || !effects.length) return null;
    return h("div", { class: "hd-block" }, [
      h("div", { class: "hd-block-k", text: L("监控范围的变化") }),
      h("ul", { class: "hd-bullets" }, effects.map(function (s) { return h("li", { text: s }); }))
    ]);
  }

  // ───────── 添加持仓 ─────────

  function resetAdd() {
    return {
      stage: "input",      // input（查代码 / 选方式）→ running（出方案）→ plan（方案）；error：出方案失败
      sym: "", lookup: null, lookupBusy: false, lookupError: null,
      mode: canLookupPrices ? "linked" : "simple", forced: false, theme: "",  // forced：“直接添加”是程序替读者换的，换代码时换回来
      job: null, progress: "", elapsed: 0, plan: null, planError: null, applyError: null, retryable: false,
      busy: false, toggling: null
    };
  }
  function openAdd() { if (!S.add) S.add = resetAdd(); }
  function closeAdd() { if (S.add) cancelJob(S.add); stopPoll(); S.add = null; renderAll(); }
  // 取消还在算的方案：后台任务也停掉、腾出位置（不然几分钟内出别的方案都是 409）
  function cancelJob(A) {
    if (A.stage !== "running" || A.job == null) return;
    api("POST", "/api/holdings/jobs/" + encodeURIComponent(A.job) + "/cancel", {});
  }
  function focusSymbol() {
    var inp = addEl.querySelector("input[data-hd=symbol]");
    if (inp) inp.focus();
  }

  function renderAdd() {
    var A = S.add;
    addEl.textContent = "";
    addEl.hidden = !A;
    if (!A) return;
    var head = h("div", { class: "ui-card-h" }, [
      h("div", null, [
        h("h2", { class: "ui-card-title", text: A.stage === "plan" && A.plan ? L("新增持仓 {s} 的方案", { s: A.plan.symbol }) : L("添加持仓") }),
        h("div", { class: "ui-card-sub", text: A.stage === "plan" ? L("勾掉不要的、加回想要的，确认后才写入配置（先备份，可以撤销）。")
                                                              : L("输入代码：先在 Yahoo 上核对，再选怎么加。") })
      ]),
      h("div", { class: "ui-card-actions" }, h("button", { type: "button", class: "ui-btn ui-btn-ghost ui-btn-sm", text: L("收起"),
        "aria-label": L("收起添加持仓"), onclick: closeAdd }))
    ]);
    var card = h("div", { class: "ui-card hd-add-card" }, head);
    if (A.stage === "input") addInput(card, A);
    else if (A.stage === "running") addRunning(card, A);
    else if (A.stage === "error") addFailed(card, A);
    else if (A.stage === "plan") addPlan(card, A);
    addEl.appendChild(card);
  }

  function addInput(card, A) {
    var inp = h("input", { type: "text", class: "ui-input ui-input-mono hd-sym-input", "data-hd": "symbol", value: A.sym,
                           placeholder: L("代码，如 AMD、000660.KS"), autocomplete: "off", spellcheck: "false", "aria-label": L("代码"),
                           oninput: function () {
                             A.sym = inp.value;
                             if (A.lookup && A.lookup.symbol !== inp.value.trim().toUpperCase()) { A.lookup = null; A.lookupError = null; redrawLookup(); }
                           } });
    var go = h("button", { type: "submit", class: "ui-btn", text: L("查一下"), disabled: A.lookupBusy });
    var form = h("form", { class: "hd-lookup", onsubmit: function (e) { e.preventDefault(); doLookup(); } }, [inp, go]);
    var slot = h("div", { class: "hd-lookup-result", "data-hd": "lookup" });
    card.appendChild(h("div", { class: "ui-card-b hd-add-b" }, [
      form,
      h("div", { class: "ui-field-help hd-hint", text: L("美股直接写代码；海外股票带交易所后缀，例如 000660.KS（首尔）、300308.SZ（深圳）、6857.T（东京）。") }),
      slot
    ]));
    fillLookup(slot, A);
  }
  function redrawLookup() {
    var slot = addEl.querySelector("[data-hd=lookup]");
    if (slot && S.add) { slot.textContent = ""; fillLookup(slot, S.add); }
  }

  function fillLookup(slot, A) {
    if (A.lookupBusy) {
      slot.appendChild(h("div", { class: "hd-busy" }, [h("span", { class: "ui-spinner" }), L("正在 Yahoo 上查 {s}…", { s: A.sym.trim().toUpperCase() })]));
      return;
    }
    if (A.lookupError) { slot.appendChild(h("div", { class: "ui-status-err hd-msg", role: "alert", text: A.lookupError })); return; }
    var lk = A.lookup;
    if (!lk) return;
    var who = h("div", { class: "hd-found" }, [
      h("div", { class: "hd-found-id" }, [
        h("span", { class: "hd-sym", text: lk.symbol }),
        lk.name ? h("span", { class: "hd-found-name", text: lk.name }) : null
      ]),
      h("div", { class: "hd-badges" }, [
        lk.class_label ? badge(lk.class_label, "muted") : null,
        lk.exchange ? badge(lk.exchange, "muted") : null,
        lk.already === "holding" ? badge(L("已经是持仓"), "ok") : lk.already === "watch" ? badge(L("现在是只盯盘"), "accent") : null
      ])
    ]);
    if (!lk.supported) {
      slot.appendChild(h("div", { class: "ui-banner ui-banner-warn" }, h("span", { class: "ui-banner-text", text: lk.reason || L("不能加这个代码") })));
      return;
    }
    slot.appendChild(who);
    if (lk.reason) slot.appendChild(h("div", { class: "ui-banner " + (lk.can_add ? "ui-banner-info" : "ui-banner-warn") }, h("span", { class: "ui-banner-text", text: lk.reason })));
    if (!lk.can_add) return;
    if (lk.theme_hint) slot.appendChild(h("div", { class: "ui-row-help hd-msg", text: lk.theme_hint }));
    slot.appendChild(modeChooser(A));
  }

  function modeChooser(A) {
    var fresh = A.lookup && A.lookup.new_listing;  // 刚上市：日线不够打分，只能直接添加
    var opts = [
      { mode: "linked", title: fresh ? L("找联动") : L("找联动（推荐）"), text: L("同业、基准、夜间信号、阈值按它自己的波动算；要 10–60 秒。"),
        off: !canLookupPrices ? L("没有行情数据源：现在只能直接添加") : fresh ? fresh.text : null },
      { mode: "simple", title: L("直接添加"), text: fresh ? L("先按默认设置盯，日线够了以后删掉再加，就能找联动。") : L("先按默认设置盯，以后可以再找联动。"), off: null }
    ];
    if (opts[0].off && A.mode === "linked") { A.mode = "simple"; A.forced = true; }
    var group = h("div", { class: "hd-modes", role: "radiogroup", "aria-label": L("怎么加") }, opts.map(function (o) {
      return h("button", { type: "button", class: "hd-mode", role: "radio", "aria-checked": A.mode === o.mode ? "true" : "false",
                           "data-mode": o.mode, disabled: !!o.off, onclick: function () { A.mode = o.mode; A.forced = false; redrawLookup(); } }, [
        h("span", { class: "hd-mode-radio", "aria-hidden": "true" }),
        h("span", { class: "hd-mode-text" }, [
          h("span", { class: "hd-mode-title", text: o.title }),
          h("span", { class: "hd-mode-desc", text: o.off || o.text })
        ])
      ]);
    }));
    var themes = ((S.data && S.data.themes) || []).filter(function (t) { return !t.default; });
    var sel = null;
    if (themes.length) {
      sel = h("select", { class: "ui-select hd-theme-select", "data-hd": "theme", onchange: function () { A.theme = sel.value; } }, [
        h("option", { value: "", text: A.mode === "linked" ? L("自动：新建主题或并入最合适的") : L("不并入（默认主题）"), selected: !A.theme })
      ].concat(themes.map(function (t) {
        var who = t.members && t.members.length ? " · " + t.members.join(", ") : " · " + L("现在没有持仓");
        return h("option", { value: t.key, text: t.name + who, selected: A.theme === t.key });
      })));
    }
    var startBtn = h("button", { type: "button", class: "ui-btn ui-btn-primary", text: L("出方案"), disabled: A.busy, onclick: function () { startPlan(); } });
    return h("div", { class: "hd-choose" }, [
      group,
      h("div", { class: "hd-choose-f" }, [
        sel ? h("label", { class: "ui-field hd-theme-field" }, [h("span", { class: "ui-field-label", text: L("加进已有主题（可选）") }), sel]) : null,
        h("span", { class: "hd-spacer" }),
        startBtn
      ]),
      A.planError ? h("div", { class: "ui-status-err hd-msg", role: "alert", text: A.planError }) : null
    ]);
  }

  var lookupSeq = 0;
  function doLookup() {
    var A = S.add;
    if (!A) return;
    var sym = (A.sym || "").trim().toUpperCase();
    if (!sym) { A.lookupError = L("先输入一个代码"); redrawLookup(); return; }
    var my = ++lookupSeq;
    A.lookupBusy = true; A.lookupError = null; A.lookup = null; A.planError = null;
    if (A.forced) { A.mode = "linked"; A.forced = false; }
    renderAdd();
    api("GET", "/api/holdings/lookup?symbol=" + encodeURIComponent(sym)).then(function (r) {
      if (my !== lookupSeq || S.add !== A) return;
      A.lookupBusy = false;
      if (!r.ok || !r.data) A.lookupError = errText(r);
      else { A.lookup = r.data; A.sym = r.data.symbol || sym; }
      renderAdd();
      var b = addEl.querySelector(".hd-mode[aria-checked=true]") || addEl.querySelector("input[data-hd=symbol]");
      if (b) b.focus({ preventScroll: true });
    });
  }

  // ── 出方案：后台任务 + 轮询 ──

  var pollTimer = null, pollSeq = 0;
  function stopPoll() { pollSeq++; clearTimeout(pollTimer); pollTimer = null; }

  function startPlan(again) {
    var A = S.add;
    if (!A) return;
    var sym = A.lookup ? A.lookup.symbol : (A.sym || "").trim().toUpperCase();
    if (!sym) return;
    var body = { symbol: sym, mode: A.mode };
    if (A.theme) body.theme = A.theme;
    A.busy = true; A.planError = null; A.applyError = null;
    if (!again) renderAdd();
    api("POST", "/api/holdings/plan", body).then(function (r) {
      if (S.add !== A) return;
      A.busy = false;
      if (r.ok && r.data && r.data.job) { follow(A, r.data.job); return; }
      var other = r.status === 409 && r.data && r.data.job;
      // 同一个代码、同一种方式、同一个主题已经在算：接着等它；主题不同（或别的代码）就说明在忙，不拿别人的方案充数
      if (other && other.symbol === sym && other.mode === A.mode && (other.theme || "") === (A.theme || "")) { follow(A, other.id); return; }
      A.planError = errText(r);
      A.stage = "input";
      renderAdd();
    });
  }

  function follow(A, jobId) {
    stopPoll();
    var my = pollSeq;
    A.stage = "running"; A.job = jobId; A.progress = ""; A.elapsed = 0;
    renderAdd();
    function tick() {
      api("GET", "/api/holdings/jobs/" + encodeURIComponent(jobId)).then(function (r) {
        if (my !== pollSeq || S.add !== A) return;
        if (!r.ok || !r.data) {
          A.stage = "error"; A.planError = errText(r); renderAdd(); return;
        }
        var j = r.data;
        if (j.state === "running") {
          A.progress = j.progress || ""; A.elapsed = j.elapsed || 0;
          updateRunning(A);
          pollTimer = setTimeout(tick, POLL_MS);
          return;
        }
        if (j.state === "done" && j.result) { showPlan(A, j.result); return; }
        A.stage = "error"; A.planError = j.error || L("出方案失败"); renderAdd();
      });
    }
    tick();
  }

  function addRunning(card, A) {
    var sym = A.lookup ? A.lookup.symbol : A.sym;
    card.appendChild(h("div", { class: "ui-card-b hd-running" }, [
      h("span", { class: "ui-spinner ui-spinner-lg" }),
      h("div", { class: "hd-running-text" }, [
        h("div", { class: "hd-running-title", text: A.mode === "linked" ? L("正在给 {s} 找联动", { s: sym }) : L("正在核对 {s}", { s: sym }) }),
        h("div", { class: "hd-running-progress", "data-hd": "progress", text: progressText(A) }),
        h("div", { class: "ui-row-help", text: A.mode === "linked"
          ? L("用近一年的日线给候选打分，再按建议的标准回放最近 {d} 个交易日；一般 10–60 秒。", { d: (S.data && S.data.replay_days) || root.getAttribute("data-replay-days") || 5 })
          : L("只核对名字和类别，按它自己的日波动定警报标准；几秒钟。") })
      ]),
      h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("取消"), onclick: function () {
        cancelJob(A); stopPoll(); A.stage = "input"; A.job = null; renderAdd();
      } })
    ]));
  }
  function progressText(A) {
    var s = A.progress || L("排队");
    return A.elapsed ? s + " · " + L("{n} 秒", { n: Math.round(A.elapsed) }) : s;
  }
  function updateRunning(A) {
    var el = addEl.querySelector("[data-hd=progress]");
    if (el) el.textContent = progressText(A);
  }

  function addFailed(card, A) {
    card.appendChild(h("div", { class: "ui-card-b hd-add-b" }, [
      h("div", { class: "ui-banner ui-banner-warn" }, [
        h("span", { class: "ui-banner-text", text: A.planError || L("出方案失败") }),
        h("span", { class: "ui-banner-actions" }, [
          h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("返回"), onclick: function () { A.stage = "input"; A.planError = null; renderAdd(); } }),
          A.mode === "linked" ? h("button", { type: "button", class: "ui-btn ui-btn-sm", "data-hd": "fallback", text: L("改用直接添加"),
                                              onclick: function () { A.mode = "simple"; A.forced = true; startPlan(true); } }) : null,
          h("button", { type: "button", class: "ui-btn ui-btn-sm ui-btn-primary", text: L("重新出方案"), onclick: function () { startPlan(true); } })
        ])
      ])
    ]));
  }

  function showPlan(A, plan) {
    stopPoll();
    A.stage = "plan"; A.plan = plan; A.applyError = null; A.retryable = false;
    renderAdd();
    var top = addEl.getBoundingClientRect().top;
    if (top < 0) addEl.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  // ── 方案 ──

  function planRow(label, kids, opts) {
    opts = opts || {};
    return h("div", { class: "ui-row hd-prow" + (opts.cls ? " " + opts.cls : ""), "data-part": opts.part || null }, [
      h("div", { class: "ui-row-text" }, [
        h("div", { class: "ui-row-label" }, [label].concat(opts.badges || [])),
        opts.help ? h("div", { class: "ui-row-help", text: opts.help }) : null
      ]),
      h("div", { class: "hd-prow-b" }, kids)
    ]);
  }

  function meter(score) {
    if (typeof score !== "number" || !isFinite(score)) return h("span", { class: "hd-score muted", text: "—" });
    var w = Math.max(0, Math.min(1, score)) * 100;
    return h("span", { class: "hd-score" }, [
      h("span", { class: "hd-meter", "aria-hidden": "true" }, h("span", { class: "hd-meter-fill", style: "width:" + w.toFixed(0) + "%" })),
      h("span", { class: "hd-score-n", text: num(score) })
    ]);
  }

  function pickList(picks, A, scoreHelp) {
    var busy = !!A.toggling || !!A.busy;
    return h("ul", { class: "hd-picks" }, picks.map(function (p) {
      var id = "hd-pk-" + p.kind + "-" + p.symbol.replace(/[^\w-]/g, "_");
      var fixed = p.toggleable === false;  // 并入已有主题：主题里原有的，勾选不改要写的东西
      var cb = h("input", { type: "checkbox", id: id, checked: p.chosen, disabled: busy || fixed,
                            title: fixed ? L("并入已有主题时不改主题：要改，加好之后点持仓卡片上的“编辑”") : null,
                            onchange: function () { toggle(A, p.symbol, cb.checked); } });
      return h("li", { class: "hd-pick" + (p.chosen ? "" : " is-off"), "data-pick": p.symbol }, [
        cb,
        h("label", { class: "hd-pick-main", for: id }, [
          h("span", { class: "hd-pick-name", text: p.name || p.symbol }),
          h("code", { class: "hd-tag-code", text: p.symbol }),
          p.exchange ? h("span", { class: "hd-pick-ex", text: p.exchange.name }) : null,
          p.note ? h("span", { class: "hd-pick-note", text: p.note }) : null,
          p.alert ? h("span", { class: "hd-pick-alert", text: p.alert }) : null
        ]),
        h("span", { title: scoreHelp + (p.n ? " · " + L("{n} 个交易日", { n: p.n }) : "") }, meter(p.score)),
        A.toggling === p.symbol ? h("span", { class: "ui-spinner" }) : null
      ]);
    }));
  }

  function rejectedList(picks, A) {
    var busy = !!A.toggling || !!A.busy;
    return h("ul", { class: "hd-picks" }, picks.map(function (p) {
      return h("li", { class: "hd-pick is-off", "data-pick": p.symbol }, [
        h("span", { class: "hd-pick-main" }, [
          h("span", { class: "hd-pick-name", text: p.name || p.symbol }),
          h("code", { class: "hd-tag-code", text: p.symbol }),
          p.exchange ? h("span", { class: "hd-pick-ex", text: p.exchange.name }) : null,
          p.note ? h("span", { class: "hd-pick-note", text: p.note }) : null
        ]),
        meter(p.score),
        A.toggling === p.symbol ? h("span", { class: "ui-spinner" })
          : p.toggleable === false ? null
          : h("button", { type: "button", class: "ui-btn ui-btn-sm", text: L("加回"), disabled: busy, onclick: function () { toggle(A, p.symbol, true); } })
      ]);
    }));
  }

  function addPlan(card, A) {
    var p = A.plan;
    var th = p.theme || {}, b = p.benchmark || {}, al = p.alert || {};
    var rows = [];
    // 主题
    var themeBadges = [th.new ? badge(L("新建主题"), "accent") : th.default ? badge(L("默认主题"), "muted") : badge(L("并入已有主题"), "ok")];
    rows.push(planRow(L("主题"), [
      h("div", { class: "hd-pv" }, [h("strong", { text: th.name || th.key || "—" }), th.file ? h("code", { class: "hd-file", text: th.file }) : null]),
      th.focus ? h("div", { class: "ui-row-help", text: th.focus }) : null,
      th.default ? h("div", { class: "ui-row-help", text: L("默认主题没有板块同业和夜间信号；以后可以删掉再用“找联动”重新加。") }) : null,
      typeof th.join_score === "number" ? h("div", { class: "ui-row-help", text: L("和主题成员剔除大盘后的平均相关 {s}", { s: num(th.join_score) }) }) : null
    ], { badges: themeBadges, part: "theme" }));
    // 基准
    var others = (b.others || []).map(function (o) { return o.label + " " + num(o.score); }).join(" · ");
    rows.push(planRow(L("板块基准"), [
      h("div", { class: "hd-pv" }, [
        h("strong", { text: b.label || "—" }),
        typeof b.score === "number" ? h("span", { class: "hd-pv-meta", text: "R² " + num(b.score) }) : null
      ]),
      b.members && b.members.length ? h("div", { class: "ui-row-help", text: L("成分：{m}", { m: b.members.join(", ") }) }) : null,
      b.from_theme ? h("div", { class: "ui-row-help", text: L("沿用主题的基准") }) : null,
      others ? h("div", { class: "ui-row-help", text: L("其他候选：{s}", { s: others }) }) : null
    ], { part: "benchmark", help: b.symbol === "basket" ? L("同业等权篮子：勾掉同业时成分跟着变；少于 2 只时退回 ETF。") : null }));
    // 同业 / 夜间信号 / 相关公司
    if (p.peers && p.peers.length) {
      rows.push(planRow(L("同业"), pickList(p.peers, A, L("剔除大盘后的残差相关")),
        { part: "peers", help: th.new ? L("分数是剔除大盘后的残差相关。勾掉的不会写进主题。")
                                     : L("主题里原有的同业（并入已有主题时不改主题文件，这里不能勾选）。分数是剔除大盘后的残差相关。"),
          badges: [badge(L("选了 {n} 只", { n: p.peers.filter(function (x) { return x.chosen; }).length }), "muted")] }));
    }
    if (p.overnight && p.overnight.length) {
      rows.push(planRow(L("夜间信号"), pickList(p.overnight, A, L("对次日开盘跳空的偏相关")),
        { part: "overnight", help: L("海外交易所的股票：美股休市时替它盯着。分数是对次日开盘跳空的偏相关。") }));
    }
    if (p.catalysts && p.catalysts.length) {
      rows.push(planRow(L("相关公司"), pickList(p.catalysts, A, L("相关")),
        { part: "catalysts", help: L("大客户、供应商等：它们的财报进事件日历，归因时对照。") }));
    }
    if (p.rejected && p.rejected.length) {
      rows.push(h("details", { class: "ui-details hd-rejected", "data-part": "rejected", open: !!A.showRejected,
                               ontoggle: function (e) { A.showRejected = e.target.open; } }, [
        h("summary", { text: th.new ? L("没选上的 {n} 个（可以加回）", { n: p.rejected.length }) : L("没选上的 {n} 个", { n: p.rejected.length }) }),
        h("div", { class: "hd-rejected-b" }, rejectedList(p.rejected, A))
      ]));
    }
    // 警报标准
    rows.push(planRow(L("警报标准"), [
      h("div", { class: "hd-pv" }, h("span", { text: al.text || "—" })),
      al.basis ? h("div", { class: "ui-row-help", text: al.basis }) : null,
      al.overnight_alert ? h("div", { class: "ui-row-help", text: L("夜间信号：{t}", { t: al.overnight_alert.text }) }) : null
    ], { part: "alert", badges: [al.default ? badge(L("类别默认"), "muted") : badge(L("按日波动换算"), "accent")] }));
    // 回放
    var rp = p.replay;
    var replayKids;
    if (!rp) {
      replayKids = h("div", { class: "ui-row-help", text: L("直接添加不做回放；写入后可以在灵敏度页回放对比。") });
    } else {
      replayKids = [
        typeof rp.alerts === "number"
          ? h("div", { class: "hd-pv" }, h("strong", { class: "hd-replay-n", text: L("最近 {d} 个交易日会推 {n} 条", { d: rp.days, n: rp.alerts }) }))
          : null,
        rp.text ? h("div", { class: "ui-row-help", text: rp.text }) : null,
        rp.stale ? h("div", { class: "ui-row-help ui-status-warn", text: L("改过勾选：这是按原方案回放的数字，没有重算。") }) : null
      ];
    }
    rows.push(planRow(L("回放"), replayKids, { part: "replay" }));
    // 检索词、板块指标
    var q = fmtQueries(p.queries), nq = fmtQueries(p.news);
    var ind = (p.indicators || []).map(function (i) { return (i.name || i.symbol) + (i.name && i.symbol ? " " + i.symbol : ""); });
    if (q || nq || ind.length) {
      rows.push(planRow(L("新闻与指标"), [
        q ? h("div", { class: "hd-kv" }, [h("span", { class: "hd-kv-k", text: L("公司新闻检索词") }), h("span", { text: q })]) : null,
        nq ? h("div", { class: "hd-kv" }, [h("span", { class: "hd-kv-k", text: L("板块新闻检索词") }), h("span", { text: nq })]) : null,
        ind.length ? h("div", { class: "hd-kv" }, [h("span", { class: "hd-kv-k", text: L("板块指标") }), h("span", { text: ind.join(sep()) })]) : null
      ], { part: "queries" }));
    }
    // 备注
    if (p.notes && p.notes.length) {
      rows.push(planRow(L("注意"), h("ul", { class: "hd-bullets" }, p.notes.map(function (n) { return h("li", { text: n }); })), { part: "notes" }));
    }
    // 写入哪些文件、范围的变化
    rows.push(planRow(L("写入"), [changesBlock(p.changes), effectsBlock(p.effects)], { part: "changes" }));

    var head = h("div", { class: "ui-card-b hd-plan-head" }, [
      h("div", { class: "hd-found" }, [
        h("div", { class: "hd-found-id" }, [h("span", { class: "hd-sym", text: p.symbol }), p.name ? h("span", { class: "hd-found-name", text: p.name }) : null]),
        h("div", { class: "hd-badges" }, [
          badge(p.class_label, "muted"),
          badge(p.mode === "linked" ? L("找联动") : L("直接添加"), "muted"),
          typeof p.sigma === "number" ? badge(L("日波动 σ≈{s}%", { s: num(p.sigma, 1) }), "muted") : null
        ])
      ])
    ]);
    card.appendChild(head);
    card.appendChild(h("div", { class: "ui-rows hd-plan" + (A.toggling ? " is-busy" : "") }, rows));

    var ro = readonly() || p.can_write === false;
    var mins = Math.max(1, Math.round((p.expires_in || 0) / 60));
    var noteText = ro ? L("预览模式不写配置") : [S.data && S.data.after_write, L("方案 {m} 分钟内有效", { m: mins })].filter(Boolean).join(" ");
    card.appendChild(h("div", { class: "ui-card-f hd-plan-f" }, [
      h("div", { class: "hd-plan-note" }, [
        h("span", { class: "muted", text: noteText }),
        A.applyError ? h("div", { class: "ui-status-err", role: "alert", text: A.applyError }) : null
      ]),
      h("span", { class: "hd-plan-actions" }, [
        A.retryable ? h("button", { type: "button", class: "ui-btn", text: L("重新出方案"), onclick: function () { startPlan(true); } }) : null,
        h("button", { type: "button", class: "ui-btn", text: L("取消"), onclick: closeAdd }),
        h("button", { type: "button", class: "ui-btn ui-btn-primary", "data-hd": "apply", text: A.busy ? L("正在写入…") : L("确认添加"),
                      disabled: ro || A.busy || !!A.toggling || A.retryable, title: ro ? L("预览模式不写配置") : null, onclick: function () { applyPlan(A); } })
      ])
    ]));
  }

  function toggle(A, symbol, chosen) {
    if (!A.plan || A.toggling) return;
    A.toggling = symbol;
    renderAdd();
    api("POST", "/api/holdings/plan/" + encodeURIComponent(A.plan.id) + "/toggle", { symbol: symbol, chosen: chosen }).then(function (r) {
      if (S.add !== A) return;
      A.toggling = null;
      if (r.ok && r.data) { A.plan = r.data; A.applyError = null; }
      else {
        A.applyError = errText(r);
        if (r.status === 404 || r.status === 410) A.retryable = true;
      }
      renderAdd();
      var el = addEl.querySelector('[data-pick="' + (window.CSS && CSS.escape ? CSS.escape(symbol) : symbol) + '"] input, [data-pick="' +
                                   (window.CSS && CSS.escape ? CSS.escape(symbol) : symbol) + '"] button');
      if (el) el.focus({ preventScroll: true });
    });
  }

  function applyPlan(A) {
    if (!A.plan || readonly() || A.busy) return;
    A.busy = true; A.applyError = null;
    renderAdd();
    api("POST", "/api/holdings/apply", { id: A.plan.id, expect: A.plan.expect }).then(function (r) {
      if (S.add !== A) return;
      A.busy = false;
      if (r.ok && r.data && r.data.ok !== false) {
        S.add = null;
        wrote(r.data);
        return;
      }
      A.applyError = errText(r);
      if (r.status === 404 || r.status === 409 || r.status === 410) A.retryable = true;  // 方案没了 / 配置在别处被改过：重新出方案
      renderAdd();
    });
  }

  // ───────── 入口 ─────────

  var editor = window.tsenHoldingEdit({
    h: h, api: api, errText: errText, openModal: openModal, changesBlock: changesBlock, effectsBlock: effectsBlock, wrote: wrote,
    modalOpen: function () { return modalRoot.children.length > 0 || removePending; },
    afterWrite: function () { return S.data ? S.data.after_write : null; }
  });

  openBtn.addEventListener("click", function () { openAdd(); renderAll(); focusSymbol(); });

  (function fromUrl() {
    var q = new URLSearchParams(window.location.search).get("add");
    if (q || window.location.hash === "#add") {
      openAdd();
      if (q) S.add.sym = q.trim().toUpperCase();
    }
  })();
  load().then(function () {
    if (S.add && S.add.sym && !S.add.lookup && !S.add.lookupBusy) doLookup();
    else if (S.add) focusSymbol();
  });
})();
