/* Layout behaviours for the local UI: density, tabs, table filter/sort, split panes,
   diagram pan/zoom. No dependencies; every feature degrades to plain HTML without it. */
(function () {
  "use strict";
  var root = document.documentElement;
  var store = {
    get: function (k) { try { return window.localStorage.getItem(k); } catch (e) { return null; } },
    set: function (k, v) { try { window.localStorage.setItem(k, v); } catch (e) { /* private mode */ } }
  };
  if (store.get("d365.density") === "compact") root.classList.add("compact");

  function each(el, sel, fn) {
    if (el.matches && el.matches(sel)) fn(el);
    Array.prototype.forEach.call(el.querySelectorAll ? el.querySelectorAll(sel) : [], fn);
  }
  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

  /* tabs */
  var tabMemory = {};
  function selectTab(tab, focus) {
    var list = tab.closest("[role=tablist]");
    if (!list) return;
    Array.prototype.forEach.call(list.querySelectorAll("[role=tab]"), function (t) {
      var on = t === tab;
      t.setAttribute("aria-selected", on ? "true" : "false");
      t.tabIndex = on ? 0 : -1;
      var panel = document.getElementById(t.getAttribute("aria-controls"));
      if (panel) panel.hidden = !on;
    });
    if (focus) tab.focus();
    if (list.dataset.remember) tabMemory[list.dataset.remember] = tab.dataset.tab;
  }
  function initTabs(list) {
    var want = list.dataset.remember && tabMemory[list.dataset.remember];
    var tab = want && list.querySelector('[role=tab][data-tab="' + want + '"]');
    selectTab(tab || list.querySelector("[role=tab][aria-selected=true]") || list.querySelector("[role=tab]"));
  }
  document.addEventListener("click", function (ev) {
    var tab = ev.target.closest("[role=tab]");
    if (tab) { selectTab(tab); return; }
    var go = ev.target.closest("[data-goto]");
    if (go) {
      var t = document.getElementById(go.dataset.goto);
      if (t) selectTab(t);
      var target = go.dataset.scroll && document.getElementById(go.dataset.scroll);
      if (target) {
        target.scrollIntoView({ block: "nearest" });
        target.classList.remove("flash");
        void target.offsetWidth;
        target.classList.add("flash");
      }
    }
  });
  document.addEventListener("keydown", function (ev) {
    var tab = ev.target.closest && ev.target.closest("[role=tab]");
    if (!tab) return;
    var tabs = Array.prototype.slice.call(tab.closest("[role=tablist]").querySelectorAll("[role=tab]"));
    var i = tabs.indexOf(tab), n = tabs.length, j = null;
    if (ev.key === "ArrowRight") j = (i + 1) % n;
    else if (ev.key === "ArrowLeft") j = (i - 1 + n) % n;
    else if (ev.key === "Home") j = 0;
    else if (ev.key === "End") j = n - 1;
    if (j !== null) { ev.preventDefault(); selectTab(tabs[j], true); }
  });

  /* table filter: <input data-filter="#table-id" data-count="#count-id"> */
  function applyFilter(input) {
    var table = document.querySelector(input.dataset.filter);
    if (!table || !table.tBodies[0]) return;
    var rows = [];
    Array.prototype.forEach.call(table.tBodies, function (b) { rows = rows.concat(Array.prototype.slice.call(b.rows)); });
    var q = input.value.trim().toLowerCase(), shown = 0;
    Array.prototype.forEach.call(rows, function (tr) {
      var hit = !q || tr.textContent.toLowerCase().indexOf(q) >= 0;
      tr.hidden = !hit;
      if (hit) shown++;
    });
    var count = input.dataset.count && document.querySelector(input.dataset.count);
    if (count) count.textContent = q ? "(" + shown + " of " + rows.length + " match)" : "";
  }
  document.addEventListener("input", function (ev) {
    if (ev.target.matches && ev.target.matches("input[data-filter]")) applyFilter(ev.target);
  });

  /* sortable tables: <table data-sortable> with a thead; a cell may carry data-sort */
  function cellValue(tr, i) {
    var c = tr.cells[i];
    if (!c) return "";
    return c.dataset.sort !== undefined ? c.dataset.sort : c.textContent.trim();
  }
  function sortBy(th) {
    var table = th.closest("table"), body = table.tBodies[0];
    if (!body) return;
    var i = th.cellIndex;
    var dir = th.getAttribute("aria-sort") === "ascending" ? "descending" : "ascending";
    Array.prototype.forEach.call(th.parentNode.cells, function (h) { h.removeAttribute("aria-sort"); });
    th.setAttribute("aria-sort", dir);
    var sign = dir === "ascending" ? 1 : -1;
    var rows = Array.prototype.slice.call(body.rows);
    rows.sort(function (a, b) {
      var x = cellValue(a, i), y = cellValue(b, i);
      var nx = parseFloat(x), ny = parseFloat(y);
      if (x !== "" && y !== "" && isFinite(x) && isFinite(y)) return sign * (nx - ny);
      return sign * x.localeCompare(y, undefined, { numeric: true, sensitivity: "base" });
    });
    rows.forEach(function (r) { body.appendChild(r); });
  }
  document.addEventListener("click", function (ev) {
    var th = ev.target.closest && ev.target.closest("table[data-sortable] thead th");
    if (th && !ev.target.closest("a, button, input, select")) sortBy(th);
  });
  document.addEventListener("keydown", function (ev) {
    if ((ev.key === "Enter" || ev.key === " ") && ev.target.matches &&
        ev.target.matches("table[data-sortable] thead th")) {
      ev.preventDefault();
      sortBy(ev.target);
    }
  });
  function initSortable(table) {
    if (!table.tHead) return;
    Array.prototype.forEach.call(table.tHead.rows[0].cells, function (th) {
      if (th.textContent.trim()) { th.tabIndex = 0; th.title = th.title || "Sort"; }
    });
  }

  /* split panes: <div class="handle" data-pane="#sel" data-side="before|after"
       data-var-x="--w" data-var-y="--h" data-key="name"> inside the grid it resizes */
  function handleAxis(h) { return h.offsetHeight >= h.offsetWidth ? "x" : "y"; }
  function setSize(h, size) {
    var box = h.parentElement, pane = document.querySelector(h.dataset.pane);
    if (!pane) return;
    var axis = handleAxis(h), v = axis === "x" ? h.dataset.varX : h.dataset.varY;
    if (!v) return;
    var r = box.getBoundingClientRect(), total = axis === "x" ? r.width : r.height;
    size = clamp(size, 140, Math.max(160, total - 180));
    box.style.setProperty(v, Math.round(size) + "px");
    h.setAttribute("aria-valuenow", String(Math.round(size)));
    store.set("d365.split." + (h.dataset.key || "") + v, String(Math.round(size)));
  }
  function paneSize(h) {
    var pane = document.querySelector(h.dataset.pane), r = pane.getBoundingClientRect();
    return handleAxis(h) === "x" ? r.width : r.height;
  }
  function initHandle(h) {
    var box = h.parentElement;
    [h.dataset.varX, h.dataset.varY].forEach(function (v) {
      var saved = v && store.get("d365.split." + (h.dataset.key || "") + v);
      if (saved) box.style.setProperty(v, saved + "px");
    });
    h.setAttribute("aria-orientation", handleAxis(h) === "x" ? "vertical" : "horizontal");
  }
  document.addEventListener("pointerdown", function (ev) {
    var h = ev.target.closest && ev.target.closest(".handle[data-pane]");
    if (!h || ev.button !== 0) return;
    ev.preventDefault();
    var pane = document.querySelector(h.dataset.pane);
    if (!pane) return;
    var axis = handleAxis(h), before = h.dataset.side === "before";
    h.setPointerCapture(ev.pointerId);
    h.classList.add("dragging");
    function move(e) {
      var r = pane.getBoundingClientRect(), pos = axis === "x" ? e.clientX : e.clientY;
      var size = before ? pos - (axis === "x" ? r.left : r.top) : (axis === "x" ? r.right : r.bottom) - pos;
      setSize(h, size);
    }
    function up() {
      h.classList.remove("dragging");
      h.removeEventListener("pointermove", move);
      h.removeEventListener("pointerup", up);
      h.removeEventListener("pointercancel", up);
      window.dispatchEvent(new Event("resize"));
    }
    h.addEventListener("pointermove", move);
    h.addEventListener("pointerup", up);
    h.addEventListener("pointercancel", up);
  });
  document.addEventListener("keydown", function (ev) {
    var h = ev.target.matches && ev.target.matches(".handle[data-pane]") ? ev.target : null;
    if (!h) return;
    var axis = handleAxis(h), grow = h.dataset.side === "before" ? 1 : -1, step = ev.shiftKey ? 96 : 24;
    var keys = axis === "x" ? { ArrowLeft: -1, ArrowRight: 1 } : { ArrowUp: -1, ArrowDown: 1 };
    if (keys[ev.key] === undefined) return;
    ev.preventDefault();
    setSize(h, paneSize(h) + keys[ev.key] * grow * step);
  });

  /* diagram pan and zoom (viewBox based, state survives htmx swaps of #diagram) */
  var pz = { x: 0, y: 0, s: 1, touched: false, ro: null };
  function dims(wrap) {
    var svg = wrap.querySelector("svg.dag");
    return svg && { svg: svg, gw: +svg.dataset.gw, gh: +svg.dataset.gh,
      cw: wrap.clientWidth || +svg.dataset.gw, ch: wrap.clientHeight || +svg.dataset.gh };
  }
  function applyView(wrap) {
    var d = dims(wrap);
    if (!d) return;
    d.svg.setAttribute("viewBox", [pz.x, pz.y, d.cw / pz.s, d.ch / pz.s].map(function (n) {
      return n.toFixed(1);
    }).join(" "));
    var label = document.getElementById("zoom-level");
    if (label) label.textContent = Math.round(pz.s * 100) + "%";
  }
  /* all=true shows the whole graph; otherwise open at a readable zoom (>= 85%), centred
     vertically and around the selected box, and pan for the rest */
  var READABLE = 0.85;
  function fit(wrap, all) {
    var d = dims(wrap);
    if (!d) return;
    var s = Math.min(d.cw / d.gw, d.ch / d.gh, 1);
    if (!all) s = Math.max(s, Math.min(READABLE, 1));
    pz.s = s;
    var vw = d.cw / s, vh = d.ch / s;
    var sel = d.svg.querySelector(".node.sel > rect");
    var fx = sel ? +sel.getAttribute("x") + +sel.getAttribute("width") / 2 : vw / 2;
    var fy = sel ? +sel.getAttribute("y") + +sel.getAttribute("height") / 2 : d.gh / 2;
    pz.x = vw >= d.gw ? (d.gw - vw) / 2 : clamp(fx - vw / 2, 0, d.gw - vw);
    pz.y = vh >= d.gh ? (d.gh - vh) / 2 : clamp(fy - vh / 2, 0, d.gh - vh);
    pz.touched = false;
    pz.all = !!all;
    applyView(wrap);
  }
  function zoomAt(wrap, factor, px, py) {
    var d = dims(wrap);
    if (!d) return;
    if (px === undefined) { px = d.cw / 2; py = d.ch / 2; }
    var gx = pz.x + px / pz.s, gy = pz.y + py / pz.s;
    pz.s = clamp(pz.s * factor, 0.1, 4);
    pz.x = gx - px / pz.s;
    pz.y = gy - py / pz.s;
    pz.touched = true;
    applyView(wrap);
  }
  function initDiagram(wrap) {
    var svg = wrap.querySelector("svg.dag");
    if (!svg || svg.dataset.gw) return;
    svg.dataset.gw = svg.getAttribute("width") || "800";
    svg.dataset.gh = svg.getAttribute("height") || "400";
    svg.removeAttribute("width");
    svg.removeAttribute("height");
    if (!wrap.hasAttribute("tabindex")) wrap.tabIndex = 0;
    wrap.setAttribute("aria-label", "Job diagram: drag to pan, wheel or + and - to zoom, 0 to fit");
    if (pz.touched) applyView(wrap); else fit(wrap, pz.all);
    if (window.ResizeObserver) {
      if (pz.ro) pz.ro.disconnect();
      pz.ro = new ResizeObserver(function () { if (pz.touched) applyView(wrap); else fit(wrap, pz.all); });
      pz.ro.observe(wrap);
    }
    var drag = null, suppress = false;
    wrap.addEventListener("wheel", function (e) {
      e.preventDefault();
      var r = wrap.getBoundingClientRect(), dy = e.deltaY * (e.deltaMode === 1 ? 16 : 1);
      zoomAt(wrap, Math.exp(-dy * 0.0015), e.clientX - r.left, e.clientY - r.top);
    }, { passive: false });
    wrap.addEventListener("pointerdown", function (e) {
      wrap.classList.add("mouse-focus");
      if (e.button !== 0) return;
      drag = { id: e.pointerId, x: e.clientX, y: e.clientY, ox: pz.x, oy: pz.y, moved: false };
    });
    wrap.addEventListener("pointermove", function (e) {
      if (!drag || e.pointerId !== drag.id) return;
      var dx = e.clientX - drag.x, dy = e.clientY - drag.y;
      if (!drag.moved && Math.abs(dx) + Math.abs(dy) < 5) return;
      if (!drag.moved) {
        drag.moved = true;
        wrap.setPointerCapture(e.pointerId);
        wrap.classList.add("panning");
        var sel = window.getSelection && window.getSelection();
        if (sel && !sel.isCollapsed) sel.removeAllRanges();
      }
      pz.x = drag.ox - dx / pz.s;
      pz.y = drag.oy - dy / pz.s;
      pz.touched = true;
      applyView(wrap);
    });
    function end() {
      if (drag && drag.moved) {
        suppress = true;
        setTimeout(function () { suppress = false; }, 0);
      }
      drag = null;
      wrap.classList.remove("panning");
    }
    wrap.addEventListener("selectstart", function (e) { e.preventDefault(); });
    wrap.addEventListener("pointerup", end);
    wrap.addEventListener("pointercancel", end);
    wrap.addEventListener("click", function (e) {
      if (suppress) { e.stopPropagation(); e.preventDefault(); }
    }, true);
    wrap.addEventListener("keydown", function (e) {
      wrap.classList.remove("mouse-focus");
      var step = 40 / pz.s;
      var pan = { ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step] };
      if (e.key === "+" || e.key === "=") zoomAt(wrap, 1.2);
      else if (e.key === "-" || e.key === "_") zoomAt(wrap, 1 / 1.2);
      else if (e.key === "0") fit(wrap, true);
      else if (pan[e.key] && e.target === wrap) {
        pz.x += pan[e.key][0];
        pz.y += pan[e.key][1];
        pz.touched = true;
        applyView(wrap);
      } else return;
      e.preventDefault();
    });
  }
  document.addEventListener("click", function (ev) {
    var b = ev.target.closest && ev.target.closest("[data-zoom]");
    if (!b) return;
    var wrap = document.getElementById("diagram");
    if (!wrap) return;
    var z = b.dataset.zoom;
    if (z === "in") zoomAt(wrap, 1.25);
    else if (z === "out") zoomAt(wrap, 0.8);
    else if (z === "one") zoomAt(wrap, 1 / pz.s);
    else fit(wrap, true);
  });

  /* small helpers */
  document.addEventListener("click", function (ev) {
    var t = ev.target.closest && ev.target.closest("#density");
    if (t) {
      var on = root.classList.toggle("compact");
      store.set("d365.density", on ? "compact" : "comfortable");
      t.setAttribute("aria-pressed", on ? "true" : "false");
      return;
    }
    var c = ev.target.closest && ev.target.closest("[data-clear]");
    if (c) {
      var box = document.querySelector(c.dataset.clear);
      if (box) box.innerHTML = "";
      return;
    }
    var a = ev.target.closest && ev.target.closest(".entlist a");
    if (a) {
      each(a.parentElement, "a.active", function (x) { x.classList.remove("active"); });
      a.classList.add("active");
    }
  });

  function init(el) {
    if (!el || !el.querySelectorAll) return;
    each(el, "[role=tablist]", initTabs);
    each(el, "table[data-sortable]", initSortable);
    each(el, ".handle[data-pane]", initHandle);
    each(el, "input[data-filter]", function (i) { if (i.value) applyFilter(i); });
    each(el, ".dagwrap", initDiagram);
    each(el, "#density", function (b) {
      b.setAttribute("aria-pressed", root.classList.contains("compact") ? "true" : "false");
    });
  }
  document.addEventListener("htmx:load", function (ev) { init(ev.target); });
  document.addEventListener("DOMContentLoaded", function () { init(document.body); });
})();

/* conditional form fields: in <form data-cond>, an element with data-when="field=a b;other=c"
   shows (and its inputs are enabled) only while every named control has one of the values */
(function () {
  function matches(form, rule) {
    return rule.split(";").every(function (clause) {
      var parts = clause.split("=");
      var ctl = form.elements[parts[0].trim()];
      if (ctl && ctl.length !== undefined && !ctl.tagName) ctl = ctl[0];
      var value = ctl ? ctl.value : "";
      return (parts[1] || "").trim().split(/\s+/).indexOf(value) >= 0;
    });
  }
  function applyCond(form) {
    var els = form.querySelectorAll("[data-when]");
    Array.prototype.forEach.call(els, function (el) { el.hidden = !matches(form, el.dataset.when); });
    Array.prototype.forEach.call(form.querySelectorAll("input, select, textarea"), function (ctl) {
      var hiddenBy = ctl.closest("[data-when][hidden]");
      ctl.disabled = !!hiddenBy;
    });
  }
  function initAll(root) {
    Array.prototype.forEach.call((root || document).querySelectorAll("form[data-cond]"), applyCond);
  }
  document.addEventListener("change", function (ev) {
    var form = ev.target.form;
    if (form && form.hasAttribute("data-cond")) applyCond(form);
  });
  document.addEventListener("DOMContentLoaded", function () { initAll(document); });
  document.addEventListener("htmx:load", function (ev) { initAll(ev.target); });

  document.addEventListener("click", function (ev) {
    var copy = ev.target.closest && ev.target.closest("[data-copy]");
    if (copy && navigator.clipboard) {
      navigator.clipboard.writeText(copy.dataset.copy).then(function () { copy.textContent = "Copied"; });
    }
    var fill = ev.target.closest && ev.target.closest("[data-fill]");
    if (fill) {
      var form = fill.closest("form");
      var input = form && form.elements[fill.dataset.fill];
      if (input && input.length !== undefined && !input.tagName) input = input[0];
      if (input) { input.value = fill.dataset.value; input.focus(); }
    }
  });

  /* welcome steps follow the step shown in the flow */
  document.addEventListener("htmx:afterSwap", function () {
    var steps = document.querySelector("ol.wsteps");
    if (!steps) return;
    var shown = document.querySelector("#flow [data-step]");
    var n = shown ? parseInt(shown.dataset.step, 10) : 1;
    Array.prototype.forEach.call(steps.children, function (li, i) {
      li.className = i + 1 < n ? "done" : i + 1 === n ? "cur" : "";
    });
  });
})();

/* designer transform forms: repeated rows, expression helpers */
(function () {
  "use strict";
  var lastExpr = null;
  document.addEventListener("focusin", function (ev) {
    if (ev.target.matches && ev.target.matches("textarea.expr")) lastExpr = ev.target;
  });
  function clearRow(row) {
    Array.prototype.forEach.call(row.querySelectorAll("input, textarea, select"), function (el) {
      if (el.type === "checkbox" || el.type === "hidden") return;
      if (el.tagName === "SELECT") el.selectedIndex = 0; else el.value = "";
    });
    Array.prototype.forEach.call(row.querySelectorAll(".exprmsg"), function (m) { m.textContent = ""; });
  }
  document.addEventListener("click", function (ev) {
    var add = ev.target.closest && ev.target.closest("[data-add-row]");
    if (add) {
      var rows = add.previousElementSibling;
      while (rows && !rows.hasAttribute("data-rows")) rows = rows.previousElementSibling;
      var last = rows && rows.querySelector(".rowedit:last-of-type");
      if (!last) return;
      var copy = last.cloneNode(true);
      clearRow(copy);
      rows.appendChild(copy);
      if (window.htmx) window.htmx.process(copy);
      var first = copy.querySelector("input, textarea, select");
      if (first) first.focus();
      return;
    }
    var del = ev.target.closest && ev.target.closest("[data-del-row]");
    if (del) {
      var row = del.closest(".rowedit");
      var list = row && row.parentNode;
      if (list && list.querySelectorAll(".rowedit").length > 1) row.remove();
      else if (row) clearRow(row);
      return;
    }
    var ins = ev.target.closest && ev.target.closest("[data-insert]");
    if (ins) {
      var form = ins.closest("form");
      var ta = lastExpr && form && form.contains(lastExpr) ? lastExpr : form && form.querySelector("textarea.expr");
      if (!ta) return;
      var s = ta.selectionStart || ta.value.length, e = ta.selectionEnd || s;
      ta.value = ta.value.slice(0, s) + ins.dataset.insert + ta.value.slice(e);
      ta.focus();
      ta.selectionStart = ta.selectionEnd = s + ins.dataset.insert.length;
      ta.dispatchEvent(new KeyboardEvent("keyup", { bubbles: true }));
    }
  });
  document.addEventListener("click", function (ev) {
    Array.prototype.forEach.call(document.querySelectorAll("details.menu[open]"), function (d) {
      if (!d.contains(ev.target) || (ev.target.closest && ev.target.closest(".menu-list button"))) d.open = false;
    });
  });
})();

/* Confirmation dialogs: focus the main action, Esc cancels. */
(function () {
  function current() {
    var all = document.querySelectorAll(".confirm[role=alertdialog]");
    return all.length ? all[all.length - 1] : null;
  }
  function focus() {
    var box = current();
    if (!box || box.contains(document.activeElement)) return;
    var el = box.querySelector("[autofocus], input:not([type=hidden]), button.danger, button");
    if (el) el.focus();
  }
  document.addEventListener("htmx:afterSettle", focus);
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Escape") return;
    var box = current();
    if (!box) return;
    ev.preventDefault();
    var cancel = Array.prototype.find.call(box.querySelectorAll("button"), function (b) {
      return /^cancel$/i.test(b.textContent.trim());
    });
    if (cancel) cancel.click(); else box.remove();
  });
  focus();
})();

/* Float open menus above scroll containers so tables and panes can't clip them. */
(function () {
  var GAP = 6, MARGIN = 8;
  /* a menu list, or the body of a <details class="pop pop-float"> */
  function bodyOf(d) {
    return d.querySelector(":scope > .menu-list") ||
      (d.classList.contains("pop-float") ? d.querySelector(":scope > .popbody, :scope > form") : null);
  }
  function place(d) {
    var list = bodyOf(d);
    var trigger = d.querySelector(":scope > summary");
    if (!list || !trigger) return;
    list.classList.add("floating");
    /* A filter or transform on an ancestor (the top bar's blur) moves the origin of
       position: fixed away from the viewport; measure it and place against it. */
    list.style.left = list.style.top = "0px";
    var o = list.getBoundingClientRect();
    var r = trigger.getBoundingClientRect();
    var w = list.offsetWidth, h = list.offsetHeight;
    var vw = document.documentElement.clientWidth, vh = document.documentElement.clientHeight;
    var right = list.classList.contains("align-right") ||
      (d.classList.contains("pop-float") && r.left + r.width / 2 > vw / 2);
    var left = right ? r.right - w : r.left;
    left = Math.max(MARGIN, Math.min(left, vw - w - MARGIN));
    var top = r.bottom + GAP;
    if (top + h > vh - MARGIN && r.top - GAP - h >= MARGIN) top = r.top - GAP - h;
    top = Math.max(MARGIN, Math.min(top, vh - h - MARGIN));
    list.style.left = left - o.left + "px";
    list.style.top = top - o.top + "px";
  }
  function reset(d) {
    var list = bodyOf(d);
    if (!list) return;
    list.classList.remove("floating");
    list.style.left = list.style.top = "";
  }
  /* Content loaded after opening (htmx) can make a menu taller; place it again. */
  var grow = window.ResizeObserver ? new ResizeObserver(function (entries) {
    entries.forEach(function (e) {
      var d = e.target.closest("details");
      if (d && d.open) place(d);
    });
  }) : null;
  document.addEventListener("toggle", function (ev) {
    var d = ev.target;
    if (!d.matches || !d.matches("details.menu, details.pop")) return;
    var list = bodyOf(d);
    if (d.open) {
      place(d);
      if (grow && list) grow.observe(list);
    } else {
      if (grow && list) grow.unobserve(list);
      reset(d);
    }
  }, true);
  function replaceAll() {
    Array.prototype.forEach.call(document.querySelectorAll("details.menu[open], details.pop[open]"), place);
  }
  window.addEventListener("scroll", replaceAll, true);
  window.addEventListener("resize", replaceAll);
})();

/* Side drawers (MCP log details): close on the button, Escape or a click beside the panel. */
(function () {
  function closeDrawer(wrap) { if (wrap) wrap.remove(); }
  document.addEventListener("click", function (ev) {
    var t = ev.target;
    if (!t || !t.closest) return;
    if (t.closest("[data-drawer-close]")) { closeDrawer(t.closest("[data-drawer]")); return; }
    if (t.matches && t.matches("[data-drawer]")) closeDrawer(t);
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Escape") return;
    var open = document.querySelector("[data-drawer]");
    if (open) { ev.preventDefault(); closeDrawer(open); }
  });
  document.addEventListener("htmx:afterSwap", function (ev) {
    var d = ev.target && ev.target.querySelector && ev.target.querySelector("[data-drawer] .drawer");
    if (d) d.focus();
  });
})();

/* Running stats panel: swapped in place every second, keeping its overall line (the only
   aria-live part) so a screen reader hears the stage change, not every refresh. */
(function () {
  document.addEventListener("htmx:beforeSwap", function (ev) {
    var old = ev.detail.target;
    if (!old || !old.matches || !old.matches("section.rstats") || !ev.detail.serverResponse) return;
    var tpl = document.createElement("template");
    tpl.innerHTML = ev.detail.serverResponse;
    /* only a panel answering for itself; a whole card (the run ended) swaps as usual */
    var neu = tpl.content.firstElementChild;
    if (!neu || tpl.content.children.length !== 1 || !neu.matches("section.rstats") || neu.id !== old.id) return;
    var a = old.querySelector("[data-rstats-overall]"), b = neu.querySelector("[data-rstats-overall]");
    if (!a || !b) return;
    ev.detail.shouldSwap = false;
    if (a.innerHTML !== b.innerHTML) a.innerHTML = b.innerHTML;
    if (b.hasAttribute("aria-live")) a.setAttribute("aria-live", "polite"); else a.removeAttribute("aria-live");
    b.replaceWith(a);
    old.replaceWith(neu);
    if (window.htmx) window.htmx.process(neu);
  });
})();

/* Jobs page folders: expand and collapse folders (remembered for the tab while folders
   open), the narrow-screen folder button, focus kept where it was after a folder opens,
   the folders' cog menus, and floating pops that close on Escape or a click elsewhere. */
(function () {
  var refocus = null;
  var KEY = "jf-expanded";
  function expanded() {
    try { return JSON.parse(sessionStorage.getItem(KEY) || "{}") || {}; } catch (e) { return {}; }
  }
  function remember(id, open) {
    var all = expanded();
    if (open) all[id] = 1; else delete all[id];
    try { sessionStorage.setItem(KEY, JSON.stringify(all)); } catch (e) { /* private window */ }
  }
  function setOpen(t, open) {
    var list = document.getElementById(t.getAttribute("aria-controls"));
    t.setAttribute("aria-expanded", open ? "true" : "false");
    if (list) list.hidden = !open;
  }
  function restore() {
    var all = expanded();
    Array.prototype.forEach.call(document.querySelectorAll("#jf-nav [data-jf-twisty]"), function (t) {
      if (all[t.getAttribute("aria-controls")]) setOpen(t, true);
    });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", restore);
  else restore();
  document.addEventListener("click", function (ev) {
    var t = ev.target.closest && ev.target.closest("[data-jf-twisty]");
    if (t) {
      var open = t.getAttribute("aria-expanded") !== "true";
      setOpen(t, open);
      remember(t.getAttribute("aria-controls"), open);
      return;
    }
    var c = ev.target.closest && ev.target.closest("details.jf-menu [data-jf-close]");
    if (c) {
      var m = c.closest("details.jf-menu");
      setTimeout(function () { m.open = false; }, 0);
    }
    var nb = ev.target.closest && ev.target.closest("[data-jf-nav-toggle]");
    if (nb) {
      var on = nb.getAttribute("aria-expanded") !== "true";
      nb.setAttribute("aria-expanded", on ? "true" : "false");
      if (nb.parentElement) nb.parentElement.classList.toggle("nav-open", on);
      return;
    }
    Array.prototype.forEach.call(document.querySelectorAll("details.pop-float[open]"), function (d) {
      if (!d.contains(ev.target) && !(ev.target.closest && ev.target.closest("dialog"))) d.open = false;
    });
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Escape") return;
    var d = ev.target.closest && ev.target.closest("details.pop-float[open]");
    if (!d) return;
    ev.preventDefault();
    d.open = false;
    var s = d.querySelector(":scope > summary");
    if (s) s.focus();
  });
  document.addEventListener("htmx:beforeRequest", function (ev) {
    var target = ev.detail && ev.detail.target;
    if (!target || target.id !== "jobs-page") return;
    var a = document.activeElement;
    refocus = a && a.closest && a.closest("#jf-nav") ? "nav" : a && a.id ? a.id : "here";
  });
  /* a cog menu's items or form arrived: place it again (its size changed) and focus it */
  document.addEventListener("htmx:afterSwap", function (ev) {
    var box = ev.detail && ev.detail.target;
    var m = box && box.closest && box.closest("details.jf-menu[open]");
    if (!m || !box.classList.contains("menu-list")) return;
    window.dispatchEvent(new Event("resize"));
    var el = box.querySelector("[data-jf-panel] input:not([type=hidden]), [data-jf-panel] select, .menu-link:not([hidden]):not([aria-disabled=true])");
    if (el) el.focus({ preventScroll: true });
  });
  document.addEventListener("htmx:afterSettle", function (ev) {
    if (document.getElementById("jf-nav")) restore();
    if (!refocus || !document.getElementById("jobs-page")) return;
    var el = refocus === "nav" ? document.querySelector("#jf-nav [aria-current]")
      : document.getElementById(refocus) || document.getElementById("jf-here");
    refocus = null;
    if (el) el.focus({ preventScroll: true });
  });
})();

/* The four steps (validate, dry run, run, revert): the stepper's chevron opens the details.
   On a job or flow page they float over the designer and close on the chevron, Escape or
   a click elsewhere; each viewer's choice is kept (per page kind) across the steps'
   refreshes and pages. */
(function () {
  var KEY = "d365.steps";
  var mem = {};
  function saved() {
    try { return JSON.parse(window.localStorage.getItem(KEY) || "{}") || {}; } catch (e) { return {}; }
  }
  function remember(mode, open) {
    mem[mode] = open;
    try {
      var s = saved();
      s[mode] = open ? "open" : "closed";
      window.localStorage.setItem(KEY, JSON.stringify(s));
    } catch (e) { /* private mode: kept for this page only */ }
  }
  function box() { return document.getElementById("safe-steps"); }
  function isOpen(el) {
    var b = el.querySelector("[data-steps-toggle]");
    return !!b && b.getAttribute("aria-expanded") === "true";
  }
  function show(el, open) {
    var panel = el.querySelector(".steps-panel");
    var b = el.querySelector("[data-steps-toggle]");
    if (!panel || !b) return;
    panel.hidden = !open;
    b.setAttribute("aria-expanded", open ? "true" : "false");
  }
  function restore() {
    var el = box();
    if (!el) return;
    var mode = el.getAttribute("data-steps");
    var s = saved()[mode];
    var open = mode in mem ? mem[mode] : s ? s === "open" : mode === "run";
    show(el, open);
  }
  function close(el, refocus) {
    show(el, false);
    remember(el.getAttribute("data-steps"), false);
    if (refocus) {
      var b = el.querySelector("[data-steps-toggle]");
      if (b) b.focus();
    }
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", restore);
  else restore();
  /* before the swapped-in steps are painted, so a refresh never flickers or closes them */
  document.addEventListener("htmx:afterSwap", function (ev) {
    if (ev.target && ev.target.id === "safe-steps") restore();
  });
  document.addEventListener("click", function (ev) {
    var el = box();
    if (!el) return;
    var t = ev.target.closest ? ev.target : ev.target.parentElement;
    if (t.closest("[data-steps-toggle]") && el.contains(t)) {
      var open = !isOpen(el);
      show(el, open);
      remember(el.getAttribute("data-steps"), open);
      return;
    }
    if (t.closest("[data-steps-close]") && el.contains(t)) { close(el, true); return; }
    if (el.getAttribute("data-steps") === "page" && isOpen(el) && !el.contains(t)) close(el, false);
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Escape" || ev.defaultPrevented) return;
    var el = box();
    if (!el || el.getAttribute("data-steps") !== "page" || !isOpen(el)) return;
    ev.preventDefault();
    close(el, el.contains(document.activeElement));
  });
})();
