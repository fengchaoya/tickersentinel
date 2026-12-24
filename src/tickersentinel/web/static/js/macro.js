/* 宏观页的脚本（决策 21）：
   - 画图用 ECharts 6（2026-11-08 用户要求，参照 ECharts 范例 intraday-breaks-1 / -2；收益率曲线、议息小图仍是 Lightweight Charts）：
     横轴是时间轴，没交易的夜里、周末、午休压成一条窄缝（xAxis.breaks，断轴），缝后标日期；十字线、提示框；拖选一段画成 markArea。
   - 趋势小图：/api/macro/series，每个变量一张小图，纵轴是实际值（原油 104、VIX 19.4、收益率 4.93%），线按较起点涨跌上色、
     线下同色渐变填充，窗口起点画一条虚线；较起点的变化（bp 或 %）写在标题和十字线读数里。每张图按自己的点断轴
     （VIX、KOSPI 只在交易时段有数据，夜里自然压掉），所以各图横轴不再严格对齐，十字线按时间联动（echarts.connect）。
     收益率夜里用国债期货折算的部分（fill）画虚线。
   - “周末”窗口（决策 27）：有周末合约的变量，休市里那段按合约折算（weekend）画点线、标“合约折算”（不是标的的成交）；
     没有周末来源的（weekend_status none / missing）灰掉、标“周末无交易”；“谁动了”只排有周末数据的、按日波动算（basis = daily）。
     “24 小时 / 5 天”跨过已经重开的休市时，小图下写一行“周末合约 +x% · 实际跳空 +y%”（weekend_note），不接合约的点。
   - “谁动了”：/api/macro/movers，横条长度 ∝ |z|；在任一张图上按住鼠标拖一段，只算那一段。持仓标“持仓”。
   - 对比视图，两种方式（S.cmode）：
     · 双轴（dual，默认；2026-11-07 用户要求，借鉴作者的 FinCharts）：左右各一个变量，各用各的纵轴、画实际值（VIX 看点数、
       美债看 %），纵轴文字和线同色（左蓝右橙）；每根轴可以反转（VIX 对标普这种反向关系反转后同向）。点标签先填左轴、再填右轴，
       两边都有时换掉右轴。图下是两者 5 分钟变化的同期相关、领先滞后（/api/macro/pair，拖选一段只算那一段）。
       选了什么记在浏览器里和网址的 ?dual=左,右&inv=l|r|lr 里；第一次打开放“谁动了”的前 2 名。
     · 多变量（multi；2026-10-31 用户要求）：自己点选几个变量（最多 8 个）放进一张图，按较窗口起点的变化画——
       “% / bp”：价格类右轴 %、收益率左轴 bp（虚线）；“几倍日波动”：变化 ÷ 平常的日波动（sigma_day），一根纵轴。
       选了哪些记在浏览器里和网址的 ?cmp= 里；颜色跟着变量走（拿掉别的变量不会改它的颜色）；第一次打开（没选过）放“谁动了”的前 3 名。
     所有线用共用时间格。
   - 收益率曲线：/api/macro/curve?days=180（日线）。
   接口返回的图表时间已经加上本地时区偏移（按 UTC 显示即本地墙上时间）。
   只用 textContent / DOM 接口写文字（名称、代码都可能来自配置）。 */
(function () {
  "use strict";

  var root = document.getElementById("macro-root");
  if (!root || root.getAttribute("data-store") !== "1") return;
  var LW = window.LightweightCharts;
  var T = window.tsen || {};
  var L = window.tsen.t;  // 界面文案（英文时查词表）
  var EN = window.tsen.lang === "en";
  var MONTH_FMT = new Intl.DateTimeFormat(EN ? "en-US" : "zh-CN", { month: "short", timeZone: "UTC" });
  var DAY_FMT = new Intl.DateTimeFormat(EN ? "en-US" : "zh-CN", { day: "numeric", timeZone: "UTC" });
  var TZ = root.getAttribute("data-tz") || undefined;
  var QUERY = root.getAttribute("data-query") || "window=24h";
  var WEEKEND = root.getAttribute("data-weekend") === "1";  // “周末”窗口：拖选一段时也按周末的口径排“谁动了”
  var MINUS = "−";

  var getJSON = T.json || function (u, o) {
    return fetch(u, o).then(function (r) {
      if (!r.ok) return r.text().then(function (t) { throw new Error(t || ("HTTP " + r.status)); });
      return r.json();
    });
  };

  var $ = function (id) { return document.getElementById(id); };
  var gridBox = $("tr-grid"), overlayBox = $("tr-compare"), moversBox = $("mv-list"), moversRange = $("mv-range");
  var resetBtn = $("mv-reset"), freshEl = $("mc-fresh"), emptyBox = $("mc-empty"), alertsBox = $("mc-alerts");

  var S = {
    series: null,     // /api/macro/series 的结果
    movers: null,
    curve: null,
    slots: [],        // 所有小图共用的时间格（升序，本地墙上时间的“UTC 秒”）
    sel: null,        // 拖选的时间段 {from, to}（时间格）
    layout: "grid",
    charts: [],       // 小图 {chart, series, box, item, values, times, hover}
    overlay: [],      // 对比图 {chart, box, lines, axis}
    cmp: [],          // 对比图里的变量（key，按加入的顺序）
    cmpSlot: {},      // key → 颜色序号（0–7）：颜色跟着变量走
    cmpTouched: false,  // 读者自己选过（或网址 / 浏览器里有记录）：不再自动放“谁动了”的前几名
    norm: "raw",      // 对比图的纵轴：raw = % / bp，sigma = 几倍日波动
    cmode: "dual",    // 对比方式：dual = 双轴（实际值），multi = 多变量（较起点）
    dual: { left: null, right: null },   // 双轴：左右各一个变量的 key
    inv: { left: false, right: false },  // 双轴：反转纵轴
    dualTouched: false,  // 双轴读者自己选过：不再自动放“谁动了”的前 2 名
    pair: null,       // /api/macro/pair 的结果（双轴下面的相关、领先滞后）
    pairQuery: null,
    pairSeq: 0,
    curveCharts: [],
    seriesSeq: 0,
    active: null,     // 鼠标所在的小图（十字线从它同步到其他图）
    moversSeq: 0
  };

  // ───── 工具 ─────

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
  }

  function errText(err) {
    var m = String((err && err.message) || err || "");
    try { var j = JSON.parse(m); if (j && j.detail) m = String(j.detail); } catch (e) { /* 不是 JSON */ }
    if (/^\s*</.test(m)) m = "";  // 整页 HTML
    return m.slice(0, 160);
  }

  function message(box, title, detail, isErr) {
    box.textContent = "";
    var m = el("div", "chart-msg" + (isErr ? " err" : ""));
    m.appendChild(el("strong", "", title));
    if (detail) m.appendChild(el("div", "", detail));
    box.appendChild(m);
  }

  /** 变化量的文字：bp 取整数，% 两位小数；负号用 “−”。 */
  function fmtChange(v, unit, digits) {
    if (v === null || v === undefined || !isFinite(v)) return "—";
    var bp = unit === "bp";
    var d = digits === undefined ? (bp ? 0 : 2) : digits;
    var r = Number(Number(v).toFixed(d));
    var sign = r > 0 ? "+" : r < 0 ? MINUS : "";
    return sign + Math.abs(r).toFixed(d) + (bp ? "bp" : "%");
  }

  function axisFormatter(unit) {
    return function (v) {
      if (unit === "bp") return fmtChange(v, "bp", Math.abs(v) < 10 ? 1 : 0);
      return fmtChange(v, "%", Math.abs(v) < 10 ? 2 : 1);
    };
  }

  /** 实际值的文字（和总览看板一致）：收益率 4.93%；≥ 1000 不带小数并加千分位；价格类（kind = price）前面加货币符号：
      prefix 是后端按代码给的（持仓：首尔 ₩、东京 ¥……），没给时 $。 */
  function fmtValue(v, kind, digits, prefix) {
    if (v === null || v === undefined || !isFinite(v)) return "—";
    if (kind === "yield") return Number(v).toFixed(digits === undefined ? 2 : digits) + "%";
    var d = digits === undefined ? (Math.abs(v) >= 1000 ? 0 : Math.abs(v) >= 1 ? 2 : 4) : digits;
    var num = Number(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
    return (kind === "price" ? (prefix == null ? "$" : prefix) : "") + num;
  }

  /** 纵轴刻度要几位小数：按这张图的数值范围，刻度大约五格、彼此分得开。 */
  function axisDigits(values, kind) {
    var lo = Infinity, hi = -Infinity;
    values.forEach(function (v) { if (isFinite(v)) { lo = Math.min(lo, v); hi = Math.max(hi, v); } });
    if (!isFinite(lo)) return 2;
    var range = Math.max(hi - lo, Math.abs(hi) * 1e-4, 1e-6);
    var d = Math.ceil(-Math.log10(range / 5));
    return Math.max(kind === "yield" ? 2 : 0, Math.min(4, d));
  }

  /** 较起点的变化（和服务端 macro_data.change 同一口径）：收益率 bp，其他 %。 */
  function changeOf(it, v) {
    var b = it.base;
    if (b === null || b === undefined || !isFinite(v) || !isFinite(b)) return null;
    if (it.kind === "yield") return (v - b) * 100;
    return b > 0 ? (v / b - 1) * 100 : null;
  }

  function ud(v, unit) {
    if (v === null || v === undefined || !isFinite(v)) return "flat";
    var eps = unit === "bp" ? 0.5 : 0.005;
    return v > eps ? "up" : v < -eps ? "down" : "flat";
  }

  function pad(n) { return n < 10 ? "0" + n : String(n); }

  /** 图表时间（本地墙上时间的“UTC 秒”）→ 文字。 */
  function wall(t, withDate) {
    var d = new Date(t * 1000);
    var hm = pad(d.getUTCHours()) + ":" + pad(d.getUTCMinutes());
    return withDate ? pad(d.getUTCMonth() + 1) + "-" + pad(d.getUTCDate()) + " " + hm : hm;
  }

  function sameDay(a, b) { return Math.floor(a / 86400) === Math.floor(b / 86400); }

  /** 图表时间 → 不带时区的 ISO（接口按本地时区理解）。 */
  function naiveIso(t) { return new Date(t * 1000).toISOString().slice(0, 19); }

  /** 真正的 ISO 时间 → 本地时区的文字。 */
  function fmtReal(iso) {
    var d = new Date(iso);
    if (isNaN(d.getTime())) return iso;
    try {
      return new Intl.DateTimeFormat(EN ? "en-US" : "zh-CN", { timeZone: TZ, month: "2-digit", day: "2-digit", hour: "2-digit",
                                                 minute: "2-digit", hour12: false }).format(d);
    } catch (e) {
      return d.toLocaleString();
    }
  }

  function colors() { return T.colors ? T.colors() : {}; }

  function allItems() {
    var out = [];
    if (S.series) S.series.groups.forEach(function (g) { g.items.forEach(function (it) { out.push(it); }); });
    return out;
  }

  /** 第一个 >= t 的下标（times 升序）。 */
  function lowerBound(times, t) {
    var lo = 0, hi = times.length;
    while (lo < hi) { var mid = (lo + hi) >> 1; if (times[mid] < t) lo = mid + 1; else hi = mid; }
    return lo;
  }

  /** t 时刻的点（或之前最近一个点）的时间；t 之前没有点、或最近的点隔了一个空档（那时没在交易）时 undefined。 */
  function pointAt(o, t) {
    if (o.values.hasOwnProperty(t)) return t;
    var i = lowerBound(o.times, t) - 1;
    if (i < 0) return undefined;
    var at = o.times[i];
    return t - at > gapSeconds() ? undefined : at;
  }

  // ───── 时间格：所有图共用，横轴才能对齐 ─────

  function buildSlots(d) {
    var step = Math.max(1, d.step_minutes || 1) * 60;
    var set = {}, first = null;
    allItems().forEach(function (it) {
      it.points.concat(it.fill || [], it.weekend || []).forEach(function (p) { set[p[0]] = 1; if (first === null || p[0] < first) first = p[0]; });
    });
    var phase = first === null ? 0 : ((first % step) + step) % step;
    var t0 = d.start_local - ((((d.start_local - phase) % step) + step) % step);
    for (var t = t0; t <= d.end_local; t += step) set[t] = 1;
    return Object.keys(set).map(Number).sort(function (a, b) { return a - b; });
  }

  // ───── 图表选项 ─────

  function chartOptions(c, unit, small) {
    return {
      autoSize: true,
      layout: { background: { type: "solid", color: c.panel || "transparent" }, textColor: c.muted,
                fontSize: small ? 10 : 12, fontFamily: getComputedStyle(document.body).fontFamily,
                attributionLogo: !small },
      grid: { vertLines: { visible: !small, color: c.border }, horzLines: { color: c.border } },
      rightPriceScale: { borderVisible: false, scaleMargins: { top: 0.12, bottom: 0.1 } },
      timeScale: { borderColor: c.border, timeVisible: true, secondsVisible: false, fixLeftEdge: true, fixRightEdge: true,
                   lockVisibleTimeRangeOnResize: true },
      crosshair: { mode: LW.CrosshairMode ? LW.CrosshairMode.Normal : 0 },
      // 小图的横轴固定在整个窗口（各图对齐）；拖动留给“拖一段看谁动了”，滚轮留给页面滚动
      handleScroll: false,
      handleScale: false,
      localization: { priceFormatter: axisFormatter(unit) }
    };
  }

  /** 纵轴范围总是包含 ref（窗口起点：叠加视图里是 0，小图里是起点的实际值），起点那条虚线才看得见。 */
  function including(ref) {
    return function (orig) {
      var r = orig();
      if (r && r.priceRange && ref !== null && ref !== undefined && isFinite(ref)) {
        r.priceRange.minValue = Math.min(r.priceRange.minValue, ref);
        r.priceRange.maxValue = Math.max(r.priceRange.maxValue, ref);
      }
      return r;
    };
  }
  var withZero = including(0);

  var CLEAR = "rgba(0,0,0,0)";

  /** 相邻两个点隔多久算“没有交易”、断开不连线：3 个步长，至少 20 分钟（偶尔缺一两分钟的不算）。 */
  function gapSeconds() {
    var step = ((S.series && S.series.step_minutes) || 1) * 60;
    return Math.max(3 * step, 20 * 60);
  }

  // ───── ECharts 公共（趋势小图、对比图） ─────

  var EC = window.echarts;
  var BREAK_MAX_TOTAL = 12;  // 所有断轴的缝合起来最多占横轴的百分之几（一个月的窗口有二三十道缝）

  function ms(t) { return t * 1000; }

  /** 颜色加透明度：#rgb / #rrggbb / rgb(…) → rgba(…)；认不出的原样返回。 */
  function alpha(color, a) {
    var s = String(color || "").trim(), m;
    if ((m = /^#([0-9a-f]{3})$/i.exec(s))) s = "#" + m[1].split("").map(function (h) { return h + h; }).join("");
    if ((m = /^#([0-9a-f]{6})$/i.exec(s))) {
      var n = parseInt(m[1], 16);
      return "rgba(" + ((n >> 16) & 255) + "," + ((n >> 8) & 255) + "," + (n & 255) + "," + a + ")";
    }
    if ((m = /^rgba?\(([^)]+)\)$/i.exec(s))) return "rgba(" + m[1].split(",").slice(0, 3).join(",") + "," + a + ")";
    return s;
  }

  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (ch) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch];
    });
  }

  /** 断轴：相邻两个点隔得比 gapSeconds() 还久（都没交易：夜里、周末、午休）就压成一条窄缝（ECharts 6 的 xAxis.breaks）。
      缝的宽度按道数分：合起来不超过横轴的 BREAK_MAX_TOTAL%，一道最宽 0.8%。 */
  function breaksOf(times) {
    var gap = gapSeconds(), out = [];
    for (var i = 1; i < times.length; i++) {
      if (times[i] - times[i - 1] > gap) out.push({ start: ms(times[i - 1]), end: ms(times[i]) });
    }
    var w = Math.min(0.8, BREAK_MAX_TOTAL / Math.max(1, out.length));
    out.forEach(function (b) { b.gap = w.toFixed(2) + "%"; });
    return out;
  }

  /** 日期标签：1 号写“11月”，其余“6日”（和原来的图一致）。v = 毫秒（本地墙上时间按 UTC 记）。 */
  function dayLabel(v) {
    var d = new Date(v);
    return d.getUTCDate() === 1 ? MONTH_FMT.format(d) : DAY_FMT.format(d);  // 中文“11月”“6日”，英文“Nov”“6”
  }

  function hhmm(v) { var d = new Date(v); return pad(d.getUTCHours()) + ":" + pad(d.getUTCMinutes()); }

  /** 横轴标签放在哪：自己挑（ECharts 在断轴的横轴上自动挑的刻度太稀，小图上常常只剩一个）。
      窗口超过 36 小时（压掉断轴的空档以后算：周日晚看“24 小时”跨了周末，按交易时间仍是短窗口）：每天第一个点标日期；
      短窗口：每天第一个点标日期，其余每隔 step 小时的第一个点标时刻。返回 {values: [毫秒], days: {毫秒: 1}}（days = 标日期的那些）。 */
  function labelTicks(times, small) {
    var out = [], days = {}, prevDay = null, prevBucket = null;
    if (!times.length) return { values: out, days: days };
    // cum：压掉断轴空档以后的横向位置（秒）。断轴两边的标签在图上挨着，按它判断挤不挤
    var gap = gapSeconds(), cum = [0];
    for (var k = 1; k < times.length; k++) cum.push(cum[k - 1] + (times[k] - times[k - 1] <= gap ? times[k] - times[k - 1] : 0));
    var span = cum[cum.length - 1], long = span > 36 * 3600;
    var step = (small ? 4 : 3) * 3600, at = [];  // at：已放的标签在 times 里的下标
    times.forEach(function (t, i) {
      var day = Math.floor(t / 86400), bucket = Math.floor(t / step);
      var date = prevDay !== null && day !== prevDay, tick = !date && !long && i > 0 && bucket !== prevBucket;
      prevDay = day;
      prevBucket = bucket;
      if (!date && !tick) return;
      if (cum[i] < span * 0.03) return;  // 离左边太近：居中的标签会出图（只剩“4日”）
      if (date) {  // 日期优先：紧挨在前面的时刻标签让掉（断轴后的“20日”不被它挤掉）
        while (at.length && !days[ms(times[at[at.length - 1]])] && cum[i] - cum[at[at.length - 1]] < step / 2) { out.pop(); at.pop(); }
        days[ms(t)] = 1;
      } else if (at.length && cum[i] - cum[at[at.length - 1]] < step / 2) return;
      out.push(ms(t));
      at.push(i);
    });
    return { values: out, days: days };
  }

  function baseOption() {
    return { useUTC: true, animation: false, backgroundColor: "transparent",
             textStyle: { fontFamily: getComputedStyle(document.body).fontFamily } };
  }

  function timeAxis(c, times, small) {
    var ticks = labelTicks(times, small);
    return {
      type: "time", min: ms(times[0]), max: ms(times[times.length - 1]),
      breaks: breaksOf(times),
      breakArea: { expandOnClick: false, zigzagAmplitude: 0, zigzagZ: 200,
                   itemStyle: { color: alpha(c.muted, 0.08), borderColor: "none", opacity: 1 } },
      axisLine: { lineStyle: { color: c.border } }, axisTick: { show: false }, splitLine: { show: false },
      axisLabel: { color: c.muted, fontSize: small ? 10 : 11, hideOverlap: true, customValues: ticks.values,
                   formatter: function (v) { return ticks.days[v] ? dayLabel(v) : hhmm(v); } },
      axisPointer: { label: { show: !small, backgroundColor: c.muted,
                              formatter: function (p) { return wall(Math.round(p.value / 1000), true); } } }
    };
  }

  /** 纵轴。o = {position, color, inverse, fmt, min, max, small, split, show} */
  function valueAxis(c, o) {
    return {
      type: "value", position: o.position || "right", inverse: !!o.inverse, scale: true, show: o.show !== false,
      min: o.min, max: o.max,
      axisLine: { show: false }, axisTick: { show: false },
      splitLine: { show: o.split !== false, lineStyle: { color: c.border } },
      axisLabel: { color: o.color || c.muted, fontSize: o.small ? 10 : 11, formatter: o.fmt,
                   showMinLabel: false, showMaxLabel: false },
      axisPointer: { label: { backgroundColor: o.color || c.muted, formatter: function (p) { return o.fmt(p.value); } } }
    };
  }

  /** 纵轴范围：数据的最低 / 最高，再把 extra（窗口起点、0）包进来，上下各留 8%。 */
  function bounds(vals, extra) {
    var lo = Infinity, hi = -Infinity;
    vals.concat(extra || []).forEach(function (v) {
      if (v !== null && v !== undefined && isFinite(v)) { lo = Math.min(lo, v); hi = Math.max(hi, v); }
    });
    if (!isFinite(lo)) return {};
    var pad8 = (hi - lo) * 0.08 || Math.abs(hi) * 0.002 || 1;
    return { min: lo - pad8, max: hi + pad8 };
  }

  /** 一条线的点 [[毫秒, 值]]。slots = 这张图的时间格（升序）：这条线没点、别的线有点的格子算“留空”，
      两点之间有留空的格子且隔得比 gapSeconds() 久就插一个 null 断开（它没交易、别的在交易）；
      大家都没交易的段交给断轴，线直接接上。 */
  function lineData(values, slots) {
    var gap = gapSeconds(), out = [], last = null, hole = false;
    slots.forEach(function (t) {
      if (!values.hasOwnProperty(t)) { hole = true; return; }
      if (last !== null && hole && t - last > gap) out.push([ms(last + 1), null]);
      out.push([ms(t), values[t]]);
      last = t;
      hole = false;
    });
    return out;
  }

  /** 拖选的时段画在这条空的线上（markArea，跟着缩放走）。 */
  function selSeries(c) {
    return { id: "sel", type: "line", data: [], silent: true, symbol: "none", tooltip: { show: false },
             markArea: { silent: true, itemStyle: { color: alpha(c.accent, 0.12) }, data: [] } };
  }

  function ecMake(o) {
    o.chart = EC.init(o.box, null, { renderer: "canvas" });
    if (window.ResizeObserver) {
      o.ro = new ResizeObserver(function () { try { o.chart.resize(); } catch (e) { /* 已经销毁 */ } });
      o.ro.observe(o.box);
    }
    return o.chart;
  }

  /** t 时刻这条线的值（t 那一格，或之前最近的一格；隔了一个空档就算没交易）。 */
  function valueAt(values, times, t) {
    if (values.hasOwnProperty(t)) return values[t];
    var i = lowerBound(times, t) - 1;
    if (i < 0 || t - times[i] > gapSeconds()) return null;
    return values[times[i]];
  }

  /** t 时刻这条线读到的点是不是周末合约折算的（valueAt 同一规则找点）：提示框里标“合约折算”。 */
  function weekendAt(l, t) {
    if (!l.implied) return "";
    var at = l.values.hasOwnProperty(t) ? t : l.times[lowerBound(l.times, t) - 1];
    return at !== undefined && l.implied[at] === "w" && valueAt(l.values, l.times, t) !== null ? L("（合约折算）") : "";
  }

  /** 对比图的提示框：时间 + 每条线的读数（readout(l, t) 给文字）。 */
  function cmpTooltip(c, o, readout) {
    return {
      trigger: "axis", confine: true, backgroundColor: c.panel, borderColor: c.border,
      textStyle: { color: c.text, fontSize: 12 }, axisPointer: { type: "cross", crossStyle: { color: c.muted } },
      formatter: function (params) {
        var p = Array.isArray(params) ? params[0] : params;
        if (!p) return "";
        var t = Math.round(p.axisValue / 1000);
        var rows = o.lines.filter(function (l) { return l.val !== null; }).map(function (l) {
          return '<div><span style="display:inline-block;width:10px;height:2px;margin-right:6px;vertical-align:middle;background:' +
                 l.color + '"></span>' + esc(l.label) + "\u3000<b>" + esc(readout(l, t)) + "</b></div>";
        });
        return '<div style="color:' + c.muted + ';margin-bottom:2px">' + esc(wall(t, true)) + "</div>" + rows.join("");
      }
    };
  }

  /** 对比图底下的缩放滑块（看局部）；图上拖一段仍是“只算这一段”。 */
  function zoomSlider(c, mode) {
    return [{ type: "slider", xAxisIndex: 0, filterMode: mode || "none", height: 16, bottom: 6, showDetail: false,
              borderColor: c.border, backgroundColor: "transparent", fillerColor: alpha(c.accent, 0.12),
              handleStyle: { color: c.panel, borderColor: c.muted }, moveHandleStyle: { color: alpha(c.muted, 0.3) },
              dataBackground: { lineStyle: { color: c.muted, opacity: 0.5 }, areaStyle: { color: alpha(c.muted, 0.08) } },
              selectedDataBackground: { lineStyle: { color: c.accent }, areaStyle: { color: alpha(c.accent, 0.12) } },
              textStyle: { color: c.muted } }];
  }

  /** 对比图的时间格：只取图上这几个变量的点（并集）。共用时间格里有比特币这种周末也交易的，一个月的窗口画两只股票时
      每个周末都留一大段空白（2026-11-07 用户反馈）；只取自己的点，都没交易的周末、夜里在横轴上直接省掉（图表库按点的顺序排）。 */
  function cmpSlots(items) {
    var set = {};
    items.forEach(function (it) {
      (it.points || []).concat(it.fill || [], it.weekend || []).forEach(function (p) { set[p[0]] = 1; });
    });
    return Object.keys(set).map(Number).sort(function (a, b) { return a - b; });
  }

  /** 变量的点 {t: v}、升序时间；fill（期货折算）、weekend（周末合约折算）的点也并进来，implied 记下哪些时间是折算的
      （"f" = 期货折算，"w" = 合约折算）。 */
  function pointsOf(it) {
    var values = {}, times = [], implied = {};
    it.points.forEach(function (p) { values[p[0]] = p[1]; });
    (it.fill || []).forEach(function (p) { if (!values.hasOwnProperty(p[0])) { values[p[0]] = p[1]; implied[p[0]] = "f"; } });
    (it.weekend || []).forEach(function (p) { if (!values.hasOwnProperty(p[0])) { values[p[0]] = p[1]; implied[p[0]] = "w"; } });
    Object.keys(values).forEach(function (k) { times.push(Number(k)); });
    times.sort(function (a, b) { return a - b; });
    return { values: values, times: times, implied: implied };
  }

  /** 释放图表：ECharts 的实例是 dispose()，Lightweight Charts（收益率曲线）是 remove()——只调 dispose 时曲线图从不释放。 */
  function destroy(list) {
    list.forEach(function (o) {
      try { if (o.ro) o.ro.disconnect(); } catch (e) { /* 已经断开 */ }
      try {
        if (typeof o.chart.dispose === "function") o.chart.dispose();
        else if (typeof o.chart.remove === "function") o.chart.remove();
      } catch (e) { /* 已经销毁 */ }
    });
    list.length = 0;
  }

  // ───── 趋势小图 ─────

  function renderSeries() {
    destroy(S.charts);
    destroy(S.overlay);
    S.active = null;
    var d = S.series;
    if (!d) return;
    var items = allItems();
    var any = items.some(function (it) { return (it.points && it.points.length) || (it.weekend && it.weekend.length); });
    if (emptyBox) emptyBox.classList.toggle("hidden", any);
    S.slots = buildSlots(d);
    var stepEl = $("tr-step");
    if (stepEl) stepEl.textContent = (d.name || "") + " · " + L("每 {n} 分钟一个点", { n: d.step_minutes });
    renderAlerts(d.alerts || []);
    if (S.layout === "compare") renderCompare(); else renderGrid();
  }

  function renderGrid() {
    var d = S.series, c = colors();
    gridBox.textContent = "";
    d.groups.forEach(function (g) {
      var sec = el("section", "tr-group");
      sec.appendChild(el("h3", "tr-group-h", g.name));
      var grid = el("div", "tr-grid");
      sec.appendChild(grid);
      gridBox.appendChild(sec);
      g.items.forEach(function (it) { grid.appendChild(card(it, c)); });
    });
    paintBands();
  }

  /** “周末合约 +x% · 实际跳空 +y%”（都较休市前最后一价）。n = {pct, reopen_pct, contract}；没有重开的只写前半句。 */
  function weekendLine(pct, reopenPct, contract) {
    var row = el("div", "tr-wknote");
    row.appendChild(el("span", "", L("周末合约")));
    row.appendChild(el("span", "num " + ud(pct, "%"), fmtChange(pct, "%")));
    if (reopenPct !== null && reopenPct !== undefined) {
      row.appendChild(el("span", "muted", "·"));
      row.appendChild(el("span", "", L("实际跳空")));
      row.appendChild(el("span", "num " + ud(reopenPct, "%"), fmtChange(reopenPct, "%")));
    }
    row.title = L("都较休市前最后一价：周末合约是 {p} 在 Hyperliquid 上的涨跌（合约自己撮合的价，不是成交价），实际跳空是重开后第一笔真实成交",
                  { p: contract || "" });
    return row;
  }

  function card(it, c) {
    var box = el("div", "tr-card");
    box.setAttribute("data-key", it.key);
    var ws = it.weekend_status;  // 周末窗口里：contract / missing / none / crypto / reopened（没有周末来源、已经重开）；别的窗口为 null
    if (ws === "none" || ws === "missing") box.classList.add("tr-closed");
    var head = el("div", "tr-head");
    var name = el("span", "tr-name", it.name);
    name.title = it.name;
    head.appendChild(name);
    if (it.futures) {
      var tag = el("span", "tag", it.sub_tag || L("期货"));
      tag.title = it.sub_tag === "ETF"
        ? L("窗口不全在美股盘中：换成盘前盘后也交易的 {s}（美东 04:00–20:00），数值是 ETF 的价格", { s: it.symbol })
        : L("窗口不全在美股盘中：股指换成 24 小时交易的期货");
      head.appendChild(tag);
    }
    if (ws === "none" || ws === "missing") {
      var wt = el("span", "tag tag-closed", ws === "none" ? L("周末无交易") : L("周末合约没有数据"));
      wt.title = ws === "none" ? L("没有周末交易的替代合约：只显示休市前的值，不编线")
                               : L("有周末合约（{p}），但这段休市库里没有可用的数据（没采到，或休市前那一刻合约没有成交）", { p: it.weekend_proxy });
      head.appendChild(wt);
    } else if (ws === "contract") {
      var wc = el("span", "tag tag-wk", L("合约折算"));
      wc.title = L("休市里那段是 {p} 合约折算的：休市前最后一价 × 合约从那以后的涨跌。合约是 Hyperliquid 上自己撮合的价，不是标的本身的成交，只当周末的风向看",
                   { p: it.weekend_proxy });
      head.appendChild(wc);
    } else if (ws === "reopened") {
      var wr = el("span", "tag", L("已重开"));
      wr.title = L("没有周末交易的替代合约；休市期间是空的，重开以后是真实成交");
      head.appendChild(wr);
    }
    var vals = el("span", "tr-vals");
    var cur = el("span", "tr-val", fmtValue(it.value, it.kind, undefined, it.prefix));
    cur.title = it.value_weekend ? L("最新值是按 {p} 周末合约折算的，不是成交价", { p: it.weekend_proxy })
      : it.value_implied ? L("最新值是按 {p} 期货折算的", { p: it.proxy }) : L("窗口里最后一个值");
    if (it.value_weekend) cur.classList.add("tr-val-wk");
    vals.appendChild(cur);
    var chg = el("span", "tr-chg " + ud(it.change, it.unit), fmtChange(it.change, it.unit));
    chg.title = (ws ? L("较休市前最后一价（{v}）", { v: fmtValue(it.base, it.kind, undefined, it.prefix) })
                    : L("较窗口起点（{v}）", { v: fmtValue(it.base, it.kind, undefined, it.prefix) })) +
                (it.proxy ? L("；起点或终点落在收益率没有数据的时段，含 {p} 期货折算", { p: it.proxy }) : "") +
                (it.value_weekend ? L("；合约折算，仅供参考") : "");
    vals.appendChild(chg);
    head.appendChild(vals);
    box.appendChild(head);
    var sub = el("div", "tr-sub");
    sub.appendChild(el("span", "mono", it.symbol));
    var cb = el("button", "tr-cmp");
    cb.type = "button";
    cb.setAttribute("data-cmp-key", it.key);
    cmpButtonState(cb, it.key);
    cb.addEventListener("click", function () { pickCmp(it.key); });
    sub.appendChild(cb);
    var hover = el("span", "tr-hover", "");
    sub.appendChild(hover);
    box.appendChild(sub);

    // 周末窗口：周末涨跌（合约折算）和重开后的实际跳空；24 小时 / 5 天跨过已经重开的休市：同一行（weekend_note）
    if (ws === "contract" && it.weekend_pct !== null && it.weekend_pct !== undefined) {
      box.appendChild(weekendLine(it.weekend_pct, it.reopen_pct, it.weekend_proxy));
    } else if (it.weekend_note) {
      box.appendChild(weekendLine(it.weekend_note.pct, it.weekend_note.reopen_pct, it.weekend_note.contract));
    }
    if (!hasData(it)) {
      box.appendChild(el("div", "tr-nodata", L("这段时间没有数据")));
      return box;
    }
    var chartBox = el("div", "tr-chart");
    box.appendChild(chartBox);
    if (!EC) { message(chartBox, L("图表库没有加载"), L("刷新页面再试"), true); return box; }

    var pv = pointsOf(it), real = {};
    it.points.forEach(function (p) { real[p[0]] = p[1]; });
    var o = { box: chartBox, item: it, values: pv.values, times: pv.times, implied: pv.implied, hover: hover, axis: pv.times };
    var dir = ud(it.change, it.unit), lineColor = c[dir === "flat" ? "muted" : dir] || c.accent;
    var all = pv.times.map(function (t) { return pv.values[t]; });
    var digits = axisDigits(all.concat(it.base !== null && it.base !== undefined ? [it.base] : []), it.kind);
    var axisKind = it.kind === "price" ? "level" : it.kind;  // 纵轴不带 $（窄），收益率带 %
    var fmt = function (v) { return fmtValue(v, axisKind, digits); };
    var b = bounds(all, [it.base]);
    var series = [{
      type: "line", data: lineData(real, pv.times), showSymbol: false, symbol: "circle", symbolSize: 5,
      lineStyle: { width: 1.6, color: lineColor }, itemStyle: { color: lineColor }, emphasis: { disabled: true },
      areaStyle: { origin: "start", color: new EC.graphic.LinearGradient(0, 0, 0, 1, [
        { offset: 0, color: alpha(lineColor, 0.28) }, { offset: 1, color: alpha(lineColor, 0.02) }]) },
      markLine: it.base !== null && it.base !== undefined ? {  // 窗口起点
        silent: true, symbol: ["none", "none"], label: { show: false },
        lineStyle: { type: "dashed", color: c.muted, width: 1 }, data: [{ yAxis: it.base }] } : undefined
    }];
    if (it.fill && it.fill.length) {  // 收益率没有数据的时段按期货折算：同色虚线
      var fv = {};
      it.fill.forEach(function (p) { fv[p[0]] = p[1]; });
      series.push({ type: "line", data: lineData(fv, pv.times), showSymbol: false, silent: true, emphasis: { disabled: true },
                    lineStyle: { width: 1, type: "dashed", color: lineColor }, itemStyle: { color: lineColor } });
      var note = el("div", "tr-proxy", L("虚线：收益率没有数据的时段，按 {p} 期货折算", { p: it.proxy }) +
                    (it.beta_bp !== null && it.beta_bp !== undefined ? L("（期货涨 1% ≈ {x}）", { x: fmtChange(it.beta_bp, "bp", 1) }) : ""));
      box.appendChild(note);
    }
    if (it.weekend && it.weekend.length) {  // 休市里按周末合约折算：同色点线（和收益率的期货虚线分开）
      var wv = {};
      it.weekend.forEach(function (p) { wv[p[0]] = p[1]; });
      series.push(weekendSeries(lineData(wv, pv.times), lineColor, 0));
      box.appendChild(el("div", "tr-proxy", L("点线：合约折算（{p}，休市前最后一价 × 合约的涨跌），不是成交价", { p: it.weekend_proxy })));
    }
    series.push(selSeries(c));
    ecMake(o);
    var opt = baseOption();
    opt.grid = { left: 4, right: 4, top: 8, bottom: 2, containLabel: true };
    opt.tooltip = { trigger: "axis", showContent: false, axisPointer: { type: "line", lineStyle: { color: c.muted, width: 1 } } };
    opt.xAxis = timeAxis(c, pv.times, true);
    opt.yAxis = valueAxis(c, { position: "right", fmt: fmt, min: b.min, max: b.max, small: true });
    opt.series = series;
    o.chart.setOption(opt);
    // 宏观页的图（趋势小图、对比图）都不画异动箭头（2026-11-07 用户要求：箭头盖住走势，图上哪里异动一目了然）；
    // 异动列在右侧“窗口里的异动”里
    wireCrosshair(o);
    wireSelect(o);
    S.charts.push(o);
    return box;
  }

  /** 周末合约折算的那段：点线（收益率夜里的期货折算是虚线），不响应鼠标。 */
  function weekendSeries(data, color, yi) {
    return { type: "line", yAxisIndex: yi, data: data, showSymbol: false, silent: true, emphasis: { disabled: true },
             lineStyle: { width: 1.6, type: "dotted", color: color }, itemStyle: { color: color } };
  }

  /** 十字线读数：时间、实际值、较起点的变化。t 落在这个变量没交易的时段：写“没有交易”。 */
  function showHover(o, t) {
    if (!o.hover) return;
    if (t === null || t === undefined) { o.hover.textContent = ""; return; }
    var at = pointAt(o, t);
    // 窗口跨过一天（24 小时、5 天、1 个月）时带上月-日：只写时分的话每天都是同样的“10:35”，看不出是哪一天
    var d = S.series, withDate = !!d && !sameDay(d.start_local, d.end_local);
    if (at === undefined) { o.hover.textContent = wall(t, withDate) + " " + L("没有交易"); return; }
    var v = o.values[at];
    o.hover.textContent = wall(at, withDate) + " " + fmtValue(v, o.item.kind, undefined, o.item.prefix) + " " + fmtChange(changeOf(o.item, v), o.item.unit) +
                          (o.implied && o.implied[at] === "w" ? L("（合约折算）") : o.implied && o.implied[at] ? L("（期货折算）") : "");
  }

  /** 十字线联动：按时间同步，不用 echarts.connect（它传的是“第几个点”，各图点数不同、横轴范围不同，审查发现点少的图收不到、
      越过别的图最后一个点时读数停在旧值、没交易的图被吸到最近的点上、“没有交易”永远出不来）。
      鼠标所在的图把横坐标换成时间（不吸附），每张图自己算读数（showHover：没交易就写“没有交易”），能落在点上的图画十字线。 */
  var hoverFrame = null, hoverReq = null;
  function syncHover(src, t) {
    hoverReq = { src: src, t: t };
    if (hoverFrame !== null) return;
    hoverFrame = requestAnimationFrame(function () {
      hoverFrame = null;
      var q = hoverReq;
      S.charts.forEach(function (x) {
        showHover(x, q.t);
        if (x === q.src) return;
        var at = q.t === null ? undefined : pointAt(x, q.t);
        try {
          if (at === undefined) { x.chart.dispatchAction({ type: "hideTip" }); return; }
          var px = x.chart.convertToPixel({ xAxisIndex: 0 }, ms(at));
          if (px === null || px === undefined || !isFinite(px)) { x.chart.dispatchAction({ type: "hideTip" }); return; }
          x.chart.dispatchAction({ type: "showTip", x: px, y: (x.box.clientHeight || 120) / 2 });
        } catch (err) { /* 已经销毁 */ }
      });
    });
  }

  function wireCrosshair(o) {
    var zr = o.chart.getZr();
    zr.on("mousemove", function (e) {
      if (!o.chart.containPixel({ gridIndex: 0 }, [e.offsetX, e.offsetY])) { syncHover(o, null); return; }
      var v = o.chart.convertFromPixel({ xAxisIndex: 0 }, e.offsetX);
      syncHover(o, v !== null && v !== undefined && isFinite(v) ? Math.round(v / 1000) : null);
    });
    zr.on("globalout", function () { syncHover(o, null); });
  }

  // ───── 拖选一段：只算这一段谁动了 ─────

  /** 离 t 最近的一格（这张图自己的时间格 o.axis）。 */
  function nearestSlot(axis, t) {
    if (!axis.length) return null;
    var i = lowerBound(axis, t);
    if (i <= 0) return axis[0];
    if (i >= axis.length) return axis[axis.length - 1];
    return t - axis[i - 1] <= axis[i] - t ? axis[i - 1] : axis[i];
  }

  /** 选区在这张图横轴上的下标 [i1, i2]：起点取 >= from 的第一个点，终点取 <= to 的最后一个点。
      这张图在选区里一个点都没有（选区落在它没交易的时段）时 null，不画选区。 */
  function bandIndex(o, from, to) {
    var axis = o.axis || S.slots;
    if (!axis.length) return null;
    var i1 = lowerBound(axis, from), i2 = lowerBound(axis, to + 1) - 1;
    if (i1 > i2) return null;
    return [i1, i2];
  }

  /** 画（或清掉）一张图上的选区：from / to 是时间（秒），null = 清掉。 */
  function selArea(o, from, to) {
    var data = from === null || from === undefined ? [] : [[{ xAxis: ms(from) }, { xAxis: ms(to) }]];
    try { o.chart.setOption({ series: [{ id: "sel", markArea: { data: data } }] }); } catch (e) { /* 已经销毁 */ }
  }

  function paintBands() {
    S.charts.concat(S.overlay).forEach(function (o) {
      var ix = S.sel ? bandIndex(o, S.sel.from, S.sel.to) : null;
      if (!ix) { selArea(o, null); return; }
      selArea(o, o.axis[ix[0]], o.axis[ix[1]]);
    });
  }

  /** 在图上按住鼠标拖一段：只算这一段谁动了（相关也是）。坐标换成时间用 ECharts 的 convertFromPixel（断轴、缩放都算进去）。 */
  function wireSelect(o) {
    var start = null;
    function rel(e) {
      var r = o.box.getBoundingClientRect();
      return [e.clientX - r.left, e.clientY - r.top];
    }
    function tAt(x) {
      var v = o.chart.convertFromPixel({ xAxisIndex: 0 }, x);
      return v === null || v === undefined || !isFinite(v) ? null : nearestSlot(o.axis, v / 1000);
    }
    function move(e) {
      if (!start) return;
      var x = rel(e)[0];
      if (Math.abs(x - start.x) < 4) return;
      var t2 = tAt(x);
      if (start.t !== null && t2 !== null) selArea(o, Math.min(start.t, t2), Math.max(start.t, t2));
    }
    function up(e) {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      if (!start) return;
      var s = start, x = rel(e)[0];
      start = null;
      if (Math.abs(x - s.x) < 4) { paintBands(); return; }  // 单击：不做什么（拖动才是选时段）
      var t2 = tAt(x);
      if (s.t === null || t2 === null || t2 === s.t) { paintBands(); return; }
      select(Math.min(s.t, t2), Math.max(s.t, t2));
    }
    o.box.addEventListener("pointerdown", function (e) {
      if (e.button !== 0 || e.pointerType === "touch") return;  // 触屏上拖动留给页面滚动
      var p = rel(e);
      if (!o.chart.containPixel({ gridIndex: 0 }, p)) return;  // 缩放滑块、坐标轴上按下不算
      start = { x: p[0], t: tAt(p[0]) };
      window.addEventListener("pointermove", move);
      window.addEventListener("pointerup", up);
    });
  }

  function select(from, to) {
    S.sel = { from: from, to: to };
    paintBands();
    loadMovers();
  }

  if (resetBtn) resetBtn.addEventListener("click", function () { S.sel = null; paintBands(); loadMovers(); });

  // ───── 对比视图 ─────

  var MAX_CMP = 8;

  function itemByKey(key) {
    var hit = null;
    allItems().forEach(function (it) { if (it.key === key) hit = it; });
    return hit;
  }

  function hasData(it) { return !!((it.points && it.points.length) || (it.fill && it.fill.length) || (it.weekend && it.weekend.length)); }

  function cmpColor(c, key) {
    var pal = (c.series && c.series.length) ? c.series : [c.accent, c.amber, c.purple, c.teal];
    var slot = S.cmpSlot.hasOwnProperty(key) ? S.cmpSlot[key] : 0;
    return pal[slot % pal.length] || c.accent;
  }

  /** 换一组对比变量：去重、最多 MAX_CMP 个；还在的保留原来的颜色，新加的取最小的空闲颜色。 */
  function setCmp(keys) {
    var seen = {}, out = [];
    keys.forEach(function (k) { if (k && !seen[k] && out.length < MAX_CMP) { seen[k] = 1; out.push(k); } });
    var slots = {}, used = {};
    out.forEach(function (k) { if (S.cmpSlot.hasOwnProperty(k)) { slots[k] = S.cmpSlot[k]; used[S.cmpSlot[k]] = 1; } });
    out.forEach(function (k) {
      if (slots.hasOwnProperty(k)) return;
      var n = 0;
      while (used[n]) n++;
      slots[k] = n;
      used[n] = 1;
    });
    S.cmp = out;
    S.cmpSlot = slots;
  }

  function saveCmp() {
    if (T.store) {
      T.store.set("tsen.macro.cmp", S.cmp.length ? S.cmp.join(",") : "");
      T.store.set("tsen.macro.cmpslots", S.cmp.length ? JSON.stringify(S.cmpSlot) : null);
      T.store.set("tsen.macro.norm", S.norm === "sigma" ? "sigma" : null);
      T.store.set("tsen.macro.cmode", S.cmode === "multi" ? "multi" : null);
      T.store.set("tsen.macro.dual", dualParam());
      T.store.set("tsen.macro.inv", invParam() || null);
    }
    try {
      var params = new URLSearchParams(window.location.search);
      if (S.cmp.length) params.set("cmp", S.cmp.join(",")); else params.delete("cmp");
      if (S.norm === "sigma") params.set("norm", "sigma"); else params.delete("norm");
      if (S.cmode === "multi") params.set("cmode", "multi"); else params.delete("cmode");
      // 双轴清空过是 ""：也要写成 ?dual=（不写的话网址里只剩 ?cmp=，刷新后 loadCmp 按老链接打开成多变量）
      var dp = dualParam();
      if (dp !== null) params.set("dual", dp); else params.delete("dual");
      if (invParam()) params.set("inv", invParam()); else params.delete("inv");
      var qs = params.toString();
      window.history.replaceState(null, "", window.location.pathname + (qs ? "?" + qs : "") + window.location.hash);
    } catch (e) { /* 老浏览器：不改网址 */ }
  }

  /** 网址 / 浏览器里记的双轴：“左,右”（空的一边留空）；都空：读者清空过（""），从没选过：null。 */
  function dualParam() {
    if (!S.dual.left && !S.dual.right) return S.dualTouched ? "" : null;
    return (S.dual.left || "") + "," + (S.dual.right || "");
  }

  function invParam() { return (S.inv.left ? "l" : "") + (S.inv.right ? "r" : ""); }

  function loadCmp() {
    var params = new URLSearchParams(window.location.search);
    // 方式：网址写了 cmode 就用它；网址里只写了双轴（?dual=）或只写了多变量（?cmp=，老链接）的，按链接本身；都没有才看浏览器记的
    var cm = params.get("cmode") ||
      (params.get("dual") !== null ? "dual" : params.get("cmp") !== null ? "multi" : (T.store ? T.store.get("tsen.macro.cmode") : null));
    S.cmode = cm === "multi" ? "multi" : "dual";
    var dual = params.get("dual");
    if (dual === null && T.store) dual = T.store.get("tsen.macro.dual");
    if (dual !== null && dual !== undefined) {
      S.dualTouched = true;
      var lr = String(dual).split(",");
      S.dual.left = (lr[0] || "").trim() || null;
      S.dual.right = (lr[1] || "").trim() || null;
      if (S.dual.right === S.dual.left) S.dual.right = null;
    }
    // 反转跟着变量走：网址里写了变量（?dual=）就只看网址里的 inv（没写 = 不反转），不拿浏览器里记的套到别的变量上
    var inv = params.get("inv");
    if (inv === null && params.get("dual") === null && T.store) inv = T.store.get("tsen.macro.inv");
    inv = String(inv || "");
    S.inv.left = inv.indexOf("l") >= 0;
    S.inv.right = inv.indexOf("r") >= 0;
    var raw = params.get("cmp");
    if (raw === null && T.store) raw = T.store.get("tsen.macro.cmp");
    if (raw !== null && raw !== undefined) {
      S.cmpTouched = true;
      // 上次的颜色序号：同一个变量刷新后还是同一个颜色（setCmp 保留已有的序号）
      try {
        var slots = JSON.parse((T.store && T.store.get("tsen.macro.cmpslots")) || "{}") || {};
        Object.keys(slots).forEach(function (k) {
          var n = Number(slots[k]);
          if (isFinite(n) && n >= 0 && n < MAX_CMP) S.cmpSlot[k] = n;
        });
      } catch (e) { /* 坏的记录：按顺序重新分配 */ }
      setCmp(String(raw).split(",").map(function (k) { return k.trim(); }).filter(Boolean));
    }
    var n = params.get("norm") || (T.store ? T.store.get("tsen.macro.norm") : null);
    S.norm = n === "sigma" ? "sigma" : "raw";
  }

  function cmpButtonState(btn, key) {
    var side = S.cmode === "dual" ? dualSide(key) : null;
    var on = S.cmode === "dual" ? !!side : S.cmp.indexOf(key) >= 0;
    btn.textContent = side ? "✓ " + SIDE_NAME[side] : on ? L("✓ 对比") : L("＋对比");
    btn.classList.toggle("on", on);
    btn.title = S.cmode === "dual"
      ? (side ? L("已在对比图的{s}，点一下拿掉", { s: SIDE_NAME[side] }) : L("放进双轴对比图（先左轴、再右轴；两边都有时换掉右轴）"))
      : (on ? L("已在对比图里，点一下拿掉") : L("加进对比图（最多 {n} 个）", { n: MAX_CMP }));
    btn.setAttribute("aria-pressed", on ? "true" : "false");
  }

  // ───── 双轴 ─────

  var SIDES = ["left", "right"];
  var SIDE_NAME = { left: L("左轴"), right: L("右轴") };

  function dualSide(key) {
    return S.dual.left === key ? "left" : S.dual.right === key ? "right" : null;
  }

  /** 左轴蓝、右轴橙（--series-1 / --series-2），纵轴文字和线同色。 */
  function axisColor(c, side) {
    var pal = c.series || [];
    return (side === "left" ? pal[0] || c.accent : pal[1] || c.amber) || c.accent;
  }

  /** 双轴的点选：已在某一边就拿掉；否则先填左轴、再填右轴，两边都有时换掉右轴。
      “反转”跟着变量走：一边换了变量或拿掉了，那一边的反转取消（左右互换时反转跟着变量一起换边）。 */
  function setSide(side, key) {
    S.dual[side] = key;
    S.inv[side] = false;
  }

  function toggleDual(key) {
    var side = dualSide(key);
    if (side) {
      setSide(side, null);
    } else if (!S.dual.left) {
      setSide("left", key);
    } else if (!S.dual.right) {
      setSide("right", key);
    } else {
      setSide("right", key);
      var it = itemByKey(key);
      if (T.toast && it) T.toast(L("右轴换成了“{n}”", { n: it.name }));
    }
    S.dualTouched = true;
    cmpChanged();
  }

  /** “＋对比”、标签、“谁动了”的一行：按当前的对比方式加进去 / 拿掉。 */
  function pickCmp(key) {
    if (S.cmode === "dual") {
      toggleDual(key);
      var it = itemByKey(key);
      if (S.layout !== "compare" && T.toast && it && dualSide(key)) {
        T.toast(L("已把“{n}”放进对比图的{s}", { n: it.name, s: SIDE_NAME[dualSide(key)] }));
      }
      return;
    }
    toggleCmp(key);
  }

  function cmpCount() {
    return S.cmode === "dual" ? (S.dual.left ? 1 : 0) + (S.dual.right ? 1 : 0) : S.cmp.length;
  }

  /** 选择变了：更新按钮、计数、排行的标记；对比视图开着就重画。 */
  function cmpChanged() {
    saveCmp();
    document.querySelectorAll("[data-cmp-key]").forEach(function (b) { cmpButtonState(b, b.getAttribute("data-cmp-key")); });
    var cnt = $("cmp-count");
    if (cnt) cnt.textContent = cmpCount() ? " · " + cmpCount() : "";
    if (S.movers) renderMovers();
    if (S.layout === "compare" && S.series) renderCompare();
  }

  function toggleCmp(key) {
    var i = S.cmp.indexOf(key);
    if (i >= 0) {
      setCmp(S.cmp.slice(0, i).concat(S.cmp.slice(i + 1)));
    } else {
      if (S.cmp.length >= MAX_CMP) { if (T.toast) T.toast(L("最多对比 {n} 个，先拿掉一个", { n: MAX_CMP })); return; }
      setCmp(S.cmp.concat([key]));
      var it = itemByKey(key);
      if (S.layout !== "compare" && T.toast && it) T.toast(L("已把“{n}”加进对比图（{k} 个）", { n: it.name, k: S.cmp.length }));
    }
    S.cmpTouched = true;
    cmpChanged();
  }

  /** 记下的变量里有已经不存在的（删了持仓、主题停用、手改的网址）：去掉，免得占着名额又没法单独拿掉。 */
  function pruneCmp() {
    var live = {};
    allItems().forEach(function (it) { live[it.key] = 1; });
    var kept = S.cmp.filter(function (k) { return live[k]; });
    var dualGone = SIDES.filter(function (s) { return S.dual[s] && !live[S.dual[s]]; });
    if (kept.length === S.cmp.length && !dualGone.length) return;
    setCmp(kept);
    dualGone.forEach(function (s) { setSide(s, null); });
    saveCmp();
    var cnt = $("cmp-count");
    if (cnt) cnt.textContent = cmpCount() ? " · " + cmpCount() : "";
  }

  /** 第一次打开（没选过）：放“谁动了”的前 3 名。 */
  function defaultCmp() {
    if (!S.movers || S.sel) return;
    var keys = (S.movers.items || []).filter(function (m) { return m.z !== null && m.z !== undefined; })
      .map(function (m) { return m.key; });
    if (!keys.length) return;
    var changed = false;
    if (!S.cmpTouched && !S.cmp.length) { setCmp(keys.slice(0, 3)); changed = true; }
    if (!S.dualTouched && !S.dual.left && !S.dual.right) {
      setSide("left", keys[0]);
      setSide("right", keys[1] || null);
      changed = true;
    }
    if (!changed) return;
    document.querySelectorAll("[data-cmp-key]").forEach(function (b) { cmpButtonState(b, b.getAttribute("data-cmp-key")); });
    var cnt = $("cmp-count");
    if (cnt) cnt.textContent = cmpCount() ? " · " + cmpCount() : "";
    renderMovers();
    if (S.layout === "compare" && S.series) renderCompare();
  }

  /** 对比图的数值文字：% 两位小数、bp 整数、σ 一位小数。 */
  function fmtNorm(v, unitKey, axis) {
    if (unitKey === "sigma") {
      if (v === null || v === undefined || !isFinite(v)) return "—";
      var r = Number(Number(v).toFixed(axis ? 1 : 1));
      return (r > 0 ? "+" : r < 0 ? MINUS : "") + Math.abs(r).toFixed(1) + "σ";
    }
    return axis ? axisFormatter(unitKey)(v) : fmtChange(v, unitKey);
  }

  function tagOf(it) {
    if (it.holding) return L("持仓");
    if (it.futures) return it.sub_tag || L("期货");
    return null;
  }

  function renderPicks(c) {
    var box = $("cmp-picks");
    if (!box) return;
    box.textContent = "";
    S.series.groups.forEach(function (g) {
      var row = el("div", "cmp-group");
      row.appendChild(el("span", "cmp-gname", g.name));
      g.items.forEach(function (it) {
        var dual = S.cmode === "dual", side = dual ? dualSide(it.key) : null;
        var on = dual ? !!side : S.cmp.indexOf(it.key) >= 0, ok = hasData(it);
        var b = el("button", "cmp-chip" + (on ? " on" : ""));
        b.type = "button";
        b.disabled = !ok && !on;
        b.setAttribute("aria-pressed", on ? "true" : "false");
        b.title = !ok ? L("这段时间没有数据")
          : dual ? (side ? L("在{s}，点一下拿掉", { s: SIDE_NAME[side] })
                         : (!S.dual.left ? L("放到左轴") : !S.dual.right ? L("放到右轴") : L("换掉右轴")))
                 : (on ? L("点一下从对比图里拿掉") : L("加进对比图"));
        var dot = el("i", "cmp-dot");
        if (on) dot.style.background = dual ? axisColor(c, side) : cmpColor(c, it.key);
        b.appendChild(dot);
        b.appendChild(el("span", "", it.name));
        if (side) b.appendChild(el("span", "cmp-side", side === "left" ? L("左") : L("右")));
        b.addEventListener("click", function () { pickCmp(it.key); });
        row.appendChild(b);
      });
      box.appendChild(row);
    });
  }

  /** 两根纵轴都有线时，把两边的范围往外扩到 0 在同一高度（只扩不缩），免得两条 0 线错开、看着像两个基准。
      返回 {left: [lo, hi], right: [lo, hi]}；只有一根纵轴时 {}（交给图表库自己定，再加上 0）。 */
  function alignZero(span, both) {
    if (!both) return {};
    var frac = {}, keys = ["left", "right"];
    keys.forEach(function (k) {
      var lo = span[k][0], hi = span[k][1];
      if (hi - lo <= 0) { lo = -1; hi = 1; }
      span[k] = [lo, hi];
      frac[k] = hi / (hi - lo);  // 0 以上占整个范围的比例
    });
    var f = (frac.left + frac.right) / 2;
    f = Math.min(0.95, Math.max(0.05, f));
    var out = {};
    keys.forEach(function (k) {
      var lo = span[k][0], hi = span[k][1];
      // 让 hi / (hi − lo) = f：0 以上不够就加高 hi，否则加深 lo
      if (hi / (hi - lo) < f) hi = -lo * f / (1 - f); else lo = -hi * (1 - f) / f;
      out[k] = [lo, hi];
    });
    return out;
  }

  function renderCompare() {
    destroy(S.overlay);
    var c = colors(), box = $("cmp-chart"), legend = $("cmp-legend");
    document.querySelectorAll("[data-cmode]").forEach(function (b) {
      b.classList.toggle("on", b.getAttribute("data-cmode") === S.cmode);
    });
    document.querySelectorAll("[data-cmode-only]").forEach(function (n) {
      n.classList.toggle("hidden", n.getAttribute("data-cmode-only") !== S.cmode);
    });
    renderPicks(c);
    box.textContent = "";
    legend.textContent = "";
    if (S.cmode === "dual") renderDual(c, box, legend); else renderMulti(c, box, legend);
  }

  function renderMulti(c, box, legend) {
    var sigma = S.norm === "sigma";
    document.querySelectorAll("[data-norm]").forEach(function (b) {
      b.classList.toggle("on", b.getAttribute("data-norm") === (sigma ? "sigma" : "raw"));
    });
    var items = S.cmp.map(itemByKey).filter(function (it) { return it && hasData(it); });
    if (!items.length) {
      message(box, S.cmp.length ? L("选的变量这段时间都没有数据") : L("还没有选变量"),
              L("点上面的标签，把想比较的变量加进来（最多 {n} 个）", { n: MAX_CMP }));
      return;
    }
    if (!EC) { message(box, L("图表库没有加载"), L("刷新页面再试"), true); return; }
    var drawn = items.filter(function (it) { return !sigma || it.sigma_day > 0; });
    var hasLeft = !sigma && drawn.some(function (it) { return it.unit === "bp"; });
    var hasRight = drawn.some(function (it) { return sigma || it.unit !== "bp"; });
    // 每次重画换一个新的子元素：wireSelect 挂的事件处理跟着旧元素一起丢掉，不会越点越多
    var host = el("div", "cmp-host");
    box.appendChild(host);
    var slots = cmpSlots(drawn);
    var o = { box: host, lines: [], axis: slots };
    // 每条线的数值（较起点的变化，或除以日波动）先算好：两根纵轴的范围要据此对齐 0
    var valuesOf = {}, span = { left: [0, 0], right: [0, 0] };
    items.forEach(function (it) {
      if (sigma && !(it.sigma_day > 0)) return;
      var pv = pointsOf(it), values = {}, sc = !sigma && it.unit === "bp" ? "left" : "right";
      pv.times.forEach(function (t) {
        var ch = changeOf(it, pv.values[t]);
        if (ch === null) return;
        var v = sigma ? ch / it.sigma_day : ch;
        values[t] = v;
        span[sc][0] = Math.min(span[sc][0], v);
        span[sc][1] = Math.max(span[sc][1], v);
      });
      valuesOf[it.key] = { values: values, times: Object.keys(values).map(Number).sort(function (a, b) { return a - b; }) };
    });
    var ranges = alignZero(span, hasLeft && hasRight);
    var yAxes = [], yIndex = {};
    ["left", "right"].forEach(function (side) {
      if (side === "left" ? !hasLeft : !(hasRight || !hasLeft)) return;
      var unitKey = sigma ? "sigma" : side === "left" ? "bp" : "%";
      var r = ranges[side] || bounds([span[side][0], span[side][1]], [0]);
      yIndex[side] = yAxes.length;
      yAxes.push(valueAxis(c, { position: side, min: r.min !== undefined ? r.min : r[0], max: r.max !== undefined ? r.max : r[1],
                                split: side === "right" || !hasRight,
                                fmt: function (v) { return fmtNorm(v, unitKey, true); } }));
    });
    var series = [], zeroOn = {};
    items.forEach(function (it) {
      var color = cmpColor(c, it.key);
      var bp = !sigma && it.unit === "bp";
      var unitKey = sigma ? "sigma" : it.unit;
      var li = el("span", "lg-item cmp-li");
      var sw = el("span", "lg-sw");
      sw.style.borderTopColor = color;
      sw.style.borderTopStyle = bp ? "dashed" : "solid";
      li.appendChild(sw);
      var tag = tagOf(it);
      var label = it.name + (tag && it.name.indexOf(tag) < 0 ? L("（{x}）", { x: tag }) : "");
      li.appendChild(el("span", "", label));
      var val = el("span", "lg-val", "");
      li.appendChild(val);
      var x = el("button", "cmp-x", "×");
      x.type = "button";
      x.title = L("从对比图里拿掉");
      x.setAttribute("aria-label", L("拿掉 {n}", { n: it.name }));
      x.addEventListener("click", function () { toggleCmp(it.key); });
      li.appendChild(x);
      legend.appendChild(li);
      if (sigma && !(it.sigma_day > 0)) {
        val.textContent = L("算不出平常的波动（历史太短），没画");
        return;
      }
      var pv = valuesOf[it.key];
      var side = bp ? "left" : "right";
      // 周末合约折算的点单独画点线（带上前后相邻的真实点接上），实线只画真实成交和期货折算
      var solid = {}, dotted = {}, wk = {};
      (it.weekend || []).forEach(function (p) { wk[p[0]] = 1; });
      var realT = {};
      it.points.concat(it.fill || []).forEach(function (p) { realT[p[0]] = 1; });
      Object.keys(pv.values).forEach(function (k) {
        if (realT[k]) solid[k] = pv.values[k];
        if (wk[k]) dotted[k] = pv.values[k];
      });
      if (Object.keys(dotted).length) {
        series.push(weekendSeries(lineData(dotted, slots), color, yIndex[side]));
      } else {
        solid = pv.values;
      }
      series.push({
        type: "line", name: label, yAxisIndex: yIndex[side], data: lineData(solid, slots), showSymbol: false,
        symbolSize: 5, lineStyle: { width: 2, color: color, type: bp ? "dashed" : "solid" }, itemStyle: { color: color },
        emphasis: { focus: "series" },
        markLine: zeroOn[side] ? undefined : { silent: true, symbol: ["none", "none"], label: { show: false },
                                               lineStyle: { type: "dashed", color: c.muted, width: 1 }, data: [{ yAxis: 0 }] }
      });
      zeroOn[side] = 1;
      var last = it.change === null || it.change === undefined ? null : (sigma ? it.change / it.sigma_day : it.change);
      val.textContent = fmtNorm(last, unitKey);
      o.lines.push({ item: it, val: val, unitKey: unitKey, last: last, values: pv.values, times: pv.times,
                     implied: pointsOf(it).implied, color: color, label: label });
    });
    series.push(selSeries(c));
    ecMake(o);
    var opt = baseOption();
    opt.grid = { left: 8, right: 8, top: 14, bottom: 34, containLabel: true };
    opt.tooltip = cmpTooltip(c, o, function (l, t) { return fmtNorm(valueAt(l.values, l.times, t), l.unitKey) + weekendAt(l, t); });
    opt.xAxis = timeAxis(c, slots, false);
    opt.yAxis = yAxes;
    opt.dataZoom = zoomSlider(c);
    opt.series = series;
    o.chart.setOption(opt);
    function readout(t) {
      o.lines.forEach(function (l) {
        var v = t === null ? null : valueAt(l.values, l.times, t);
        l.val.textContent = fmtNorm(v === null ? l.last : v, l.unitKey);
      });
    }
    o.chart.on("updateAxisPointer", function (ev) {
      var info = ev && ev.axesInfo && ev.axesInfo.filter(function (a) { return a.axisDim === "x"; })[0];
      if (info && isFinite(info.value)) readout(Math.round(info.value / 1000));
    });
    host.addEventListener("mouseleave", function () { readout(null); });
    wireSelect(o);
    S.overlay.push(o);
    paintBands();
  }

  /** 双轴图例里的一边：色块、名称、读数（实际值 + 较起点）、反转、拿掉。没选时提示点标签。 */
  function dualSlot(side, it, c) {
    var li = el("div", "lg-item cmp-li cmp-slot");
    var sw = el("span", "lg-sw");
    sw.style.borderTopColor = axisColor(c, side);
    sw.style.borderTopWidth = "3px";
    li.appendChild(sw);
    var lbl = el("span", "cmp-axis", SIDE_NAME[side]);
    lbl.style.color = axisColor(c, side);
    li.appendChild(lbl);
    if (!it) {
      li.appendChild(el("span", "muted", side === "left" || S.dual.left ? L("点上面的标签选一个") : "—"));
      return { li: li, val: null };
    }
    var tag = tagOf(it);
    li.appendChild(el("span", "cmp-name", it.name + (tag && it.name.indexOf(tag) < 0 ? L("（{x}）", { x: tag }) : "")));
    var val = el("span", "lg-val", "");
    li.appendChild(val);
    var inv = el("label", "cmp-inv");
    inv.title = L("把这根纵轴上下颠倒：反向关系（VIX 对标普、美元/韩元对 KOSPI）反转后两条线同向");
    var cb = el("input");
    cb.type = "checkbox";
    cb.checked = !!S.inv[side];
    cb.addEventListener("change", function () {
      S.inv[side] = cb.checked;
      saveCmp();
      renderCompare();
    });
    inv.appendChild(cb);
    inv.appendChild(el("span", "", L("反转")));
    li.appendChild(inv);
    var x = el("button", "cmp-x", "×");
    x.type = "button";
    x.title = L("从{s}拿掉", { s: SIDE_NAME[side] });
    x.setAttribute("aria-label", L("拿掉 {n}", { n: it.name }));
    x.addEventListener("click", function () { setSide(side, null); S.dualTouched = true; cmpChanged(); });
    li.appendChild(x);
    return { li: li, val: val };
  }

  /** 读数：实际值 + 较窗口起点的变化（收益率 bp，其余 %）。小数位和趋势小图一样用 fmtValue 的默认位数：
      纵轴刻度的位数（axisDigits，按范围挑，价格类可以是 0 位）只给刻度和线尾标签用，读数用它会把 $203.47 写成 $203。 */
  function dualReading(it, v) {
    if (v === null || v === undefined || !isFinite(v)) return "—";
    var ch = changeOf(it, v);
    return fmtValue(v, it.kind, undefined, it.prefix) + (ch === null ? "" : L("（{x}）", { x: fmtChange(ch, it.unit) }));
  }

  function renderDual(c, box, legend) {
    var its = { left: itemByKey(S.dual.left), right: itemByKey(S.dual.right) };
    var slots = {};
    SIDES.forEach(function (side) {
      slots[side] = dualSlot(side, its[side], c);
      legend.appendChild(slots[side].li);
    });
    var drawn = SIDES.filter(function (s) { return its[s] && hasData(its[s]); });
    SIDES.forEach(function (s) { if (its[s] && !hasData(its[s]) && slots[s].val) slots[s].val.textContent = L("这段时间没有数据"); });
    loadPair();
    if (!drawn.length) {
      message(box, its.left || its.right ? L("选的变量这段时间没有数据") : L("还没有选变量"),
              L("点上面的标签：第一个放左轴，第二个放右轴"));
      return;
    }
    if (!EC) { message(box, L("图表库没有加载"), L("刷新页面再试"), true); return; }
    var host = el("div", "cmp-host");
    box.appendChild(host);
    var axisSlots = cmpSlots(drawn.map(function (s) { return its[s]; }));  // （slots 是上面两边的图例）
    var o = { box: host, lines: [], axis: axisSlots };
    var yAxes = [], series = [];
    drawn.forEach(function (side) {
      var it = its[side], color = axisColor(c, side), pv = pointsOf(it), real = {};
      it.points.forEach(function (p) { real[p[0]] = p[1]; });
      var all = pv.times.map(function (t) { return pv.values[t]; });
      var digits = axisDigits(all, it.kind);
      var axisKind = it.kind === "price" ? "level" : it.kind;  // 纵轴不带 $（窄）
      var fmt = function (v) { return fmtValue(v, axisKind, digits); };
      var yi = yAxes.length;
      // 不定死范围：缩放滑块拉到一段时（filterMode filter），两根纵轴按看得见的部分重算
      yAxes.push(valueAxis(c, { position: side, color: color, inverse: !!S.inv[side], fmt: fmt, split: yi === 0 }));
      var tag = tagOf(it);
      var label = it.name + (tag && it.name.indexOf(tag) < 0 ? L("（{x}）", { x: tag }) : "");
      var data = lineData(real, axisSlots);
      series.push({
        id: "line-" + side, type: "line", name: label, yAxisIndex: yi, data: data, showSymbol: false, symbolSize: 5,
        lineStyle: { width: 2, color: color }, itemStyle: { color: color }, emphasis: { disabled: true },
        // 线尾标签写看得见的最后一个点的值（缩放到前面一段、收益率最后是期货折算时，和“最新值”不是一回事）；
        // ECharts 给 formatter 的是整条线的最后一点，所以自己算（endValue，缩放时 refreshEnd 重算）
        endLabel: { show: true, formatter: function () { return fmt(endValue(data, null)); },
                    color: "#fff", backgroundColor: color, padding: [2, 4], borderRadius: 3, fontSize: 11, distance: 4 }
      });
      if (it.fill && it.fill.length) {  // 收益率夜里按期货折算的部分：同色虚线
        var fv = {};
        it.fill.forEach(function (p) { fv[p[0]] = p[1]; });
        series.push({ type: "line", yAxisIndex: yi, data: lineData(fv, axisSlots), showSymbol: false, silent: true,
                      emphasis: { disabled: true }, lineStyle: { width: 1, type: "dashed", color: color }, itemStyle: { color: color } });
      }
      if (it.weekend && it.weekend.length) {  // 周末合约折算：同色点线
        var wv = {};
        it.weekend.forEach(function (p) { wv[p[0]] = p[1]; });
        series.push(weekendSeries(lineData(wv, axisSlots), color, yi));
      }
      var last = it.value;
      if (slots[side].val) slots[side].val.textContent = dualReading(it, last);
      o.lines.push({ item: it, val: slots[side].val, digits: digits, last: last, side: side, values: pv.values,
                     times: pv.times, implied: pv.implied, color: color, label: label, data: data, fmt: fmt });
    });
    series.push(selSeries(c));
    ecMake(o);
    var opt = baseOption();
    opt.grid = { left: 8, right: 8, top: 14, bottom: 34, containLabel: true };
    opt.tooltip = cmpTooltip(c, o, function (l, t) { return dualReading(l.item, valueAt(l.values, l.times, t)) + weekendAt(l, t); });
    opt.xAxis = timeAxis(c, axisSlots, false);
    opt.yAxis = yAxes;
    opt.dataZoom = zoomSlider(c, "filter");
    opt.series = series;
    o.chart.setOption(opt);
    function readout(t) {
      o.lines.forEach(function (l) {
        if (!l.val) return;
        var v = t === null ? null : valueAt(l.values, l.times, t);
        l.val.textContent = dualReading(l.item, v === null ? l.last : v);
      });
    }
    o.chart.on("updateAxisPointer", function (ev) {
      var info = ev && ev.axesInfo && ev.axesInfo.filter(function (a) { return a.axisDim === "x"; })[0];
      if (info && isFinite(info.value)) readout(Math.round(info.value / 1000));
    });
    host.addEventListener("mouseleave", function () { readout(null); });
    // 缩放以后：线尾标签换成看得见的最后一个点的值
    o.chart.on("datazoom", function () {
      var ext = null;
      try { ext = o.chart.getModel().getComponent("xAxis", 0).axis.scale.getExtent(); } catch (e) { ext = null; }
      o.chart.setOption({ series: o.lines.map(function (l) {
        var v = endValue(l.data, ext);
        return { id: "line-" + l.side, endLabel: { formatter: function () { return l.fmt(v); } } };
      }) });
    });
    wireSelect(o);
    S.overlay.push(o);
    paintBands();
  }

  /** 线上 ext（[起, 止] 毫秒，null = 整条）范围里最后一个有值的点的值。 */
  function endValue(data, ext) {
    for (var i = data.length - 1; i >= 0; i--) {
      var p = data[i];
      if (p[1] === null || p[1] === undefined) continue;
      if (ext && (p[0] < ext[0] || p[0] > ext[1])) continue;
      return p[1];
    }
    return null;
  }

  /** 双轴下面的统计：两边都选了才取；同一组参数（变量 + 时段）不重复取。 */
  function loadPair() {
    var box = $("cmp-stats");
    if (!box) return;
    var ready = S.layout === "compare" && S.cmode === "dual" && S.series && S.dual.left && S.dual.right;
    box.classList.toggle("hidden", !ready);
    if (!ready) return;
    var ia = itemByKey(S.dual.left), ib = itemByKey(S.dual.right);
    var q = "a=" + encodeURIComponent(S.dual.left) + "&b=" + encodeURIComponent(S.dual.right) +
            (ia && ia.symbol ? "&sa=" + encodeURIComponent(ia.symbol) : "") +
            (ib && ib.symbol ? "&sb=" + encodeURIComponent(ib.symbol) : "") + "&" + moversQuery();
    if (q === S.pairQuery) {
      if (S.pair && S.pair._q === q) renderPair();  // 已经取到；还在取的话等它回来
      return;
    }
    S.pairQuery = q;
    var seq = ++S.pairSeq;
    box.classList.add("loading");
    getJSON("/api/macro/pair?" + q).then(function (d) {
      if (seq !== S.pairSeq) return;
      d._q = q;
      S.pair = d;
      renderPair();
    }).catch(function (err) {
      if (seq !== S.pairSeq) return;
      S.pairQuery = null;  // 下次再试
      box.textContent = "";
      box.appendChild(el("div", "mv-msg err", L("算相关失败：") + (errText(err) || L("网络错误"))));
    }).then(function () { if (seq === S.pairSeq) box.classList.remove("loading"); });
  }

  function fmtR(r) {
    if (r === null || r === undefined || !isFinite(r)) return "—";
    return (r > 0 ? "+" : r < 0 ? MINUS : "") + Math.abs(r).toFixed(2);
  }

  /** 各个滞后的相关画成小柱图（−60 … +60 分钟）：正 = 左轴领先；最强的那根描边。 */
  function lagBars(d, c) {
    var W = 260, H = 64, mid = H / 2, n = d.lags.length, bw = W / n;
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 " + W + " " + (H + 14));
    svg.setAttribute("class", "cmp-lagbars");
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", L("错开不同分钟数时的相关系数"));
    var axis = document.createElementNS(ns, "line");
    axis.setAttribute("x1", 0); axis.setAttribute("x2", W); axis.setAttribute("y1", mid); axis.setAttribute("y2", mid);
    axis.setAttribute("stroke", c.border);
    svg.appendChild(axis);
    d.lags.forEach(function (x, i) {
      if (x.r === null || x.r === undefined) return;
      var h = Math.abs(x.r) * (mid - 2);
      var rect = document.createElementNS(ns, "rect");
      rect.setAttribute("x", (i * bw + bw * 0.15).toFixed(1));
      rect.setAttribute("width", (bw * 0.7).toFixed(1));
      rect.setAttribute("y", (x.r >= 0 ? mid - h : mid).toFixed(1));
      rect.setAttribute("height", Math.max(h, 0.5).toFixed(1));
      var best = d.best && d.best.lag_min === x.lag_min;
      rect.setAttribute("fill", x.lag_min === 0 ? c.text : best ? c.accent : c.muted);
      rect.setAttribute("opacity", best || x.lag_min === 0 ? "1" : "0.55");
      var tt = document.createElementNS(ns, "title");
      tt.textContent = (x.lag_min > 0 ? L("左轴领先 {n} 分钟", { n: x.lag_min }) : x.lag_min < 0 ? L("右轴领先 {n} 分钟", { n: -x.lag_min }) : L("同期")) +
                       L("：r = {r}（{n} 对）", { r: fmtR(x.r), n: x.n });
      rect.appendChild(tt);
      svg.appendChild(rect);
    });
    [["−" + d.max_lag_min, 0, "start"], ["0", W / 2, "middle"], ["+" + d.max_lag_min, W, "end"]].forEach(function (a) {
      var tx = document.createElementNS(ns, "text");
      tx.setAttribute("x", a[1]); tx.setAttribute("y", H + 11); tx.setAttribute("text-anchor", a[2]);
      tx.setAttribute("font-size", "9"); tx.setAttribute("fill", c.muted);
      tx.textContent = a[0];
      svg.appendChild(tx);
    });
    return svg;
  }

  function renderPair() {
    var box = $("cmp-stats"), d = S.pair;
    if (!box || !d) return;
    var c = colors();
    box.textContent = "";
    var range = S.sel ? L("所选：") + wall(S.sel.from, true) + " – " + wall(S.sel.to, !sameDay(S.sel.from, S.sel.to))
                      : ((S.series && S.series.name) || "") + L("（整个窗口）");
    var cards = el("div", "cmp-cards");
    var c1 = el("div", "cmp-card");
    c1.appendChild(el("div", "cmp-card-l", L("同期相关（5 分钟变化）")));
    var rv = el("div", "cmp-card-v", fmtR(d.r));
    if (d.r !== null && d.r !== undefined) rv.appendChild(el("span", "cmp-card-s", " " + d.strength + (d.significant ? "" : L("，不显著"))));
    c1.appendChild(rv);
    c1.appendChild(el("div", "cmp-card-sub", L("{n} 对", { n: d.n }) + " · " + range));
    cards.appendChild(c1);
    var c2 = el("div", "cmp-card");
    c2.appendChild(el("div", "cmp-card-l", L("领先滞后（±{n} 分钟）", { n: d.max_lag_min })));
    var lead = d.lead_min;
    var who = lead === null || lead === undefined ? L("看不出谁领先")
      : L("{a} 领先 {n} 分钟", { a: lead > 0 ? d.a.name : d.b.name, n: Math.abs(lead) });
    c2.appendChild(el("div", "cmp-card-v cmp-card-txt", who));
    c2.appendChild(el("div", "cmp-card-sub", d.best && d.best.r !== null
      ? L("最强：") + (d.best.lag_min === 0 ? L("同期") : (d.best.lag_min > 0 ? L("左轴领先 {n} 分钟", { n: d.best.lag_min }) : L("右轴领先 {n} 分钟", { n: -d.best.lag_min }))) + L("，r {r}", { r: fmtR(d.best.r) })
      : "—"));
    cards.appendChild(c2);
    if (d.lags && d.r !== null && d.r !== undefined) {
      var c3 = el("div", "cmp-card cmp-card-wide");
      c3.appendChild(el("div", "cmp-card-l", L("错开几分钟时的相关（右边 = 左轴领先）")));
      c3.appendChild(lagBars(d, c));
      cards.appendChild(c3);
    }
    box.appendChild(cards);
    var notes = (d.summary || []).slice();
    if (S.inv.left !== S.inv.right && d.r !== null && d.r < 0) notes.push(L("反转了一根纵轴：负相关在图上看起来是同向"));
    notes.forEach(function (s) { box.appendChild(el("div", "cmp-sum small", s)); });
  }

  document.querySelectorAll("[data-cmode]").forEach(function (b) {
    b.addEventListener("click", function () {
      S.cmode = b.getAttribute("data-cmode") === "multi" ? "multi" : "dual";
      cmpChanged();
    });
  });
  var swapBtn = $("cmp-swap");
  if (swapBtn) swapBtn.addEventListener("click", function () {
    var l = S.dual.left, il = S.inv.left;
    S.dual.left = S.dual.right; S.dual.right = l;
    S.inv.left = S.inv.right; S.inv.right = il;
    S.dualTouched = true;
    cmpChanged();
  });

  document.querySelectorAll("[data-norm]").forEach(function (b) {
    b.addEventListener("click", function () {
      S.norm = b.getAttribute("data-norm") === "sigma" ? "sigma" : "raw";
      saveCmp();
      if (S.series) renderCompare();
    });
  });
  var clearBtn = $("cmp-clear");
  if (clearBtn) clearBtn.addEventListener("click", function () {
    if (S.cmode === "dual") { setSide("left", null); setSide("right", null); S.dualTouched = true; } else { setCmp([]); S.cmpTouched = true; }
    cmpChanged();
  });

  function setLayout(layout) {
    S.layout = layout === "compare" || layout === "overlay" ? "compare" : "grid";
    document.querySelectorAll("[data-layout]").forEach(function (b) {
      b.classList.toggle("on", b.getAttribute("data-layout") === S.layout);
    });
    gridBox.classList.toggle("hidden", S.layout !== "grid");
    overlayBox.classList.toggle("hidden", S.layout !== "compare");
    if (T.store) T.store.set("tsen.macro.layout", S.layout === "grid" ? null : S.layout);
    if (S.series) renderSeries();
  }

  document.querySelectorAll("[data-layout]").forEach(function (b) {
    b.addEventListener("click", function () { setLayout(b.getAttribute("data-layout")); });
  });

  // ───── 窗口里的异动 ─────

  function renderAlerts(list) {
    if (!alertsBox) return;
    alertsBox.textContent = "";
    if (!list.length) { alertsBox.appendChild(el("li", "muted small", L("这段时间没有异动"))); return; }
    list.forEach(function (a) {
      var li = el("li");
      var link = el("a");
      link.href = "/alerts/" + encodeURIComponent(a.id);
      var up = a.direction > 0;
      link.appendChild(el("span", up ? "up" : "down", up ? "▲" : "▼"));
      link.appendChild(el("strong", "", a.name || a.symbol));
      link.appendChild(el("span", "num muted", wall(a.t, true)));
      if (a.move_pct !== null && a.move_pct !== undefined) {
        link.appendChild(el("span", "num " + ud(a.move_pct, "%"), fmtChange(a.move_pct, "%")));
      }
      li.appendChild(link);
      alertsBox.appendChild(li);
    });
  }

  // ───── 谁动了 ─────

  function moversQuery() {
    if (!S.sel) return QUERY;
    // 图上的点画在那一根 K 线自己的时间（降采样取桶内最后一根，macro_data.last_in_bucket）：起点取它之后一分钟
    // （接口取严格早于起点的最后一根，就是这个点），终点就是终点那个点（接口取不晚于终点的最后一根）
    var from = S.sel.from + 60, to = S.sel.to;
    if (to <= from) to = from + 60;
    return "start=" + encodeURIComponent(naiveIso(from)) + "&end=" + encodeURIComponent(naiveIso(to)) + (WEEKEND ? "&wk=1" : "");
  }

  function loadMovers() {
    loadPair();
    var seq = ++S.moversSeq;
    if (resetBtn) resetBtn.classList.toggle("hidden", !S.sel);
    moversRange.textContent = S.sel
      ? L("所选：") + wall(S.sel.from, true) + " – " + wall(S.sel.to, !sameDay(S.sel.from, S.sel.to))
      : "";
    moversBox.classList.add("loading");
    getJSON("/api/macro/movers?" + moversQuery()).then(function (d) {
      if (seq !== S.moversSeq) return;
      S.movers = d;
      renderMovers();
      defaultCmp();
    }).catch(function (err) {
      if (seq !== S.moversSeq) return;
      moversBox.textContent = "";
      moversBox.appendChild(el("div", "mv-msg err", L("取排行失败：") + (errText(err) || L("网络错误"))));
    }).then(function () { moversBox.classList.remove("loading"); });
  }

  function renderMovers() {
    var d = S.movers;
    moversBox.textContent = "";
    if (!S.sel) moversRange.textContent = (d.name || "") + L("（整个窗口）");
    var items = d.items || [];
    var weekend = d.mode === "weekend";
    if (!items.length) {
      moversBox.appendChild(el("div", "mv-msg", weekend ? L("这段休市里没有周末合约的数据，排不出来")
                                                        : L("这段时间里分钟线库没有数据，排不出来")));
      return;
    }
    if (weekend) moversBox.appendChild(el("div", "mv-sep mv-wk", L("周末：合约折算，仅供参考；按平常一天的波动排")));
    var withZ = items.filter(function (i) { return i.z !== null && i.z !== undefined; });
    var noZ = items.filter(function (i) { return i.z === null || i.z === undefined; });
    var zmax = 3;
    withZ.forEach(function (i) { zmax = Math.max(zmax, Math.abs(i.z)); });
    withZ.forEach(function (i) { moversBox.appendChild(moverRow(i, zmax)); });
    if (noZ.length) {
      moversBox.appendChild(el("div", "mv-sep", weekend ? L("下面几个算不出平常一天的波动（历史太短），只列变化：")
                                                         : L("下面几个算不出 z（这段时间没有交易，或历史太短），只列变化：")));
      noZ.forEach(function (i) { moversBox.appendChild(moverRow(i, zmax)); });
    }
  }

  function moverRow(it, zmax) {
    var hasZ = it.z !== null && it.z !== undefined;
    var az = hasZ ? Math.abs(it.z) : 0;
    var row = el("div", "mv-row" + (hasZ ? (az >= 2 ? " strong" : az < 1 ? " weak" : "") : " nz"));
    var daily = it.basis === "daily";  // 周末：变化 ÷ 平常一天的波动
    var tip = L("{n}（{s}）：{c}", { n: it.name, s: it.symbol, c: fmtChange(it.change, it.unit) });
    if (it.minutes) tip += L("，有成交 {n} 分钟", { n: it.minutes });
    if (daily) {
      tip += hasZ ? L("，是平常一天波动的 {z} 倍", { z: Math.abs(it.z).toFixed(2) }) : L("，历史太短，算不出平常一天的波动");
      if (it.implied) tip += L("；{p} 合约折算（不是成交价），仅供参考", { p: it.contract || "" });
      if (it.reopen_pct !== null && it.reopen_pct !== undefined) tip += L("；重开时实际跳空 {x}", { x: fmtChange(it.reopen_pct, "%") });
    } else {
      tip += hasZ ? L("，z = {z}", { z: it.z.toFixed(2) }) : (it.minutes === 0 ? L("，这段时间没有交易") : L("，历史太短，算不出平常波动"));
    }
    if (it.proxy) tip += L("；含 {p} 期货折算（收益率没有数据的时段）", { p: it.proxy });
    row.title = tip;
    var name = el("div", "mv-name", it.name);
    var tg = tagOf(it);
    if (tg) name.appendChild(el("span", "tag" + (it.holding ? " tag-hold" : ""), tg));
    row.appendChild(name);
    var side = S.cmode === "dual" ? dualSide(it.key) : null;
    var inCmp = S.cmode === "dual" ? !!side : S.cmp.indexOf(it.key) >= 0;
    if (inCmp) {
      row.classList.add("in-cmp");
      row.style.setProperty("--cmp-color", side ? axisColor(colors(), side) : cmpColor(colors(), it.key));
    }
    row.setAttribute("data-key", it.key);
    var bar = el("div", "mv-bar");
    if (hasZ) {
      bar.appendChild(el("i", "mid"));
      var off = Math.min(2 / zmax, 1) * 50;
      var t1 = el("i", "thr"), t2 = el("i", "thr");
      t1.style.left = (50 - off) + "%";
      t2.style.left = (50 + off) + "%";
      bar.appendChild(t1);
      bar.appendChild(t2);
      var w = Math.min(az / zmax, 1) * 50;
      var fill = el("i", "fill " + (it.z > 0 ? "up" : it.z < 0 ? "down" : "flat"));
      fill.style.width = Math.max(w, 0.5) + "%";
      fill.style.left = (it.z >= 0 ? 50 : 50 - w) + "%";
      bar.appendChild(fill);
    }
    row.appendChild(bar);
    row.appendChild(el("div", "mv-chg " + ud(it.change, it.unit), fmtChange(it.change, it.unit)));
    var zs = hasZ ? (it.z > 0 ? "+" : it.z < 0 ? MINUS : "") + Math.abs(it.z).toFixed(1) : "—";
    row.appendChild(el("div", "mv-z", hasZ ? (daily ? zs + "σ" : "z " + zs) : zs));
    row.title = tip + "\n" + (S.layout === "compare" ? L("点一下：") + (inCmp ? L("从对比图里拿掉") : S.cmode === "dual" ? L("放进双轴对比图") : L("加进对比图"))
                                                   : L("点一下：跳到这张小图（切到“对比”视图后点一下是加进对比图）"));
    row.addEventListener("click", function () {
      if (S.layout === "compare") { pickCmp(it.key); return; }
      var target = gridBox.querySelector('.tr-card[data-key="' + (window.CSS && CSS.escape ? CSS.escape(it.key) : it.key) + '"]');
      if (target) target.scrollIntoView({ behavior: "smooth", block: "center" });
    });
    return row;
  }

  // ───── 数据新鲜度、补抓 ─────

  function renderFresh() {
    var d = S.series;
    var f = (d && d.freshness) || {};
    var parts = [];
    parts.push(d && d.data_until ? L("数据截至 {t}", { t: fmtReal(d.data_until) }) : L("这段时间里没有数据"));
    if (!f.running) parts.push(L("tsen run 没在运行，不会自动更新"));
    else parts.push(L("tsen run 在运行，会定时补库（刷新页面看最新）"));
    var bf = f.collector && f.collector.backfilling;
    if (bf > 0) parts.push(L("正在后台补 {n} 个代码的历史，过几分钟再刷新", { n: bf }));
    freshEl.textContent = parts.join(" · ");
  }

  var refreshBtn = $("mc-refresh"), refreshNote = $("mc-refresh-note");
  if (refreshBtn && root.getAttribute("data-can-refresh") === "1") {
    refreshBtn.addEventListener("click", function () {
      refreshBtn.disabled = true;
      refreshNote.textContent = L("正在补抓…");
      getJSON("/api/bars/refresh", { method: "POST" }).then(function (r) {
        var msg = L("补抓完成，写入 {n} 行", { n: r.rows || 0 });
        if (r.backfilling > 0) msg += L("；正在后台补历史，过几分钟再刷新");
        if (r.error) msg += L("；有的没取到：") + r.error;
        refreshNote.textContent = msg;
        loadAll();
      }).catch(function (err) {
        refreshNote.textContent = L("补抓失败：") + (errText(err) || L("网络错误"));
      }).then(function () { refreshBtn.disabled = false; });
    });
  }

  // ───── 收益率曲线 ─────

  function renderCurve() {
    destroy(S.curveCharts);
    var d = S.curve, c = colors();
    var lvBox = $("cv-levels"), spBox = $("cv-spread");
    if (!lvBox || !spBox || !d) return;
    lvBox.textContent = "";
    spBox.textContent = "";
    $("cv-legend").textContent = "";
    $("cv-legend-spread").textContent = "";
    if (!d.days || !d.days.length) {
      message(lvBox, L("还没有收益率曲线数据"), L("每天由 tsen run 从财政部取一次"));
      message(spBox, L("还没有收益率曲线数据"), L("每天由 tsen run 从财政部取一次"));
      return;
    }
    if (!LW) { message(lvBox, L("图表库没有加载"), "", true); message(spBox, L("图表库没有加载"), "", true); return; }
    var series = d.series || {};
    var pct = function (v) { return Number(v).toFixed(2) + "%"; };
    var bp = function (v) { return fmtChange(v, "bp", 1); };
    curveChart(lvBox, $("cv-legend"), [["2Y", c.amber], ["10Y", c.accent], ["30Y", c.purple]], series, pct, c, false);
    curveChart(spBox, $("cv-legend-spread"), [["2s10s", c.teal]], series, bp, c, true);
  }

  function curveChart(box, legend, defs, series, fmt, c, zero) {
    defs = defs.filter(function (x) { return series[x[0]] && series[x[0]].length; });
    if (!defs.length) { message(box, L("没有这几个期限的数据"), ""); return; }
    var opts = chartOptions(c, "%", false);
    opts.localization = { priceFormatter: fmt };
    opts.timeScale.timeVisible = false;
    var chart = LW.createChart(box, opts);
    var lines = [];
    defs.forEach(function (x, i) {
      var s = chart.addSeries(LW.LineSeries, { color: x[1], lineWidth: 2, priceLineVisible: false, lastValueVisible: true,
                                               crosshairMarkerRadius: 3,
                                               autoscaleInfoProvider: zero ? withZero : undefined });
      var pts = series[x[0]];
      s.setData(pts.map(function (p) { return p[1] === null ? { time: p[0] } : { time: p[0], value: p[1] }; }));
      if (zero && i === 0) s.createPriceLine({ price: 0, color: c.muted, lineWidth: 1, lineStyle: LW.LineStyle.Dashed, axisLabelVisible: false, title: "" });
      var last = null;
      for (var k = pts.length - 1; k >= 0; k--) { if (pts[k][1] !== null) { last = pts[k][1]; break; } }
      var item = el("span", "lg-item");
      var sw = el("span", "lg-sw");
      sw.style.borderTopColor = x[1];
      item.appendChild(sw);
      item.appendChild(el("span", "", x[0]));
      var val = el("span", "lg-val", last === null ? "—" : fmt(last));
      item.appendChild(val);
      legend.appendChild(item);
      lines.push({ series: s, val: val, last: last });
    });
    chart.subscribeCrosshairMove(function (p) {
      lines.forEach(function (l) {
        var v = p && p.time && p.seriesData ? p.seriesData.get(l.series) : null;
        l.val.textContent = v && v.value !== undefined ? fmt(v.value) : (l.last === null ? "—" : fmt(l.last));
      });
    });
    chart.timeScale().fitContent();
    S.curveCharts.push({ chart: chart });
  }

  // ───── 读取 ─────

  /** 趋势数据出错时把提示写在看得见的那一格：对比视图里 gridBox 是隐藏的。 */
  function seriesBox() {
    return (S.layout === "compare" && $("cmp-chart")) || gridBox;
  }

  function loadAll() {
    S.pairQuery = null;  // 数据重新读了（补抓）：相关也重算，不用缓存
    var seq = ++S.seriesSeq;  // 丢掉过期的响应（连点“现在补抓”时先发的后到）
    getJSON("/api/macro/series?" + QUERY).then(function (d) {
      if (seq !== S.seriesSeq) return;
      S.series = d;
      pruneCmp();
      renderFresh();
      try { renderSeries(); } catch (err) { message(seriesBox(), L("画图出错"), errText(err), true); }
    }).catch(function (err) {
      if (seq !== S.seriesSeq) return;
      freshEl.textContent = L("读取分钟线库失败");
      // 不改视图（setLayout 会把读者选的“对比”从浏览器里抹掉，一次网络错误之后每次打开都是“分开”）；
      // 旧的图先释放，提示写在当前看得见的那一格
      destroy(S.charts);
      destroy(S.overlay);
      message(seriesBox(), L("取趋势数据失败"), errText(err) || L("网络错误"), true);
      if (alertsBox) { alertsBox.textContent = ""; alertsBox.appendChild(el("li", "muted small", "—")); }
    });
    loadMovers();
  }

  function loadCurve() {
    getJSON("/api/macro/curve?days=180").then(function (d) {
      S.curve = d;
      try { renderCurve(); } catch (err) { message($("cv-levels"), L("画图出错"), errText(err), true); }
    }).catch(function (err) {
      message($("cv-levels"), L("取收益率曲线失败"), errText(err) || L("网络错误"), true);
      $("cv-spread").textContent = "";
    });
  }

  // 配色（浅色 / 深色、红涨 / 绿涨）变了：用缓存的数据重画
  document.addEventListener("tsen:colors", function () {
    if (S.series) renderSeries();
    if (S.curve) renderCurve();
  });


  loadCmp();
  var cnt0 = $("cmp-count");
  if (cnt0) cnt0.textContent = cmpCount() ? " · " + cmpCount() : "";
  var saved = T.store ? T.store.get("tsen.macro.layout") : null;
  if (saved === "compare" || saved === "overlay") {
    S.layout = "compare";
    document.querySelectorAll("[data-layout]").forEach(function (b) {
      b.classList.toggle("on", b.getAttribute("data-layout") === "compare");
    });
    gridBox.classList.add("hidden");
    overlayBox.classList.remove("hidden");
  }
  loadAll();
  loadCurve();
})();
