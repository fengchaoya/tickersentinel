/* 总览页的 24 小时走势图：自己画 SVG，不依赖图表库。
   横轴是压掉休市后的分钟数（0 → total，后端算好，web/overview_holdings.py），所以段与段之间不留空白，休市处断开、画双细线。
   - ovChart.create(容器, {onSelect}) → {set(data, 选中的异动 id), destroy()}；data 是 /api/overview/chart 的 JSON
   - 颜色只用 CSS 变量（css/overview.css 的 .oc-*），换主题、换涨跌配色时不用重画
   - 前半部分是纯函数（刻度、抽稀、图上批注的摆放），可以在 node 里单独测：require("./ov-chart.js") */
(function (root) {
  "use strict";

  // ───── 纯函数 ─────
  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

  // 价格刻度：步长取 1 / 2 / 2.5 / 5 × 10^k，在 [lo, hi] 里最接近 want 条
  function niceTicks(lo, hi, want) {
    if (!(hi > lo) || !isFinite(hi - lo)) return { step: 0, values: isFinite(lo) ? [lo] : [] };
    var raw = (hi - lo) / Math.max(1, want), mag = Math.pow(10, Math.floor(Math.log(raw) / Math.LN10)), best = null;
    [0.5, 1, 2, 2.5, 5, 10].forEach(function (m) {
      var step = m * mag, first = Math.ceil(lo / step - 1e-9), last = Math.floor(hi / step + 1e-9), n = last - first + 1;
      var score = Math.abs(n - want) + (m === 2.5 ? 0.3 : 0);
      if (n >= 1 && (!best || score < best.score)) best = { step: step, first: first, last: last, score: score };
    });
    if (!best) return { step: 0, values: [(lo + hi) / 2] };
    var out = [];
    for (var i = best.first; i <= best.last; i++) out.push(i * best.step);
    return { step: best.step, values: out };
  }

  // 写清这个步长最少要几位小数（不超过 max）
  function stepDecimals(step, max) {
    for (var d = 0; d < max; d++) if (Math.abs(step * Math.pow(10, d) - Math.round(step * Math.pow(10, d))) < 1e-6) return d;
    return max;
  }

  // 时间刻度抽稀：先按整点的间隔（1、2、3、4、6、12 小时）选最密又放得下的一档，再从左到右去掉仍然挨着的（休市断开处）。
  // ticks = [{px, label}]，width(label) → 像素；返回 [{px, label, x0, x1}]，文字夹在 [left, right] 里
  function thinTicks(ticks, width, left, right, gap) {
    function boxes(list) {
      return list.map(function (t) {
        var w = width(t.label), x0 = clamp(t.px - w / 2, left, Math.max(left, right - w));
        return { px: t.px, label: t.label, x0: x0, x1: x0 + w };
      });
    }
    function clean(list) {
      var out = [];
      list.forEach(function (t) { if (!out.length || t.x0 >= out[out.length - 1].x1 + gap) out.push(t); });
      return out;
    }
    var steps = [1, 2, 3, 4, 6, 12], kept = [];
    for (var i = 0; i < steps.length; i++) {
      var list = boxes(ticks.filter(function (t) {
        var m = /(\d{1,2}):\d\d\s*$/.exec(t.label);
        return !m || (+m[1]) % steps[i] === 0;
      }));
      kept = clean(list);
      if (kept.length >= list.length - 1 && list.length) return kept;
    }
    return kept.length ? kept : clean(boxes(ticks));
  }

  // 折线在横向 [a, b] 这一段里的最高 / 最低（像素，两端按直线插值）；line = [[x, y]…]，x 递增
  function lineRange(line, a, b) {
    var lo = Infinity, hi = -Infinity;
    function add(y) { if (y < lo) lo = y; if (y > hi) hi = y; }
    for (var i = 0; i < line.length; i++) {
      var p = line[i];
      if (p[0] >= a && p[0] <= b) add(p[1]);
      if (i === 0) continue;
      var q = line[i - 1], dx = p[0] - q[0];
      if (dx <= 0) continue;
      [a, b].forEach(function (x) { if (x > q[0] && x < p[0]) add(q[1] + (p[1] - q[1]) * (x - q[0]) / dx); });
    }
    return lo <= hi ? [lo, hi] : null;
  }

  function hit(r, s, pad) { return r.x0 < s.x1 + pad && r.x1 > s.x0 - pad && r.y0 < s.y1 + pad && r.y1 > s.y0 - pad; }

  /* 图上批注的摆放。按 notes 的顺序一条一条放（选中的排最前），每条试：文字的几种写法（variants，从完整到只剩时间）×
     左右几个位置 × 线的上方 / 下方 × 逐步拉远，以及紧挨着圆点的左边 / 右边（不用引线，尖顶、尖底时用得上）；
     不出框、不压折线、不碰已有的文字和圆点，取离圆点最近的；都不行就不画。
     o = {box: {x0, y0, x1, y1}, line: [[x, y]…], gap: 圆点到文字的最小距离,
          notes: [{id, x, y, maxLead, variants: [{w, h}]}], avoid: [矩形…], soft: [矩形 + cost…]（昨收虚线、时段分隔线：能躲就躲）}
     返回 [{id, variant, x0, y0, x1, y1, lead: {x, y0, y1}}]（y0 = 圆点一侧；紧挨着时 lead 为 null） */
  function placeNotes(o) {
    var box = o.box, gap = o.gap || 14, placed = [], leads = [];
    (o.notes || []).forEach(function (n) {
      var best = null, maxLead = n.maxLead || Infinity;
      var near = lineRange(o.line, n.x - 26, n.x + 26) || [n.y, n.y];
      function blocked(r) {
        return (o.avoid || []).concat(leads).some(function (a) { return hit(r, a, 3); }) || placed.some(function (p) { return hit(r, p, 6); });
      }
      function offer(c) {
        (o.soft || []).forEach(function (a) { if (hit(c, a, 1)) c.cost += a.cost || 22; });
        if (!best || c.cost < best.cost) best = c;
      }
      var below = n.y > (near[0] + near[1]) / 2;  // 在附近的低点：文字优先放下面
      n.variants.forEach(function (v, vi) {
        if (v.w > box.x1 - box.x0 || v.h > box.y1 - box.y0) return;
        var tried = {};
        var lefts = [n.x - 4, n.x - v.w * 0.5, n.x + 4 - v.w, n.x - v.w * 0.25, n.x - v.w * 0.75];
        (o.soft || []).forEach(function (a) {  // 贴着时段分隔线的左边、右边（引线还要落在文字宽度里）
          if (a.x1 - a.x0 < 10) [a.x1 + 5, a.x0 - 5 - v.w].forEach(function (l) { if (n.x >= l - 2 && n.x <= l + v.w + 2) lefts.push(l); });
        });
        lefts.forEach(function (want, fi) {
          var left = clamp(want, box.x0, box.x1 - v.w);
          var key = Math.round(left);
          if (tried[key]) return;
          tried[key] = true;
          var range = lineRange(o.line, left - 6, left + v.w + 6) || [n.y, n.y];
          [-1, 1].forEach(function (side) {
            var start = side < 0 ? Math.min(range[0] - 7, n.y - gap) - v.h : Math.max(range[1] + 7, n.y + gap);
            for (var k = 0; k < 60; k++) {
              var y0 = start + side * k * 6, r = { x0: left, y0: y0, x1: left + v.w, y1: y0 + v.h };
              if (r.y0 < box.y0 || r.y1 > box.y1) break;
              var edge = side < 0 ? r.y1 + 2 : r.y0 - 2, len = Math.abs(edge - n.y);
              if (len > maxLead) break;
              var lead = { x0: n.x - 1, x1: n.x + 1, y0: Math.min(edge, n.y), y1: Math.max(edge, n.y) };
              if (blocked(r) || placed.some(function (p) { return hit(lead, p, 3); })) continue;
              offer({ cost: len + Math.min(fi, 5) * 3 + vi * 70 + ((side > 0) === below ? 0 : 18), id: n.id, variant: vi, x0: r.x0, y0: r.y0, x1: r.x1, y1: r.y1,
                      lead: { x: n.x, y0: n.y, y1: edge }, rect: lead });
              break;  // 同一侧越远越差：第一个放得下的就是最好的
            }
          });
        });
        [1, -1].forEach(function (dir) {
          var left = dir > 0 ? n.x + 13 : n.x - 13 - v.w;
          if (left < box.x0 || left + v.w > box.x1) return;
          var range = lineRange(o.line, left - 4, left + v.w + 4);
          [0, -8, 8, -16, 16].forEach(function (off) {
            var y0 = n.y - v.h / 2 + off, r = { x0: left, y0: y0, x1: left + v.w, y1: y0 + v.h };
            if (r.y0 < box.y0 || r.y1 > box.y1 || range && range[0] < r.y1 + 5 && range[1] > r.y0 - 5 || blocked(r)) return;
            offer({ cost: 34 + Math.abs(off) + vi * 70, id: n.id, variant: vi, x0: r.x0, y0: r.y0, x1: r.x1, y1: r.y1, lead: null, rect: null, side: dir });
          });
        });
      });
      if (!best) return;
      if (best.rect) leads.push(best.rect);
      delete best.rect;
      delete best.cost;
      placed.push(best);
    });
    return placed;
  }

  // 竖线在 [y0, y1] 里避开压在它上面的文字：返回剩下的几段 [[上, 下]…]；boxes = 文字的矩形，x0 / x1 = 线的左右边
  function cutLine(x0, x1, y0, y1, boxes, pad) {
    var out = [], from = y0;
    boxes.filter(function (b) { return b.x0 < x1 + pad && b.x1 > x0 - pad; }).sort(function (a, b) { return a.y0 - b.y0; }).forEach(function (b) {
      if (b.y0 - pad > from) out.push([from, Math.min(b.y0 - pad, y1)]);
      from = Math.max(from, b.y1 + pad);
    });
    if (from < y1) out.push([from, y1]);
    return out;
  }

  // 幅度（move_pct；没有时从“−5.5%” / “5.5 个点”里取数），挑自动批注用
  function magnitude(a) {
    if (typeof a.move_pct === "number") return Math.abs(a.move_pct);
    var m = /(\d+(?:\.\d+)?)/.exec(String(a.move_text || ""));
    if (!m) { var all = String(a.why || "").match(/\d+(?:\.\d+)?/g); m = all ? [0, all[all.length - 1]] : null; }
    return m ? parseFloat(m[1]) : 0;
  }

  // 哪几条写在图上：选中的一定要，另外挑幅度最大的最多 extra 条；同一波（第一条 + 跟帖）只写一条
  function pickNotes(alerts, selected, extra) {
    function wave(a) { return a.follow && a.lead_id ? a.lead_id : a.id; }
    var out = alerts.filter(function (a) { return a.id === selected; }), seen = {};
    out.forEach(function (a) { seen[wave(a)] = true; });
    var room = out.length + Math.max(0, extra);
    alerts.slice().sort(function (a, b) { return magnitude(b) - magnitude(a); }).forEach(function (a) {
      if (out.length >= room || seen[wave(a)]) return;
      seen[wave(a)] = true;
      out.push(a);
    });
    return out;
  }

  // ───── 画图 ─────
  var M = { top: 28, bottom: 24, left: 2, gutter: 10 };
  var DOT = 4.5, HIT = 14, uid = 0;

  function esc(s) {
    return String(s === null || s === undefined ? "" : s).replace(/[&<>"']/g, function (c) { return "&#" + c.charCodeAt(0) + ";"; });
  }
  function n1(v) { return (Math.round(v * 10) / 10).toString(); }
  function fmt(v, decimals) { return Number(v).toLocaleString("en-US", { minimumFractionDigits: decimals, maximumFractionDigits: decimals }); }

  var canvas = null;
  function textWidth(s, size, weight) {
    if (root.document && !canvas) canvas = document.createElement("canvas").getContext("2d");
    if (!canvas) return s.length * size * 0.6;
    canvas.font = (weight || 400) + " " + size + "px " + (getComputedStyle(document.documentElement).getPropertyValue("--font") || "sans-serif");
    return canvas.measureText(s).width;
  }

  function segAt(segs, x) {
    for (var i = 0; i < segs.length; i++) if (x < segs[i].x1 || i === segs.length - 1) return segs[i];
    return null;
  }
  function refAt(refs, x) {
    for (var i = 0; i < refs.length; i++) if (x >= refs[i].x0 - 0.01 && x < refs[i].x1 + (i === refs.length - 1 ? 0.01 : 0)) return refs[i];
    return null;
  }

  function create(box, opts) {
    var L = function (s, v) { return root.tsen.t(s, v); };
    var data = null, selected = null, geo = null, hoverId = null, last = null;  // last：指针最后停在哪（不在图上为 null），重画后接着显示那里的提示
    box.classList.add("oc");

    function draw() {
      var W = box.clientWidth, H = box.clientHeight;
      if (!data || !W || !H) return;
      var active = box.contains(document.activeElement) ? document.activeElement.getAttribute("data-id") : null;
      var pts = data.points || [], segs = data.segments || [], refs = data.refs || [], alerts = data.alerts || [];
      var decimals = data.decimals === undefined || data.decimals === null ? 2 : data.decimals;
      var tone = data.change_pct > 0.005 ? "up" : data.change_pct < -0.005 ? "down" : "flat";

      // 纵轴：价格和昨收都在里面，上下各留一截给批注
      var lo = Infinity, hi = -Infinity;
      pts.forEach(function (p) { lo = Math.min(lo, p[1]); hi = Math.max(hi, p[1]); });
      refs.forEach(function (r) { if (r.value) { lo = Math.min(lo, r.value); hi = Math.max(hi, r.value); } });
      var pad = (hi - lo) * 0.12 || Math.max(Math.abs(hi) * 0.004, 0.01);
      lo -= pad; hi += pad;
      var tk = niceTicks(lo, hi, H < 240 ? 4 : 5), td = stepDecimals(tk.step, decimals);
      // 参照价的文字写在右边刻度栏：最后一段的，和管得最长的那一段的（盘后看时 = 今收 + 昨收）；再早的写在图里
      var refText = function (r) { return r.label + " " + fmt(r.value, decimals); };
      var valid = refs.filter(function (r) { return r.value; });
      var longest = valid.slice().sort(function (a, b) { return (b.x1 - b.x0) - (a.x1 - a.x0); })[0];
      var side = valid.filter(function (r, i) { return i === valid.length - 1 || r === longest; });
      var R = M.gutter + Math.max.apply(null, tk.values.map(function (v) { return textWidth(fmt(v, td), 11.5); })
        .concat(side.map(function (r) { return textWidth(refText(r), 11.5, 600); }), [0]));
      var x0 = M.left, x1 = W - Math.ceil(R) - 3, y0 = M.top, y1 = H - M.bottom, total = data.total || 1;
      if (x1 - x0 < 60) return;
      var X = function (m) { return x0 + m / total * (x1 - x0); }, Y = function (v) { return y0 + (hi - v) / (hi - lo) * (y1 - y0); };
      var line = pts.map(function (p) { return [X(p[0]), Y(p[1])]; });
      var s = "", id = "oc" + (++uid);

      // 横向网格和价格刻度（挨着“昨收”文字的那一档不写）
      var tags = side.map(function (r) { return { r: r, y: Y(r.value) }; }).sort(function (a, b) { return a.y - b.y; });
      if (tags.length === 2 && tags[1].y - tags[0].y < 15) {  // 两个价挨得太近：文字上下错开
        var midY = clamp((tags[0].y + tags[1].y) / 2, y0 + 8, y1 - 8);
        tags[0].y = midY - 7.5;
        tags[1].y = midY + 7.5;
      }
      tk.values.forEach(function (v) {
        var y = Y(v);
        s += '<path class="oc-grid" d="M' + x0 + " " + n1(y) + "H" + n1(x1) + '"/>';
        if (!tags.some(function (t) { return Math.abs(t.y - y) < 14; })) s += '<text class="oc-ax" x="' + n1(x1 + M.gutter) + '" y="' + n1(y + 4) + '">' + esc(fmt(v, td)) + "</text>";
      });

      // 异动圆点的位置、图上批注摆在哪（先算好：时段分隔线要给文字让开）
      var dots = alerts.map(function (a) { return { a: a, x: X(a.x), y: Y(a.price) }; });
      var byId = {};
      dots.forEach(function (d) { byId[d.a.id] = d; });
      var plotW = x1 - x0, extra = plotW < 420 ? 0 : plotW < 620 ? 1 : 2;
      var notes = pickNotes(alerts, selected, extra).map(function (a) {
        var tw = textWidth(a.time, 12.5, 600), ww = textWidth(a.why || "", 12.5);
        return { id: a.id, x: byId[a.id].x, y: byId[a.id].y, maxLead: a.id === selected ? 0 : 110,
                 // 两行（时间 / 说明）→ 一行；只有选中的才退到只写时间
                 variants: [{ w: Math.ceil(Math.max(tw, ww)), h: 33 }, { w: Math.ceil(tw + 7 + ww), h: 16 }]
                   .concat(a.id === selected ? [{ w: Math.ceil(tw), h: 16 }] : []) };
      });
      var soft = valid.map(function (r) { var y = Y(r.value); return { x0: X(r.x0), x1: X(r.x1), y0: y, y1: y }; });
      segs.forEach(function (g, i) { if (i) soft.push({ x0: X(g.x0) - (g.gap_before ? 3 : 0), x1: X(g.x0) + (g.gap_before ? 3 : 0), y0: y0 - 16, y1: y1, cost: 45 }); });
      var avoid = dots.map(function (d) { var r = DOT + 2; return { x0: d.x - r, x1: d.x + r, y0: d.y - r, y1: d.y + r }; });
      var placed = placeNotes({ box: { x0: x0 + 2, y0: y0 + 2, x1: x1 - 4, y1: y1 - 3 }, line: line, notes: notes, avoid: avoid, soft: soft });

      // 时段：顶上一行名字，段与段之间细竖线；休市断开处两条细线。躲不开的批注文字压在线上时，线在那一截断开
      var rule = function (cls, x, w) {
        return cutLine(x - w, x + w, y0 - 16, y1, placed, 3).map(function (c) {
          var v = "V" + n1(c[1]);
          return '<path class="' + cls + '" d="' + (w ? "M" + n1(x - w) + " " + n1(c[0]) + v + "M" + n1(x + w) + " " + n1(c[0]) + v : "M" + n1(x) + " " + n1(c[0]) + v) + '"/>';
        }).join("");
      };
      segs.forEach(function (g, i) {
        var a = X(g.x0), b = X(g.x1);
        if (i > 0 && g.gap_before) {
          s += '<rect class="oc-gap" x="' + n1(a - 2.5) + '" y="' + (y0 - 16) + '" width="5" height="' + n1(y1 - y0 + 16) + '"/>' + rule("oc-break", a, 2.5);
        } else if (i > 0) s += rule("oc-sep", a, 0);
        if (g.label && textWidth(g.label, 12) + 10 <= b - a) {
          s += '<text class="oc-seg' + (g.regular ? " is-reg" : "") + '" text-anchor="middle" x="' + n1((a + b) / 2) + '" y="' + (y0 - 11) + '">' + esc(g.label) + "</text>";
        }
      });

      // 昨收虚线：按参照价分段
      valid.forEach(function (r) {
        var y = Y(r.value);
        s += '<path class="oc-ref" d="M' + n1(X(r.x0)) + " " + n1(y) + "H" + n1(X(r.x1)) + '"/>';
      });
      tags.forEach(function (t) { s += '<text class="oc-reft" x="' + n1(x1 + M.gutter) + '" y="' + n1(t.y + 4) + '">' + esc(refText(t.r)) + "</text>"; });

      // 走势：每段一条路径（盘中实、其余淡），段首接上一段的末点；休市断开处不接。线和参照价之间淡淡地铺一层底色
      var grads = "", areas = "", lines = "", prev = null;
      segs.forEach(function (g, i) {
        var own = [];
        pts.forEach(function (p, k) { if (p[0] >= g.x0 && (p[0] < g.x1 || (i === segs.length - 1 && p[0] <= g.x1 + 0.01))) own.push(line[k]); });
        if (!own.length) return;
        var run = prev && !g.gap_before ? [prev].concat(own) : own;
        prev = own[own.length - 1];
        var d = run.map(function (p, k) { return (k ? "L" : "M") + n1(p[0]) + " " + n1(p[1]); }).join("");
        var cls = g.regular ? " is-reg" : "";
        if (run.length === 1) { lines += '<circle class="oc-pt' + cls + '" cx="' + n1(run[0][0]) + '" cy="' + n1(run[0][1]) + '" r="1.6"/>'; return; }
        lines += '<path class="oc-line' + cls + '" d="' + d + '"/>';
        var ref = refAt(refs, (g.x0 + g.x1) / 2);
        if (!ref || !ref.value) return;
        var by = clamp(Y(ref.value), y0, y1), f = (by - y0) / (y1 - y0), gid = id + "g" + i;
        grads += '<linearGradient id="' + gid + '" gradientUnits="userSpaceOnUse" x1="0" x2="0" y1="' + y0 + '" y2="' + n1(y1) + '">' +
          '<stop class="oc-st" offset="0"/><stop class="oc-st0" offset="' + f.toFixed(3) + '"/><stop class="oc-st" offset="1"/></linearGradient>';
        areas += '<path class="oc-area' + cls + '" fill="url(#' + gid + ')" d="' + d + "L" + n1(run[run.length - 1][0]) + " " + n1(by) + "L" + n1(run[0][0]) + " " + n1(by) + 'Z"/>';
      });
      s = "<defs>" + grads + "</defs>" + areas + s + lines;

      // 时间刻度
      thinTicks((data.ticks || []).map(function (t) { return { px: X(t.x), label: t.label }; }), function (t) { return textWidth(t, 11.5); }, x0, x1, 16)
        .forEach(function (t) { s += '<text class="oc-ax" x="' + n1(t.x0) + '" y="' + (H - 6) + '">' + esc(t.label) + "</text>"; });

      // 图上批注
      placed.forEach(function (p) {
        var a = byId[p.id].a, on = a.id === selected ? " on" : "", mid = false, end = p.side < 0;
        if (p.lead) {
          var dir = p.lead.y1 > p.lead.y0 ? 1 : -1, w = p.x1 - p.x0, off = p.lead.x - p.x0;
          s += '<path class="oc-lead' + on + '" d="M' + n1(p.lead.x) + " " + n1(p.lead.y0 + dir * (on ? 9 : 7)) + "V" + n1(p.lead.y1) + '"/>';
          mid = off > w * 0.25 && off < w * 0.75;  // 文字和引线哪边近就往哪边对齐
          end = !mid && off > w / 2;
        }
        var tx = mid ? (p.x0 + p.x1) / 2 : end ? p.x1 : p.x0, anchor = mid ? "middle" : end ? "end" : "start";
        var T = function (cls, x, y, txt) { return '<text class="oc-note ' + cls + on + '" text-anchor="' + anchor + '" x="' + n1(x) + '" y="' + n1(y) + '">' + txt + "</text>"; };
        if (p.variant === 0) s += T("oc-nt", tx, p.y0 + 12, esc(a.time)) + T("oc-nw", tx, p.y0 + 28, esc(a.why));
        else if (p.variant === 1) s += T("oc-nw", tx, p.y0 + 12, '<tspan class="oc-nt">' + esc(a.time) + "</tspan>" + '<tspan dx="7">' + esc(a.why) + "</tspan>");
        else s += T("oc-nt", tx, p.y0 + 12, esc(a.time));
      });

      // 刻度栏里没写的参照价：虚线旁边写一个小字，放得下才写
      var taken = avoid.concat(placed, placed.filter(function (p) { return p.lead; }).map(function (p) { return { x0: p.lead.x - 1, x1: p.lead.x + 1, y0: Math.min(p.lead.y0, p.lead.y1), y1: Math.max(p.lead.y0, p.lead.y1) }; }));
      valid.filter(function (r) { return side.indexOf(r) < 0; }).forEach(function (r) {
        var txt = refText(r), w = textWidth(txt, 11.5), y = Y(r.value), a = X(r.x0), b = X(r.x1);
        var ok = [[b - w - 6, y - 17], [b - w - 6, y + 4], [a + 6, y - 17], [a + 6, y + 4]].filter(function (c) {
          var box2 = { x0: c[0], x1: c[0] + w, y0: c[1], y1: c[1] + 13 }, lr = lineRange(line, c[0] - 4, c[0] + w + 4);
          return c[0] >= a + 2 && box2.x1 <= b - 2 && box2.y0 >= y0 && box2.y1 <= y1 && !(lr && lr[0] < box2.y1 + 3 && lr[1] > box2.y0 - 3) &&
            !taken.some(function (t) { return hit(box2, t, 4); });
        })[0];
        if (!ok) return;
        taken.push({ x0: ok[0], x1: ok[0] + w, y0: ok[1], y1: ok[1] + 13 });
        s += '<text class="oc-note oc-refin" x="' + n1(ok[0]) + '" y="' + n1(ok[1] + 11) + '">' + esc(txt) + "</text>";
      });

      // 最新一点（还在交易时）
      if (data.live && line.length) {
        var e = line[line.length - 1];
        s += '<circle class="oc-live" cx="' + n1(e[0]) + '" cy="' + n1(e[1]) + '" r="7"/><circle class="oc-livec" cx="' + n1(e[0]) + '" cy="' + n1(e[1]) + '" r="3"/>';
      }
      s += '<g class="oc-cross" hidden><path/><circle r="3.5"/></g>';

      // 圆点：整组只占一个 Tab 停留点，左右方向键在异动之间移动；选中的画在最上面
      var focusId = byId[selected] ? selected : dots.length ? dots[dots.length - 1].a.id : null;
      dots.slice().sort(function (p, q) { return (p.a.id === selected) - (q.a.id === selected); }).forEach(function (d) {
        var a = d.a, on = a.id === selected;
        s += '<g class="oc-dot' + (on ? " on" : "") + (a.follow ? " is-follow" : "") + '" role="button" data-id="' + a.id + '" tabindex="' + (a.id === focusId ? 0 : -1) +
          '" aria-pressed="' + on + '" aria-label="' + esc(a.time + " " + (a.why || "")) + '">' +
          '<circle class="oc-hit" cx="' + n1(d.x) + '" cy="' + n1(d.y) + '" r="' + HIT + '"/>' +
          '<circle class="oc-mk" cx="' + n1(d.x) + '" cy="' + n1(d.y) + '" r="' + (on ? 6.5 : a.follow ? 3.5 : DOT) + '"/></g>';
      });

      var label = L("{s} {w}走势：{p}，{c}，{n} 条异动", { s: data.name || data.symbol, w: data.window_label || "", p: data.price_text || "", c: data.change_text || "", n: alerts.length });
      box.innerHTML = '<svg class="oc-svg tone-' + tone + '" width="' + W + '" height="' + H + '" role="group" aria-label="' + esc(label) + '">' + s + "</svg>" +
        '<div class="oc-tip" hidden></div>' +
        '<ul class="sr-only">' + alerts.map(function (a) { return "<li>" + esc(a.time + " " + (a.why || "")) + "</li>"; }).join("") + "</ul>";
      geo = { W: W, x0: x0, x1: x1, y0: y0, y1: y1, line: line, dots: dots, decimals: decimals };
      hoverId = null;
      box.style.cursor = "";
      if (active) focusDot(active);
      if (last) show(last);
    }

    function focusDot(id) { var g = box.querySelector('.oc-dot[data-id="' + id + '"]'); if (g) g.focus({ preventScroll: true }); }

    function at(e) { var r = box.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; }
    function nearestDot(p) {
      var best = null, bd = HIT;
      if (geo) geo.dots.forEach(function (d) { var k = Math.hypot(d.x - p[0], d.y - p[1]); if (k <= bd) { bd = k; best = d; } });
      return best;
    }

    function leave() { last = null; hide(); }
    function hide() {
      var c = box.querySelector(".oc-cross"), tip = box.querySelector(".oc-tip");
      if (c) c.setAttribute("hidden", "");
      if (tip) tip.hidden = true;
      markHover(null);
    }
    function markHover(id) {
      if (id === hoverId) return;
      hoverId = id;
      box.style.cursor = id === null ? "" : "pointer";
      box.querySelectorAll(".oc-dot").forEach(function (g) { g.classList.toggle("hover", id !== null && g.getAttribute("data-id") === String(id)); });
    }

    function move(e) { last = at(e); show(last); }
    function show(p) {
      if (!geo || !geo.line.length) return;
      if (p[0] < geo.x0 - 6 || p[0] > geo.x1 + 6) { hide(); return; }
      var d = nearestDot(p), px = d ? d.x : p[0], lo = 0, hi = geo.line.length - 1;
      while (hi - lo > 1) { var m = (lo + hi) >> 1; if (geo.line[m][0] < px) lo = m; else hi = m; }
      var i = Math.abs(geo.line[lo][0] - px) <= Math.abs(geo.line[hi][0] - px) ? lo : hi;
      var q = geo.line[i], pt = data.points[i], seg = segAt(data.segments || [], pt[0]), ref = refAt(data.refs || [], pt[0]);
      var c = box.querySelector(".oc-cross"), tip = box.querySelector(".oc-tip");
      c.removeAttribute("hidden");
      c.firstChild.setAttribute("d", "M" + n1(q[0]) + " " + geo.y0 + "V" + n1(geo.y1));
      c.lastChild.setAttribute("cx", n1(q[0]));
      c.lastChild.setAttribute("cy", n1(q[1]));
      markHover(d ? d.a.id : null);
      var chg = ref && ref.value ? (pt[1] / ref.value - 1) * 100 : null, dir = chg === null ? "" : chg > 0.005 ? "up" : chg < -0.005 ? "down" : "flat";
      tip.innerHTML = "<div><b>" + esc((data.prefix || "") + fmt(pt[1], geo.decimals)) + "</b>" +
        (chg === null ? "" : '<span class="' + dir + '">' + esc((chg > 0.005 ? "+" : chg < -0.005 ? "-" : "") + Math.abs(chg).toFixed(1) + "%") + "</span>") + "</div>" +
        "<div class=\"muted\">" + esc(pt[2]) + (seg && seg.label ? " · " + esc(seg.label) : "") + "</div>" +
        (d ? '<div class="oc-tipw">' + esc(d.a.why) + "</div>" : "");
      tip.hidden = false;
      var w = tip.offsetWidth, h = tip.offsetHeight, left = q[0] + 14;
      if (left + w > geo.W - 2) left = q[0] - 14 - w;
      tip.style.left = Math.max(0, left) + "px";
      tip.style.top = clamp(q[1] - h - 14, 0, Math.max(0, geo.y1 - h)) + "px";
    }

    function choose(id, focus) {
      if (opts && opts.onSelect) opts.onSelect(id);
      if (focus) focusDot(id);
    }
    function click(e) { var d = nearestDot(at(e)); if (d) choose(d.a.id, false); }
    function key(e) {
      var g = e.target.closest ? e.target.closest(".oc-dot") : null;
      if (!g || !data) return;
      var ids = data.alerts.map(function (a) { return String(a.id); }), i = ids.indexOf(g.getAttribute("data-id")), to = null;
      if (e.key === "Enter" || e.key === " ") to = i;
      else if (e.key === "ArrowRight" || e.key === "ArrowDown") to = Math.min(ids.length - 1, i + 1);
      else if (e.key === "ArrowLeft" || e.key === "ArrowUp") to = Math.max(0, i - 1);
      else if (e.key === "Home") to = 0;
      else if (e.key === "End") to = ids.length - 1;
      if (to === null || i < 0) return;
      e.preventDefault();
      choose(data.alerts[to].id, true);
    }
    box.addEventListener("pointermove", move);
    box.addEventListener("pointerdown", move);
    box.addEventListener("pointerleave", leave);
    box.addEventListener("click", click);
    box.addEventListener("keydown", key);

    var size = "", ro = null;
    if (root.ResizeObserver) {
      ro = new ResizeObserver(function () {
        var now = box.clientWidth + "x" + box.clientHeight;
        if (now !== size) { size = now; draw(); }
      });
      ro.observe(box);
    } else root.addEventListener("resize", draw);

    return {
      set: function (d, sel) { data = d; selected = sel === undefined ? null : sel; draw(); },
      // 没有数据：写一句原因（纯文字）
      message: function (text) {
        data = null; geo = null; hoverId = null;
        box.style.cursor = "";
        box.textContent = "";
        var m = document.createElement("div");
        m.className = "oc-msg";
        m.textContent = text;
        box.appendChild(m);
      },
      destroy: function () { if (ro) ro.disconnect(); }
    };
  }

  var api = { create: create, niceTicks: niceTicks, stepDecimals: stepDecimals, thinTicks: thinTicks, lineRange: lineRange,
              placeNotes: placeNotes, cutLine: cutLine, pickNotes: pickNotes, magnitude: magnitude, textWidth: textWidth, esc: esc };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.ovChart = api;
})(typeof window !== "undefined" ? window : globalThis);
