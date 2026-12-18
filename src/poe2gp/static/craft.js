/* Craft item builder: the mod picker's live parts (tier chips, counter, search, blocked rows).
   Progressive enhancement: without this script the picker is checkboxes + a min-tier select. */
(function () {
  "use strict";
  var DEFAULT_MAX = 3;

  function rows(picker) {
    return Array.prototype.slice.call(picker.querySelectorAll(".fam"));
  }

  function isOn(row) {
    var box = row.querySelector('input[name="target"]');
    return !!(box && box.checked);
  }

  function refresh(picker) {
    var MAX = parseInt(picker.dataset.max, 10) || DEFAULT_MAX;
    var all = rows(picker);
    var ticked = all.filter(isOn);
    var count = { prefix: 0, suffix: 0 };
    ticked.forEach(function (r) { count[r.dataset.side] = (count[r.dataset.side] || 0) + 1; });

    var query = ((picker.querySelector(".cp-search") || {}).value || "").trim().toLowerCase();
    all.forEach(function (row) {
      var box = row.querySelector('input[name="target"]');
      var on = isOn(row);
      row.classList.toggle("fam-on", on);

      // blocked: shares a modifier group with a ticked row, or the side is full
      var reason = "";
      if (!on) {
        var mine = (row.dataset.groups || "").split(" ").filter(Boolean);
        var clash = ticked.filter(function (t) {
          var theirs = (t.dataset.groups || "").split(" ");
          return mine.some(function (g) { return theirs.indexOf(g) >= 0; });
        })[0];
        if (clash) reason = "conflicts with " + clash.dataset.label;
        else if ((count[row.dataset.side] || 0) >= MAX) reason = row.dataset.side + " slots full (" + MAX + "/" + MAX + ")";
      }
      row.classList.toggle("fam-blocked", !!reason);
      if (box) box.disabled = !!reason;
      var note = row.querySelector("[data-reason]");
      if (note) note.textContent = reason;

      // tier chips: everything up to the chosen minimum tier is accepted
      var select = row.querySelector(".fam-min-select");
      var min = select && select.value ? parseInt(select.value, 10) : 0;
      Array.prototype.forEach.call(row.querySelectorAll(".tier-chip"), function (chip) {
        var tier = parseInt(chip.dataset.tier, 10);
        chip.classList.toggle("on", !!min && tier <= min);
        chip.setAttribute("aria-pressed", min === tier ? "true" : "false");
      });

      // search keeps ticked rows visible so a choice is never lost from view
      var hide = !!query && !on && (row.dataset.text || "").indexOf(query) < 0;
      row.hidden = hide;
    });

    Array.prototype.forEach.call(picker.querySelectorAll(".craft-side"), function (side) {
      var any = Array.prototype.some.call(side.querySelectorAll(".fam"), function (r) { return !r.hidden; });
      var none = side.querySelector(".cp-nomatch");
      if (none) none.hidden = any || !query;
    });

    var counter = picker.querySelector("[data-counter]");
    if (counter) {
      var text = "prefixes " + count.prefix + "/" + MAX + ", suffixes " + count.suffix + "/" + MAX;
      if (counter.textContent !== text) counter.textContent = text; // aria-live: only announce changes
      counter.classList.toggle("cp-full", count.prefix >= MAX && count.suffix >= MAX);
    }
  }

  function pickerOf(el) { return el.closest ? el.closest(".craft-picker") : null; }

  document.addEventListener("click", function (e) {
    var chip = e.target.closest && e.target.closest(".tier-chip");
    if (!chip || chip.disabled) return;
    var row = chip.closest(".fam");
    if (!row || row.classList.contains("fam-blocked")) return;
    var select = row.querySelector(".fam-min-select");
    var box = row.querySelector('input[name="target"]');
    if (!select || !box) return;
    var same = select.value === chip.dataset.tier;
    select.value = same ? "" : chip.dataset.tier;
    if (!same) box.checked = true; // choosing a tier means you want this mod
    refresh(pickerOf(row));
  });

  document.addEventListener("change", function (e) {
    var p = pickerOf(e.target);
    if (!p) return;
    var t = e.target;
    if (t.name === "target" && !t.checked) { // unticked: forget its minimum tier
      var sel = t.closest(".fam").querySelector(".fam-min-select");
      if (sel) sel.value = "";
    }
    refresh(p);
  });

  document.addEventListener("input", function (e) {
    if (e.target.classList && e.target.classList.contains("cp-search")) {
      var p = pickerOf(e.target);
      if (p) refresh(p);
    }
  });

  // Enter must not submit a form and lose the picked base or mods: the mod search never submits,
  // the base search / item level fields apply their value live (htmx) instead of reloading
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Enter" || !e.target.closest) return;
    if (e.target.closest(".cp-search")) e.preventDefault();
    else if (e.target.closest("#base-form input")) {
      e.preventDefault();
      if (e.target.id === "ilvl") e.target.blur(); // commits the value -> change -> picker reload
    }
  });

  function init(scope) {
    Array.prototype.forEach.call((scope || document).querySelectorAll(".craft-picker"), refresh);
  }

  document.addEventListener("htmx:afterSwap", function (e) {
    var target = e.detail && e.detail.target;
    if (!target) return;
    init(target);
    if (target.id === "pool" && window.matchMedia("(max-width: 720px)").matches) {
      target.scrollIntoView({ block: "start", behavior: "smooth" });
    }
  });

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", function () { init(); });
  else init();
})();
