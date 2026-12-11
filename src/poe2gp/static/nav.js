/* Header menus (More, user): <details> works without JS; this adds hover-open on
   desktop, one-open-at-a-time, close on outside click / Escape / link activation. */
(function () {
  "use strict";
  var menus = Array.prototype.slice.call(document.querySelectorAll("details.menu"));
  if (!menus.length) return;
  var hoverCapable = window.matchMedia && window.matchMedia("(hover: hover) and (min-width: 721px)");

  function closeAll(except) {
    menus.forEach(function (m) {
      if (m !== except && m.open) m.open = false;
    });
  }

  menus.forEach(function (menu) {
    var timer = null;
    menu.addEventListener("toggle", function () {
      if (menu.open) closeAll(menu);
    });
    menu.addEventListener("pointerenter", function (ev) {
      if (ev.pointerType !== "mouse" || !hoverCapable.matches) return;
      clearTimeout(timer);
      closeAll(menu);
      menu.open = true;
    });
    menu.addEventListener("pointerleave", function (ev) {
      if (ev.pointerType !== "mouse" || !hoverCapable.matches) return;
      clearTimeout(timer);
      timer = setTimeout(function () {
        menu.open = false;
      }, 200);
    });
  });

  menus.forEach(function (menu) {
    var summary = menu.querySelector("summary");
    if (!summary) return;
    summary.addEventListener("click", function (ev) {
      // A mouse click on a hover-opened menu keeps it open instead of toggling it shut.
      if (ev.detail > 0 && hoverCapable.matches && menu.open) {
        ev.preventDefault();
      }
    });
  });

  document.addEventListener("click", function (ev) {
    menus.forEach(function (m) {
      if (m.open && !m.contains(ev.target)) m.open = false;
    });
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Escape") return;
    menus.forEach(function (m) {
      if (!m.open) return;
      m.open = false;
      var summary = m.querySelector("summary");
      if (summary && m.contains(document.activeElement)) summary.focus();
    });
  });
})();
