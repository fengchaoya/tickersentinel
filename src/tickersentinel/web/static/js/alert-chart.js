/* 异动详情的走势图：这只资产、基准、几只同业较各自参照价的涨跌（%），自己画 SVG，样子和总览的 24 小时图一致（css/quiet.css 的 .oc-*，
   这一页多出来的 .ac-* 在 css/alerts.css）。刻度、批注的摆放用 ov-chart.js 里的纯函数，要先加载它。
   - alertChart.create(容器, {onHover(values | null)}) → {set(data), toggle(key, 显示?), message(标题, 说明), destroy()}
     data 是 /api/alerts/{id}/bars 的 JSON；values = {key: 涨跌 %}（指针所在那一刻，没有时为 null）
   - 时间是已经加上本地时区偏移的 Unix 秒，按 UTC 取时分就是本地时间
   - 颜色只用 CSS 变量，换主题、换涨跌配色时不用重画；不可信的文字一律转义或用 textContent */
(function (root) {
  "use strict";

  var C = typeof module !== "undefined" && module.exports ? require("./ov-chart.js") : root.ovChart;
  var M = { top: 26, bottom: 24, left: 2, gutter: 10 };
  var STEPS = [5, 10, 15, 30, 60, 120, 180];  // 时间刻度的间隔（分钟）
  var NEAR = 5 * 60;  // 指针那一刻前后这么多秒以内有 K 线才写它的涨跌

  // ───── 纯函数 ─────
  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
  function pct(v, digits) {
    if (v === null || v === undefined || isNaN(v)) return "—";
    var s = Math.abs(v).toFixed(digits === undefined ? 2 : digits);
    return (+s === 0 ? "" : v > 0 ? "+" : "-") + s + "%";
  }
  function hhmm(t) { return new Date(t * 1000).toISOString().slice(11, 16); }

  // 线的样式名：这只 = symbol，基准 = benchmark，同业依次 peer0 / peer1 / peer2
  function roles(series) {
    var n = 0;
    return series.map(function (s) { return s.role === "symbol" || s.role === "benchmark" ? s.role : "peer" + Math.min(n++, 2); });
  }

  // 纵轴范围：看得见的线、参照价（0）；档位线离得不远（不超过现有范围的 35%）才撑开，远的不画
  function yRange(series, levels) {
    var lo = 0, hi = 0;
    series.forEach(function (s) { s.points.forEach(function (p) { lo = Math.min(lo, p.value); hi = Math.max(hi, p.value); }); });
    var room = (hi - lo) * 0.35, lo0 = lo, hi0 = hi;
    (levels || []).forEach(function (l) {
      if (l.value < lo0 - room || l.value > hi0 + room) return;
      lo = Math.min(lo, l.value);
      hi = Math.max(hi, l.value);
    });
    var pad = (hi - lo) * 0.1 || 0.1;
    return [lo - (lo < 0 ? pad : pad * 0.4), hi + (hi > 0 ? pad : pad * 0.4)];
  }

  // 整点 / 半点……的时间刻度，间隔取放得下的最小一档
  function timeTicks(t0, t1, width, gap) {
    var step = STEPS[STEPS.length - 1] * 60;
    for (var i = 0; i < STEPS.length; i++) if (STEPS[i] * 60 / Math.max(1, t1 - t0) * width >= gap) { step = STEPS[i] * 60; break; }
    var out = [];
    for (var t = Math.ceil(t0 / step) * step; t <= t1; t += step) out.push(t);
    return out;
  }

  // 离 t 最近的点（points 按时间升序）；差得超过 near 秒时为 null
  function nearest(points, t, near) {
    if (!points.length) return null;
    var lo = 0, hi = points.length - 1;
    while (hi - lo > 1) { var m = (lo + hi) >> 1; if (points[m].time < t) lo = m; else hi = m; }
    var p = Math.abs(points[lo].time - t) <= Math.abs(points[hi].time - t) ? points[lo] : points[hi];
    return near !== undefined && Math.abs(p.time - t) > near ? null : p;
  }

  // 档位的字可以放的几处（宽 w、高 16）：贴着那条线，从左到右五处，先线上再线下；出了上下边的不要
  function levelSpots(y, w, box) {
    var out = [];
    [0, 0.25, 0.5, 0.75, 1].forEach(function (f) {
      var x = box.x0 + Math.max(0, box.x1 - box.x0 - w) * f;
      [[y - 17, y - 1], [y + 1, y + 17]].forEach(function (r) {
        if (r[0] >= box.y0 && r[1] <= box.y1) out.push({ x0: x, x1: x + w, y0: r[0], y1: r[1] });
      });
    });
    return out;
  }

  // ───── 画图 ─────
  function n1(v) { return (Math.round(v * 10) / 10).toString(); }

  function create(box, opts) {
    var L = function (s, v) { return root.tsen.t(s, v); };
    var esc = C.esc, data = null, hidden = {}, geo = null, last = null, uid = "ac" + Math.random().toString(36).slice(2, 8);
    box.classList.add("oc");

    function draw() {
      var W = box.clientWidth, H = box.clientHeight;
      if (!data || !W || !H) return;
      var names = roles(data.series), own = data.series[0], mk = data.marker || {};
      var shown = data.series.map(function (s, i) { return { s: s, cls: names[i] }; })
        .filter(function (x) { return x.s === own || !hidden[x.s.key]; });
      var tone = mk.direction > 0 ? "up" : mk.direction < 0 ? "down" : "flat";
      var range = yRange(shown.map(function (x) { return x.s; }), data.levels), lo = range[0], hi = range[1];
      var t0 = Infinity, t1 = -Infinity;
      shown.forEach(function (x) { t0 = Math.min(t0, x.s.points[0].time); t1 = Math.max(t1, x.s.points[x.s.points.length - 1].time); });
      if (t1 <= t0) t1 = t0 + 60;
      var tk = C.niceTicks(lo, hi, H < 240 ? 4 : 5), td = C.stepDecimals(tk.step, 2);
      var label = function (v) { return Math.abs(v) < 1e-9 ? "0%" : pct(v, td); };
      var R = M.gutter + Math.max.apply(null, tk.values.map(function (v) { return C.textWidth(label(v), 11.5, 600); }).concat([0]));
      var x0 = M.left, x1 = W - Math.ceil(R) - 3, y0 = M.top, y1 = H - M.bottom;
      if (x1 - x0 < 60) return;
      var X = function (t) { return x0 + (t - t0) / (t1 - t0) * (x1 - x0); }, Y = function (v) { return y0 + (hi - v) / (hi - lo) * (y1 - y0); };
      var ownLine = own.points.map(function (p) { return [X(p.time), Y(p.value)]; });
      var at = function (t) { var p = t ? nearest(own.points, t) : null; return p ? { x: X(p.time), y: Y(p.value), t: p.time } : null; };
      var dot = at(mk.time), anchor = at(data.anchor_time), from = data.anchor_earlier ? { x: x0 } : at(data.anchor_time || data.window_start);
      var s = "";

      // 网格、价格刻度；参照价（0%）是虚线
      tk.values.forEach(function (v) {
        var y = Y(v), zero = Math.abs(v) < 1e-9;
        if (!zero) s += '<path class="oc-grid" d="M' + x0 + " " + n1(y) + "H" + n1(x1) + '"/>';
        s += '<text class="' + (zero ? "oc-reft" : "oc-ax") + '" x="' + n1(x1 + M.gutter) + '" y="' + n1(y + 4) + '">' + esc(label(v)) + "</text>";
      });
      s += '<path class="ac-zero" d="M' + x0 + " " + n1(Y(0)) + "H" + n1(x1) + '"/>';

      // 这一波（起点 → 异动时刻）：竖着的淡色带
      if (from && dot && dot.x > from.x) {
        s += '<rect class="ac-band" x="' + n1(from.x) + '" y="' + y0 + '" width="' + n1(Math.max(dot.x - from.x, 2)) + '" height="' + n1(y1 - y0) + '"/>';
      }

      // 时段：顶上写名字，段与段之间细竖线
      (data.segments || []).forEach(function (g, i) {
        var a = clamp(X(g.start), x0, x1), b = clamp(X(g.end), x0, x1);
        if (i > 0 && a > x0 + 1) s += '<path class="oc-sep" d="M' + n1(a) + " " + (y0 - 16) + "V" + n1(y1) + '"/>';
        if (g.label && C.textWidth(g.label, 12) + 10 <= b - a) {
          s += '<text class="oc-seg' + (g.regular ? " is-reg" : "") + '" text-anchor="middle" x="' + n1((a + b) / 2) + '" y="' + (y0 - 11) + '">' + esc(g.label) + "</text>";
        }
      });

      // 批注（时间 + 触发）先摆好：档位的字给它让开
      var notes = [], avoid = [];
      if (dot) {
        avoid = [dot].concat(anchor ? [anchor] : []).map(function (d) { return { x0: d.x - 8, x1: d.x + 8, y0: d.y - 8, y1: d.y + 8 }; });
        var tw = C.textWidth(hhmm(dot.t), 12.5, 600), ww = C.textWidth(mk.text || "", 12.5);
        notes = C.placeNotes({ box: { x0: x0 + 2, y0: y0 + 2, x1: x1 - 4, y1: y1 - 3 }, line: ownLine, avoid: avoid,
          soft: [{ x0: x0, x1: x1, y0: Y(0), y1: Y(0) }],
          notes: [{ id: 1, x: dot.x, y: dot.y, variants: [{ w: Math.ceil(Math.max(tw, ww)), h: 33 }, { w: Math.ceil(tw + 7 + ww), h: 16 }, { w: Math.ceil(tw), h: 16 }] }] });
      }

      // 全天累计的档位：虚线 + 字。字从左到右试几处（线上、线下），取不压走势线的；都压着时取不碰批注的第一处
      var lines = shown.map(function (x) { return x.s === own ? ownLine : x.s.points.map(function (p) { return [X(p.time), Y(p.value)]; }); });
      (data.levels || []).forEach(function (l) {
        var y = Y(l.value), txt = l.title + (l.hit ? "" : L("（未到）"));
        if (y < y0 || y > y1) return;
        var spots = levelSpots(y, C.textWidth(txt, 11.5), { x0: x0 + 4, y0: y0, x1: x1 - 6, y1: y1 }).filter(function (r) {
          return !notes.concat(avoid).some(function (n) { return n.x0 < r.x1 + 4 && n.x1 > r.x0 - 4 && n.y0 < r.y1 && n.y1 > r.y0; });
        });
        var spot = spots.filter(function (r) {
          return !lines.some(function (ln) { var g = C.lineRange(ln, r.x0, r.x1); return g && g[0] < r.y1 && g[1] > r.y0; });
        })[0] || spots[0];
        s += '<path class="ac-level" d="M' + x0 + " " + n1(y) + "H" + n1(x1) + '"/>';
        if (spot) s += '<text class="oc-note oc-refin" x="' + n1(spot.x0) + '" y="' + n1(spot.y1 - 4) + '">' + esc(txt) + "</text>";
      });

      // 线：同业、基准在下，这只在最上面
      shown.slice().reverse().forEach(function (x) {
        var d = x.s.points.map(function (p, k) { return (k ? "L" : "M") + n1(X(p.time)) + " " + n1(Y(p.value)); }).join("");
        s += '<g class="ac-' + x.cls + " tone-" + tone + '">' + (x.s.points.length === 1
          ? '<circle class="oc-mk" cx="' + n1(X(x.s.points[0].time)) + '" cy="' + n1(Y(x.s.points[0].value)) + '" r="3"/>'
          : '<path class="ac-line" d="' + d + '"/>') + "</g>";
      });

      // 时间刻度
      timeTicks(t0, t1, x1 - x0, 64).forEach(function (t) {
        var w = C.textWidth(hhmm(t), 11.5), left = clamp(X(t) - w / 2, x0, x1 - w);
        s += '<text class="oc-ax" x="' + n1(left) + '" y="' + (H - 6) + '">' + hhmm(t) + "</text>";
      });

      notes.forEach(function (p) {
        var end = p.side < 0, mid = false;
        if (p.lead) {
          var dir = p.lead.y1 > p.lead.y0 ? 1 : -1, w = p.x1 - p.x0, off = p.lead.x - p.x0;
          s += '<path class="oc-lead on" d="M' + n1(p.lead.x) + " " + n1(p.lead.y0 + dir * 9) + "V" + n1(p.lead.y1) + '"/>';
          mid = off > w * 0.25 && off < w * 0.75;
          end = !mid && off > w / 2;
        }
        var tx = mid ? (p.x0 + p.x1) / 2 : end ? p.x1 : p.x0, anc = mid ? "middle" : end ? "end" : "start";
        var T = function (cls, y, txt) { return '<text class="oc-note on ' + cls + '" text-anchor="' + anc + '" x="' + n1(tx) + '" y="' + n1(y) + '">' + txt + "</text>"; };
        if (p.variant === 0) s += T("oc-nt", p.y0 + 12, hhmm(dot.t)) + T("oc-nw", p.y0 + 28, esc(mk.text));
        else if (p.variant === 1) s += T("oc-nw", p.y0 + 12, '<tspan class="oc-nt">' + hhmm(dot.t) + '</tspan><tspan dx="7">' + esc(mk.text) + "</tspan>");
        else s += T("oc-nt", p.y0 + 12, hhmm(dot.t));
      });
      if (anchor && (!dot || anchor.x < dot.x - 4)) s += '<circle class="ac-anchor" cx="' + n1(anchor.x) + '" cy="' + n1(anchor.y) + '" r="4"/>';
      s += '<g class="oc-cross" hidden><path/><circle r="3.5"/></g>';
      if (dot) s += '<circle class="oc-mk" cx="' + n1(dot.x) + '" cy="' + n1(dot.y) + '" r="6.5"/>';

      var end = own.points[own.points.length - 1];
      var aria = L("{s} 走势：{a} {t}，{b} 时 {v}", { s: own.label, a: dot ? hhmm(dot.t) : "", t: mk.text || "", b: hhmm(end.time), v: pct(end.value) });
      box.innerHTML = '<svg class="oc-svg tone-' + tone + '" id="' + uid + '" width="' + W + '" height="' + H + '" role="img" aria-label="' + esc(aria) + '">' + s + "</svg>" +
        '<div class="oc-tip" hidden></div>';
      geo = { W: W, x0: x0, x1: x1, y0: y0, y1: y1, t0: t0, t1: t1, X: X, Y: Y, shown: shown, own: own, tone: tone };
      if (last !== null) show(last);
    }

    function hide() {
      var c = box.querySelector(".oc-cross"), tip = box.querySelector(".oc-tip");
      if (c) c.setAttribute("hidden", "");
      if (tip) tip.hidden = true;
      if (opts && opts.onHover) opts.onHover(null);
    }
    function leave() { last = null; hide(); }
    function move(e) { last = e.clientX - box.getBoundingClientRect().left; show(last); }

    function show(px) {
      if (!geo) return;
      if (px < geo.x0 - 6 || px > geo.x1 + 6) { hide(); return; }
      var p = nearest(geo.own.points, geo.t0 + (px - geo.x0) / (geo.x1 - geo.x0) * (geo.t1 - geo.t0));
      var qx = geo.X(p.time), qy = geo.Y(p.value), c = box.querySelector(".oc-cross"), tip = box.querySelector(".oc-tip"), vals = {};
      c.removeAttribute("hidden");
      c.firstChild.setAttribute("d", "M" + n1(qx) + " " + geo.y0 + "V" + n1(geo.y1));
      c.lastChild.setAttribute("cx", n1(qx));
      c.lastChild.setAttribute("cy", n1(qy));
      var price = data.prefix !== undefined && geo.own.ref ? data.prefix + (geo.own.ref * (1 + p.value / 100)).toLocaleString("en-US",
        { minimumFractionDigits: data.decimals, maximumFractionDigits: data.decimals }) : "";
      var rows = geo.shown.map(function (x) {
        var q = x.s === geo.own ? p : nearest(x.s.points, p.time, NEAR), v = q ? q.value : null;
        vals[x.s.key] = v;
        return '<span><i class="ac-' + x.cls + " tone-" + geo.tone + '"></i>' + esc(x.s.label) + "</span><span>" + esc(pct(v)) + "</span>";
      }).join("");
      tip.innerHTML = "<div><b>" + hhmm(p.time) + "</b>" + esc(price) + '</div><div class="ac-tip">' + rows + "</div>";
      tip.hidden = false;
      var w = tip.offsetWidth, h = tip.offsetHeight, left = qx + 14;
      if (left + w > geo.W - 2) left = qx - 14 - w;
      tip.style.left = Math.max(0, left) + "px";
      tip.style.top = clamp(qy - h - 14, 0, Math.max(0, geo.y1 - h)) + "px";
      if (opts && opts.onHover) opts.onHover(vals);
    }

    box.addEventListener("pointermove", move);
    box.addEventListener("pointerdown", move);
    box.addEventListener("pointerleave", leave);
    var size = "", ro = null;
    if (root.ResizeObserver) {
      ro = new ResizeObserver(function () {
        var now = box.clientWidth + "x" + box.clientHeight;
        if (now !== size) { size = now; draw(); }
      });
      ro.observe(box);
    } else root.addEventListener("resize", draw);

    return {
      set: function (d) { data = d; draw(); },
      toggle: function (key, on) { hidden[key] = !on; draw(); },
      message: function (title, detail) {
        data = null; geo = null;
        box.textContent = "";
        var m = document.createElement("div");
        m.className = "oc-msg";
        m.textContent = detail ? title + L("：") + detail : title;
        box.appendChild(m);
      },
      destroy: function () { if (ro) ro.disconnect(); }
    };
  }

  var api = { create: create, roles: roles, yRange: yRange, timeTicks: timeTicks, nearest: nearest, levelSpots: levelSpots, pct: pct, hhmm: hhmm };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.alertChart = api;
})(typeof window !== "undefined" ? window : globalThis);
