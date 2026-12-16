/* Run debugging in the job and flow designers: breakpoint dots, the run controls bar,
   live node status / row counts from the run's events (polled with a cursor), the
   timeline, and the data viewer. Works with the server's /debug/* and /runs/{id}/command. */
(function () {
  "use strict";
  var FINAL = { succeeded: 1, failed: 1, stopped: 1, interrupted: 1, ok: 1, planned: 1, completed_with_errors: 1 };
  var POLL_MS = 800;
  var D = { run: null, profile: "", cursor: 0, timer: null, state: "", bps: new Set(), debug: false,
    jobRuns: {}, paused: null, rows: {}, seenFinal: false };

  function $(s, el) { return (el || document).querySelector(s); }
  function $$(s, el) { return Array.prototype.slice.call((el || document).querySelectorAll(s)); }
  function store(k, v) {
    try { if (v === undefined) return window.localStorage.getItem(k); window.localStorage.setItem(k, v); }
    catch (e) { return null; }
  }
  function csrf() {
    try { return JSON.parse(document.body.getAttribute("hx-headers"))["X-CSRF-Token"] || ""; }
    catch (e) { return ""; }
  }
  function scope() { return $("[data-debug-key]"); }
  function isFlow() { return !!$("svg.flowdag"); }
  function key() { var s = scope(); return s ? "d365.bp." + s.dataset.debugKey : null; }
  function post(url, data) {
    var body = new URLSearchParams(data || {});
    body.set("csrf", csrf());
    return fetch(url, { method: "POST", body: body, headers: { "X-CSRF-Token": csrf() }, credentials: "same-origin" });
  }

  /* breakpoints */
  function loadBps() {
    var k = key();
    D.bps = new Set();
    if (!k) return;
    try { (JSON.parse(store(k) || "[]") || []).forEach(function (b) { D.bps.add(b); }); } catch (e) { /* ignore */ }
    D.debug = store(k + ".on") === "1";
  }
  function saveBps() {
    var k = key();
    if (!k) return;
    store(k, JSON.stringify(Array.from(D.bps)));
    store(k + ".on", D.debug ? "1" : "0");
  }
  function bpList() { return D.debug ? Array.from(D.bps).join(",") : ""; }
  function paint() {
    document.body.classList.toggle("debugging", D.debug);
    $$("[data-debug-toggle]").forEach(function (b) { b.setAttribute("aria-pressed", D.debug ? "true" : "false"); });
    $$("svg.dag .bp").forEach(function (c) { c.classList.toggle("on", D.debug && D.bps.has(c.dataset.bp)); });
    $$("[data-bp-field]").forEach(function (i) { i.value = bpList(); });
  }
  function pushBps() {
    if (!D.run || FINAL[D.state]) return;
    post("/debug/breakpoints?profile=" + encodeURIComponent(D.profile) + "&run=" + D.run, { nodes: bpList() });
  }

  /* mapping events to boxes */
  function generic(node) { return (node || "").replace(/\[\d+\]/g, ""); }
  function boxFor(node) {
    if (!node) return null;
    if (isFlow()) {
      var g = generic(node), exact = true;
      while (g) {
        var el = document.querySelector('svg.flowdag [data-node="' + g.replace(/"/g, "") + '"]');
        if (el) return { el: el, exact: exact };
        var cut = g.lastIndexOf("/");
        if (cut < 0) return null;
        g = g.slice(0, cut);
        exact = false;
      }
      return null;
    }
    var base = node.split("/")[0];
    var e2 = document.querySelector('svg.dag [data-run="' + base.replace(/"/g, "") + '"]');
    return e2 ? { el: e2, exact: base === node } : null;
  }
  var ICON = { done: "check-circle", failed: "x-circle", skipped: "chevron-right" };
  function setStatus(el, st) {
    ["st-running", "st-done", "st-failed", "st-skipped"].forEach(function (c) { el.classList.remove(c); });
    if (st) el.classList.add("st-" + st);
    var slot = el.querySelector(".nstat");
    if (!slot) return;
    if (st === "running") slot.innerHTML = '<circle class="spin" cx="7" cy="7" r="6"/>';
    else if (ICON[st]) slot.innerHTML = '<use href="/static/icons.svg#' + ICON[st] + '" width="14" height="14"/>';
    else slot.innerHTML = "";
  }
  function fmt(n) { return Number(n).toLocaleString(); }
  function setRows(el, rows, total, loop) {
    var t = el.querySelector(".nrows");
    if (!t || rows === null || rows === undefined) return;
    t.textContent = loop ? (total ? (Math.min(rows + 1, total) + " / " + total) : ("#" + (rows + 1)))
      : (fmt(rows) + (total ? " / " + fmt(total) : "") + " rows");
    var id = el.getAttribute("data-run") || el.getAttribute("data-node");
    if (!loop && id) {
      D.rows[id] = rows;
      $$('svg.dag [data-erows="' + id.replace(/"/g, "") + '"]').forEach(function (x) { x.textContent = fmt(rows); });
    }
  }
  function setPaused(node) {
    $$("svg.dag .st-paused").forEach(function (x) { x.classList.remove("st-paused"); });
    $$("svg.dag .pbadge").forEach(function (x) { x.remove(); });
    D.paused = node;
    var hit = boxFor(node);
    if (!hit) return;
    hit.el.classList.add("st-paused");
    var r = hit.el.querySelector("rect");
    if (!r) return;
    var x = +r.getAttribute("x"), y = +r.getAttribute("y");
    var g = document.createElementNS("http://www.w3.org/2000/svg", "g");
    g.setAttribute("class", "pbadge");
    g.innerHTML = '<rect x="' + (x + 10) + '" y="' + (y - 9) + '" width="64" height="17" rx="8.5"/>' +
      '<text x="' + (x + 42) + '" y="' + (y + 3.5) + '" text-anchor="middle">❚❚ paused</text>';
    hit.el.appendChild(g);
  }

  function apply(ev) {
    var hit = boxFor(ev.node), el = hit && hit.el;
    var loop = el && /^(foreach|for)$/.test(el.getAttribute("data-type") || "");
    var d = ev.data || {};
    if (el && d.job_run_id) D.jobRuns[el.getAttribute("data-node")] = { run: d.job_run_id, profile: d.job_profile || D.profile };
    switch (ev.kind) {
      case "node_started":
        if (el && hit.exact) setStatus(el, "running");
        break;
      case "node_progress":
        if (el && (hit.exact || !isFlow())) setRows(el, ev.rows, ev.total, loop && hit.exact);
        break;
      case "node_finished":
        if (el && hit.exact) {
          setStatus(el, "done");
          if (!loop) setRows(el, ev.rows, null, false);
          if (d.status === "planned" && !ev.rows && el.querySelector(".nrows")) el.querySelector(".nrows").textContent = "planned";
        }
        else if (el && !isFlow()) setRows(el, ev.rows, null, false);
        break;
      case "node_failed":
        if (el && hit.exact) setStatus(el, "failed");
        break;
      case "node_skipped":
        if (el && hit.exact) setStatus(el, ev.message === "done earlier" ? "done" : "skipped");
        break;
      case "breakpoint_hit":
      case "paused":
        setPaused(ev.node);
        break;
      case "resumed":
        setPaused(null);
        break;
    }
    log(ev);
  }

  /* timeline */
  var LABEL = { run_started: "started", run_resumed: "resumed run", node_started: "started", node_finished: "done",
    node_failed: "failed", node_skipped: "skipped", node_progress: "progress", breakpoint_hit: "breakpoint",
    paused: "paused", resumed: "continued", stopping: "stopping", stopped: "stopped", run_finished: "finished",
    check_passed: "check ok", check_failed: "check failed", warning: "warning", checkpoint: "checkpoint" };
  function log(ev) {
    var ol = $("#debug-log");
    if (!ol || ev.kind === "node_progress" && ol.lastElementChild && ol.lastElementChild.dataset.node === (ev.node || "")
        && ol.lastElementChild.dataset.kind === "node_progress") {
      if (ol && ol.lastElementChild) ol.lastElementChild.querySelector(".tl-m").textContent = progressText(ev);
      return;
    }
    var empty = ol.querySelector(".tl-empty");
    if (empty) empty.remove();
    var li = document.createElement("li");
    li.className = "k-" + ev.kind;
    li.dataset.node = ev.node || "";
    li.dataset.kind = ev.kind;
    var t = new Date((ev.ts || 0) * 1000);
    li.innerHTML = '<span class="tl-t"></span><span class="tl-k"></span><span class="tl-m"></span>';
    li.querySelector(".tl-t").textContent = t.toLocaleTimeString();
    li.querySelector(".tl-k").textContent = LABEL[ev.kind] || ev.kind;
    var m = li.querySelector(".tl-m");
    if (ev.node) { var c = document.createElement("code"); c.textContent = ev.node; m.appendChild(c); m.appendChild(document.createTextNode(" ")); }
    m.appendChild(document.createTextNode(ev.kind === "node_progress" ? progressText(ev) : (ev.message || (ev.rows != null ? fmt(ev.rows) + " rows" : ""))));
    ol.appendChild(li);
    while (ol.children.length > 600) ol.removeChild(ol.firstElementChild);
    ol.scrollTop = ol.scrollHeight;
  }
  function progressText(ev) { return (ev.node ? ev.node + " " : "") + fmt(ev.rows || 0) + (ev.total ? " / " + fmt(ev.total) : ""); }

  /* run controls bar */
  function bar() {
    var b = $("#debugbar");
    if (!b || !D.run) return;
    b.hidden = false;
    var st = D.state || "running";
    b.dataset.state = st;
    $("[data-dbg-state]", b).textContent = st.replace(/_/g, " ");
    $("[data-dbg-state]", b).className = "badge " + (st === "succeeded" || st === "ok" ? "ok" : FINAL[st] ? "bad" : st === "paused" ? "on" : "");
    $("[data-dbg-title]", b).textContent = "Run " + D.run;
    $("[data-dbg-where]", b).textContent = D.paused ? "held at " + D.paused : "";
    var link = $("[data-dbg-runlink]", b);
    if (link) link.href = "/runs/" + D.run + "?profile=" + encodeURIComponent(D.profile);
    var on = { resume: st === "paused" || st === "pausing", step: st === "paused", pause: st === "running", stop: !FINAL[st] && st !== "stopping" };
    $$("[data-dbg-cmd]", b).forEach(function (btn) { btn.disabled = !on[btn.dataset.dbgCmd]; });
    document.body.classList.add("has-run");
  }

  function poll() {
    if (!D.run) return;
    var url = "/debug/events?profile=" + encodeURIComponent(D.profile) + "&run=" + D.run + "&since=" + D.cursor;
    fetch(url, { credentials: "same-origin" }).then(function (r) { return r.ok ? r.json() : null; }).then(function (j) {
      if (!j) return;
      j.events.forEach(apply);
      D.cursor = j.cursor;
      D.state = j.state;
      if (j.state === "running" && D.paused) setPaused(null);
      bar();
      if (FINAL[j.state] && !j.more) {
        if (D.seenFinal) { stopPolling(); return; }
        D.seenFinal = true;
      }
      D.timer = setTimeout(poll, j.more ? 50 : POLL_MS);
    }).catch(function () { D.timer = setTimeout(poll, POLL_MS * 2); });
  }
  function stopPolling() { if (D.timer) clearTimeout(D.timer); D.timer = null; }
  function start(run, profile) {
    if (String(run) === String(D.run)) return;
    stopPolling();
    D.run = run; D.profile = profile; D.cursor = 0; D.state = "running"; D.paused = null; D.seenFinal = false;
    D.jobRuns = {}; D.rows = {};
    $$("svg.dag .st-running, svg.dag .st-done, svg.dag .st-failed, svg.dag .st-skipped").forEach(function (el) { setStatus(el, null); });
    $$("svg.dag .nrows, svg.dag .erows").forEach(function (t) { t.textContent = ""; });
    var ol = $("#debug-log");
    if (ol) ol.innerHTML = "";
    bar();
    poll();
  }
  function scan(el) {
    var marks = $$("[data-debug-run]", el && el.querySelectorAll ? el : document);
    if (!marks.length) return;
    var m = marks[marks.length - 1];
    if (m.dataset.profile) start(m.dataset.debugRun, m.dataset.profile);
  }
  function restoreAfterSwap() {
    paint();
    if (!D.run) return;
    /* the diagram was redrawn (a save): replay the events for the new boxes */
    var keep = D.run, prof = D.profile;
    D.run = null;
    start(keep, prof);
  }

  /* data viewer */
  function openData(run, profile, table, label) {
    var target = $("#dataview");
    if (!target || !window.htmx) return;
    var url = "/debug/data?profile=" + encodeURIComponent(profile) + "&run=" + run +
      (table ? "&table=" + encodeURIComponent(table) : "") + (label ? "&label=" + encodeURIComponent(label) : "");
    window.htmx.ajax("GET", url, { target: "#dataview", swap: "innerHTML" });
    var tab = $("#dtab-data");
    if (tab) tab.click();
    var dock = $("#dock");
    if (dock && dock.classList.contains("collapsed")) { var t = $("[data-dock-toggle]"); if (t) t.click(); }
  }
  function dataFor(target) {
    if (!D.run && !Object.keys(D.jobRuns).length) return false;
    var edge = target.closest && target.closest("svg.dag .ehit");
    var node = target.closest && target.closest("svg.dag .node, svg.flowdag .fgroup");
    if (isFlow()) {
      if (!node) return false;
      var id = node.getAttribute("data-node"), jr = D.jobRuns[id];
      if (!jr) return false;
      $$("svg.dag .viewing").forEach(function (x) { x.classList.remove("viewing"); });
      node.classList.add("viewing");
      openData(jr.run, jr.profile, null, id);
      return false;
    }
    var table = edge ? edge.getAttribute("data-table") : node && node.getAttribute("data-table");
    if (!table || !D.run) return false;
    $$("svg.dag .viewing").forEach(function (x) { x.classList.remove("viewing"); });
    if (node) node.classList.add("viewing");
    openData(D.run, D.profile, table, table);
    return !!edge;
  }

  /* events */
  document.addEventListener("click", function (ev) {
    var bp = ev.target.closest && ev.target.closest("svg.dag .bp");
    if (bp) {
      ev.preventDefault();
      ev.stopPropagation();
      if (!D.debug) { D.debug = true; }
      var id = bp.dataset.bp;
      if (D.bps.has(id)) D.bps.delete(id); else D.bps.add(id);
      saveBps(); paint(); pushBps();
      return;
    }
    if (dataFor(ev.target)) { ev.preventDefault(); ev.stopPropagation(); }
  }, true);
  document.addEventListener("click", function (ev) {
    var t = ev.target.closest && ev.target.closest("[data-debug-toggle]");
    if (t) { D.debug = !D.debug; saveBps(); paint(); pushBps(); return; }
    var c = ev.target.closest && ev.target.closest("[data-dbg-cmd]");
    if (c && D.run) {
      c.disabled = true;
      post("/runs/" + D.run + "/command?profile=" + encodeURIComponent(D.profile), { cmd: c.dataset.dbgCmd, view: "none" })
        .then(function () { stopPolling(); poll(); });
      return;
    }
    var x = ev.target.closest && ev.target.closest("[data-dbg-close]");
    if (x) { var b = $("#debugbar"); if (b) b.hidden = true; return; }
    var add = ev.target.closest && ev.target.closest("[data-add-handler]");
    if (add) {
      var sel = add.parentElement.querySelector("[data-add-type]");
      if (window.htmx) window.htmx.ajax("POST", add.dataset.addHandler + "&type=" + encodeURIComponent(sel ? sel.value : "set"), { target: "#panel" });
      return;
    }
    var addRow = ev.target.closest && ev.target.closest("[data-row-add]");
    if (addRow) {
      var rows = addRow.closest("fieldset").querySelector("[data-rows]"), last = rows && rows.lastElementChild;
      if (last) {
        var copy = last.cloneNode(true);
        $$("input", copy).forEach(function (i) { i.value = ""; });
        $$("select", copy).forEach(function (s) { s.selectedIndex = 0; });
        rows.appendChild(copy);
        var radio = addRow.closest("fieldset").querySelector('input[name=after_kind][value=custom]');
        if (radio) radio.checked = true;
      }
      return;
    }
    var rm = ev.target.closest && ev.target.closest("[data-row-remove]");
    if (rm) {
      var row = rm.closest(".prec-row");
      if (row && row.parentElement.children.length > 1) row.remove();
      else if (row) { $$("input", row).forEach(function (i) { i.value = ""; }); $$("select", row).forEach(function (s) { s.selectedIndex = 0; }); }
    }
  });
  document.addEventListener("keydown", function (ev) {
    if (!D.run || /INPUT|TEXTAREA|SELECT/.test((ev.target.tagName || ""))) return;
    var map = { F8: "resume", F10: "step" };
    var cmd = map[ev.key];
    if (!cmd) return;
    var b = $('[data-dbg-cmd="' + cmd + '"]');
    if (b && !b.disabled) { ev.preventDefault(); b.click(); }
  });
  document.addEventListener("htmx:configRequest", function (ev) {
    /* run requests carry the breakpoints when debugging */
    var p = ev.detail && ev.detail.parameters;
    if (p && ("breakpoints" in p || /\/(jobs\/(dryrun|run)|flows\/run)/.test(ev.detail.path || ""))) {
      if (p.set) p.set("breakpoints", bpList()); else p.breakpoints = bpList();
    }
  });
  document.addEventListener("htmx:afterSwap", function (ev) {
    var t = ev.detail && ev.detail.target;
    if (t && t.id === "diagram") restoreAfterSwap(); else paint();
    scan(t);
  });
  document.addEventListener("htmx:oobAfterSwap", function (ev) {
    var t = ev.detail && ev.detail.target;
    if (t && t.id === "diagram") restoreAfterSwap();
  });
  document.addEventListener("DOMContentLoaded", function () {
    if (!scope()) return;
    loadBps(); paint(); scan(document);
  });
  window.d365debug = { state: D, start: start, apply: apply };
})();
