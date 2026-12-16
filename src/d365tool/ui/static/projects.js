/* Folder pickers: the native folder dialog in the desktop app, else a folder browser served
   by the app (a browser can't hand over a folder's path).

   [data-folder-pick] buttons fill the input named by data-target:
     data-scope="project"   limit the choice to the job's project (data-job / data-flow)
     data-outside="#checkbox"  a checkbox that allows folders outside the project
     data-keep-name         replace only the folder part of a file path in the input
     data-title             the dialog title
   [data-pm-add] / [data-pm-remove] add and remove path map rows; [data-reveal] shows a
   project folder in Finder / Explorer (desktop app only). */
(function () {
  "use strict";
  var current = null;

  function api() { return window.pywebview && window.pywebview.api; }
  function $(sel, root) { return (root || document).querySelector(sel); }

  function folderOf(text) {
    var s = String(text || "");
    var i = Math.max(s.lastIndexOf("/"), s.lastIndexOf("\\"));
    return i < 0 ? { dir: "", name: s } : { dir: s.slice(0, i), name: s.slice(i + 1) };
  }

  function fill(btn, chosen) {
    var input = $(btn.dataset.target);
    if (!input) return;
    var value = chosen;
    if (btn.hasAttribute("data-keep-name")) {
      var name = folderOf(input.value).name;
      value = chosen.replace(/[\\/]+$/, "") + "/" + name;
    }
    input.value = value;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
    input.focus();
  }

  function note(btn, text) {
    var out = btn.closest("form, .folder-pick-wrap, fieldset") || document.body;
    var el = out.querySelector(".folder-pick-msg");
    if (!el) {
      el = document.createElement("div");
      el.className = "msg warn folder-pick-msg";
      el.setAttribute("role", "alert");
      btn.insertAdjacentElement("afterend", el);
    }
    el.textContent = text;
  }

  function outsideAllowed(btn) {
    var cb = btn.dataset.outside ? $(btn.dataset.outside) : null;
    return !!(cb && cb.checked);
  }

  function refParams(btn) {
    var p = new URLSearchParams();
    if (btn.dataset.job) p.set("job", btn.dataset.job);
    if (btn.dataset.flow) p.set("flow", btn.dataset.flow);
    if (btn.dataset.project) p.set("project", btn.dataset.project);
    return p;
  }

  function useNative(btn, path) {
    if (btn.dataset.scope !== "project") { fill(btn, path); return; }
    var p = refParams(btn);
    p.set("path", path);
    fetch("/projects/relpath?" + p.toString(), { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d.inside && !outsideAllowed(btn)) {
          note(btn, "That folder is outside the project. Tick “Allow folders outside the project” to use it.");
          return;
        }
        fill(btn, d.rel);
      });
  }

  function openBrowser(btn) {
    var dlg = $("#folder-dlg");
    if (!dlg) return;
    current = btn;
    var p = refParams(btn);
    if (btn.dataset.scope === "project") {
      p.set("scope", "project");
      if (outsideAllowed(btn)) p.set("outside", "1");
    }
    var t = dlg.querySelector("[data-folder-title]");
    if (t) t.textContent = btn.dataset.title || "Choose a folder";
    var body = $("#folder-body");
    body.innerHTML = '<p class="muted">Loading&hellip;</p>';
    if (typeof dlg.showModal === "function") dlg.showModal(); else dlg.setAttribute("open", "");
    if (window.htmx) window.htmx.ajax("GET", "/projects/browse?" + p.toString(), { target: "#folder-body" });
  }

  document.addEventListener("click", function (ev) {
    var t = ev.target;
    if (!t.closest) return;
    var pick = t.closest("[data-folder-pick]");
    if (pick) {
      ev.preventDefault();
      var a = api();
      if (a && a.pick_project_folder) {
        a.pick_project_folder().then(function (path) { if (path) useNative(pick, path); });
      } else {
        openBrowser(pick);
      }
      return;
    }
    var use = t.closest("[data-fs-use]");
    if (use && current) {
      var chosen = use.dataset.rel != null && current.dataset.scope === "project" ? use.dataset.rel : use.dataset.path;
      fill(current, chosen);
      var dlg = use.closest("dialog");
      if (dlg && dlg.open) dlg.close();
      current = null;
      return;
    }
    var add = t.closest("[data-pm-add]");
    if (add) {
      ev.preventDefault();
      var box = add.closest("[data-pm]");
      var tpl = box && box.querySelector("template[data-pm-template]");
      var rows = box && box.querySelector("[data-pm-rows]");
      if (!tpl || !rows) return;
      var n = Date.now().toString(36);
      var frag = tpl.content.cloneNode(true);
      Array.prototype.forEach.call(frag.querySelectorAll("[id*='__N__'], [data-target*='__N__']"), function (el) {
        if (el.id) el.id = el.id.replace("__N__", n);
        if (el.dataset.target) el.dataset.target = el.dataset.target.replace("__N__", n);
      });
      var src = frag.querySelector("[name='pm.src']"), dst = frag.querySelector("[name='pm.dst']");
      if (src && add.dataset.src) src.value = add.dataset.src;
      if (dst && add.dataset.dst) dst.value = add.dataset.dst;
      rows.appendChild(frag);
      var empty = box.querySelector("[data-pm-empty]");
      if (empty) empty.hidden = true;
      if (add.dataset.src) add.disabled = true;
      var focus = rows.lastElementChild && rows.lastElementChild.querySelector(add.dataset.src ? "[name='pm.dst']" : "[name='pm.src']");
      if (focus) focus.focus();
      return;
    }
    var rm = t.closest("[data-pm-remove]");
    if (rm) {
      ev.preventDefault();
      var row = rm.closest(".pm-row");
      if (row) row.remove();
      return;
    }
    var rev = t.closest("[data-reveal]");
    if (rev) {
      ev.preventDefault();
      var b = api();
      if (b && b.reveal) b.reveal(rev.dataset.reveal);
    }
  });

  function desktopOnly(scope) {
    var a = api();
    Array.prototype.forEach.call((scope || document).querySelectorAll("[data-desktop-only]"), function (el) {
      el.hidden = !(a && a.reveal);
    });
  }
  window.addEventListener("pywebviewready", function () { desktopOnly(); });
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", function () { desktopOnly(); });
  else desktopOnly();
  document.addEventListener("htmx:load", function (ev) { desktopOnly(ev.target); });
})();
