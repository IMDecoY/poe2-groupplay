/* Passive skill tree viewer (T33 / U1). Vanilla JS, no dependencies.
 *
 * Finds <div class="passive-tree" data-version="0_5" data-nodes="1,2,3" data-ascendancy="Ritualist"
 * data-class="Huntress">, lazily fetches /static/tree/<version>.json (see poe2gp/tree.py for the format)
 * and renders ONE <svg> with a single transform on a <g>. Nodes and edges are merged into a handful of
 * <path>s (one per kind/state), so a pan or zoom only changes one transform attribute. Hit testing for
 * the hover/tap card uses a spatial grid instead of per-node DOM elements.
 *
 * Optional change view (planner): data-added="1,2" data-removed="3" data-focus="1,2,3" draws the added
 * nodes (incl. the path PoB takes) green with a "+", the removed ones red with a "−", and zooms to them.
 * Quest-reward passives (7th element {q:true}) are drawn as purple hexagon rings: free, never connected.
 *
 * Ascendancies sit on a ring far outside the main tree. In "fit" mode the build's own ascendancy is shown
 * as an inset next to the allocated passives; "full tree" shows it at its real position.
 */
(function () {
  "use strict";
  if (window.__poeTreeLoaded) return;
  window.__poeTreeLoaded = true;

  var SVGNS = "http://www.w3.org/2000/svg";
  var CELL = 300; // hit-test grid cell, tree units
  var TYPES = ["small", "notable", "keystone", "socket", "start", "ascstart"];
  var TYPE_LABEL = ["", "Notable passive", "Keystone", "Jewel socket", "Class start", "Ascendancy start"];
  var RADIUS = [52, 90, 135, 90, 200, 120]; // node radius per type, tree units
  var cache = {};

  function el(name, attrs, parent) {
    var node = document.createElementNS(SVGNS, name);
    for (var key in attrs || {}) node.setAttribute(key, attrs[key]);
    if (parent) parent.appendChild(node);
    return node;
  }

  function html(tag, cls, text, parent) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    if (parent) parent.appendChild(node);
    return node;
  }

  // rev (data-rev, the file's mtime) changes the URL whenever the bundled tree file is rewritten,
  // so the day-long browser cache never serves a stale file
  function loadTree(version, rev) {
    var key = version + "@" + rev;
    if (!cache[key]) {
      var url = "/static/tree/" + encodeURIComponent(version) + ".json" + (rev ? "?v=" + encodeURIComponent(rev) : "");
      cache[key] = fetch(url).then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      });
    }
    return cache[key];
  }

  // --- node shapes as path data (filled), centred on x,y ------------------------------------------------
  function circle(x, y, r) {
    return "M" + (x - r) + " " + y + "a" + r + " " + r + " 0 1 0 " + 2 * r + " 0a" + r + " " + r + " 0 1 0 " + -2 * r + " 0z";
  }

  function diamond(x, y, r) {
    return "M" + x + " " + (y - r) + "l" + r + " " + r + "l" + -r + " " + r + "l" + -r + " " + -r + "z";
  }

  function square(x, y, r) {
    return "M" + (x - r) + " " + (y - r) + "h" + 2 * r + "v" + 2 * r + "h" + -2 * r + "z";
  }

  function hexagon(x, y, r) {
    var d = "";
    for (var i = 0; i < 6; i++) {
      var a = (Math.PI / 3) * i;
      d += (i ? "L" : "M") + (x + r * Math.cos(a)).toFixed(0) + " " + (y + r * Math.sin(a)).toFixed(0);
    }
    return d + "z";
  }

  function shape(type, x, y) {
    var r = RADIUS[type];
    if (type === 1) return diamond(x, y, r);
    if (type === 2) return square(x, y, r);
    if (type === 3) return circle(x, y, r) + circle(x, y, r * 0.55); // ring (even-odd fill)
    if (type === 4) return circle(x, y, r) + circle(x, y, r * 0.65);
    if (type === 5) return hexagon(x, y, r);
    return circle(x, y, r);
  }

  function questShape(x, y) {
    var r = RADIUS[1] * 1.3;
    return hexagon(x, y, r) + hexagon(x, y, r * 0.55);
  }

  function isQuest(n) {
    return !!(n[7] && n[7].q);
  }

  // drawn radius of a node (quest rewards are bigger hexagon rings)
  function nodeRadius(n) {
    return isQuest(n) ? RADIUS[1] * 1.3 : RADIUS[n[3]];
  }

  function idSet(text) {
    var out = {};
    (text || "").split(",").forEach(function (t) { t = t.trim(); if (t) out[t] = true; });
    return out;
  }

  var ATTR_NAME = { str: "Strength", dex: "Dexterity", int: "Intelligence" };

  // "12:str:int,40::dex" -> { "12": {from: "str", to: "int"}, "40": {from: "", to: "dex"} }
  function switchSet(text) {
    var out = {};
    (text || "").split(",").forEach(function (t) {
      var p = t.trim().split(":");
      if (p.length === 3 && p[0]) out[p[0]] = { from: p[1], to: p[2] };
    });
    return out;
  }

  function switchText(sw) {
    var to = ATTR_NAME[sw.to] || "another attribute";
    return sw.from && ATTR_NAME[sw.from] ? ATTR_NAME[sw.from] + " → " + to : "Switch to " + to;
  }

  function edgePath(a, b, r) {
    var d = "M" + a[1] + " " + a[2];
    if (r) d += "A" + Math.abs(r) + " " + Math.abs(r) + " 0 0 " + (r > 0 ? 1 : 0) + " " + b[1] + " " + b[2];
    else d += "L" + b[1] + " " + b[2];
    return d;
  }

  // --- one viewer ---------------------------------------------------------------------------------------
  function Viewer(host, data) {
    this.host = host;
    this.data = data;
    this.alloc = {};
    var ids = (host.getAttribute("data-nodes") || "").split(",");
    for (var i = 0; i < ids.length; i++) if (ids[i].trim()) this.alloc[ids[i].trim()] = true;
    this.added = idSet(host.getAttribute("data-added"));
    this.removed = idSet(host.getAttribute("data-removed"));
    this.focusIds = idSet(host.getAttribute("data-focus"));
    this.switched = switchSet(host.getAttribute("data-switched"));
    this.hasChanges = Object.keys(this.added).length + Object.keys(this.removed).length + Object.keys(this.switched).length > 0;
    this.view = { k: 1, tx: 0, ty: 0 };
    this.mode = this.hasChanges ? "focus" : "fit";
    this.touched = false;
    this.offsets = []; // per shown ascendancy: {idx, dx, dy}
    this.build();
  }

  Viewer.prototype.build = function () {
    var self = this;
    var data = this.data;
    var host = this.host;
    host.textContent = "";
    var wrap = html("div", "pt-wrap");
    host.parentNode.insertBefore(wrap, host);
    this.wrap = wrap;
    var bar = html("div", "pt-bar", null, wrap);
    var buttons = [["fit", "Fit", "Fit to the allocated passives"], ["in", "+", "Zoom in"], ["out", "−", "Zoom out"], ["full", "Full tree", "Show the whole tree"]];
    if (this.hasChanges) buttons.unshift(["focus", "Changes", "Zoom to the changed passives"]);
    buttons.forEach(function (b) {
      var btn = html("button", "pt-btn", b[1], bar);
      btn.type = "button";
      btn.setAttribute("aria-label", b[2]);
      btn.addEventListener("click", function () { self.command(b[0]); });
    });
    this.count = html("span", "pt-count", "", bar);
    wrap.appendChild(host);
    host.classList.add("pt-ready");

    // node tables
    var byId = {};
    this.nodes = data.nodes;
    for (var i = 0; i < data.nodes.length; i++) byId[data.nodes[i][0]] = data.nodes[i];
    this.byId = byId;
    var shown = {};
    var own = host.getAttribute("data-ascendancy") || "";
    data.ascs.forEach(function (a, idx) { if (a.name === own) shown[idx] = true; });
    var nAlloc = 0;
    data.nodes.forEach(function (n) {
      if (self.alloc[n[0]] || self.added[n[0]]) {
        if (self.alloc[n[0]]) nAlloc++;
        if (n[6] >= 0) shown[n[6]] = true;
      }
    });
    this.shown = shown;
    this.count.textContent = nAlloc + " allocated";
    if (this.hasChanges) {
      this.count.textContent += " · + " + Object.keys(this.added).length + " / − " + Object.keys(this.removed).length;
      if (Object.keys(this.switched).length) this.count.textContent += " / ↔ " + Object.keys(this.switched).length;
    }

    // svg
    var svg = el("svg", { "class": "pt-svg", focusable: "false", "aria-hidden": "true" });
    this.svg = svg;
    this.vp = el("g", {}, svg);
    this.mainG = el("g", {}, this.vp);
    this.ascG = el("g", {}, this.vp);
    this.draw(this.mainG, false);
    this.drawAscs();
    this.hoverRing = el("circle", { "class": "pt-hover", r: 0, display: "none" }, this.vp);
    host.appendChild(svg);
    this.card = html("div", "item-card pt-card", null, wrap);
    this.card.setAttribute("role", "tooltip");
    this.buildGrid();
    this.bindEvents();
    var size = this.size();
    this.fitAll = this.fitScale(this.data.bounds, size, 0.02);
    this.minK = this.fitAll * 0.7;
    this.maxK = 1.2;
    this.layoutFit();
    if (this.hasChanges) this.focus(); else this.fit();
    if (window.ResizeObserver) {
      var ro = new ResizeObserver(function () {
        if (!host.isConnected) { ro.disconnect(); return; }  // swapped out by htmx
        if (!self.touched) self.command(self.mode);
      });
      ro.observe(host);
    }
  };

  // Adds the merged paths for the main tree (asc=false) or one ascendancy's node list.
  Viewer.prototype.draw = function (g, asc, filter) {
    var self = this;
    var dimNodes = ["", "", "", "", "", ""];
    var allocNodes = ["", "", "", "", "", ""];
    var addNodes = "";
    var remNodes = "";
    var dimQuest = "";
    var allocQuest = "";
    var dimEdges = "";
    var allocEdges = "";
    var addEdges = "";
    var remEdges = "";
    this.nodes.forEach(function (n) {
      var isAsc = n[6] >= 0;
      if (isAsc !== asc || (filter && !filter(n))) return;
      var id = n[0];
      if (self.added[id]) addNodes += shape(n[3], n[1], n[2]);
      else if (self.removed[id]) remNodes += shape(n[3], n[1], n[2]);
      else if (isQuest(n)) {
        if (self.alloc[id]) allocQuest += questShape(n[1], n[2]);
        else dimQuest += questShape(n[1], n[2]);
      } else if (self.alloc[id]) allocNodes[n[3]] += shape(n[3], n[1], n[2]);
      else dimNodes[n[3]] += shape(n[3], n[1], n[2]);
    });
    this.data.edges.forEach(function (e) {
      var a = self.byId[e[0]];
      var b = self.byId[e[1]];
      if (!a || !b || (a[6] >= 0) !== asc || (filter && !filter(a))) return;
      var d = edgePath(a, b, e[2]);
      var onA = self.alloc[e[0]] || self.added[e[0]];
      var onB = self.alloc[e[1]] || self.added[e[1]];
      if ((self.removed[e[0]] || self.removed[e[1]]) && self.alloc[e[0]] && self.alloc[e[1]]) remEdges += d;
      else if ((self.added[e[0]] || self.added[e[1]]) && onA && onB && !self.removed[e[0]] && !self.removed[e[1]]) addEdges += d;
      else if (self.alloc[e[0]] && self.alloc[e[1]]) allocEdges += d;
      else dimEdges += d;
    });
    var pre = asc ? "pt-asc " : "";
    // All lines first, then the change marks, then every node on top: a mark or glyph never
    // covers a passive (the one to take included).
    if (dimEdges) el("path", { "class": pre + "pt-edge", d: dimEdges }, g);
    if (allocEdges) el("path", { "class": pre + "pt-edge pt-on", d: allocEdges }, g);
    if (remEdges) el("path", { "class": pre + "pt-edge pt-rem", d: remEdges }, g);
    if (addEdges) el("path", { "class": pre + "pt-edge pt-add", d: addEdges }, g);
    this.drawMarks(g, asc, filter);
    for (var t = 0; t < 6; t++) {
      if (dimNodes[t]) el("path", { "class": pre + "pt-node pt-t" + t, "fill-rule": "evenodd", d: dimNodes[t] }, g);
    }
    if (dimQuest) el("path", { "class": pre + "pt-node pt-quest", "fill-rule": "evenodd", d: dimQuest }, g);
    for (t = 0; t < 6; t++) {
      if (allocNodes[t]) el("path", { "class": pre + "pt-node pt-on pt-t" + t, "fill-rule": "evenodd", d: allocNodes[t] }, g);
    }
    if (allocQuest) el("path", { "class": pre + "pt-node pt-quest pt-on", "fill-rule": "evenodd", d: allocQuest }, g);
    if (remNodes) el("path", { "class": pre + "pt-node pt-rem", "fill-rule": "evenodd", d: remNodes }, g);
    if (addNodes) el("path", { "class": pre + "pt-node pt-add", "fill-rule": "evenodd", d: addNodes }, g);
  };

  // A ring and a "+" / "−" glyph on every changed main-tree node: colour is not the only signal.
  // Drawn inside the main tree group or an ascendancy group, so inset placement moves them along.
  Viewer.prototype.drawMarks = function (parent, asc, filter) {
    if (!this.hasChanges) return;
    var self = this;
    var g = el("g", { "class": "pt-marks" }, parent);
    this.nodes.forEach(function (n) {
      var kind = self.added[n[0]] ? "add" : self.removed[n[0]] ? "rem" : self.switched[n[0]] ? "sw" : "";
      if (!kind || (n[6] >= 0) !== asc || (filter && !filter(n))) return;
      var r = RADIUS[n[3]];
      el("circle", { "class": "pt-mark pt-mark-" + kind, cx: n[1], cy: n[2], r: r * 2.3 }, g);
      var glyph = el("text", { "class": "pt-glyph pt-glyph-" + kind, x: n[1] + r * 2.6, y: n[2] - r * 1.6 }, g);
      glyph.textContent = kind === "add" ? "+" : kind === "rem" ? "−" : "↔";
    });
  };

  // One <g> per shown ascendancy so each can be moved as a unit (inset placement).
  Viewer.prototype.drawAscs = function () {
    var self = this;
    this.ascGroups = [];
    Object.keys(this.shown).forEach(function (key) {
      var idx = +key;
      var info = self.data.ascs[idx];
      var g = el("g", { "class": "pt-ascg" }, self.ascG);
      var b = info.bounds;
      var pad = 260;
      el("rect", { "class": "pt-asc-bg", x: b[0] - pad, y: b[1] - pad - 170, width: b[2] - b[0] + 2 * pad, height: b[3] - b[1] + 2 * pad + 170, rx: 120 }, g);
      var title = el("text", { "class": "pt-asc-title", x: (b[0] + b[2]) / 2, y: b[1] - pad + 120, "text-anchor": "middle" }, g);
      title.textContent = info.name;
      self.draw(g, true, function (n) { return n[6] === idx; });
      self.ascGroups.push({ idx: idx, g: g, dx: 0, dy: 0, bounds: [b[0] - pad, b[1] - pad - 170, b[2] + pad, b[3] + pad] });
    });
  };

  // --- layout ---------------------------------------------------------------------------------------------
  Viewer.prototype.allocBounds = function () {
    var minx = Infinity, miny = Infinity, maxx = -Infinity, maxy = -Infinity;
    var start = this.data.starts[this.host.getAttribute("data-class") || ""];
    var any = false;
    for (var i = 0; i < this.nodes.length; i++) {
      var n = this.nodes[i];
      if (n[6] >= 0 || !(this.alloc[n[0]] || this.added[n[0]] || n[0] === start)) continue;
      any = true;
      if (n[1] < minx) minx = n[1];
      if (n[1] > maxx) maxx = n[1];
      if (n[2] < miny) miny = n[2];
      if (n[2] > maxy) maxy = n[2];
    }
    if (!any) return this.data.bounds.slice();
    var pad = 220;
    return [minx - pad, miny - pad, maxx + pad, maxy + pad];
  };

  // Inset placement: ascendancy boxes go right of (or below, for wide builds) the allocated passives.
  Viewer.prototype.layoutFit = function () {
    var b = this.allocBounds();
    var w = b[2] - b[0];
    var h = b[3] - b[1];
    var gap = 500;
    var right = w <= h * 1.3;
    var x = b[2] + gap;
    var y = b[3] + gap;
    var box = b.slice();
    var groups = this.ascGroups;
    var total = 0;
    groups.forEach(function (a) { total += right ? a.bounds[3] - a.bounds[1] : a.bounds[2] - a.bounds[0]; });
    var cursor = right ? b[1] + (h - total - gap * (groups.length - 1)) / 2 : b[0] + (w - total - gap * (groups.length - 1)) / 2;
    groups.forEach(function (a) {
      var ab = a.bounds;
      if (right) {
        a.dx = x - ab[0];
        a.dy = cursor - ab[1];
        cursor += ab[3] - ab[1] + gap;
      } else {
        a.dx = cursor - ab[0];
        a.dy = y - ab[1];
        cursor += ab[2] - ab[0] + gap;
      }
      box[0] = Math.min(box[0], ab[0] + a.dx);
      box[1] = Math.min(box[1], ab[1] + a.dy);
      box[2] = Math.max(box[2], ab[2] + a.dx);
      box[3] = Math.max(box[3], ab[3] + a.dy);
    });
    this.fitBox = box;
  };

  Viewer.prototype.placeAscs = function (inset) {
    this.ascGroups.forEach(function (a) {
      var dx = inset ? a.dx : 0;
      var dy = inset ? a.dy : 0;
      a.ox = dx;
      a.oy = dy;
      a.g.setAttribute("transform", "translate(" + dx + " " + dy + ")");
    });
    this.buildGrid();
  };

  Viewer.prototype.size = function () {
    var r = this.host.getBoundingClientRect();
    return { w: Math.max(r.width, 100), h: Math.max(r.height, 100) };
  };

  Viewer.prototype.fitScale = function (b, size, margin) {
    var w = Math.max(b[2] - b[0], 200);
    var h = Math.max(b[3] - b[1], 200);
    return Math.min(size.w / (w * (1 + 2 * margin)), size.h / (h * (1 + 2 * margin)));
  };

  Viewer.prototype.showBox = function (box, inset) {
    this.placeAscs(inset);
    var size = this.size();
    var k = Math.min(this.fitScale(box, size, 0.05), this.maxK);
    this.view.k = k;
    this.view.tx = size.w / 2 - ((box[0] + box[2]) / 2) * k;
    this.view.ty = size.h / 2 - ((box[1] + box[3]) / 2) * k;
    this.apply();
  };

  Viewer.prototype.fit = function () {
    this.mode = "fit";
    this.layoutFit();
    this.showBox(this.fitBox, true);
  };

  // Zoom to the changed passives (a minimum span keeps some surrounding tree visible).
  Viewer.prototype.focus = function () {
    this.mode = "focus";
    this.layoutFit();
    var ids = Object.keys(this.focusIds).length ? this.focusIds : {};
    if (!Object.keys(ids).length) {
      for (var a in this.added) ids[a] = true;
      for (var r in this.removed) ids[r] = true;
      for (var s in this.switched) ids[s] = true;
    }
    var minx = Infinity, miny = Infinity, maxx = -Infinity, maxy = -Infinity;
    for (var i = 0; i < this.nodes.length; i++) {
      var n = this.nodes[i];
      if (n[6] >= 0 || !ids[n[0]]) continue;
      minx = Math.min(minx, n[1]); maxx = Math.max(maxx, n[1]);
      miny = Math.min(miny, n[2]); maxy = Math.max(maxy, n[2]);
    }
    if (minx === Infinity) { this.fit(); return; }
    var pad = 450;
    var w = Math.max(maxx - minx + 2 * pad, 2600);
    var h = Math.max(maxy - miny + 2 * pad, 1800);
    var cx = (minx + maxx) / 2;
    var cy = (miny + maxy) / 2;
    this.showBox([cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2], true);
  };

  Viewer.prototype.full = function () {
    this.mode = "full";
    var box = this.data.bounds.slice();
    this.ascGroups.forEach(function (a) { // ascendancies sit on a ring outside the main tree
      box = [Math.min(box[0], a.bounds[0]), Math.min(box[1], a.bounds[1]), Math.max(box[2], a.bounds[2]), Math.max(box[3], a.bounds[3])];
    });
    this.showBox(box, false);
  };

  Viewer.prototype.command = function (name) {
    this.hideCard();
    if (name === "focus" && this.hasChanges) { this.touched = false; this.focus(); }
    else if (name === "fit" || name === "focus") { this.touched = false; this.fit(); }
    else if (name === "full") { this.touched = false; this.full(); }
    else {
      var s = this.size();
      this.zoomAt(s.w / 2, s.h / 2, name === "in" ? 1.5 : 1 / 1.5);
      this.touched = true;
    }
  };

  // --- view transform -------------------------------------------------------------------------------------
  Viewer.prototype.apply = function () {
    var v = this.view;
    this.vp.setAttribute("transform", "translate(" + v.tx.toFixed(2) + " " + v.ty.toFixed(2) + ") scale(" + v.k.toFixed(5) + ")");
  };

  Viewer.prototype.zoomAt = function (cx, cy, factor) {
    var v = this.view;
    var k = Math.max(this.minK, Math.min(this.maxK, v.k * factor));
    factor = k / v.k;
    v.tx = cx - (cx - v.tx) * factor;
    v.ty = cy - (cy - v.ty) * factor;
    v.k = k;
    this.apply();
  };

  Viewer.prototype.toTree = function (clientX, clientY) {
    var r = this.host.getBoundingClientRect();
    return { x: (clientX - r.left - this.view.tx) / this.view.k, y: (clientY - r.top - this.view.ty) / this.view.k };
  };

  // --- hit testing ----------------------------------------------------------------------------------------
  Viewer.prototype.buildGrid = function () {
    var main = {};
    var asc = [];
    var self = this;
    function put(grid, n, ox, oy) {
      var key = Math.floor((n[1] + ox) / CELL) + "," + Math.floor((n[2] + oy) / CELL);
      (grid[key] = grid[key] || []).push(n);
    }
    this.mainGrid = main;
    this.ascGrids = [];
    this.nodes.forEach(function (n) { if (n[6] < 0) put(main, n, 0, 0); });
    this.ascGroups.forEach(function (a) {
      var grid = {};
      self.nodes.forEach(function (n) { if (n[6] === a.idx) put(grid, n, a.ox || 0, a.oy || 0); });
      asc.push({ g: a, grid: grid });
    });
    this.ascGrids = asc;
  };

  function nearest(grid, x, y, reach, best, ox, oy) {
    var cx = Math.floor(x / CELL);
    var cy = Math.floor(y / CELL);
    var span = Math.ceil(reach / CELL);
    for (var i = cx - span; i <= cx + span; i++) {
      for (var j = cy - span; j <= cy + span; j++) {
        var list = grid[i + "," + j];
        if (!list) continue;
        for (var q = 0; q < list.length; q++) {
          var n = list[q];
          var d = Math.hypot(n[1] + ox - x, n[2] + oy - y);
          var r = Math.max(nodeRadius(n) * 1.6, reach);
          if (d <= r && d < best.d) { best.d = d; best.n = n; best.ox = ox; best.oy = oy; }
        }
      }
    }
  }

  Viewer.prototype.hit = function (clientX, clientY) {
    var p = this.toTree(clientX, clientY);
    var reach = 14 / this.view.k; // ~14 screen px
    var best = { d: Infinity, n: null, ox: 0, oy: 0 };
    nearest(this.mainGrid, p.x, p.y, reach, best, 0, 0);
    this.ascGrids.forEach(function (a) { nearest(a.grid, p.x, p.y, reach, best, a.g.ox || 0, a.g.oy || 0); });
    return best.n ? best : null;
  };

  // --- card -----------------------------------------------------------------------------------------------
  Viewer.prototype.showCard = function (hit, clientX, clientY) {
    var n = hit.n;
    var card = this.card;
    card.textContent = "";
    var head = html("div", "ic-head pt-head", null, card);
    var sw = this.switched[n[0]];
    html("span", "ic-name", sw ? switchText(sw) : n[4] || "(unnamed)", head);
    var label = TYPE_LABEL[n[3]];
    if (n[6] >= 0) label = (label ? label + " · " : "") + this.data.ascs[n[6]].name;
    if (label) html("span", "ic-base", label, head);
    if (n[5] && n[5].length) {
      var block = html("div", "ic-block", null, card);
      n[5].forEach(function (line) { html("span", "ic-mod", line, block); });
    }
    if (isQuest(n)) html("div", "pt-badge pt-badge-quest", "quest reward: free, no point spent", card);
    if (n[7] && n[7].options && n[7].options.length) {
      var opts = html("div", "ic-block", null, card);
      html("span", "ic-note", "Choose one:", opts);
      n[7].options.forEach(function (o) { html("span", "ic-mod", o.name + (o.stats && o.stats.length ? ": " + o.stats.join("; ") : ""), opts); });
    }
    if (this.added[n[0]]) html("div", "pt-badge pt-badge-add", "+ will be allocated", card);
    else if (this.removed[n[0]]) html("div", "pt-badge pt-badge-rem", "− will be removed", card);
    else if (sw) html("div", "pt-badge pt-badge-sw", "↔ will switch to " + (ATTR_NAME[sw.to] || "another attribute"), card);
    else if (this.alloc[n[0]]) html("div", "pt-badge", "allocated", card);
    card.classList.add("show");
    this.hoverRing.setAttribute("cx", n[1] + hit.ox);
    this.hoverRing.setAttribute("cy", n[2] + hit.oy);
    this.hoverRing.setAttribute("r", nodeRadius(n) * 1.9);
    this.hoverRing.removeAttribute("display");
    this.cardNode = n[0];
    if (window.matchMedia && window.matchMedia("(max-width: 600px)").matches) {
      card.style.left = card.style.top = ""; // bottom sheet, see app.css
      return;
    }
    var r = this.wrap.getBoundingClientRect();
    var x = clientX - r.left + 16;
    var y = clientY - r.top + 16;
    x = Math.max(4, Math.min(x, r.width - card.offsetWidth - 4));
    if (y + card.offsetHeight > r.height) y = Math.max(4, clientY - r.top - card.offsetHeight - 12);
    card.style.left = x + "px";
    card.style.top = y + "px";
  };

  Viewer.prototype.hideCard = function () {
    this.card.classList.remove("show");
    this.hoverRing.setAttribute("display", "none");
    this.cardNode = null;
  };

  // --- events ---------------------------------------------------------------------------------------------
  Viewer.prototype.bindEvents = function () {
    var self = this;
    var host = this.host;
    var pointers = {};
    var drag = null;
    var pinch = null;

    function count() { return Object.keys(pointers).length; }

    function pinchState() {
      var ids = Object.keys(pointers);
      var a = pointers[ids[0]];
      var b = pointers[ids[1]];
      return { d: Math.hypot(a.x - b.x, a.y - b.y) || 1, x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
    }

    host.addEventListener("pointerdown", function (e) {
      if (e.pointerType === "mouse" && e.button !== 0) return;
      pointers[e.pointerId] = { x: e.clientX, y: e.clientY };
      try { host.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
      if (count() === 1) drag = { x: e.clientX, y: e.clientY, moved: 0, t: Date.now() };
      else if (count() === 2) { pinch = pinchState(); drag = null; }
    });

    host.addEventListener("pointermove", function (e) {
      var p = pointers[e.pointerId];
      if (!p) {
        if (e.pointerType === "mouse") self.hover(e);
        return;
      }
      var dx = e.clientX - p.x;
      var dy = e.clientY - p.y;
      p.x = e.clientX;
      p.y = e.clientY;
      if (count() === 2 && pinch) {
        var now = pinchState();
        var r = host.getBoundingClientRect();
        self.view.tx += now.x - pinch.x;
        self.view.ty += now.y - pinch.y;
        self.zoomAt(now.x - r.left, now.y - r.top, now.d / pinch.d);
        pinch = now;
        self.touched = true;
        self.hideCard();
      } else if (drag) {
        drag.moved += Math.abs(dx) + Math.abs(dy);
        if (drag.moved > 6) {
          self.view.tx += dx;
          self.view.ty += dy;
          self.apply();
          self.touched = true;
          if (self.cardNode != null) self.hideCard();
        }
      }
    });

    function up(e) {
      if (!pointers[e.pointerId]) return;
      delete pointers[e.pointerId];
      if (count() < 2) pinch = null;
      if (drag && count() === 0) {
        var tap = drag.moved <= 6 && Date.now() - drag.t < 600;
        drag = null;
        if (tap && e.type === "pointerup") {
          var h = self.hit(e.clientX, e.clientY);
          if (h && h.n[0] !== self.cardNode) self.showCard(h, e.clientX, e.clientY);
          else self.hideCard();
        }
      }
    }
    host.addEventListener("pointerup", up);
    host.addEventListener("pointercancel", up);

    host.addEventListener("pointerleave", function (e) {
      if (e.pointerType === "mouse" && !pointers[e.pointerId]) self.hideCard();
    });

    // The wheel zooms only after the tree was clicked/tapped/focused (or with Ctrl/Meta held),
    // so scrolling the page with the cursor over the tree still scrolls the page.
    var active = false;
    function setActive(on) {
      active = on;
      host.classList.toggle("pt-active", on);
    }
    host.addEventListener("pointerdown", function () { setActive(true); });
    host.addEventListener("focusin", function () { setActive(true); });
    host.addEventListener("focusout", function () { setActive(false); });
    host.addEventListener("pointerleave", function (e) {
      if (e.pointerType === "mouse") setActive(false);
    });
    function outside(e) {
      if (!host.isConnected) { document.removeEventListener("pointerdown", outside); return; }
      if (!host.contains(e.target)) setActive(false);
    }
    document.addEventListener("pointerdown", outside);
    var hint = html("div", "pt-hint", "Click the tree to zoom with the wheel", host);
    hint.setAttribute("aria-hidden", "true");

    host.addEventListener("wheel", function (e) {
      if (!active && !e.ctrlKey && !e.metaKey) return;  // let the page scroll
      e.preventDefault();
      var r = host.getBoundingClientRect();
      var unit = e.deltaMode === 1 ? 16 : 1;
      self.zoomAt(e.clientX - r.left, e.clientY - r.top, Math.exp(-e.deltaY * unit * 0.0016));
      self.touched = true;
      self.hideCard();
    }, { passive: false });
  };

  Viewer.prototype.hover = function (e) {
    var h = this.hit(e.clientX, e.clientY);
    if (h) {
      if (h.n[0] !== this.cardNode) this.showCard(h, e.clientX, e.clientY);
    } else if (this.cardNode != null) this.hideCard();
  };

  // --- bootstrapping --------------------------------------------------------------------------------------
  function start(host) {
    if (host.getAttribute("data-ready")) return;
    host.setAttribute("data-ready", "1");
    var version = host.getAttribute("data-version") || "";
    loadTree(version, host.getAttribute("data-rev") || "").then(function (data) {
      new Viewer(host, data);
    }).catch(function () {
      host.textContent = "Passive tree data for version " + version + " is not available.";
      host.classList.add("pt-error");
    });
  }

  function init(root) {
    var scope = root || document;
    var hosts = Array.prototype.slice.call(scope.querySelectorAll(".passive-tree:not([data-ready])"));
    // an element swapped in by htmx can itself be the tree host
    if (scope.matches && scope.matches(".passive-tree:not([data-ready])")) hosts.unshift(scope);
    var observer = null;
    if ("IntersectionObserver" in window) {
      observer = new IntersectionObserver(function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting) {
            observer.unobserve(entry.target);
            start(entry.target);
          }
        });
      }, { rootMargin: "300px" });
    }
    for (var i = 0; i < hosts.length; i++) {
      if (observer) observer.observe(hosts[i]);
      else start(hosts[i]);
    }
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", function () { init(); });
  else init();
  document.body && document.body.addEventListener("htmx:afterSettle", function (e) { init(e.target); });
})();
