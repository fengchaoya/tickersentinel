/* 宏观页“议息预期”卡片里的小图：下一次会议各档概率随时间的变化（/api/macro/fed/history，窗口和页面上的一致）。
   实线 = 期货（ZQ，按分钟线库现算），虚线 = Kalshi（它的历史 K 线）。各档的颜色和概率表的横条一致（fed.css 的 --fd-*）。
   纵轴 0–100%；配色、深浅色切换时重画（tsen:colors）。 */
(function () {
  "use strict";

  var root = document.getElementById("macro-root");
  var box = document.getElementById("fd-chart");
  var LW = window.LightweightCharts;
  if (!root || !box || !LW) return;
  var T = window.tsen || {};
  var QUERY = root.getAttribute("data-query") || "window=24h";
  var legend = document.getElementById("fd-legend");
  var note = document.getElementById("fd-chart-note");
  var CLS_VAR = { "b-hold": "--fd-hold", "b-h1": "--fd-h1", "b-h2": "--fd-h2", "b-c1": "--fd-c1", "b-c2": "--fd-c2" };
  var data = null, chart = null;

  /** 图例读数保留一位小数（77.5% 这种半格不四舍五入成整数，免得两档加起来不是 100）。 */
  function fmt(v) { return (Math.round(v * 10) / 10).toFixed(1) + "%"; }

  function cssVar(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
  function colorOf(cls) { return cssVar(CLS_VAR[cls] || "--fd-hold") || cssVar("--accent"); }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
  }

  function msg(text) {
    if (chart) { try { chart.remove(); } catch (e) { /* 已经移除 */ } chart = null; }
    box.textContent = "";
    box.appendChild(el("div", "chart-msg", text));
    if (legend) legend.textContent = "";
  }

  function draw() {
    var lines = (data.zq || []).map(function (l) { return { l: l, kalshi: false }; })
      .concat((data.kalshi || []).map(function (l) { return { l: l, kalshi: true }; }))
      .filter(function (x) { return x.l.points && x.l.points.length; });
    if (!lines.length) {
      msg(data.store === false ? T.t("分钟线库没有打开：小图要用库里的期货分钟线") :
          T.t("这段时间里没有期货分钟线（tsen run 会把 ZQ 合约存进分钟线库；也可能这段正好休市）"));
      return;
    }
    if (chart) { try { chart.remove(); } catch (e) { /* 已经移除 */ } }
    box.textContent = "";
    var c = T.colors ? T.colors() : {};
    chart = LW.createChart(box, {
      autoSize: true,
      layout: { background: { type: "solid", color: c.panel || "transparent" }, textColor: c.muted, fontSize: 11,
                fontFamily: getComputedStyle(document.body).fontFamily, attributionLogo: false },
      grid: { vertLines: { visible: false }, horzLines: { color: c.border } },
      rightPriceScale: { borderVisible: false, scaleMargins: { top: 0.08, bottom: 0.06 } },
      timeScale: { borderColor: c.border, timeVisible: true, secondsVisible: false, fixLeftEdge: true, fixRightEdge: true },
      handleScroll: false, handleScale: false,
      localization: { priceFormatter: function (v) { return Math.round(v) + "%"; } }
    });
    if (legend) legend.textContent = "";
    var keep = function () { return { priceRange: { minValue: 0, maxValue: 100 } }; };
    var items = [];
    lines.forEach(function (x) {
      var color = colorOf(x.l.cls);
      var s = chart.addSeries(LW.LineSeries, {
        color: color, lineWidth: x.kalshi ? 1 : 2, lineStyle: x.kalshi ? LW.LineStyle.Dashed : LW.LineStyle.Solid,
        priceLineVisible: false, lastValueVisible: !x.kalshi, crosshairMarkerRadius: 3,
        autoscaleInfoProvider: keep
      });
      s.setData(x.l.points.map(function (p) { return { time: p[0], value: p[1] }; }));
      var last = x.l.points[x.l.points.length - 1][1];
      if (legend) {
        var item = el("span", "lg-item");
        var sw = el("span", "lg-sw");
        sw.style.borderTopColor = color;
        if (x.kalshi) sw.style.borderTopStyle = "dashed";
        item.appendChild(sw);
        item.appendChild(el("span", "", (x.kalshi ? "Kalshi " : "") + x.l.label));
        var val = el("span", "lg-val", fmt(last));
        item.appendChild(val);
        legend.appendChild(item);
        items.push({ s: s, val: val, last: last });
      }
    });
    chart.subscribeCrosshairMove(function (p) {
      items.forEach(function (it) {
        var v = p && p.time && p.seriesData ? p.seriesData.get(it.s) : null;
        it.val.textContent = fmt(v && v.value !== undefined ? v.value : it.last);
      });
    });
    chart.timeScale().fitContent();
    if (note && data.meeting) {
      note.textContent = T.t("（{d} 会议；实线期货、虚线 Kalshi；起点不早于上一次会议）", { d: data.meeting.slice(5) });
    }
  }

  function load() {
    var get = T.json || function (u) { return fetch(u).then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); }); };
    get("/api/macro/fed/history?" + QUERY).then(function (d) { data = d; draw(); })
      .catch(function (e) { msg(T.t("议息概率的走势取不到：") + String((e && e.message) || e).slice(0, 120)); });
  }

  document.addEventListener("tsen:colors", function () { if (data) draw(); });
  load();
  setInterval(load, 300000);
})();
