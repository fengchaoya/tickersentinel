/* 飞书绑定（首次向导“推送”那一步和设置页“推送”组的“绑定会话”共用）：接口在 web/pages/feishu_bind.py。
   - 左边：飞书开放平台要做的事（GET /api/feishu/guide：建应用、加机器人、开权限、事件选长连接、发布版本），每步带直达链接；飞书 / Lark 国际版切换。
   - 右边：App ID / Secret → [连接] POST /api/feishu/bind/start → 每 1.5 秒轮询 GET /api/feishu/bind/{job}：
     connecting（建长连接）→ waiting（已连接，等读者在飞书里给机器人发一句话）→ got（收到：会话类型、chat_id、发送人）
     → [确认绑定] POST …/confirm（写 FEISHU_CHAT_ID、主人 open_id、可选把推送渠道切到飞书）→ 完成：会话类型、主人说明、[发测试消息] POST /api/feishu/test。
     error（连不上、key 不对、5 分钟没收到消息）显示原因和提示，可以重试；等待中可以取消（POST …/cancel）。
   - 用法：TsenFeishuBind.mount(容器, {readonly, appId, appSecret, askProvider, onSecretsSaved(names), onWrite(), onBound(结果)}) → {destroy()}；
     onWrite：“连接”写了 .env 或 settings.yaml（App ID / Secret、飞书版本）之后调用（宿主页面重读配置的指纹）。
     destroy 时、页面关掉 / 刷新 / 跳走时（pagehide），还在连接 / 等待 / 收到消息没确认的任务会取消（临时长连接随之关掉）。TsenFeishuBind.sendTest(chatId?) → Promise<{ok, text}>。
   - 组件类来自 css/ui.css，布局在 css/feishu-bind.css；文字一律 L("中文")（= tsen.t，英文在 i18n.en.js）。 */
(function () {
  "use strict";
  if (!window.tsen) return;
  var T = window.tsen;
  function L(s, v) { return T.t(s, v); }
  var POLL_MS = 1500;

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
        else if (k === "checked" || k === "disabled" || k === "hidden") e[k] = !!v;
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
  function chatTypeLabel(t) {
    return t === "p2p" ? L("单聊") : t === "group" ? L("群聊") : t === "topic_group" ? L("话题群") : L("会话");
  }
  function mmss(sec) {
    sec = Math.max(0, Math.round(sec));
    var m = Math.floor(sec / 60), s = sec % 60;
    return m + ":" + (s < 10 ? "0" : "") + s;
  }

  function sendTest(chatId) {
    var body = {};
    if (chatId) body.chat_id = chatId;
    return api("POST", "/api/feishu/test", body).then(function (r) {
      if (r.ok && r.data && r.data.ok) return { ok: true, text: r.data.note || L("已发送测试消息，请在飞书里查看。") };
      return { ok: false, text: errText(r) };
    });
  }

  function mount(el, opts) {
    opts = opts || {};
    var S = {
      secrets: {}, domain: "feishu", guide: null, blocked: null, loadError: null,
      appId: opts.appId || "", appSecret: opts.appSecret || "",
      job: null, phase: "idle",  // idle / starting / polling / confirming / done
      error: null, result: null, test: null, provider: true, destroyed: false, timer: null, guideTimer: null
    };
    var readonly = !!opts.readonly;
    var root = h("div", { class: "fb-root" });
    el.textContent = "";
    el.appendChild(root);
    var guideBox = h("div", { class: "fb-guide-steps" });
    var connectBox = h("div", { class: "fb-connect-body" });
    var statusBox = h("div", { class: "fb-status", "aria-live": "polite" });

    function alive() { return !S.destroyed && document.body.contains(root); }
    function active() { return S.phase === "starting" || S.phase === "confirming" || (S.job && (S.job.state === "connecting" || S.job.state === "waiting")); }

    // ───── 载入：密钥状态、飞书版本、清单 ─────
    function load() {
      api("GET", "/api/settings").then(function (r) {
        if (!alive()) return;
        if (r.ok && r.data) {
          (r.data.secrets || []).forEach(function (s) { if (s.name.indexOf("FEISHU_") === 0) S.secrets[s.name] = s; });
          (r.data.fields || []).forEach(function (f) { if (f.key === "notify.feishu_domain" && f.value) S.domain = f.value; });
          readonly = readonly || !!r.data.readonly;
        } else {
          S.loadError = errText(r);
        }
        draw();
        loadGuide();
      });
    }
    function validAppId(v) { return /^[A-Za-z0-9_-]+$/.test(v); }
    function loadGuide() {
      var q = "?domain=" + encodeURIComponent(S.domain);
      var aid = S.appId.trim();
      if (aid && validAppId(aid)) q += "&app_id=" + encodeURIComponent(aid);
      api("GET", "/api/feishu/guide" + q).then(function (r) {
        if (!alive()) return;
        if (r.ok && r.data) { S.guide = r.data; S.blocked = r.data.blocked || null; }
        drawGuide();
        drawStatus();
      });
    }

    // ───── 左边：飞书后台的清单 ─────
    function drawGuide() {
      guideBox.textContent = "";
      var g = S.guide;
      if (!g) {
        add(guideBox, [h("span", { class: "ui-skeleton" }), h("span", { class: "ui-skeleton", style: "width: 70%" })]);
        return;
      }
      var list = h("ol", { class: "fb-steps" });
      (g.steps || []).forEach(function (s, i) {
        list.appendChild(h("li", { class: "fb-step", "data-step": s.key }, [
          h("span", { class: "fb-num", text: String(i + 1) }),
          h("div", { class: "fb-step-text" }, [
            h("div", { class: "fb-step-title" }, [
              h("span", { text: s.title }),
              s.url ? h("a", { class: "ui-link fb-step-link", href: s.url, target: "_blank", rel: "noopener noreferrer", text: L("打开 ↗") }) : null
            ]),
            h("div", { class: "fb-step-detail", text: s.detail })
          ])
        ]));
      });
      guideBox.appendChild(list);
      if (g.permissions && g.permissions.length) {
        guideBox.appendChild(h("div", { class: "fb-perms" }, [
          h("span", { class: "fb-perms-k", text: L("要开的权限") }),
          h("span", { class: "fb-codes" }, g.permissions.map(function (p) { return h("code", { text: p }); })),
          h("span", { class: "fb-perms-k", text: L("要加的事件") }),
          h("span", { class: "fb-codes" }, h("code", { text: g.event }))
        ]));
      }
    }

    function domainSeg() {
      var seg = h("div", { class: "ui-seg", role: "radiogroup", "aria-label": L("飞书版本") });
      [["feishu", L("飞书")], ["lark", L("Lark（国际版）")]].forEach(function (o) {
        seg.appendChild(h("button", { type: "button", role: "radio", "aria-checked": S.domain === o[0] ? "true" : "false", text: o[1],
                                      disabled: active(), onclick: function () {
                                        if (S.domain === o[0]) return;
                                        S.domain = o[0];
                                        Array.prototype.forEach.call(seg.children, function (b) { b.setAttribute("aria-checked", "false"); });
                                        this.setAttribute("aria-checked", "true");
                                        loadGuide();
                                      } }));
      });
      return seg;
    }

    // ───── 右边：App ID / Secret、连接、状态 ─────
    function secretInput(name, kind) {
      var row = S.secrets[name] || {};
      var isId = kind === "id";
      var input = h("input", {
        class: "ui-input ui-input-mono", type: isId ? "text" : "password", autocomplete: "off", spellcheck: "false",
        "data-1p-ignore": "true", "data-lpignore": "true", "data-fb": isId ? "app_id" : "app_secret",
        value: isId ? S.appId : S.appSecret, disabled: readonly || active(),
        placeholder: row.set ? (row.tail ? L("已填 · 末 4 位 {t}（留空 = 不改）", { t: row.tail }) : L("已填（留空 = 不改）")) : (isId ? "cli_…" : L("还没填")),
        oninput: function () {
          if (isId) {
            S.appId = input.value.trim();
            clearTimeout(S.guideTimer);
            S.guideTimer = setTimeout(loadGuide, 400);  // 清单里的直达链接换成这个应用的
          } else S.appSecret = input.value.trim();
        }
      });
      return h("label", { class: "ui-field" }, [
        h("span", { class: "ui-field-label" }, [isId ? "App ID" : "App Secret",
          row.set ? h("span", { class: "ui-badge ui-badge-ok fb-set", text: L("已填") }) : null]),
        input
      ]);
    }

    function draw() {
      root.textContent = "";
      if (S.loadError) {
        root.appendChild(h("div", { class: "ui-banner ui-banner-warn" }, h("span", { class: "ui-banner-text", text: S.loadError })));
      }
      connectBox.textContent = "";
      add(connectBox, [secretInput("FEISHU_APP_ID", "id"), secretInput("FEISHU_APP_SECRET", "secret"),
        h("div", { class: "fb-help", text: L("在“凭证与基础信息”页复制；保存在数据文件夹的 .env，不回显。") })]);
      root.appendChild(h("div", { class: "fb-grid" }, [
        h("section", { class: "fb-guide" }, [
          h("div", { class: "fb-sec-head" }, [h("h3", { class: "fb-sec-title", text: L("在飞书开放平台") }), domainSeg()]),
          guideBox
        ]),
        h("section", { class: "fb-connect" }, [
          h("div", { class: "fb-sec-head" }, h("h3", { class: "fb-sec-title", text: L("连接并绑定会话") })),
          connectBox,
          statusBox
        ])
      ]));
      drawGuide();
      drawStatus();
    }

    function hasKeys() {
      return (S.appId || (S.secrets.FEISHU_APP_ID && S.secrets.FEISHU_APP_ID.set)) &&
             (S.appSecret || (S.secrets.FEISHU_APP_SECRET && S.secrets.FEISHU_APP_SECRET.set));
    }

    function setInputsDisabled() {
      Array.prototype.forEach.call(root.querySelectorAll("[data-fb], .fb-guide .ui-seg button"), function (i) { i.disabled = readonly || active(); });
    }

    function drawStatus() {
      statusBox.textContent = "";
      setInputsDisabled();
      var job = S.job;
      if (S.blocked) {
        statusBox.appendChild(h("div", { class: "ui-banner ui-banner-warn" }, h("span", { class: "ui-banner-text", text: S.blocked })));
      }
      if (S.phase === "done" && S.result) { drawDone(); return; }
      if (S.error) {
        statusBox.appendChild(h("div", { class: "ui-banner ui-banner-bad fb-msg", role: "alert" }, h("span", { class: "ui-banner-text", text: S.error })));
      }
      if (!job || S.phase === "starting") {
        var connect = h("button", { type: "button", class: "ui-btn ui-btn-primary", "data-fb-action": "connect",
                                    disabled: readonly || !!S.blocked || S.phase === "starting", onclick: start },
          S.phase === "starting" ? [h("span", { class: "ui-spinner" }), L("正在连接…")] : L("连接"));
        statusBox.appendChild(h("div", { class: "fb-actions" }, [connect,
          h("span", { class: "fb-hint", text: L("连上以后，去飞书给机器人发一句话：这边会自动记下会话。") })]));
        return;
      }
      var st = job.state;
      if (st === "connecting") {
        statusBox.appendChild(stateBox("muted", h("span", { class: "ui-spinner" }), L("正在建立长连接…"), job.hint, cancelBtn()));
      } else if (st === "waiting") {
        var left = (job.timeout || 300) - (job.elapsed || 0);
        statusBox.appendChild(stateBox("accent", h("span", { class: "ui-dot ui-dot-ok fb-pulse" }),
          job.bot_name ? L("已连接：{bot}", { bot: job.bot_name }) : L("已连接"),
          [h("div", { class: "fb-big", text: L("现在去飞书，给这个机器人发一句话（在群里要 @ 它）。") }),
           h("div", { class: "fb-sub", text: L("还会等 {t}。", { t: mmss(left) }) + (job.reused ? " " + L("用的是正在运行的推送连接。") : "") }),
           job.hint ? h("div", { class: "fb-sub ui-status-warn", text: job.hint }) : null],
          cancelBtn()));
      } else if (st === "got") {
        var c = job.chat || {};
        var group = c.chat_type && c.chat_type !== "p2p";
        var cb = opts.askProvider ? h("input", { type: "checkbox", checked: S.provider, onchange: function () { S.provider = cb.checked; } }) : null;
        statusBox.appendChild(stateBox("ok", h("span", { class: "ui-dot ui-dot-ok" }),
          L("收到了：来自{type}", { type: chatTypeLabel(c.chat_type) }),
          [h("dl", { class: "fb-facts" }, [
            h("dt", { text: L("会话 ID") }), h("dd", null, h("code", { text: c.chat_id || "—" })),
            c.sender_open_id ? h("dt", { text: L("发送人") }) : null, c.sender_open_id ? h("dd", null, h("code", { text: c.sender_open_id })) : null
          ]),
           group ? h("div", { class: "fb-sub", text: L("群聊不会自动记主人（群里谁都能 @ 机器人），机器人在群里只回答主人：确认后到“设置 → 推送”填“飞书主人 open_id”（上面的发送人就是发这句话的人）；或者先用和机器人的单聊绑定一次（会记下你），再绑定这个群。") }) : null,
           cb ? h("label", { class: "fb-check" }, [cb, h("span", { text: L("同时把推送渠道切到飞书") })]) : null],
          h("span", { class: "fb-actions" }, [
            h("button", { type: "button", class: "ui-btn ui-btn-primary", "data-fb-action": "confirm", disabled: readonly || S.phase === "confirming",
                          onclick: confirm }, S.phase === "confirming" ? [h("span", { class: "ui-spinner" }), L("确认绑定")] : L("确认绑定")),
            h("button", { type: "button", class: "ui-btn", text: L("不是这个会话，重新等"), disabled: S.phase === "confirming", onclick: restart })
          ])));
      } else if (st === "error") {
        statusBox.appendChild(stateBox("bad", h("span", { class: "ui-dot ui-dot-bad" }), job.error || L("出错了"),
          [job.detail ? h("div", { class: "fb-detail", text: job.detail }) : null,
           job.hint ? h("div", { class: "fb-sub", text: job.hint }) : null],
          h("button", { type: "button", class: "ui-btn", "data-fb-action": "retry", text: L("重试"), disabled: readonly || !!S.blocked, onclick: restart })));
      }
    }

    function stateBox(kind, icon, title, body, actions) {
      return h("div", { class: "fb-state fb-state-" + kind, "data-state": S.job ? S.job.state : "" }, [
        h("div", { class: "fb-state-h" }, [icon, h("span", { class: "fb-state-title", text: title })]),
        body ? h("div", { class: "fb-state-b" }, body) : null,
        actions ? h("div", { class: "fb-state-f" }, actions) : null
      ]);
    }
    function cancelBtn() {
      return h("button", { type: "button", class: "ui-btn ui-btn-sm", "data-fb-action": "cancel", text: L("取消"), onclick: cancel });
    }

    function drawDone() {
      var r = S.result || {};
      var restart = (r.restart || []).map(function (x) { return x.label; });
      var testBtn = h("button", { type: "button", class: "ui-btn", "data-fb-action": "test", disabled: S.test && S.test.running,
                                  onclick: function () {
                                    S.test = { running: true };
                                    drawStatus();
                                    sendTest().then(function (t) { if (!alive()) return; S.test = t; drawStatus(); });
                                  } }, S.test && S.test.running ? [h("span", { class: "ui-spinner" }), L("发测试消息")] : L("发测试消息"));
      statusBox.appendChild(stateBox("ok", h("span", { class: "ui-dot ui-dot-ok" }),
        L("绑定好了：{type}", { type: r.chat_type_label || chatTypeLabel(r.chat && r.chat.chat_type) }),
        [r.owner_note ? h("div", { class: "fb-sub", text: r.owner_note }) : null,
         r.chat && r.chat.chat_id ? h("div", { class: "fb-sub" }, [L("会话 ID") + L("："), h("code", { text: r.chat.chat_id })]) : null,
         r.note ? h("div", { class: "fb-sub", text: r.note }) : null,
         restart.length ? h("div", { class: "fb-sub ui-status-warn", text: L("要重启盯盘才生效：{names}", { names: restart.join(L("、")) }) }) : null,
         S.test && !S.test.running ? h("div", { class: "fb-sub " + (S.test.ok ? "ui-status-ok" : "ui-status-err"), role: "status", text: S.test.text }) : null],
        h("span", { class: "fb-actions" }, [testBtn,
          h("button", { type: "button", class: "ui-btn ui-btn-ghost", text: L("重新绑定"), onclick: function () {
            S.phase = "idle"; S.job = null; S.result = null; S.test = null; S.error = null; draw();
          } })])));
    }

    // ───── 动作 ─────
    function start() {
      if (readonly || S.blocked || active()) return;
      if (!hasKeys()) { S.error = L("先填 App ID 和 App Secret（飞书开发者后台 → 凭证与基础信息）"); drawStatus(); return; }
      if (S.appId && !validAppId(S.appId)) { S.error = L("App ID 只有字母、数字、下划线和短横线（一般是 cli_ 开头）"); drawStatus(); return; }
      S.error = null; S.phase = "starting"; S.job = null;
      drawStatus();
      var body = { domain: S.domain };
      if (S.appId) body.app_id = S.appId;
      if (S.appSecret) body.app_secret = S.appSecret;
      api("POST", "/api/feishu/bind/start", body).then(function (r) {
        if (!alive()) { if (r.ok && r.data && r.data.id) api("POST", "/api/feishu/bind/" + encodeURIComponent(r.data.id) + "/cancel", {}); return; }
        var wrote = r.data && ((r.data.secrets_saved || []).length || (r.data.settings_saved || []).length);
        if (wrote && opts.onWrite) opts.onWrite();
        if (!r.ok || !r.data || !r.data.id) {
          (r.data && r.data.secrets_saved || []).forEach(function (n) { if (S.secrets[n]) S.secrets[n].set = true; });
          S.phase = "idle"; S.error = errText(r); drawStatus(); return;
        }
        var saved = r.data.secrets_saved || [];
        if (saved.length) {  // App ID / Secret 已写进 .env：输入框清空，显示“已填”
          saved.forEach(function (n) { if (S.secrets[n]) S.secrets[n].set = true; });
          if (saved.indexOf("FEISHU_APP_ID") >= 0 && S.secrets.FEISHU_APP_ID) S.secrets.FEISHU_APP_ID.tail = S.appId.slice(-4);
          if (saved.indexOf("FEISHU_APP_SECRET") >= 0 && S.secrets.FEISHU_APP_SECRET) S.secrets.FEISHU_APP_SECRET.tail = S.appSecret.slice(-4);
          if (opts.onSecretsSaved) opts.onSecretsSaved(saved);
        }
        S.phase = "polling";
        S.job = r.data;
        draw();
        schedule();
      });
    }
    function schedule() {
      clearTimeout(S.timer);
      if (!S.job || S.job.state === "got" || S.job.state === "error") return;
      S.timer = setTimeout(poll, POLL_MS);
    }
    function poll() {
      if (!alive()) { destroy(); return; }
      var id = S.job && S.job.id;
      if (!id) return;
      api("GET", "/api/feishu/bind/" + encodeURIComponent(id)).then(function (r) {
        if (!alive() || !S.job || S.job.id !== id) return;
        if (!r.ok || !r.data) {
          S.job = { id: id, state: "error", error: errText(r) };
          draw();
          return;
        }
        var was = S.job.state;
        S.job = r.data;
        if (was !== S.job.state) draw(); else drawStatus();
        schedule();
      });
    }
    function cancel() {
      var id = S.job && S.job.id;
      clearTimeout(S.timer);
      S.job = null; S.phase = "idle"; S.error = null;
      draw();
      if (id) api("POST", "/api/feishu/bind/" + encodeURIComponent(id) + "/cancel", {});
    }
    function restart() {
      var id = S.job && S.job.id;
      clearTimeout(S.timer);
      var go = function () { S.job = null; S.phase = "idle"; start(); };
      if (id && S.job.state !== "error") api("POST", "/api/feishu/bind/" + encodeURIComponent(id) + "/cancel", {}).then(go);
      else go();
    }
    function confirm() {
      if (!S.job || S.job.state !== "got" || readonly) return;
      S.phase = "confirming"; S.error = null;
      drawStatus();
      var provider = opts.askProvider ? S.provider : opts.setProvider !== false;
      api("POST", "/api/feishu/bind/" + encodeURIComponent(S.job.id) + "/confirm", { provider: provider }).then(function (r) {
        if (!alive()) return;
        if (!r.ok || !r.data || !r.data.ok) {
          S.phase = "polling";
          S.error = errText(r);
          if (r.status === 404) S.job = null;  // 任务没了（网页重启过）：从头来
          draw();
          return;
        }
        S.phase = "done"; S.result = r.data; S.job = null;
        if (S.secrets.FEISHU_CHAT_ID) S.secrets.FEISHU_CHAT_ID.set = true;
        if (T.refreshStatus) T.refreshStatus();
        draw();
        if (opts.onBound) opts.onBound(r.data);
      });
    }

    function pending() {
      return S.job && S.job.id && (S.job.state === "connecting" || S.job.state === "waiting" || S.job.state === "got") ? S.job.id : null;
    }
    function destroy() {
      if (S.destroyed) return;
      S.destroyed = true;
      clearTimeout(S.timer);
      clearTimeout(S.guideTimer);
      window.removeEventListener("pagehide", onPageHide);
      window.removeEventListener("pageshow", onPageShow);
      var id = pending();
      if (id) api("POST", "/api/feishu/bind/" + encodeURIComponent(id) + "/cancel", {});  // 临时长连接随之关掉
    }
    // 刷新、点顶栏跳走、关标签页：页面上已经没有人能点“确认”了，取消任务（keepalive：页面卸载后请求照样发完；
    // sendBeacon 带不了 X-Tsen-Token 头）。从往返缓存（bfcache）回来时任务已经没了，轮询拿到 404 会显示“重新开始”
    function onPageHide() {
      var id = pending();
      if (!id) return;
      clearTimeout(S.timer);
      T.fetch("/api/feishu/bind/" + encodeURIComponent(id) + "/cancel",
              { method: "POST", keepalive: true, headers: { "Content-Type": "application/json" }, body: "{}" }).catch(function () {});
    }
    function onPageShow(e) { if (e.persisted && S.job && !S.destroyed) schedule(); }
    window.addEventListener("pagehide", onPageHide);
    window.addEventListener("pageshow", onPageShow);

    draw();
    load();
    return { destroy: destroy, state: function () { return S.phase === "done" ? "done" : S.job ? S.job.state : S.phase; } };
  }

  window.TsenFeishuBind = { mount: mount, sendTest: sendTest };
})();
