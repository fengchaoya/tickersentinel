/* 异动页的脚本：
   - 列表：每行的标题链接铺满整行，文字浮在上面（选得中）；点在文字上时打开详情，正在选字时不打开
   - 详情的走势图：从 /api/alerts/{id}/bars 取数据，交给 alert-chart.js 画这只资产、基准和同业较各自参照价的涨跌（%）；
     图例点一下隐藏 / 显示那条线，指针在图上时图例跟着写那一刻的涨跌。
   只用 textContent / DOM 接口写不可信的文字。 */
(function () {
  "use strict";

  // ───── 列表 ─────
  document.addEventListener("click", function (e) {
    var row = e.target.closest(".al-row"), link = row && row.querySelector(".al-h");
    if (!link || e.defaultPrevented || e.target.closest("a") || String(window.getSelection())) return;
    if (e.metaKey || e.ctrlKey) window.open(link.href, "_blank", "noopener");
    else window.location.href = link.href;
  });

  // ───── 详情：走势图 ─────
  var box = document.getElementById("alert-chart");
  if (!box) return;
  var legend = document.getElementById("chart-legend");
  var note = document.getElementById("chart-note");
  var A = window.alertChart;
  var L = window.tsen.t;  // 界面文案（英文时查词表）
  var values = [];  // [{key, node, last}]：图例里的数值

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
  }

  var chart = A.create(box, {
    onHover: function (at) {
      values.forEach(function (v) { v.node.textContent = A.pct(at && v.key in at ? at[v.key] : v.last); });
    }
  });

  if (box.getAttribute("data-has-prices") === "0") {
    chart.message(L("画不了走势"), L("没有行情数据源（预览或配置里没有启用）"));
    return;
  }

  function drawLegend(d) {
    var names = A.roles(d.series), tone = d.marker && d.marker.direction > 0 ? "up" : "down";
    legend.textContent = "";
    values = [];
    d.series.forEach(function (s, i) {
      var own = i === 0, b = el(own ? "span" : "button", "al-lg" + (own ? " is-own" : ""));
      if (!own) {
        b.type = "button";
        b.setAttribute("aria-pressed", "true");
        b.addEventListener("click", function () {
          var on = b.getAttribute("aria-pressed") !== "true";
          b.setAttribute("aria-pressed", String(on));
          chart.toggle(s.key, on);
        });
      }
      b.title = [s.name, own ? "" : L("点一下隐藏 / 显示")].filter(Boolean).join(" · ");
      b.appendChild(el("i", "ac-" + names[i] + " tone-" + tone));
      b.appendChild(el("span", "", s.label + (s.role === "benchmark" ? L("（基准）") : "")));
      var last = s.points[s.points.length - 1].value, v = el("span", "v", A.pct(last));
      values.push({ key: s.key, node: v, last: last });
      b.appendChild(v);
      legend.appendChild(b);
    });
  }

  function describe(d) {
    var parts = [L("较各自参照价的涨跌：{s} {r}，基准与同业同一口径", { s: d.series[0].label || "", r: d.ref_label || "" }),
                 L("时间为 {tz}", { tz: d.tz_label || L("本地时间") })];
    if (d.anchor_earlier) parts.push(L("这一波的起点早于这张图"));
    else if (d.anchor_time) parts.push(L("底色 = 这一波的起点到异动时刻"));
    else if (d.window_start) parts.push(d.window_minutes ? L("底色 = {n} 分钟的检测窗口", { n: d.window_minutes }) : L("底色 = 检测窗口"));
    if (d.ref_note) parts.push(d.ref_note);
    if (d.source) parts.push(L("分钟线来自{s}", { s: d.source }));
    note.textContent = parts.join(L("；")) + L("。");
    note.hidden = false;
  }

  window.tsen.json("/api/alerts/" + encodeURIComponent(box.getAttribute("data-id")) + "/bars").then(function (d) {
    if (!d || !d.available) {
      chart.message(L("画不了走势"), (d && d.reason) || L("没有数据"));
      return;
    }
    d.series = d.series.filter(function (s) { return s.points && s.points.length; });
    if (!d.series.length || d.series[0].role !== "symbol") { chart.message(L("没有可画的数据")); return; }
    try { drawLegend(d); describe(d); chart.set(d); }
    catch (err) { chart.message(L("画图出错"), String(err && err.message || err).slice(0, 120)); }
  }).catch(function (err) {
    chart.message(L("取走势数据失败"), String(err && err.message || err).slice(0, 120));
  });
})();
