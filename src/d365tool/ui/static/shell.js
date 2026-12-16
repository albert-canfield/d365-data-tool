/* App shell: sidebar, theme, toasts, command palette, keyboard shortcuts, menus.
   Everything degrades to plain links and forms without it. */
(function () {
  "use strict";
  var root = document.documentElement;
  var isMac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
  var store = {
    get: function (k) { try { return window.localStorage.getItem(k); } catch (e) { return null; } },
    set: function (k, v) { try { window.localStorage.setItem(k, v); } catch (e) { /* private mode */ } },
    sget: function (k) { try { return window.sessionStorage.getItem(k); } catch (e) { return null; } },
    sset: function (k, v) { try { if (v === null) window.sessionStorage.removeItem(k); else window.sessionStorage.setItem(k, v); } catch (e) { /* */ } }
  };
  function $(sel, el) { return (el || document).querySelector(sel); }
  function $$(sel, el) { return Array.prototype.slice.call((el || document).querySelectorAll(sel)); }
  function icon(name) {
    var ns = "http://www.w3.org/2000/svg", svg = document.createElementNS(ns, "svg"), use = document.createElementNS(ns, "use");
    svg.setAttribute("class", "i");
    svg.setAttribute("aria-hidden", "true");
    use.setAttribute("href", "/static/icons.svg#" + name);
    svg.appendChild(use);
    return svg;
  }
  function typing(el) {
    if (!el || !el.tagName) return false;
    var t = el.tagName;
    return t === "INPUT" || t === "TEXTAREA" || t === "SELECT" || el.isContentEditable ||
      !!(el.closest && el.closest(".CodeMirror"));
  }
  function openDialog(d) {
    if (!d) return;
    if (d.open) return;
    if (typeof d.showModal === "function") d.showModal(); else d.setAttribute("open", "");
  }
  function closeDialog(d) {
    if (!d) return;
    if (typeof d.close === "function" && d.open) d.close(); else d.removeAttribute("open");
  }

  /* modifier key labels */
  function labelKeys(el) {
    if (!isMac) return;
    $$("[data-mod]", el).forEach(function (k) { k.textContent = k.textContent.replace(/^Ctrl/, "⌘"); });
  }

  /* toasts */
  var D365 = (window.D365 = window.D365 || {});
  D365.toast = function (msg, kind, opts) {
    var box = document.getElementById("toasts");
    if (!box) return null;
    kind = kind || "ok";
    var t = document.createElement("div");
    t.className = "toast " + kind;
    t.setAttribute("role", kind === "err" ? "alert" : "status");
    t.appendChild(icon({ ok: "check-circle", info: "info", warn: "alert", err: "x-circle" }[kind] || "info"));
    var body = document.createElement("div");
    body.className = "toast-body";
    if (typeof msg === "string") body.textContent = msg; else if (msg) body.appendChild(msg);
    t.appendChild(body);
    var x = document.createElement("button");
    x.type = "button";
    x.setAttribute("aria-label", "Dismiss");
    x.appendChild(icon("x"));
    x.addEventListener("click", function () { t.remove(); });
    t.appendChild(x);
    box.appendChild(t);
    var ms = (opts && opts.ms) || (kind === "err" ? 9000 : 4500);
    var timer = setTimeout(function () { t.remove(); }, ms);
    t.addEventListener("mouseenter", function () { clearTimeout(timer); });
    t.addEventListener("mouseleave", function () { timer = setTimeout(function () { t.remove(); }, 2000); });
    while (box.children.length > 4) box.firstChild.remove();
    return body;
  };
  function toastFrom(el) {
    var found = $$("[data-toast]", el);
    if (el.matches && el.matches("[data-toast]")) found.unshift(el);
    found.forEach(function (n) {
      D365.toast(n.dataset.toast || n.textContent.trim(), n.dataset.toastKind || "ok");
      if (n.hasAttribute("data-toast-remove") || n.hidden) n.remove();
      else n.removeAttribute("data-toast");
    });
  }
  /* a toast to show after the next page load (e.g. after HX-Redirect) */
  document.addEventListener("htmx:beforeOnLoad", function (ev) {
    var src = ev.detail && ev.detail.elt;
    var xhr = ev.detail && ev.detail.xhr;
    var holder = src && src.closest && src.closest("[data-toast-next]");
    if (holder && xhr && xhr.status < 400 && (xhr.getResponseHeader("HX-Redirect") || xhr.getResponseHeader("HX-Refresh"))) {
      store.sset("d365.toast", JSON.stringify([holder.dataset.toastNext, holder.dataset.toastKind || "ok"]));
    }
  });
  document.addEventListener("submit", function (ev) {
    var f = ev.target;
    if (f && f.dataset && f.dataset.toastNext && !f.hasAttribute("hx-post")) {
      store.sset("d365.toast", JSON.stringify([f.dataset.toastNext, f.dataset.toastKind || "ok"]));
    }
  });
  /* A 403 means the page's security token is stale (the app restarted): offer a reload that
     keeps what was typed in the SQL editor, the FetchXML builder and the designer form. */
  var RESTORE = "d365.restore";
  function here() { return location.pathname + location.search; }
  function saveUnsaved() {
    var st = { at: here(), when: Date.now() };
    var cmEl = document.querySelector("#qf .CodeMirror"), sql = document.getElementById("sql");
    if (cmEl && cmEl.CodeMirror) st.sql = cmEl.CodeMirror.getValue(); else if (sql) st.sql = sql.value;
    if (window.D365Fetch && window.D365Fetch.serialize) { try { st.fetchxml = window.D365Fetch.serialize(); } catch (e) { /* */ } }
    var nf = document.getElementById("node-form");
    if (nf) {
      st.node = [];
      Array.prototype.forEach.call(nf.elements, function (el) {
        if (!el.name || el.name === "csrf" || el.type === "hidden" || el.type === "file") return;
        st.node.push([el.name, el.type === "checkbox" || el.type === "radio" ? el.checked : el.value]);
      });
    }
    store.sset(RESTORE, JSON.stringify(st));
  }
  function restoreUnsaved() {
    var raw = store.sget(RESTORE);
    if (!raw) return;
    store.sset(RESTORE, null);
    var st;
    try { st = JSON.parse(raw); } catch (e) { return; }
    if (!st || st.at !== here() || Date.now() - st.when > 10 * 60 * 1000) return;
    var done = false;
    if (typeof st.sql === "string") {
      var cmEl = document.querySelector("#qf .CodeMirror"), sql = document.getElementById("sql");
      if (cmEl && cmEl.CodeMirror) { cmEl.CodeMirror.setValue(st.sql); done = true; }
      else if (sql) { sql.value = st.sql; done = true; }
    }
    if (st.fetchxml && window.D365Fetch && window.D365Fetch.load) {
      try { window.D365Fetch.load(st.fetchxml); done = true; } catch (e) { /* */ }
    }
    var nf = document.getElementById("node-form");
    if (st.node && nf) {
      var seen = {};
      st.node.forEach(function (pair) {
        var list = nf.querySelectorAll('[name="' + pair[0].replace(/"/g, "") + '"]:not([type=hidden])');
        var i = seen[pair[0]] || 0, el = list[i];
        seen[pair[0]] = i + 1;
        if (!el) return;
        if (el.type === "checkbox" || el.type === "radio") el.checked = !!pair[1]; else el.value = pair[1];
      });
      done = true;
    }
    if (done) D365.toast("Your unsaved changes were kept across the reload.", "info");
  }
  D365.reloadKeeping = function () { saveUnsaved(); location.reload(); };
  document.addEventListener("htmx:responseError", function (ev) {
    var x = ev.detail.xhr, tgt = ev.detail.target;
    if (tgt && tgt.id === "fout" && tgt.children.length === 1 && tgt.firstElementChild.matches(".card.muted")) tgt.textContent = "";
    if (x && x.status === 403) {
      if (document.querySelector(".toast.stale")) return;
      var box = document.createElement("span");
      box.appendChild(document.createTextNode("This page is out of date (the app restarted). Reload to continue; what you typed is kept. "));
      var b = document.createElement("button");
      b.type = "button";
      b.className = "small";
      b.textContent = "Reload";
      b.addEventListener("click", D365.reloadKeeping);
      box.appendChild(b);
      var body = D365.toast(box, "warn", { ms: 600000 });
      if (body) body.parentNode.classList.add("stale");
      b.focus();
    } else {
      D365.toast("Something went wrong (" + (x ? x.status : "?") + "). Try again.", "err");
    }
  });
  document.addEventListener("htmx:sendError", function () {
    D365.toast("Can't reach the app. Is it still running?", "err");
  });

  /* sidebar: collapse (wide screens) and drawer (phones) */
  function setNavOpen(on) {
    root.classList.toggle("nav-open", on);
    var scrim = $(".scrim");
    if (scrim) scrim.hidden = !on;
    var b = $("[data-nav-open]");
    if (b) b.setAttribute("aria-expanded", on ? "true" : "false");
    if (on) { var first = $("#sidebar .nav-item.active") || $("#sidebar .nav-item"); if (first) first.focus(); }
  }
  function toggleCollapse() {
    var on = !root.classList.contains("nav-collapsed");
    root.classList.toggle("nav-collapsed", on);
    store.set("d365.nav", on ? "collapsed" : "expanded");
    syncCollapse();
  }
  function syncCollapse() {
    var b = $("[data-nav-toggle]");
    if (!b) return;
    var on = root.classList.contains("nav-collapsed");
    b.setAttribute("aria-label", on ? "Expand sidebar" : "Collapse sidebar");
    b.dataset.tip = on ? "Expand sidebar" : "Collapse sidebar";
  }

  /* theme: system / light / dark */
  function applyTheme(t) {
    if (t === "light" || t === "dark") root.setAttribute("data-theme", t); else root.removeAttribute("data-theme");
    store.set("d365.theme", t || "system");
    $$("[data-theme-set]").forEach(function (b) { b.setAttribute("aria-checked", b.dataset.themeSet === (t || "system") ? "true" : "false"); });
  }

  /* menus: one open at a time, Esc closes, click outside closes */
  function closeMenus(except) {
    $$("details.menu[open], details.pop[open]").forEach(function (d) { if (d !== except && !d.contains(except)) d.open = false; });
  }
  document.addEventListener("toggle", function (ev) {
    var d = ev.target;
    if (d.tagName === "DETAILS" && d.open && (d.classList.contains("menu") || d.classList.contains("pop"))) {
      closeMenus(d);
      var first = d.querySelector(".menu-list [aria-checked=true], .menu-list a, .menu-list button, form input:not([type=hidden])");
      if (first && d.classList.contains("envmenu")) setTimeout(function () { first.focus(); }, 0);
    }
  }, true);
  document.addEventListener("click", function (ev) {
    var t = ev.target;
    if (!t.closest) return;
    if (!t.closest("details.menu, details.pop")) closeMenus(null);
    var link = t.closest(".menu-list a");
    if (link) { var d = link.closest("details"); if (d) d.open = false; }

    if (t.closest("[data-nav-open]")) { setNavOpen(true); return; }
    if (t.closest("[data-nav-close]")) { setNavOpen(false); return; }
    if (t.closest("[data-nav-toggle]")) { toggleCollapse(); return; }
    var th = t.closest("[data-theme-set]");
    if (th) { applyTheme(th.dataset.themeSet); return; }
    if (t.closest("[data-palette-open]")) { ev.preventDefault(); palette.open(); return; }
    if (t.closest("[data-shortcuts-open]")) { closeMenus(null); openDialog($("#shortcuts")); return; }
    if (t.closest("[data-dlg-close]")) { closeDialog(t.closest("dialog")); return; }
    if (t.closest("[data-open-envmenu]")) {
      var em = $("#envmenu");
      if (em) { ev.stopPropagation(); em.open = true; em.querySelector("summary").focus(); }
      return;
    }
    var go = t.closest("[data-focus-target]");
    if (go) {
      var target = document.querySelector(go.dataset.focusTarget);
      if (target) {
        var det = target.closest("details");
        if (det) det.open = true;
        target.focus();
      }
    }
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Escape") return;
    var open = $$("details.menu[open], details.pop[open]");
    if (open.length) {
      open.forEach(function (d) { d.open = false; });
      var s = open[0].querySelector("summary");
      if (s) s.focus();
      ev.preventDefault();
      return;
    }
    if (root.classList.contains("nav-open")) { setNavOpen(false); ev.preventDefault(); }
  });

  /* command palette */
  var palette = (function () {
    var dlg, input, list, status, data, jobs = null, tables = null, items = [], sel = 0, tablesFor = null;
    var RECENT = "d365.recent";
    function recent() { try { return JSON.parse(store.get(RECENT) || "[]"); } catch (e) { return []; } }
    function remember(it) {
      if (!it.href || it.href.charAt(0) === "#") return;
      var r = recent().filter(function (x) { return x.href !== it.href; });
      r.unshift({ label: it.label, href: it.href, icon: it.icon, hint: it.hint || "" });
      store.set(RECENT, JSON.stringify(r.slice(0, 6)));
    }
    function init() {
      if (dlg) return true;
      dlg = $("#palette");
      if (!dlg) return false;
      input = $("#pal-input");
      list = $("#pal-list");
      status = $("#pal-status");
      try { data = JSON.parse(($("#palette-data") || {}).textContent || "{}"); } catch (e) { data = {}; }
      input.addEventListener("input", function () { sel = 0; render(); });
      input.addEventListener("keydown", function (ev) {
        if (ev.key === "ArrowDown") { move(1); ev.preventDefault(); }
        else if (ev.key === "ArrowUp") { move(-1); ev.preventDefault(); }
        else if (ev.key === "Home" && ev.ctrlKey) { sel = 0; paint(); ev.preventDefault(); }
        else if (ev.key === "Enter") { choose(items[sel], ev); ev.preventDefault(); }
      });
      list.addEventListener("click", function (ev) {
        var li = ev.target.closest("[role=option]");
        if (li) choose(items[+li.dataset.i], ev);
      });
      list.addEventListener("mousemove", function (ev) {
        var li = ev.target.closest("[role=option]");
        if (li && +li.dataset.i !== sel) { sel = +li.dataset.i; paint(); }
      });
      dlg.addEventListener("click", function (ev) { if (ev.target === dlg) closeDialog(dlg); });
      return true;
    }
    function load() {
      if (jobs === null) {
        jobs = [];
        fetch("/api/nav/jobs", { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (j) {
          jobs = (j.jobs || []).map(function (x) {
            return { label: x.name, href: "/jobs/edit?job=" + encodeURIComponent(x.ref), icon: "workflow", hint: x.ref, group: "Jobs", keywords: x.description };
          });
          render();
        }).catch(function () { /* jobs are optional */ });
      }
      var prof = data.profile;
      if (prof && tablesFor !== prof) {
        tablesFor = prof;
        var key = "d365.tables." + prof, cached = store.sget(key);
        if (cached) { try { tables = JSON.parse(cached); return; } catch (e) { /* refetch */ } }
        tables = null;
        if (status) status.textContent = "Loading tables…";
        fetch("/api/meta/entities?profile=" + encodeURIComponent(prof), { credentials: "same-origin" })
          .then(function (r) { return r.ok ? r.json() : { entities: [] }; })
          .then(function (j) {
            tables = (j.entities || []).map(function (e) { return [e[0], e[2] || ""]; });
            store.sset(key, JSON.stringify(tables));
            if (status) status.textContent = "";
            render();
          }).catch(function () { tables = []; if (status) status.textContent = "Tables unavailable"; });
      }
    }
    function score(q, text) {
      if (!q) return 1;
      text = text.toLowerCase();
      var i = text.indexOf(q);
      if (i >= 0) return 100 - i + (i === 0 || /\W/.test(text.charAt(i - 1)) ? 30 : 0) - text.length * 0.05;
      var s = 0, pos = -1, run = 0;
      for (var k = 0; k < q.length; k++) {
        var p = text.indexOf(q.charAt(k), pos + 1);
        if (p < 0) return 0;
        run = p === pos + 1 ? run + 1 : 0;
        s += 1 + run * 2 + (p === 0 || /\W/.test(text.charAt(p - 1)) ? 3 : 0);
        pos = p;
      }
      return s - text.length * 0.05;
    }
    function marks(label, q) {
      var frag = document.createDocumentFragment();
      if (!q) { frag.appendChild(document.createTextNode(label)); return frag; }
      var low = label.toLowerCase(), i = low.indexOf(q);
      if (i >= 0) {
        frag.appendChild(document.createTextNode(label.slice(0, i)));
        var m = document.createElement("mark"); m.textContent = label.slice(i, i + q.length); frag.appendChild(m);
        frag.appendChild(document.createTextNode(label.slice(i + q.length)));
        return frag;
      }
      var pos = 0;
      for (var c = 0; c < label.length; c++) {
        if (pos < q.length && low.charAt(c) === q.charAt(pos)) {
          var mm = document.createElement("mark"); mm.textContent = label.charAt(c); frag.appendChild(mm); pos++;
        } else frag.appendChild(document.createTextNode(label.charAt(c)));
      }
      return frag;
    }
    function render() {
      if (!list) return;
      var q = input.value.trim().toLowerCase();
      var groups = [];
      function add(name, arr, limit) {
        var hits = arr.map(function (it) {
          return { it: it, s: Math.max(score(q, it.label), it.keywords ? score(q, it.keywords) * 0.6 : 0, it.hint ? score(q, it.hint) * 0.4 : 0) };
        }).filter(function (x) { return x.s > 0; });
        if (q) hits.sort(function (a, b) { return b.s - a.s; });
        if (hits.length) groups.push([name, hits.slice(0, limit).map(function (x) { x.it.group = x.it.group || name; return x.it; })]);
      }
      if (!q) add("Recent", recent().map(function (r) { return { label: r.label, href: r.href, icon: r.icon || "clock", hint: r.hint }; }), 6);
      add("Go to", data.pages || [], q ? 5 : 9);
      add("Actions", data.actions || [], q ? 6 : 6);
      if (q) {
        add("Jobs", jobs || [], 6);
        add("Tables" + (data.profile ? " in " + data.profile : ""), (tables || []).map(function (t) {
          return { label: t[1] ? t[1] + " (" + t[0] + ")" : t[0], href: "/explorer?profile=" + encodeURIComponent(data.profile) + "&entity=" + encodeURIComponent(t[0]), icon: "table", hint: "Table" };
        }), 8);
      }
      items = [];
      list.textContent = "";
      groups.forEach(function (g) {
        var h = document.createElement("li");
        h.className = "pal-group";
        h.setAttribute("role", "presentation");
        h.textContent = g[0];
        list.appendChild(h);
        g[1].forEach(function (it) {
          var li = document.createElement("li");
          li.setAttribute("role", "option");
          li.id = "pal-opt-" + items.length;
          li.dataset.i = String(items.length);
          li.appendChild(icon(it.icon || "arrow-right"));
          var l = document.createElement("span"); l.className = "pal-label"; l.appendChild(marks(it.label, q)); li.appendChild(l);
          if (it.hint) { var hnt = document.createElement("span"); hnt.className = "pal-hint"; hnt.textContent = it.hint; li.appendChild(hnt); }
          list.appendChild(li);
          items.push(it);
        });
      });
      if (!items.length) {
        var e = document.createElement("li");
        e.className = "pal-empty";
        e.setAttribute("role", "presentation");
        e.textContent = "Nothing matches “" + input.value.trim() + "”.";
        list.appendChild(e);
      }
      if (sel >= items.length) sel = Math.max(0, items.length - 1);
      paint();
    }
    function paint() {
      $$("[role=option]", list).forEach(function (li) {
        var on = +li.dataset.i === sel;
        li.setAttribute("aria-selected", on ? "true" : "false");
        if (on) { input.setAttribute("aria-activedescendant", li.id); li.scrollIntoView({ block: "nearest" }); }
      });
      if (!items.length) input.removeAttribute("aria-activedescendant");
    }
    function move(d) { if (items.length) { sel = (sel + d + items.length) % items.length; paint(); } }
    function choose(it, ev) {
      if (!it) return;
      remember(it);
      closeDialog(dlg);
      var h = it.href;
      if (h === "#shortcuts") return openDialog($("#shortcuts"));
      if (h === "#theme-light" || h === "#theme-dark" || h === "#theme-system") return applyTheme(h.slice(7));
      if (h === "#toggle-nav") return toggleCollapse();
      if (ev && (ev.metaKey || ev.ctrlKey)) window.open(h, "_blank"); else window.location.href = h;
    }
    return {
      open: function () {
        if (!init()) return;
        closeMenus(null);
        input.value = "";
        sel = 0;
        openDialog(dlg);
        load();
        render();
        input.focus();
      },
      isOpen: function () { return !!(dlg && dlg.open); }
    };
  })();
  D365.palette = palette;

  /* keyboard: Cmd/Ctrl+K, ?, and g then a letter */
  var GO = { h: "home", e: "explorer", q: "query", f: "fetch", j: "jobs", r: "runs" };
  var gPending = 0;
  document.addEventListener("keydown", function (ev) {
    if ((ev.metaKey || ev.ctrlKey) && !ev.altKey && !ev.shiftKey && (ev.key === "k" || ev.key === "K")) {
      ev.preventDefault();
      if (palette.isOpen()) closeDialog($("#palette")); else palette.open();
      return;
    }
    if (ev.metaKey || ev.ctrlKey || ev.altKey || typing(ev.target) || $("dialog[open]")) return;
    if (ev.target.closest && ev.target.closest(".dagwrap, [role=tree], [role=tablist]") && ev.key !== "?") return;
    if (ev.key === "?") { ev.preventDefault(); openDialog($("#shortcuts")); return; }
    if (gPending && Date.now() - gPending < 1200) {
      gPending = 0;
      var sec = GO[ev.key.toLowerCase()];
      var a = sec && $('#sidebar [data-nav="' + sec + '"]');
      if (a) { ev.preventDefault(); window.location.href = a.getAttribute("href"); }
      return;
    }
    if (ev.key === "g" || ev.key === "G") gPending = Date.now();
  });

  /* designer: problems link highlights its node; inspector/dock tabs follow results */
  document.addEventListener("click", function (ev) {
    var f = ev.target.closest && ev.target.closest("[data-node-ref]");
    if (!f) return;
    var g = document.querySelector('svg.dag [data-node="' + f.dataset.nodeRef.replace(/"/g, "") + '"]');
    $$("svg.dag .node.pulse").forEach(function (n) { n.classList.remove("pulse"); });
    if (g) { g.classList.add("pulse"); setTimeout(function () { g.classList.remove("pulse"); }, 2400); }
  });
  function showDock(tabId) {
    var dock = document.getElementById("dock");
    if (!dock) return;
    dock.classList.remove("collapsed");
    var t = document.getElementById(tabId);
    if (t) t.click();
    var tog = $("[data-dock-toggle]", dock);
    if (tog) tog.setAttribute("aria-expanded", "true");
  }
  document.addEventListener("htmx:afterSwap", function (ev) {
    var id = ev.detail && ev.detail.target && ev.detail.target.id;
    if (id === "problems") showDock("dtab-problems");
    else if (id === "out" && ev.detail.target.closest("#dock")) showDock("dtab-out");
    else if (id === "preview-out") { var tp = document.getElementById("itab-preview"); if (tp) tp.click(); }
    else if (id === "sql-out") { var ts = document.getElementById("itab-sql"); if (ts) ts.click(); }
  });
  document.addEventListener("click", function (ev) {
    var tab = ev.target.closest && ev.target.closest("#dock [role=tab]");
    if (tab && ev.isTrusted) {
      var dk = document.getElementById("dock");
      dk.classList.remove("collapsed");
      var tg = $("[data-dock-toggle]", dk);
      if (tg) tg.setAttribute("aria-expanded", "true");
    }
    var b = ev.target.closest && ev.target.closest("[data-dock-toggle]");
    if (!b) return;
    var dock = document.getElementById("dock");
    var on = dock.classList.toggle("collapsed");
    b.setAttribute("aria-expanded", on ? "false" : "true");
    store.set("d365.dock", on ? "collapsed" : "open");
  });
  document.addEventListener("click", function (ev) {
    var b = ev.target.closest && ev.target.closest("[data-palette-toggle]");
    if (!b) return;
    var on = root.classList.toggle("pal-collapsed");
    store.set("d365.dpal", on ? "collapsed" : "open");
    b.setAttribute("aria-pressed", on ? "false" : "true");
  });
  if (store.get("d365.dpal") === "collapsed") root.classList.add("pal-collapsed");
  /* designer palette: remembered groups, filter, add after the selected box, drag onto the canvas */
  var PALKEY = "d365.dpal.groups";
  function palGroups() { try { return JSON.parse(store.get(PALKEY) || "null"); } catch (e) { return null; } }
  function restorePalette(nav) {
    var saved = palGroups() || { sources: true };
    $$("details[data-group]", nav).forEach(function (d) { d.open = !!saved[d.dataset.group]; });
  }
  document.addEventListener("toggle", function (ev) {
    var d = ev.target;
    if (!d.dataset || !d.dataset.group || !d.closest(".dpalette")) return;
    var nav = d.closest(".dpalette");
    if (nav.dataset.filtering) return;
    var state = {};
    $$("details[data-group]", nav).forEach(function (x) { state[x.dataset.group] = x.open; });
    store.set(PALKEY, JSON.stringify(state));
  }, true);
  document.addEventListener("input", function (ev) {
    var f = ev.target;
    if (!f.matches || !f.matches("[data-pal-filter]")) return;
    var nav = f.closest(".dpalette"), q = f.value.trim().toLowerCase(), any = false;
    if (q) nav.dataset.filtering = "1"; else delete nav.dataset.filtering;
    $$(".pal-item", nav).forEach(function (b) { b.hidden = !!q && b.textContent.toLowerCase().indexOf(q) < 0; });
    $$(".pgrp", nav).forEach(function (g) { g.hidden = !!q && !g.querySelector(".pal-item:not([hidden])"); });
    $$("details[data-group]", nav).forEach(function (d) {
      var hit = !!d.querySelector(".pal-item:not([hidden])");
      d.hidden = !!q && !hit;
      if (q && hit) { d.open = true; any = true; }
    });
    var none = $(".dpal-none", nav);
    if (none) none.hidden = !q || any;
    if (!q) restorePalette(nav);
  });
  function selectedNode() {
    var n = document.querySelector("svg.dag .node.sel");
    return n ? n.getAttribute("data-node") : "";
  }
  document.addEventListener("htmx:configRequest", function (ev) {
    var elt = ev.detail.elt;
    if (!elt || !elt.matches || !elt.matches(".pal-item, .dz-add [hx-post]")) return;
    var sel = selectedNode();
    if (sel) ev.detail.parameters.after = sel;
  });
  var dragged = null;
  document.addEventListener("dragstart", function (ev) {
    var b = ev.target.closest && ev.target.closest(".pal-item[data-add]");
    if (!b) return;
    dragged = b;
    ev.dataTransfer.effectAllowed = "copy";
    ev.dataTransfer.setData("text/plain", b.textContent.trim());
    root.classList.add("pal-dragging");
  });
  document.addEventListener("dragend", function () {
    dragged = null;
    root.classList.remove("pal-dragging");
    $$(".dagwrap.drop-over").forEach(function (w) { w.classList.remove("drop-over"); });
  });
  document.addEventListener("dragover", function (ev) {
    var w = dragged && ev.target.closest && ev.target.closest(".dagwrap");
    if (!w) return;
    ev.preventDefault();
    ev.dataTransfer.dropEffect = "copy";
    w.classList.add("drop-over");
  });
  document.addEventListener("dragleave", function (ev) {
    var w = ev.target.closest && ev.target.closest(".dagwrap");
    if (w && !w.contains(ev.relatedTarget)) w.classList.remove("drop-over");
  });
  document.addEventListener("drop", function (ev) {
    var w = dragged && ev.target.closest && ev.target.closest(".dagwrap");
    if (!w) return;
    ev.preventDefault();
    w.classList.remove("drop-over");
    var b = dragged, sel = selectedNode();
    dragged = null;
    if (window.htmx) window.htmx.ajax("POST", b.dataset.add, { source: b, values: sel ? { after: sel } : {} });
  });

  /* location builder: the scheme picker rewrites the path's URL prefix and follows typing */
  var SCHEME = /^[a-z0-9]+:\/\//i;
  document.addEventListener("change", function (ev) {
    var sel = ev.target;
    if (!sel.matches || !sel.matches(".loc-scheme")) return;
    var input = document.getElementById(sel.dataset.locFor);
    if (!input) return;
    var rest = input.value.replace(SCHEME, "");
    input.value = sel.value ? sel.value + rest : rest;
    input.focus();
  });
  document.addEventListener("input", function (ev) {
    var input = ev.target;
    if (!input.matches || !input.matches(".loc-path")) return;
    var sel = document.querySelector('.loc-scheme[data-loc-for="' + input.id + '"]');
    if (!sel) return;
    var m = SCHEME.exec(input.value), want = m ? m[0].toLowerCase() : "";
    sel.value = Array.prototype.some.call(sel.options, function (o) { return o.value === want; }) ? want : "";
  });

  /* Run <-> Stop for the SQL query and the FetchXML builder: while a .qrunning fragment sits
     in the result area, its Run button becomes a red Stop that cancels the query server-side */
  var RUNS = [["qout", "run-btn"], ["fout", "fb-run"]];
  function runState() {
    RUNS.forEach(function (pair) {
      var box = document.getElementById(pair[0]), btn = document.getElementById(pair[1]);
      if (!box || !btn) return;
      var r = box.querySelector(".qrunning");
      if (r) {
        if (btn.dataset.idle === undefined) { btn.dataset.idle = btn.innerHTML; btn.dataset.idleTitle = btn.title; }
        btn.dataset.cancel = r.dataset.cancel;
        btn.classList.add("danger", "is-running");
        btn.innerHTML = '<span class="spinner" aria-hidden="true"></span>Stop<span class="run-status"></span>';
        btn.querySelector(".run-status").textContent = r.dataset.status || "";
        btn.title = "Stop the query (Esc)";
        btn.setAttribute("aria-label", "Stop the query");
      } else if (btn.dataset.idle !== undefined) {
        btn.innerHTML = btn.dataset.idle;
        btn.title = btn.dataset.idleTitle || "";
        delete btn.dataset.idle;
        delete btn.dataset.idleTitle;
        delete btn.dataset.cancel;
        btn.classList.remove("danger", "is-running");
        btn.removeAttribute("aria-label");
      }
    });
  }
  function stopQuery(btn) {
    if (!btn.dataset.cancel || !window.htmx) return;
    var out = btn.id === "run-btn" ? "#qout" : "#fout";
    window.htmx.ajax("POST", btn.dataset.cancel, { target: out, swap: "innerHTML", headers: { "X-CSRF-Token": csrfToken() } });
  }
  function csrfToken() {
    try { return JSON.parse(document.body.getAttribute("hx-headers") || "{}")["X-CSRF-Token"] || ""; } catch (e) { return ""; }
  }
  document.addEventListener("click", function (ev) {
    var btn = ev.target.closest && ev.target.closest("#run-btn.is-running, #fb-run.is-running");
    if (!btn) return;
    ev.preventDefault();
    ev.stopImmediatePropagation();
    if (ev.isTrusted) stopQuery(btn);  /* a shortcut's synthetic Run click leaves it running */
  }, true);
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Escape") return;
    var btn = document.querySelector("#run-btn.is-running, #fb-run.is-running");
    if (!btn || document.querySelector(".CodeMirror-hints, dialog[open], details.menu[open], details.pop[open], .confirm[role=alertdialog]")) return;
    ev.preventDefault();
    stopQuery(btn);
  });
  document.addEventListener("htmx:afterSettle", runState);

  /* job name input grows with its text */
  document.addEventListener("input", function (ev) {
    if (ev.target.matches && ev.target.matches(".jobname input[name=name]")) ev.target.style.setProperty("--len", Math.max(8, ev.target.value.length));
  });

  function init(el) {
    labelKeys(el);
    toastFrom(el);
    $$(".jobname input[name=name]", el).forEach(function (i) { i.style.setProperty("--len", Math.max(8, i.value.length)); });
  }
  document.addEventListener("htmx:load", function (ev) { init(ev.target); });
  function boot() {
    applyTheme(store.get("d365.theme") || "system");
    restoreUnsaved();
    $$(".dpalette").forEach(restorePalette);
    syncCollapse();
    init(document.body);
    var pending = store.sget("d365.toast");
    if (pending) {
      store.sset("d365.toast", null);
      try { var p = JSON.parse(pending); D365.toast(p[0], p[1]); } catch (e) { /* ignore */ }
    }
    var dock = document.getElementById("dock");
    if (dock && store.get("d365.dock") === "collapsed" && !dock.dataset.keepOpen) dock.classList.add("collapsed");
    var params = new URLSearchParams(window.location.search);
    if (params.get("new") === "1") { var n = $("#new-job-pop"); if (n) { n.open = true; var i = $("input[name=name]", n); if (i) i.focus(); } }
    $$(".msgs .msg.ok[role=status]").forEach(function (m) { if (!m.closest("[data-keep]")) { D365.toast(m.textContent.trim(), "ok"); m.remove(); } });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot); else boot();
  window.matchMedia && window.matchMedia("(min-width: 760px)").addEventListener("change", function (m) { if (m.matches) setNavOpen(false); });
})();
