/* Item cards: tap toggles on touch devices, hover cards on desktop are kept inside the viewport.
   Progressive enhancement: without this script the cards still show on hover and keyboard focus. */
(function () {
  "use strict";
  var root = document.documentElement;
  root.classList.add("js");
  var NARROW = window.matchMedia("(max-width: 600px)");

  function closeAll(except) {
    var open = document.querySelectorAll(".item-tip.open");
    for (var i = 0; i < open.length; i++) {
      if (open[i] !== except) open[i].classList.remove("open");
    }
  }

  // Place the card with fixed coordinates so table scroll boxes cannot clip it.
  function place(tip) {
    var card = tip.querySelector(".item-card");
    if (!card) return;
    if (NARROW.matches) {
      tip.classList.remove("item-tip-fixed");
      ["left", "top"].forEach(function (p) { card.style.removeProperty(p); });
      return;
    }
    tip.classList.add("item-tip-fixed");
    var prev = card.style.display;
    card.style.display = "block";
    card.style.visibility = "hidden";
    var r = tip.getBoundingClientRect();
    var w = card.offsetWidth, h = card.offsetHeight;
    var left = Math.min(Math.max(4, r.left), Math.max(4, window.innerWidth - w - 4));
    var top = r.bottom + 4;
    if (top + h > window.innerHeight - 4 && r.top - h - 4 > 4) top = r.top - h - 4;
    card.style.left = left + "px";
    card.style.top = Math.max(4, top) + "px";
    card.style.visibility = "";
    card.style.display = prev;
  }

  document.addEventListener("mouseover", function (e) {
    var tip = e.target.closest && e.target.closest(".item-tip");
    if (tip) place(tip);
  });
  document.addEventListener("focusin", function (e) {
    root.classList.remove("tips-hold"); // keyboard users: a focused card is shown again after a scroll
    var tip = e.target.closest && e.target.closest(".item-tip");
    if (tip) place(tip);
  });
  document.addEventListener("click", function (e) {
    // a tap inside an open card (the phone bottom sheet) must not close it
    if (e.target.closest && e.target.closest(".item-card")) return;
    var tip = e.target.closest && e.target.closest(".item-tip");
    if (!tip) { closeAll(null); return; }
    closeAll(tip);
    place(tip);
    tip.classList.toggle("open");
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") closeAll(null);
    if ((e.key === "Enter" || e.key === " ") && e.target.classList &&
        e.target.classList.contains("item-tip")) {
      e.preventDefault();
      closeAll(e.target);
      place(e.target);
      e.target.classList.toggle("open");
    }
  });
  // Desktop: fixed-position cards would drift away from their item, so hide them while the page
  // scrolls (the next pointer move shows the card again at the right place).
  window.addEventListener("scroll", function () {
    if (NARROW.matches) return;
    closeAll(null);
    root.classList.add("tips-hold");
  }, { passive: true });
  document.addEventListener("mousemove", function () {
    if (!root.classList.contains("tips-hold")) return;
    root.classList.remove("tips-hold");
    var hovered = document.querySelectorAll(".item-tip:hover");
    for (var i = 0; i < hovered.length; i++) place(hovered[i]);
  }, { passive: true });
})();
