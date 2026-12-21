// 异动详情走势图（static/js/alert-chart.js）的纯函数。由 tests/test_web_ov_chart.py 调，也可以直接 node tests/js/alert_chart.test.js
const assert = require("assert");
const A = require("../../src/tickersentinel/web/static/js/alert-chart.js");
const S = (role, vals, t0 = 0) => ({ role, points: vals.map((v, i) => ({ time: t0 + i * 60, value: v })) });

// 线的样式：基准中间插着时同业照样从 0 数；超过三只的都用最后一种
assert.deepStrictEqual(A.roles(["symbol", "benchmark", "peer", "peer", "peer", "peer"].map((r) => ({ role: r }))),
  ["symbol", "benchmark", "peer0", "peer1", "peer2", "peer2"]);

// 纵轴一定包含参照价（0）；离得近的档位撑开范围，远的不撑
let [lo, hi] = A.yRange([S("symbol", [-4, -6])], [{ value: -8 }]);
assert(lo < -8 && hi > 0);
[lo, hi] = A.yRange([S("symbol", [-1, -2])], [{ value: -12 }]);
assert(lo > -3 && lo < -2 && hi > 0);
[lo, hi] = A.yRange([S("symbol", [0, 0])], []);
assert(lo < hi, "一条平线也要有高度");

// 时间刻度：都在整点 / 半点上，间隔放得下
const t0 = Date.UTC(2026, 11, 18, 14, 34) / 1000, t1 = t0 + 5.5 * 3600;
const ticks = A.timeTicks(t0, t1, 700, 70);
assert(ticks.length >= 4 && ticks.every((t) => t % 1800 === 0 && t >= t0 && t <= t1));
ticks.slice(1).forEach((t, i) => assert((t - ticks[i]) / (t1 - t0) * 700 >= 70));
assert(A.timeTicks(t0, t0 + 30 * 3600, 300, 70).length <= 11, "跨一天多的窗口也不会密成一片");

// 指针附近的点：太远（休市、停牌）时没有
const pts = S("symbol", [1, 2, 3], 600).points;
assert.strictEqual(A.nearest(pts, 665).value, 2);
assert.strictEqual(A.nearest(pts, 0, 300), null);
assert.strictEqual(A.nearest([], 0), null);

// 档位的字：贴着线、不出上下边，从左到右、先线上再线下
const box = { x0: 4, y0: 26, x1: 600, y1: 300 };
let spots = A.levelSpots(150, 60, box);
assert(spots.length === 10 && spots[0].x0 === 4 && spots[0].y1 < 150 && spots[1].y0 > 150 && spots[9].x1 === 600);
assert(A.levelSpots(30, 60, box).every((r) => r.y0 > 30) && A.levelSpots(295, 60, box).every((r) => r.y1 < 295));

assert.strictEqual(A.pct(-1.234), "-1.23%");
assert.strictEqual(A.pct(0.001), "0.00%");
assert.strictEqual(A.pct(null), "—");
assert.strictEqual(A.hhmm(Date.UTC(2026, 11, 18, 9, 5) / 1000), "09:05");
console.log("全部通过");
