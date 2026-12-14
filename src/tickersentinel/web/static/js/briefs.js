/* 简报存档页的脚本：
   - 列表：月份下拉框改了就提交（日期、搜索按“筛选”或回车）
   - 详情：复制正文（推送时的原文）；← / → 快捷键翻到上一份（更早）/ 下一份（更新） */
(function () {
  "use strict";
  var T = window.tsen || {};

  document.querySelectorAll("form[data-autosubmit] select").forEach(function (sel) {
    sel.addEventListener("change", function () { sel.form.submit(); });
  });

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    return new Promise(function (resolve, reject) {
      // 退路：临时的 textarea + execCommand（老浏览器、非安全上下文）
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand("copy") ? resolve() : reject(new Error("copy")); }
      catch (e) { reject(e); }
      finally { ta.remove(); }
    });
  }

  document.addEventListener("click", function (e) {
    var btn = e.target.closest ? e.target.closest("[data-copy]") : null;
    if (!btn) return;
    var src = document.getElementById(btn.getAttribute("data-copy"));
    if (!src) return;
    copyText(src.value.trim()).then(function () {
      if (T.toast) T.toast(T.t("已复制"));
    }, function () {
      if (T.toast) T.toast(T.t("复制失败：浏览器不允许访问剪贴板"));
    });
  });

  document.addEventListener("keydown", function (e) {
    if (e.defaultPrevented || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
    var t = e.target;
    if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
    var which = e.key === "ArrowLeft" ? "older" : e.key === "ArrowRight" ? "newer" : null;
    if (!which) return;
    var a = document.querySelector('a[data-nav="' + which + '"]');
    if (a) { e.preventDefault(); window.location.href = a.getAttribute("href"); }
  });
})();
