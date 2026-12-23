/* Build planner: tiny helpers on top of htmx. Everything works without it except the
   live paste result (htmx) -- the forms fall back to full page posts. */
(function () {
  "use strict";

  // 1. Pre-select the slot from the "Item Class:" line of the pasted item.
  function slotFor(text, map) {
    var m = /^\s*Item Class:\s*(.+?)\s*$/im.exec(text || "");
    return m ? map[m[1].toLowerCase()] || "" : "";
  }
  function bindPaste() {
    var area = document.getElementById("item-text");
    var select = document.getElementById("item-slot");
    if (!area || !select) return;
    var map = {};
    try { map = JSON.parse(area.getAttribute("data-slot-map") || "{}"); } catch (e) { map = {}; }
    var touched = false;
    select.addEventListener("change", function () { touched = true; });
    function guess() {
      if (touched && select.value) return;
      var slot = slotFor(area.value, map);
      if (!slot) return;
      for (var i = 0; i < select.options.length; i++) {
        if (select.options[i].value === slot) { select.value = slot; return; }
      }
    }
    area.addEventListener("input", guess);
    area.addEventListener("paste", function () { setTimeout(guess, 0); });
    guess();
  }

  // 2. Discard: clear the result box without a request.
  document.addEventListener("click", function (e) {
    var btn = e.target.closest ? e.target.closest("[data-pl-dismiss]") : null;
    if (!btn) return;
    var box = document.querySelector(btn.getAttribute("data-pl-dismiss"));
    if (box) box.innerHTML = "";
  });

  // 3. htmx does not swap 4xx/5xx by default. Our fragments carry the reason: show them.
  document.addEventListener("htmx:beforeSwap", function (e) {
    var d = e.detail;
    if (!d || !d.xhr || !d.target || !(d.target.id === "paste-result" || d.target.id.indexOf("adv-show-") === 0)) return;
    if (d.xhr.status < 400) return;
    if (d.xhr.getResponseHeader("X-Planner-Fragment")) {
      d.shouldSwap = true;
      d.isError = false;
    } else {
      d.shouldSwap = true;
      d.isError = false;
      d.serverResponse = '<div class="pl-alert pl-alert-error" role="alert">That did not work (error ' +
        d.xhr.status + '). Reload the page and try again.</div>';
    }
  });
  document.addEventListener("htmx:sendError", function (e) {
    var box = document.getElementById("paste-result");
    if (box) box.innerHTML = '<div class="pl-alert pl-alert-error" role="alert">Could not reach the server. Check your connection and try again.</div>';
  });

  // 4. Bring a fresh result into view (it sits below the form on phones).
  document.addEventListener("htmx:afterSwap", function (e) {
    var t = e.detail && e.detail.target;
    if (t && t.id === "paste-result" && t.scrollIntoView) t.scrollIntoView({ block: "nearest", behavior: "smooth" });
  });

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", bindPaste);
  else bindPaste();
})();
