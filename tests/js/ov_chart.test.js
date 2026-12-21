// 总览走势图（static/js/ov-chart.js）的纯函数：图上批注的摆放、挑哪几条、刻度。由 tests/test_web_ov_chart.py 调，也可以直接 node tests/js/ov_chart.test.js
const assert = require("assert");
const C = require("../../src/tickersentinel/web/static/js/ov-chart.js");
const hit = (a, b, p = 0) => a.x0 < b.x1 + p && a.x1 > b.x0 - p && a.y0 < b.y1 + p && a.y1 > b.y0 - p;
const V = (w) => [{ w, h: 33 }, { w: w + 40, h: 16 }, { w: 34, h: 16 }];
function rng(seed) { return () => (seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648; }
function check(name, o, must) {
  const out = C.placeNotes(o);
  out.forEach((p, i) => {
    const b = o.box;
    assert(p.x0 >= b.x0 - .01 && p.x1 <= b.x1 + .01 && p.y0 >= b.y0 - .01 && p.y1 <= b.y1 + .01, name + " 出界 " + JSON.stringify(p));
    const r = C.lineRange(o.line, p.x0, p.x1);
    if (r) assert(r[1] <= p.y0 || r[0] >= p.y1, name + " 压线 " + JSON.stringify([p, r]));
    (o.avoid || []).forEach((a) => assert(!hit(p, a), name + " 压圆点"));
    out.slice(0, i).forEach((q) => {
      assert(!hit(p, q), name + " 互相重叠");
      [[p, q], [q, p]].forEach(([m, n]) => !m.lead || assert(!hit({ x0: m.lead.x, x1: m.lead.x, y0: Math.min(m.lead.y0, m.lead.y1), y1: Math.max(m.lead.y0, m.lead.y1) }, n), name + " 引线穿字"));
    });
    if (p.lead) assert(p.lead.x >= p.x0 - 6 && p.lead.x <= p.x1 + 6, name + " 引线不在文字宽度里");
  });
  if (must !== undefined) assert(out.some((p) => p.id === must), name + " 选中的没画出来");
  console.log("ok", name, out.map((p) => `#${p.id} v${p.variant} (${p.x0 | 0},${p.y0 | 0})`).join(" "));
  return out;
}
const dot = (n) => ({ x0: n.x - 6.5, x1: n.x + 6.5, y0: n.y - 6.5, y1: n.y + 6.5 });
const mk = (line, idx, w) => idx.map((i, k) => ({ id: k + 1, x: line[i][0], y: line[i][1], maxLead: k ? 110 : 0, variants: V(w) }));
const box = (w, h) => ({ x0: 4, y0: 30, x1: w, y1: h });
const wave = (W, H, f) => Array.from({ length: 200 }, (_, i) => [i / 199 * W, f(i / 199) * (H - 60) + 45]);

let l = wave(600, 300, (t) => .5 + .35 * Math.sin(t * 9));
let n = mk(l, [60, 110, 160], 130); check("一般", { box: box(596, 280), line: l, notes: n, avoid: n.map(dot) }, 1);
n = mk(l, [100, 104, 108, 112], 130); check("挤在一起", { box: box(596, 280), line: l, notes: n.slice(0, 3), avoid: n.map(dot) }, 1);
n = mk(l, [0, 199, 198], 130); check("贴着左右边", { box: box(596, 280), line: l, notes: n, avoid: n.map(dot) }, 1);
let pk = wave(400, 160, (t) => Math.min(1, Math.abs(t - .3) * 8)); n = mk(pk, [60, 150], 120);
check("尖顶贴着上边", { box: box(396, 150), line: pk, notes: n, avoid: n.map(dot) }, 1);
let v = wave(600, 300, (t) => Math.abs(t - .5) * 2); n = mk(v, [0, 100, 199], 150);
check("贴着上下边", { box: box(596, 280), line: v, notes: n, avoid: n.map(dot) }, 1);
let s = wave(220, 200, (t) => .5 + .4 * Math.sin(t * 14)); n = mk(s, [100], 150);
check("窄图", { box: box(216, 180), line: s, notes: n, avoid: n.map(dot) }, 1);
n = [{ id: 1, x: 100, y: 120, variants: V(120) }];
check("只有一个点", { box: box(596, 280), line: [[100, 120]], notes: n, avoid: n.map(dot) }, 1);
assert.deepStrictEqual(C.placeNotes({ box: box(30, 60), line: [[10, 40]], notes: n }), []); console.log("ok 太小：不画");
assert.deepStrictEqual(C.placeNotes({ box: box(300, 200), line: [], notes: [] }), []);
let drawn = 0, total = 0, sel = 0, runs = 4000;
for (let k = 0; k < runs; k++) {
  const r = rng(k + 7), W = 200 + r() * 700, H = 200 + r() * 260; let y = .5;
  const line = Array.from({ length: 240 }, (_, i) => [i / 239 * W, (y = Math.min(1, Math.max(0, y + (r() - .5) * .12))) * (H - 60) + 34]);
  const all = Array.from({ length: 1 + (r() * 12 | 0) }, () => r() * 240 | 0), notes = mk(line, all.slice(0, 3), 90 + r() * 80);
  const log = console.log; console.log = () => {};
  const out = check("随机" + k, { box: box(W - 4, H - 24), line, notes, avoid: mk(line, all, 1).map(dot) }); console.log = log;
  drawn += out.length; total += notes.length; sel += out.some((p) => p.id === 1) ? 1 : 0;
}
console.log("ok 随机", runs, "组：画出", (100 * drawn / total).toFixed(1) + "%，选中的画出", (100 * sel / runs).toFixed(1) + "%");

// 时段分隔线碰到批注文字：在那一截断开（上下各留一点），碰不到的整根画
assert.deepStrictEqual(C.cutLine(100, 100, 14, 300, [], 3), [[14, 300]]);
assert.deepStrictEqual(C.cutLine(100, 100, 14, 300, [{ x0: 120, x1: 200, y0: 50, y1: 80 }], 3), [[14, 300]]);
assert.deepStrictEqual(C.cutLine(100, 100, 14, 300, [{ x0: 60, x1: 160, y0: 150, y1: 180 }, { x0: 90, x1: 140, y0: 50, y1: 80 }], 3), [[14, 47], [83, 147], [183, 300]]);
assert.deepStrictEqual(C.cutLine(100, 100, 14, 300, [{ x0: 60, x1: 160, y0: 10, y1: 60 }, { x0: 60, x1: 160, y0: 50, y1: 298 }], 3), []);
// 分隔线能躲就躲：圆点旁边有地方时，文字放到线的一侧，不骑在线上
const flat = wave(600, 300, () => .9), near = [{ id: 1, x: 290, y: 261, maxLead: 110, variants: V(120) }];
const sep = { x0: 300, x1: 300, y0: 14, y1: 280, cost: 45 };
const side = C.placeNotes({ box: box(596, 280), line: flat, notes: near, avoid: near.map(dot), soft: [sep] })[0];
assert(side.x1 < sep.x0 || side.x0 > sep.x1, "骑在分隔线上 " + JSON.stringify(side));
console.log("ok 分隔线");

// 刻度
for (const [lo, hi] of [[760, 870], [1.02, 1.09], [1234000, 1301000], [96.1, 96.9], [0.0011, 0.0019]]) {
  const t = C.niceTicks(lo, hi, 5); assert(t.values.length >= 3 && t.values.length <= 7, JSON.stringify(t)); t.values.forEach((x) => assert(x >= lo - 1e-9 && x <= hi + 1e-9));
  console.log("ok 刻度", lo, hi, t.step, t.values.length, "条，小数", C.stepDecimals(t.step, 4));
}
assert.deepStrictEqual(C.niceTicks(5, 5, 4).values, [5]);
const hrs = (W) => Array.from({ length: 24 }, (_, i) => ({ px: (i + .5) / 24 * W, label: String((i + 19) % 24).padStart(2, "0") + ":00" }));
for (const W of [160, 300, 500, 900]) {
  const t = C.thinTicks(hrs(W), () => 30, 0, W, 16); t.forEach((a, i) => assert(a.x0 >= 0 && a.x1 <= W && (!i || a.x0 - t[i - 1].x1 >= 16)));
  console.log("ok 时间刻度", W, t.map((x) => x.label).join(" "));
}
const al = [{ id: 1, move_pct: -2.1 }, { id: 2, move_pct: -6, follow: true, lead_id: 1 }, { id: 3, move_pct: 5.5 }, { id: 4, move_pct: 5, follow: true, lead_id: 3 }, { id: 5, why: "49 分钟急跌 3.0 个点" }, { id: 6, move_text: "+1.2%" }];
assert.deepStrictEqual(C.pickNotes(al, 1, 2).map((a) => a.id), [1, 3, 5]);
assert.deepStrictEqual(C.pickNotes(al, 6, 2).map((a) => a.id), [6, 2, 3]);
assert.deepStrictEqual(C.pickNotes(al, null, 1).map((a) => a.id), [2]);
console.log("全部通过");
