/* Code view of the job and flow designers: CodeMirror YAML editor with schema and metadata
   suggestions, validation as you type (gutter markers and a problems list), save with
   confirmation, reload when the file changes elsewhere, the read-only Compiled panel, and
   the history / diff dialogs (also used by the Design view). */
(function () {
  "use strict";

  function csrf() {
    try {
      return JSON.parse(document.body.getAttribute("hx-headers") || "{}")["X-CSRF-Token"] || "";
    } catch (e) {
      return "";
    }
  }
  function post(url, data, asText) {
    return fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-CSRF-Token": csrf(), "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams(data).toString()
    }).then(function (r) {
      if (asText) return r.text();
      return r.json().catch(function () { return { error: "HTTP " + r.status }; });
    });
  }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  }
  function debounce(fn, ms) {
    var t = null;
    var f = function () {
      var a = arguments, self = this;
      clearTimeout(t);
      t = setTimeout(function () { fn.apply(self, a); }, ms);
    };
    f.cancel = function () { clearTimeout(t); };
    return f;
  }

  /* dialogs: [data-dialog-open="#id"] opens it (after loading data-dialog-load into
     data-dialog-target when given); [data-dialog-close] closes the dialog it is in */
  function openDialog(trigger) {
    var dlg = document.querySelector(trigger.getAttribute("data-dialog-open"));
    if (!dlg || !dlg.showModal) return;
    var url = trigger.getAttribute("data-dialog-load");
    var target = trigger.getAttribute("data-dialog-target");
    if (url && target && window.htmx) window.htmx.ajax("GET", url, { target: target, swap: "innerHTML" });
    if (!dlg.open) dlg.showModal();
  }
  document.addEventListener("click", function (ev) {
    var close = ev.target.closest && ev.target.closest("[data-dialog-close]");
    if (close) {
      var d = close.closest("dialog");
      if (d) d.close();
      return;
    }
    var t = ev.target.closest && ev.target.closest("[data-dialog-open]");
    if (t && t.getAttribute("data-open-on") !== "submit") openDialog(t);
    if (ev.target.tagName === "DIALOG" && ev.target.classList.contains("dlg")) {
      var r = ev.target.getBoundingClientRect();
      var inside = ev.clientX >= r.left && ev.clientX <= r.right && ev.clientY >= r.top && ev.clientY <= r.bottom;
      if (!inside) ev.target.close();
    }
  });
  document.addEventListener("submit", function (ev) {
    var f = ev.target;
    if (f.getAttribute && f.getAttribute("data-open-on") === "submit") openDialog(f);
  }, true);

  /* code page */
  var BADGE = {
    String: "text", Memo: "text", Integer: "int", BigInt: "int", Decimal: "dec", Double: "num",
    Money: "money", Boolean: "bool", DateTime: "date", Lookup: "lookup", Customer: "lookup",
    Owner: "owner", Picklist: "choice", State: "state", Status: "status", Uniqueidentifier: "id"
  };
  function renderItem(node, self, d) {
    node.appendChild(el("span", "h-label", d.displayText || d.text));
    if (d.detail) node.appendChild(el("span", "h-detail", d.detail));
    if (d.badge) node.appendChild(el("span", "h-type", d.badge));
  }

  function init() {
    var root = document.getElementById("codeview");
    var ta = document.getElementById("cv-text");
    if (!root || !ta) return;
    var q = root.dataset.q, kind = root.dataset.kind, ref = root.dataset.ref;
    var profile = root.dataset.profile || "";
    var base = root.dataset.base;
    var statusEl = document.getElementById("cv-status");
    var msgEl = document.getElementById("cv-msg");
    var listEl = document.getElementById("cv-problems");
    var countEl = document.getElementById("cv-count");
    var saveBtn = document.getElementById("cv-save");
    var stateKey = "d365.code." + kind + "." + ref;
    var deepNext = false, lastProblems = [], saving = false, cleanText = "", dirty = false, cm = null;
    var isMac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
    document.querySelectorAll("kbd[data-mod]").forEach(function (k) { k.textContent = isMac ? "Cmd" : "Ctrl"; });

    if (!window.CodeMirror) {
      ta.addEventListener("input", function () { setDirty(true); });
      ta.addEventListener("keydown", function (ev) {
        if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "s") { ev.preventDefault(); save(false); }
      });
      return finishInit(null);
    }

    var hint = function (cm, callback) {
      var data = { text: cm.getValue(), pos: cm.indexFromPos(cm.getCursor()), profile: profile };
      post("/jobs/code/complete?" + q, data).then(function (r) {
        var items = (r.items || []).map(function (i) {
          return {
            text: i.text, displayText: i.label, detail: i.detail, render: renderItem,
            badge: i.type ? (BADGE[i.type] || String(i.type).toLowerCase()) : (i.kind === "key" ? null : i.kind)
          };
        });
        if (!items.length) return callback(null);
        var res = { list: items, from: cm.posFromIndex(r.from), to: cm.posFromIndex(r.to) };
        callback(res);
      }).catch(function () { callback(null); });
    };
    hint.async = true;

    var lint = function (text, done, options, cm) {
      var deep = deepNext;
      deepNext = false;
      setStatus(deep ? "Checking against metadata…" : null);
      post("/jobs/code/check?" + q, { text: text, deep: deep ? "1" : "", profile: profile }).then(function (r) {
        lastProblems = r.problems || [];
        showProblems(lastProblems, r.notes || []);
        var anns = [];
        lastProblems.forEach(function (p) {
          if (p.line === null || p.line === undefined || p.line >= cm.lineCount()) return;
          var line = cm.getLine(p.line) || "";
          var start = p.col !== null && p.col !== undefined && p.col < line.length ? p.col : line.search(/\S|$/);
          anns.push({
            from: CodeMirror.Pos(p.line, start), to: CodeMirror.Pos(p.line, Math.max(line.length, start + 1)),
            message: p.message, severity: p.level === "error" ? "error" : "warning"
          });
        });
        if (deep) setStatus(null);
        var cp = document.getElementById("cp-compiled");
        if (cp && !cp.hidden && !r.syntax) compiledSoon();
        done(anns);
      }).catch(function () { done([]); });
    };
    lint.async = true;

    var keys = {
      "Ctrl-Space": function (c) { c.showHint({ hint: hint, completeSingle: false }); },
      Tab: function (c) {
        if (c.state.completionActive) return CodeMirror.Pass;
        if (c.somethingSelected()) c.indentSelection("add");
        else c.replaceSelection("  ");
      },
      "Shift-Tab": function (c) { c.indentSelection("subtract"); },
      "Ctrl-Q": function (c) { c.foldCode(c.getCursor()); },
      "Alt-F": "findPersistent"
    };
    keys[(isMac ? "Cmd" : "Ctrl") + "-S"] = function () { save(false); };
    keys[(isMac ? "Cmd" : "Ctrl") + "-/"] = "toggleComment";
    cm = CodeMirror.fromTextArea(ta, {
      mode: "yaml", lineNumbers: true, indentUnit: 2, tabSize: 2, indentWithTabs: false,
      lineWrapping: false, matchBrackets: true, autoCloseBrackets: true, foldGutter: true,
      foldOptions: { rangeFinder: CodeMirror.fold.indent, widget: "…" },
      gutters: ["CodeMirror-lint-markers", "CodeMirror-linenumbers", "CodeMirror-foldgutter"],
      lint: { getAnnotations: lint, async: true, delay: 700 },
      extraKeys: keys, viewportMargin: 50
    });
    cm.getInputField().setAttribute("aria-label", (kind === "flow" ? "Flow" : "Job") + " YAML");
    var go = debounce(function () {
      if (cm.state.completionActive || !cm.hasFocus()) return;
      cm.showHint({ hint: hint, completeSingle: false });
    }, 160);
    cm.on("inputRead", function (c, change) {
      if (change.origin !== "+input") return;
      var typed = change.text.join("\n");
      var line = c.getLine(change.to.line).slice(0, c.getCursor().ch);
      if (/^[A-Za-z_]$/.test(typed) && /^\s*(- )?[A-Za-z_][\w.-]*$|:\s+[\w.-]*$|^\s*- [\w.-]*$/.test(line)) go();
      else if (typed === " " && /(:|^\s*-) $/.test(line)) go();
    });
    cm.on("blur", function () { go.cancel(); });
    cm.on("changes", function () { setDirty(cm.getValue() !== cleanText); });
    try {
      var saved = JSON.parse(window.sessionStorage.getItem(stateKey) || "null");
      if (saved && saved.base === base) {
        cm.setCursor(saved.cursor);
        cm.scrollTo(saved.left, saved.top);
      }
    } catch (e) { /* ignore */ }
    window.addEventListener("pagehide", function () {
      try {
        var s = cm.getScrollInfo();
        window.sessionStorage.setItem(stateKey, JSON.stringify({ base: base, cursor: cm.getCursor(), left: s.left, top: s.top }));
      } catch (e) { /* ignore */ }
    });
    finishInit(cm);

    function finishInit(cmi) {
      cleanText = value();
      if (!cmi) check();
      saveBtn.addEventListener("click", function () { save(false); });
      var revert = document.getElementById("cv-revert");
      if (revert) revert.addEventListener("click", function () { reload(true); });
      var deepBtn = document.getElementById("cv-deep");
      if (deepBtn) deepBtn.addEventListener("click", function () {
        showTab("problems");
        if (cmi) { deepNext = true; cmi.performLint(); } else check(true);
      });
      window.addEventListener("beforeunload", function (ev) {
        if (dirty) { ev.preventDefault(); ev.returnValue = ""; }
      });
      document.addEventListener("visibilitychange", function () {
        if (document.visibilityState === "visible") reload(false);
      });
      window.addEventListener("focus", function () { reload(false); });
      var ctab = document.getElementById("ctab-compiled");
      if (ctab) ctab.addEventListener("click", function () { compiled(false); });
      listEl.addEventListener("click", function (ev) {
        var a = ev.target.closest("[data-line]");
        if (!a || !cmi) return;
        var line = parseInt(a.getAttribute("data-line"), 10);
        cmi.focus();
        cmi.setCursor({ line: line, ch: 0 });
        cmi.scrollIntoView({ line: line, ch: 0 }, 80);
      });
      setDirty(false);
    }

    function value() { return cm ? cm.getValue() : ta.value; }
    function setValue(text) {
      if (cm) {
        var cur = cm.getCursor(), s = cm.getScrollInfo();
        cm.setValue(text);
        cm.setCursor(cur);
        cm.scrollTo(s.left, s.top);
        cm.clearHistory();
      } else ta.value = text;
    }
    function setDirty(d) {
      dirty = d;
      document.title = (d ? "● " : "") + document.title.replace(/^● /, "");
      if (!saving) setStatus(null);
    }
    function setStatus(text) {
      statusEl.textContent = text || (dirty ? "Unsaved changes" : "Saved");
      statusEl.classList.toggle("dirty", !text && dirty);
    }
    function showTab(name) {
      var t = document.getElementById("ctab-" + name);
      if (t && t.getAttribute("aria-selected") !== "true") t.click();
    }
    function showMsg(kind2, text, actions) {
      msgEl.innerHTML = "";
      if (!text) { msgEl.hidden = true; return; }
      msgEl.className = "cv-msg msg " + kind2;
      msgEl.appendChild(el("span", "cv-msg-text", text));
      (actions || []).forEach(function (a) {
        var b = el("button", "small " + (a.cls || "secondary"), a.label);
        b.type = "button";
        b.addEventListener("click", a.run);
        msgEl.appendChild(b);
      });
      msgEl.hidden = false;
    }

    function showProblems(problems, notes) {
      var errors = problems.filter(function (p) { return p.level === "error"; }).length;
      var warnings = problems.length - errors;
      countEl.hidden = !problems.length;
      countEl.textContent = String(problems.length);
      countEl.className = "badge " + (errors ? "bad" : problems.length ? "warn" : "");
      listEl.innerHTML = "";
      (notes || []).forEach(function (n) { listEl.appendChild(el("p", "small muted", n)); });
      if (!problems.length) {
        var ok = el("p", "cv-ok");
        ok.appendChild(el("span", "good", "✓ "));
        ok.appendChild(document.createTextNode("No problems found."));
        listEl.appendChild(ok);
        return;
      }
      listEl.appendChild(el("p", "small muted", errors + " error" + (errors === 1 ? "" : "s") + ", " +
        warnings + " warning" + (warnings === 1 ? "" : "s") + (cm ? ". Click one to go to its line." : ".")));
      var ul = el("ul", "cv-findings");
      problems.forEach(function (p) {
        var li = el("li", "cv-f cv-" + p.level);
        var has = p.line !== null && p.line !== undefined;
        var btn = el(has ? "button" : "div", "cv-f-row");
        if (has) { btn.type = "button"; btn.setAttribute("data-line", String(p.line)); }
        btn.appendChild(el("span", "badge " + (p.level === "error" ? "bad" : "warn"), p.level));
        if (has) btn.appendChild(el("span", "cv-f-line", "line " + (p.line + 1)));
        if (p.where && p.where !== "yaml") btn.appendChild(el("span", "cv-f-where", p.where));
        btn.appendChild(el("span", "cv-f-msg", p.message));
        li.appendChild(btn);
        ul.appendChild(li);
      });
      listEl.appendChild(ul);
    }

    function check(deep) {
      post("/jobs/code/check?" + q, { text: value(), deep: deep ? "1" : "", profile: profile }).then(function (r) {
        lastProblems = r.problems || [];
        showProblems(lastProblems, r.notes || []);
      });
    }

    function save(force) {
      if (saving) return;
      saving = true;
      setStatus("Saving…");
      var text = value();
      post("/jobs/code/save?" + q, { text: text, base: base, force: force ? "1" : "" }).then(function (r) {
        saving = false;
        if (r.ok) {
          base = r.hash || base;
          cleanText = text;
          setDirty(false);
          showMsg(null, "");
          setStatus(r.unchanged ? "No changes to save" : "Saved" + (r.version ? " as " + r.version : ""));
          if (!r.unchanged) document.body.dispatchEvent(new CustomEvent("cv-saved"));
          var hc = document.getElementById("cv-hcount");
          if (hc && r.versions) { hc.textContent = String(r.versions); hc.hidden = false; }
          if (document.getElementById("cp-compiled") && !document.getElementById("cp-compiled").hidden) compiled();
          return;
        }
        setStatus(null);
        if (r.problems) showProblems(r.problems, []);
        if (r.blocked) {
          showTab("problems");
          showMsg("err", r.message, [{ label: "Dismiss", cls: "ghost", run: function () { showMsg(null, ""); } }]);
        } else if (r.conflict) {
          showMsg("warn", r.message, [
            { label: "Save anyway", cls: "danger", run: function () { save(true); } },
            { label: "Load the file", cls: "secondary", run: function () { reload(true); } },
            { label: "Cancel", cls: "ghost", run: function () { showMsg(null, ""); } }
          ]);
        } else if (r.confirm) {
          showTab("problems");
          showMsg("warn", r.message, [
            { label: "Save anyway", cls: "secondary", run: function () { save(true); } },
            { label: "Cancel", cls: "ghost", run: function () { showMsg(null, ""); } }
          ]);
        } else {
          showMsg("err", r.error || r.message || "Not saved.");
        }
      }).catch(function (e) {
        saving = false;
        setStatus(null);
        showMsg("err", "Not saved: " + e);
      });
    }

    var reloading = false;
    function reload(explicit) {
      if (reloading) return;
      reloading = true;
      fetch("/jobs/code/text?" + q, { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (r) {
        reloading = false;
        if (!r || typeof r.text !== "string") return;
        if (r.hash === base && !explicit) return;
        if (dirty && !explicit) {
          showMsg("warn", "The file changed on disk (in the designer or another program).", [
            { label: "Load it (drop my edits)", cls: "secondary", run: function () { reload(true); } },
            { label: "Keep editing", cls: "ghost", run: function () { showMsg(null, ""); } }
          ]);
          return;
        }
        base = r.hash;
        cleanText = r.text;
        setValue(r.text);
        setDirty(false);
        showMsg(explicit ? null : "info", explicit ? "" : "Reloaded: the file changed in the designer or another program.");
        if (!cm) check();
      }).catch(function () { reloading = false; });
    }

    var compiledSoon = debounce(function () { compiled(true); }, 300);
    function compiled(quiet) {
      var box = document.getElementById("cv-compiled");
      if (!quiet) box.innerHTML = '<p class="muted small"><span class="spinner"></span>Compiling…</p>';
      post("/jobs/code/compiled?" + q, { text: value() }, true).then(function (html) {
        box.innerHTML = html;
        if (!window.CodeMirror || !CodeMirror.runMode) return;
        box.querySelectorAll("pre[data-mode]").forEach(function (pre) {
          var code = pre.textContent;
          pre.textContent = "";
          CodeMirror.runMode(code, pre.getAttribute("data-mode"), pre);
        });
      });
    }
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
