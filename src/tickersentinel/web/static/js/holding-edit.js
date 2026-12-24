/* 持仓页的“编辑”框（holdings.js 用 tsenHoldingEdit(工具) 取得 open(代码, {at: [哪一块, 字段]})）：直接改一只标的的详细信息，不用找 yaml。
   - GET /api/holdings/edit?symbol= 拿现值 → 填表 → POST /api/holdings/edit/plan 看改前改后 → 确认 → POST /api/holdings/edit。
   - 分成“只属于这一只”（assets.yaml）和“主题共用”（themes/*.yaml，写明还影响谁）两块；提交的是目标值，变没变由服务器比。
   - 规则、核对、文字都在服务器（scope/details.py、web/holding_edit_data.py），这里只渲染和收集输入。 */
(function () {
  "use strict";
  window.tsenHoldingEdit = function (K) {
    var h = K.h, api = K.api, errText = K.errText, openModal = K.openModal;
    function L(s, v) { return window.tsen.t(s, v); }
    function copy(v) { return JSON.parse(JSON.stringify(v)); }
    var NEW = "+new";
    var pending = false;

    function open(symbol, opts) {
      if (pending || K.modalOpen()) return;
      pending = true;
      api("GET", "/api/holdings/edit?symbol=" + encodeURIComponent(symbol)).then(function (r) {
        pending = false;
        if (K.modalOpen()) return;
        if (!r.ok || !r.data) {
          var m = openModal({ title: L("打不开 {s} 的编辑", { s: symbol }), body: h("p", { class: "hd-p", text: errText(r) }),
                              actions: [{ label: L("知道了"), kind: "primary", onclick: function () { m.close(); } }] });
          return;
        }
        show(r.data, opts || {});
      });
    }

    function show(F, opts) {
      var E = { asset: copy(F.asset), themes: {}, main: "", extras: [], fresh: copy(F.new_theme.values) };
      F.themes.forEach(function (t) { E.themes[t.key] = copy(t.values); });
      if (F.holding) {
        E.main = E.asset.themes[0] || "";
        E.extras = E.asset.themes.slice(1);
        if (E.main === "default") E.main = "";  // 写明 theme: default 和不写一个意思
      }
      var was = { main: E.main, extras: E.extras.slice() };  // 换走主题再换回来时，“还属于”的那几个要回来
      var root = h("div", { class: "hd-edit" });
      function info(key) { return F.themes.filter(function (t) { return t.key === key; })[0]; }
      function has(f) { return F.fields.indexOf(f) >= 0; }

      // 现在归入的主题里能在这里改的（有自己的文件的）；没归入时是默认主题（一般没有文件）
      function shown() {
        var keys = [E.main || "default"].concat(E.extras);
        return keys.filter(function (k) { return k === NEW || (info(k) && info(k).editable); });
      }
      function byLang(q) { var out = {}; Object.keys(q).sort().forEach(function (k) { out[k] = q[k]; }); return out; }
      function payload() {
        var asset = {}, themes = {};
        F.fields.forEach(function (f) { asset[f] = f === "queries" ? byLang(E.asset[f]) : E.asset[f]; });
        if (F.holding) {
          asset.themes = (E.main ? [E.main] : []).concat(E.extras).map(function (k) { return k === NEW ? F.new_theme.key : k; });
          shown().forEach(function (k) {
            if (k !== NEW) { themes[k] = E.themes[k]; return; }
            var v = copy(E.fresh);
            v["new"] = true;
            themes[F.new_theme.key] = v;
          });
          Object.keys(themes).forEach(function (k) { themes[k] = Object.assign({}, themes[k], { news: byLang(themes[k].news) }); });
        }
        return copy({ asset: asset, themes: themes });
      }
      var first = JSON.stringify(payload());
      function dirty() { return JSON.stringify(payload()) !== first; }

      // 改过、但已经不归在里面的主题：那些改动不会提交，预览里说清楚
      function dropped() {
        var on = shown();
        return F.themes.filter(function (t) { return on.indexOf(t.key) < 0 && JSON.stringify(E.themes[t.key]) !== JSON.stringify(t.values); });
      }

      // ── 控件 ──
      function row(field, label, control, help) {
        return h("div", { class: "hd-ed-row", "data-field": field }, [
          h("div", { class: "hd-ed-k" }, [h("div", { class: "hd-ed-label", text: label }), help ? h("div", { class: "hd-ed-help", text: help }) : null]),
          h("div", { class: "hd-ed-v" }, control)
        ]);
      }
      function input(obj, key, attrs) {
        var p = { type: "text", class: "ui-input", value: obj[key] || "", autocomplete: "off", spellcheck: "false",
                  oninput: function (e) { obj[key] = e.target.value; } };
        Object.keys(attrs || {}).forEach(function (k) { p[k] = attrs[k]; });
        return h("input", p);
      }
      function area(obj, key, rows, label) {
        return h("textarea", { class: "ui-textarea hd-ed-area", rows: rows, value: obj[key] || "", "aria-label": label,
                               oninput: function (e) { obj[key] = e.target.value; } });
      }
      // {语言: [检索词]}：每种语言一个框，一行一条
      function queries(obj, key, label) {
        return h("div", { class: "hd-ed-langs" }, F.langs.filter(function (l) { return l.used || (obj[key][l.code] || []).length; }).map(function (l) {
          var qs = obj[key][l.code] || [];
          return h("label", { class: "hd-ed-lang" }, [
            h("span", { class: "hd-ed-lang-k", text: l.label, title: l.used ? null : L("这种语言现在不会检索") }),
            h("textarea", { class: "ui-textarea hd-ed-area", rows: Math.max(1, qs.length), value: qs.join("\n"), "aria-label": label + " " + l.label,
              oninput: function (e) {
                var list = e.target.value.split("\n").map(function (s) { return s.trim(); }).filter(Boolean);
                if (list.length) obj[key][l.code] = list; else delete obj[key][l.code];
                e.target.rows = Math.max(1, e.target.value.split("\n").length);
              } })
          ]);
        }));
      }
      // 代码列表：原有的只改名称（换代码 = 去掉再加一个），新加的填代码，名称可以空着（去 Yahoo 查）
      function codes(obj, key, label) {
        var box = h("div", { class: "hd-ed-codes" });
        function paint(focusLast) {
          box.textContent = "";
          obj[key].forEach(function (x, i) {
            box.appendChild(h("div", { class: "hd-ed-code" }, [
              x._new ? h("input", { type: "text", class: "ui-input ui-input-mono", value: x.symbol, placeholder: L("代码"), autocomplete: "off", spellcheck: "false",
                                    "aria-label": label + " " + L("代码"), oninput: function (e) { x.symbol = e.target.value.trim().toUpperCase(); } })
                     : h("code", { class: "hd-ed-sym", text: x.symbol }),
              input(x, "name", { placeholder: x._new ? L("名称（空着就用 Yahoo 上的）") : L("名称"), "aria-label": x.symbol + " " + L("名称") }),
              h("button", { type: "button", class: "ui-btn ui-btn-sm ui-btn-ghost hd-del", text: L("去掉"), "aria-label": L("去掉") + " " + (x.name || x.symbol),
                            onclick: function () { obj[key].splice(i, 1); paint(); box.querySelector(".hd-ed-add").focus({ preventScroll: true }); } })
            ]));
          });
          var addBtn = h("button", { type: "button", class: "ui-btn ui-btn-sm hd-ed-add", text: L("＋ 加一个"), "aria-label": L("＋ 加一个") + " " + label,
                                     onclick: function () { obj[key].push({ symbol: "", name: "", _new: true }); paint(true); } });
          box.appendChild(addBtn);
          if (focusLast) { var ins = box.querySelectorAll(".hd-ed-code input.ui-input-mono"); if (ins.length) ins[ins.length - 1].focus(); }
        }
        paint();
        return box;
      }
      function benchmark(v) {
        var code = v.benchmark === "basket" ? "" : v.benchmark;
        var inp = h("input", { type: "text", class: "ui-input ui-input-mono hd-ed-bench", value: code, placeholder: "SOXX", autocomplete: "off", spellcheck: "false",
                               "aria-label": L("基准代码"), hidden: v.benchmark === "basket",
                               oninput: function (e) { code = e.target.value.trim().toUpperCase(); v.benchmark = code; } });
        return h("div", { class: "hd-ed-inline" }, [
          h("select", { class: "ui-select", "aria-label": L("基准"), onchange: function (e) {
            var basket = e.target.value === "basket";
            v.benchmark = basket ? "basket" : code;
            inp.hidden = basket;
            if (!basket) inp.focus();
          } }, [
            h("option", { value: "code", text: L("一只 ETF 或股票"), selected: v.benchmark !== "basket" }),
            h("option", { value: "basket", text: L("同业篮子（下面的美股同业等权）"), selected: v.benchmark === "basket" })
          ]), inp
        ]);
      }

      // ── 两块 ──
      function box(title, sub, rows, kind, block) {
        return h("section", { class: "hd-ed-box" + (kind ? " " + kind : ""), "data-block": block || null }, [
          h("div", { class: "hd-ed-box-h" }, [h("h3", { text: title }), sub ? h("p", { class: kind === "is-shared" ? "hd-ed-shared" : null, text: sub }) : null]),
          rows
        ]);
      }
      function themeControl() {
        var sel = h("select", { class: "ui-select", "aria-label": L("主题"), onchange: function (e) {
          E.main = e.target.value;
          E.extras = E.main ? was.extras.filter(function (k) { return k !== E.main; }) : [];
          render("themes");
        } });
        F.themes.forEach(function (t) { if (!t.default) sel.appendChild(h("option", { value: t.key, text: t.name, selected: E.main === t.key })); });
        sel.appendChild(h("option", { value: "", text: L("不归入主题"), selected: !E.main }));
        sel.appendChild(h("option", { value: NEW, text: L("＋ 新建一个主题"), selected: E.main === NEW }));
        return h("div", { class: "hd-ed-inline" }, [sel, E.extras.map(function (k) {
          var t = info(k);
          return h("span", { class: "hd-tag" }, [L("还属于 {n}", { n: t ? t.name : k }),
            h("button", { type: "button", class: "ui-link", text: L("去掉"), onclick: function () {
              was.extras = was.extras.filter(function (x) { return x !== k; });
              E.extras = E.extras.filter(function (x) { return x !== k; }); render("themes"); } })]);
        })]);
      }
      function assetBox() {
        var a = E.asset, rows = [];
        if (has("name")) rows.push(row("name", L("名称"), input(a, "name", { "aria-label": L("名称") }), L("第一个空格前的词用作事件标题里的简称。")));
        if (has("themes")) rows.push(row("themes", L("主题"), themeControl(), L("决定基准、同业、夜间信号和板块新闻。")));
        if (has("queries")) rows.push(row("queries", L("公司新闻检索词"), queries(a, "queries", L("公司新闻检索词")), L("一行一条，按这些词搜 Google 新闻。")));
        if (has("note")) rows.push(row("note", L("补充背景"), area(a, "note", 3, L("补充背景")), L("每次归因、写简报都会带给大模型：写它不知道的事，过时了要删。")));
        if (has("monitor")) rows.push(row("monitor", L("异动检测"), h("label", { class: "ui-switch" }, [
          h("input", { type: "checkbox", checked: a.monitor, "aria-label": L("异动检测"), onchange: function (e) { a.monitor = e.target.checked; } }),
          h("span", { class: "ui-switch-track" })]), F.holding ? L("关掉就只在简报、新闻、对话里出现。") : L("关掉就不再推送它的急涨急跌。")));
        if (has("hours")) rows.push(row("hours", L("盯盘时段"), h("select", { class: "ui-select", "aria-label": L("盯盘时段"),
          onchange: function (e) { a.hours = e.target.value; } }, F.hours.map(function (o) {
          return h("option", { value: o.value, text: o.label, selected: a.hours === o.value }); }))));
        return box(L("只属于 {s}", { s: F.symbol }), null, rows, "", "asset");
      }
      function themeBox(key) {
        var fresh = key === NEW, t = fresh ? null : info(key), v = fresh ? E.fresh : E.themes[key];
        var others = fresh ? [] : t.holdings.filter(function (s) { return s !== F.symbol; });
        var sub = fresh ? L("新主题现在只有 {s} 一只，以后加的持仓也可以归进来。", { s: F.symbol })
          : others.length ? L("这一块是共用的，改了对 {s} 也生效。", { s: others.join(L("、")) })
          : L("现在只有 {s} 归在这个主题。", { s: F.symbol });
        return box(fresh ? L("新主题") : L("主题「{n}」", { n: t.name }), sub, [
          row("t-name", L("主题名称"), input(v, "name", { "aria-label": L("主题名称"), placeholder: fresh ? L("例如 光模块") : null })),
          row("benchmark", L("板块基准"), benchmark(v), L("异动时用它拆分“板块带动”和“个股自己”。")),
          row("peers", L("同业"), codes(v, "peers", L("同业")), L("同涨同跌的公司：同一时段交易的进同期对比，全部进简报和财报日历。同主题的其他持仓自动算在内。")),
          row("overnight", L("夜间信号"), codes(v, "overnight", L("夜间信号")), L("美股休市时替持仓盯着的海外标的，大动时会推送。同一交易所有两只以上时合成一个篮子触发。")),
          row("catalysts", L("相关公司"), codes(v, "catalysts", L("相关公司")), L("大客户、供应商等：财报进事件日历，归因时对照；不取行情，也不搜新闻。")),
          row("news", L("板块新闻检索词"), queries(v, "news", L("板块新闻检索词")), L("一行一条。这个主题的每次归因、每份简报都会逐条检索。")),
          row("indicators", L("板块指标"), codes(v, "indicators", L("板块指标")), L("附在这个板块的异动推送里，宏观页也显示。填 Yahoo 代码，如 KRW=X。")),
          row("focus", L("领域描述"), input(v, "focus", { "aria-label": L("领域描述") }), L("一句话，写进给大模型的提示。")),
          row("t-note", L("主题背景"), area(v, "note", 2, L("主题背景")), L("整个板块共用的补充背景，会带给大模型。"))
        ], "is-shared", fresh ? F.new_theme.key : key);
      }
      function noThemeBox() {
        return box(L("没有归入主题"), L("板块基准用 {b}，没有同业、夜间信号、相关公司和板块新闻。在上面的“主题”里选一个已有的，或新建一个，就能填这些。", { b: F.fallback_benchmark }), null);
      }
      function render(field) {
        var sc = root.parentNode, top = sc ? sc.scrollTop : 0;
        root.textContent = "";
        root.appendChild(assetBox());
        if (F.holding) {
          var keys = shown();
          keys.forEach(function (k) { root.appendChild(themeBox(k)); });
          if (!E.main && !keys.length) root.appendChild(noThemeBox());
        }
        if (sc) sc.scrollTop = top;
        var el = field && root.querySelector('[data-field="' + field + '"] select');
        if (el) el.focus({ preventScroll: true });
      }
      render();
      // at = [哪一块（"asset" / 主题的 key）, 字段]：滚过去、把光标放进去；bad = 报错的文字：标红
      function goto_(at, bad) {
        var blk = at && [].filter.call(root.querySelectorAll("[data-block]"), function (b) { return b.getAttribute("data-block") === at[0]; })[0];
        var name = at && (at[0] !== "asset" && (at[1] === "name" || at[1] === "note") ? "t-" + at[1] : at[1]);
        var el = blk && blk.querySelector('[data-field="' + name + '"]');
        if (!el) return false;
        if (bad) el.classList.add("is-bad");
        el.scrollIntoView({ block: bad ? "center" : "start" });
        var c = bad && [].filter.call(el.querySelectorAll("input:not([hidden])"), function (x) { return x.value && bad.indexOf(x.value) >= 0; })[0] ||
          el.querySelector("input:not([hidden]), select, textarea, button");  // 报错里点了名的那一格
        if (c) c.focus({ preventScroll: true });
        return true;
      }
      function unload(e) { if (dirty()) { e.preventDefault(); e.returnValue = ""; return ""; } }
      window.addEventListener("beforeunload", unload);

      // ── 框、预览、写入 ──
      function discard() {
        var c = openModal({ title: L("放弃没写入的改动？"), body: h("p", { class: "hd-p", text: L("{s} 的改动还没有写入。", { s: F.symbol }) }), focus: "back",
          actions: [{ id: "back", label: L("继续编辑"), onclick: function () { c.close(); } },
                    { id: "drop", label: L("放弃"), kind: "danger", onclick: function () { c.close(); m.close(); } }] });
      }
      function leave() { if (dirty()) { discard(); return false; } return true; }
      var m = openModal({
        title: L("编辑 {s}", { s: F.symbol }), cls: "hd-edit-dialog", body: root, canClose: leave,
        onClose: function () { window.removeEventListener("beforeunload", unload); },
        note: F.can_write ? L("警报阈值在灵敏度页调") : L("预览模式不写配置"),
        actions: [{ id: "cancel", label: L("取消"), onclick: function () { if (leave()) m.close(); } },
                  { id: "next", label: L("看改动"), kind: "primary", onclick: next }]
      });
      if (!goto_(opts.at)) { var inp = root.querySelector("input, select, textarea"); if (inp) inp.focus({ preventScroll: true }); }

      function next() {
        var p = payload();
        m.error("");
        root.querySelectorAll(".is-bad").forEach(function (x) { x.classList.remove("is-bad"); });
        m.busy(true);
        root.inert = true;  // 等结果时先不让改：这时候改的不在预览里，写入后就丢了
        m.buttons.next.textContent = L("正在核对…");
        api("POST", "/api/holdings/edit/plan", { symbol: F.symbol, expect: F.expect, asset: p.asset, themes: p.themes }).then(function (r) {
          m.busy(false);
          root.inert = false;
          m.buttons.next.textContent = L("看改动");
          if (!m.el.isConnected) return;
          if (!r.ok || !r.data) { m.error(errText(r)); if (!goto_(r.data && r.data.at, errText(r))) m.buttons.next.focus(); return; }
          if (!r.data.changed) { m.error(L("没有改动。")); m.buttons.next.focus(); return; }
          m.buttons.next.focus();  // 预览关掉后焦点回到这里
          dropped().forEach(function (t) {
            r.data.warnings.push(L("主题「{n}」里改过的内容没有带上：{s} 已经不归在这个主题", { n: t.name, s: F.symbol })); });
          preview(r.data);
        });
      }
      function preview(P) {
        var body = h("div", { class: "hd-modal-body" }, [
          P.warnings.length ? h("div", { class: "ui-banner ui-banner-warn hd-warn" }, h("ul", { class: "hd-bullets ui-banner-text" },
            P.warnings.map(function (w) { return h("li", { text: w }); }))) : null,
          h("ul", { class: "ui-diff" }, P.diffs.map(function (d) {
            return h("li", null, [
              h("span", { class: "ui-diff-label", text: d.label }), h("span", { class: "muted hd-ed-where", text: d.where }),
              h("div", { class: "ui-diff-vals" }, [
                d.old ? h("span", { class: "ui-diff-old", text: d.old }) : null,
                d.old && d.new ? h("span", { class: "ui-diff-arrow", text: "→" }) : null,
                d.new ? h("span", { class: "ui-diff-new", text: (d.old ? "" : "+ ") + d.new }) : null
              ])
            ]);
          })),
          K.changesBlock(P.changes), K.effectsBlock(P.effects)
        ]);
        var ro = !P.can_write;
        var c = openModal({
          title: L("确认改动：{s}", { s: F.symbol }), wide: true, body: body, note: ro ? L("预览模式不写配置") : K.afterWrite(),
          actions: [
            { id: "back", label: L("返回修改"), onclick: function () { c.close(); } },
            { id: "ok", label: L("确认写入"), kind: "primary", disabled: ro, title: ro ? L("预览模式不写配置") : null, onclick: function () {
              c.busy(true);
              c.error("");
              api("POST", "/api/holdings/edit", { symbol: F.symbol, expect: P.expect, asset: P.payload.asset, themes: P.payload.themes }).then(function (r) {
                c.busy(false);
                if (!r.ok) { c.error(errText(r)); return; }
                c.close(true);
                m.close(true);
                K.wrote(r.data);
              });
            } }
          ]
        });
        if (ro) c.buttons.ok.setAttribute("data-off", "1");
      }
    }
    return { open: open };
  };
})();
