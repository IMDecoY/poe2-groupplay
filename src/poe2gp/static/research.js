/* Research run page: stop live polling when a poll fails (the page keeps what it has). */
(function () {
  "use strict";
  function stop(evt) {
    var elt = evt.detail && evt.detail.elt;
    if (!elt || elt.id !== "run-events" || !elt.hasAttribute("hx-get")) return;
    // a detached element ends htmx's polling loop; the clone keeps the content without hx-* attrs
    var copy = elt.cloneNode(true);
    ["hx-get", "hx-trigger", "hx-swap"].forEach(function (a) { copy.removeAttribute(a); });
    var note = document.createElement("p");
    note.className = "muted poll-stopped";
    note.setAttribute("role", "status");
    note.textContent = "Live updates stopped (connection problem). Reload the page to resume.";
    copy.insertBefore(note, copy.firstChild);
    elt.replaceWith(copy);
  }
  ["htmx:responseError", "htmx:sendError", "htmx:timeout"].forEach(function (name) {
    document.addEventListener(name, stop);
  });
})();
