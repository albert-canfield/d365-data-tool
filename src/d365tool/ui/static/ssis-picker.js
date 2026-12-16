/* Import SSIS panel: searchable file picker (combobox), Browse (native dialog in the
   desktop app, upload in a browser), folder upload and drag and drop. */
(function () {
  "use strict";
  var EXT = /\.(slnx|sln|dtproj|dtsx|params|conmgr|database)$/i;
  var ARCHIVE = /\.(zip|ispac)$/i;
  var ICONS = "/static/icons.svg#";

  function init(root) {
    if (!root || root.__ssis) return;
    root.__ssis = true;
    var form = root.querySelector("#ssis-pick");
    var input = root.querySelector("#ssis-q");
    var list = root.querySelector("#ssis-list");
    var hidden = root.querySelector("#ssis-ref");
    var count = root.querySelector("#ssis-count");
    var out = root.querySelector("#ssis-out");
    var csrf = form.querySelector("[name=csrf]").value;
    var active = -1, timer = null, seq = 0;

    function api() { return window.pywebview && window.pywebview.api; }
    function options() { return Array.prototype.slice.call(list.querySelectorAll("[role=option]")); }
    function open(on) {
      list.hidden = !on || !options().length;
      input.setAttribute("aria-expanded", list.hidden ? "false" : "true");
      if (list.hidden) { active = -1; input.removeAttribute("aria-activedescendant"); }
    }
    function mark(i) {
      var opts = options();
      if (!opts.length) return;
      active = (i + opts.length) % opts.length;
      opts.forEach(function (o, j) { o.setAttribute("aria-selected", j === active ? "true" : "false"); });
      input.setAttribute("aria-activedescendant", opts[active].id);
      opts[active].scrollIntoView({ block: "nearest" });
    }
    function el(tag, cls, text) {
      var e = document.createElement(tag);
      if (cls) e.className = cls;
      if (text) e.textContent = text;
      return e;
    }
    function icon(name, cls) {
      var ns = "http://www.w3.org/2000/svg";
      var svg = document.createElementNS(ns, "svg");
      svg.setAttribute("class", "i " + (cls || ""));
      svg.setAttribute("aria-hidden", "true");
      var use = document.createElementNS(ns, "use");
      use.setAttribute("href", ICONS + name);
      svg.appendChild(use);
      return svg;
    }
    function render(data) {
      list.textContent = "";
      data.results.forEach(function (r, i) {
        var li = el("li");
        li.setAttribute("role", "option");
        li.id = "ssis-opt-" + (i + 1);
        li.dataset.ref = r.ref;
        li.dataset.name = r.name;
        li.setAttribute("aria-selected", "false");
        li.appendChild(icon(r.icon, "ssis-ico k-" + r.kind));
        var text = el("span", "ssis-opt-text");
        text.appendChild(el("strong", "", r.name));
        text.appendChild(el("small", "muted", r.folder || "(top folder)"));
        li.appendChild(text);
        var meta = el("small", "ssis-opt-meta muted");
        if (r.recent) { meta.appendChild(el("span", "badge", "recent")); meta.appendChild(document.createTextNode(" ")); }
        meta.appendChild(document.createTextNode((r.size ? r.size + " · " : "") + r.modified));
        li.appendChild(meta);
        list.appendChild(li);
      });
      if (count) {
        count.textContent = data.results.length ? data.total + " match" + (data.total === 1 ? "" : "es") +
          (data.truncated ? " (search stopped early)" : "") + ". ↑ ↓ and Enter to pick, Esc to close."
          : "No SSIS files match. Try another name, add a folder below, or upload.";
      }
      open(document.activeElement === input);
      if (input.value.trim() && options().length) mark(0);
    }
    function search(refresh) {
      var n = ++seq;
      var url = "/jobs/ssis/search?q=" + encodeURIComponent(input.value) + (refresh ? "&refresh=1" : "");
      fetch(url, { credentials: "same-origin" }).then(function (r) { return r.json(); })
        .then(function (data) { if (n === seq) render(data); })
        .catch(function () {});
    }
    function show(html) {
      out.innerHTML = html;
      if (window.htmx) window.htmx.process(out);
      out.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
    function preview(ref, label) {
      hidden.value = ref;
      if (label) input.value = label;
      open(false);
      if (window.htmx) window.htmx.trigger(form, "ssis-pick");
    }
    function choose(li) { if (li) preview(li.dataset.ref, li.dataset.name); }

    input.addEventListener("input", function () {
      clearTimeout(timer);
      timer = setTimeout(function () { search(false); }, 120);
    });
    input.addEventListener("focus", function () { if (!input.value) search(false); else open(true); });
    input.addEventListener("keydown", function (ev) {
      if (ev.key === "ArrowDown") { ev.preventDefault(); if (list.hidden) open(true); mark(active + 1); }
      else if (ev.key === "ArrowUp") { ev.preventDefault(); if (list.hidden) open(true); mark(active - 1); }
      else if (ev.key === "Enter") {
        ev.preventDefault();
        var opts = options();
        if (!list.hidden && opts.length) choose(opts[active < 0 ? 0 : active]);
      } else if (ev.key === "Escape") {
        if (!list.hidden) { ev.preventDefault(); ev.stopPropagation(); open(false); }
        else if (input.value) { input.value = ""; search(false); }
      }
    });
    input.addEventListener("blur", function () { setTimeout(function () { open(false); }, 150); });
    list.addEventListener("mousedown", function (ev) { ev.preventDefault(); });
    list.addEventListener("click", function (ev) { choose(ev.target.closest("[role=option]")); });
    root.querySelector("[data-ssis-refresh]").addEventListener("click", function () { search(true); input.focus(); });

    function upload(items) {
      var files = items.filter(function (x) { return EXT.test(x.path) || ARCHIVE.test(x.path); });
      var archives = files.filter(function (x) { return ARCHIVE.test(x.path); });
      if (archives.length && files.length > 1) files = [archives[0]];
      if (!files.length) {
        show('<div class="msg err" role="alert">No SSIS project files there (.slnx, .sln, .dtproj, .dtsx, .ispac or a .zip).</div>');
        return;
      }
      var data = new FormData();
      data.append("csrf", csrf);
      files.forEach(function (x) { data.append("files", x.file, x.file.name); data.append("paths", x.path); });
      show('<p class="muted" role="status">Uploading ' + files.length + " file" + (files.length === 1 ? "" : "s") + "&hellip;</p>");
      fetch("/jobs/ssis/upload", { method: "POST", body: data, credentials: "same-origin", headers: { "X-CSRF-Token": csrf } })
        .then(function (r) { return r.text(); }).then(show)
        .catch(function (e) { show('<div class="msg err" role="alert">Upload failed: ' + e + "</div>"); });
    }
    function fromInput(inp) {
      upload(Array.prototype.map.call(inp.files, function (f) { return { file: f, path: f.webkitRelativePath || f.name }; }));
      inp.value = "";
    }
    var filesIn = root.querySelector("#ssis-files"), dirIn = root.querySelector("#ssis-dir");
    filesIn.addEventListener("change", function () { fromInput(filesIn); });
    dirIn.addEventListener("change", function () { fromInput(dirIn); });

    function desktop(method, args) {
      var a = api();
      return a[method].apply(a, args || []).then(function (path) {
        if (!path) return null;
        return a.stage_ssis(path);
      }).then(function (r) {
        if (!r) return;
        if (r.error) show('<div class="msg err" role="alert">' + r.error.replace(/</g, "&lt;") + "</div>");
        else preview(r.ref, r.name);
      });
    }
    root.querySelector("[data-ssis-browse]").addEventListener("click", function () {
      if (api() && api().pick_file) desktop("pick_file", [["*.slnx", "*.sln", "*.dtproj", "*.dtsx", "*.ispac", "*.zip"]]);
      else filesIn.click();
    });
    root.querySelector("[data-ssis-folder]").addEventListener("click", function () {
      if (api() && api().pick_folder) desktop("pick_folder");
      else dirIn.click();
    });

    /* drag and drop: folders are walked with the entries API to keep their structure */
    function walk(entry, prefix, acc) {
      return new Promise(function (done) {
        if (entry.isFile) {
          entry.file(function (f) { acc.push({ file: f, path: prefix + f.name }); done(); }, function () { done(); });
        } else if (entry.isDirectory) {
          var reader = entry.createReader(), all = [];
          (function more() {
            reader.readEntries(function (batch) {
              if (!batch.length) {
                Promise.all(all.map(function (e) { return walk(e, prefix + entry.name + "/", acc); })).then(done);
              } else { all = all.concat(Array.prototype.slice.call(batch)); more(); }
            }, function () { done(); });
          })();
        } else done();
      });
    }
    var depth = 0;
    root.addEventListener("dragenter", function (ev) { ev.preventDefault(); depth++; root.classList.add("drop-on"); });
    root.addEventListener("dragover", function (ev) { ev.preventDefault(); });
    root.addEventListener("dragleave", function () { if (--depth <= 0) { depth = 0; root.classList.remove("drop-on"); } });
    root.addEventListener("drop", function (ev) {
      ev.preventDefault();
      depth = 0;
      root.classList.remove("drop-on");
      var items = ev.dataTransfer.items, acc = [];
      if (items && items.length && items[0].webkitGetAsEntry) {
        var entries = Array.prototype.map.call(items, function (it) { return it.webkitGetAsEntry(); }).filter(Boolean);
        Promise.all(entries.map(function (e) { return walk(e, "", acc); })).then(function () { upload(acc); });
      } else {
        upload(Array.prototype.map.call(ev.dataTransfer.files, function (f) { return { file: f, path: f.name }; }));
      }
    });
  }

  function boot(scope) {
    Array.prototype.forEach.call((scope || document).querySelectorAll("[data-ssis-picker]"), init);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", function () { boot(); });
  else boot();
  document.addEventListener("htmx:load", function (ev) { boot(ev.target); });
})();
