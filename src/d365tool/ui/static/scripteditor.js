/* Script editor for script steps and script tasks: CodeMirror highlighting by language
   (Python, C#, VB.NET), a "New script" template, and compile diagnostics shown as line
   markers. Without CodeMirror the plain textarea keeps working. */
(function () {
  "use strict";
  var CM = "/static/vendor/codemirror/";
  var MODES = { python: "python", csharp: "text/x-csharp", vb: "text/x-vb" };
  var loading = null;

  function load(src) {
    return new Promise(function (resolve, reject) {
      var s = document.createElement("script");
      s.src = src;
      s.onload = resolve;
      s.onerror = reject;
      document.head.appendChild(s);
    });
  }

  function css(href) {
    if (document.querySelector('link[href="' + href + '"]')) return;
    var l = document.createElement("link");
    l.rel = "stylesheet";
    l.href = href;
    document.head.appendChild(l);
  }

  function ensure() {
    if (loading) return loading;
    css(CM + "codemirror.min.css");
    var style = document.createElement("style");
    style.textContent =
      ".script-cm .CodeMirror{height:auto;min-height:14em;max-height:34em;border:1px solid var(--border,#ccc);border-radius:6px;font-size:13px}" +
      ".script-cm .CodeMirror-scroll{min-height:14em;max-height:34em}" +
      ".cm-diag-error{background:rgba(220,38,38,.12)}.cm-diag-warning{background:rgba(217,119,6,.12)}" +
      ".script-diag{width:12px}.script-diag-mark{display:inline-block;width:8px;height:8px;border-radius:50%;margin-left:2px}" +
      ".script-diag-mark.error{background:#dc2626}.script-diag-mark.warning{background:#d97706}" +
      ".script-diags{margin:.4em 0;padding-left:1.2em}.script-diags li.error{color:var(--err,#b91c1c)}" +
      ".script-diags button.link{background:none;border:0;padding:0;color:inherit;text-decoration:underline;cursor:pointer}";
    document.head.appendChild(style);
    var base = window.CodeMirror ? Promise.resolve() : load(CM + "codemirror.min.js");
    loading = base.then(function () {
      return Promise.all(
        ["clike", "python", "vb", "matchbrackets", "closebrackets"].map(function (f) {
          return load(CM + f + ".min.js");
        })
      );
    });
    return loading;
  }

  function parts(box) {
    var form = box.closest("form") || document;
    return {
      ta: form.querySelector('textarea[name="' + box.dataset.codeField + '"]'),
      sel: form.querySelector('[name="' + box.dataset.langField + '"]'),
    };
  }

  function lang(box) {
    var p = parts(box);
    return (p.sel && p.sel.value) || box.dataset.language || "python";
  }

  function templates(box) {
    var el = box.querySelector("[data-script-templates]");
    try {
      return el ? JSON.parse(el.textContent) || {} : {};
    } catch (e) {
      return {};
    }
  }

  function editor(box) {
    var p = parts(box);
    return p.ta && p.ta._cm;
  }

  function clearMarks(cm) {
    if (!cm || !cm._diagLines) return;
    cm._diagLines.forEach(function (h) {
      cm.removeLineClass(h, "background");
    });
    cm._diagLines = [];
    cm.clearGutter("script-diag");
  }

  function enhance(box) {
    if (box._done) return;
    box._done = true;
    var p = parts(box);
    var newBtn = box.querySelector("[data-script-new]");
    if (newBtn) {
      newBtn.addEventListener("click", function () {
        var t = templates(box)[lang(box)];
        if (!t || !p.ta) return;
        var cm = p.ta._cm;
        var cur = cm ? cm.getValue() : p.ta.value;
        if (cur.trim() && !window.confirm("Replace the code with a new " + lang(box) + " script?")) return;
        if (cm) cm.setValue(t);
        else p.ta.value = t;
      });
    }
    if (!p.ta) return;
    ensure().then(function () {
      if (p.ta._cm || !window.CodeMirror) return;
      var wrap = document.createElement("div");
      wrap.className = "script-cm";
      p.ta.parentNode.insertBefore(wrap, p.ta);
      wrap.appendChild(p.ta);
      var cm = CodeMirror.fromTextArea(p.ta, {
        mode: MODES[lang(box)] || "python",
        lineNumbers: true,
        indentUnit: 4,
        matchBrackets: true,
        autoCloseBrackets: true,
        viewportMargin: Infinity,
        gutters: ["script-diag", "CodeMirror-linenumbers"],
      });
      p.ta._cm = cm;
      var status = box.dataset.dirtyStatus;
      cm.on("change", function () {
        cm.save();
        clearMarks(cm);
        var st = status && document.querySelector(status);
        if (st) {
          st.textContent = "Unsaved changes";
          st.classList.add("dirty");
        }
      });
      if (document.querySelector("[data-script-save]")) {
        cm.setOption("extraKeys", { "Ctrl-S": saveNow, "Cmd-S": saveNow });
      }
      if (p.sel) {
        p.sel.addEventListener("change", function () {
          cm.setOption("mode", MODES[p.sel.value] || "python");
        });
      }
    });
  }

  function saveNow() {
    var b = document.querySelector("[data-script-save]");
    if (b) b.click();
  }

  function showDiags(result) {
    var box = result.closest("fieldset, form, .tabbody, #panel") || document;
    var tools = box.querySelector("[data-script-editor]") || document.querySelector("[data-script-editor]");
    if (!tools) return;
    var cm = editor(tools);
    if (!cm && parts(tools).ta && !result._waited) {
      // The editor is still loading: mark the lines once it is there.
      result._waited = true;
      ensure().then(function () {
        setTimeout(function () {
          showDiags(result);
        }, 30);
      });
      return;
    }
    var diags = [];
    try {
      diags = JSON.parse(result.dataset.diags || "[]");
    } catch (e) {
      diags = [];
    }
    if (cm) {
      clearMarks(cm);
      cm._diagLines = [];
      diags.forEach(function (d) {
        if (!d.line) return;
        var h = cm.addLineClass(d.line - 1, "background", "cm-diag-" + d.severity);
        cm._diagLines.push(h);
        var mark = document.createElement("span");
        mark.className = "script-diag-mark " + d.severity;
        mark.title = d.id + " " + d.message;
        cm.setGutterMarker(d.line - 1, "script-diag", mark);
      });
    }
    result.querySelectorAll("[data-goto-line]").forEach(function (b) {
      b.addEventListener("click", function () {
        var line = parseInt(b.dataset.gotoLine, 10) || 1;
        var col = parseInt(b.dataset.gotoCol, 10) || 1;
        var c = editor(tools);
        if (c) {
          c.setCursor({ line: line - 1, ch: col - 1 });
          c.focus();
        }
      });
    });
  }

  function scan(root) {
    (root || document).querySelectorAll("[data-script-editor]").forEach(enhance);
    (root || document).querySelectorAll(".script-result[data-diags]").forEach(function (r) {
      if (r._shown) return;
      r._shown = true;
      showDiags(r);
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    scan(document);
  });
  document.addEventListener("htmx:afterSettle", function (e) {
    scan(e.target && e.target.querySelectorAll ? e.target : document);
  });
  document.addEventListener("htmx:configRequest", function (e) {
    // Send the editor's current text even if the textarea has not caught up yet.
    var params = e.detail && e.detail.parameters;
    document.querySelectorAll("[data-script-editor]").forEach(function (box) {
      var cm = editor(box);
      if (!cm) return;
      cm.save();
      var name = box.dataset.codeField;
      if (params && name && typeof params.set === "function" && params.has && params.has(name)) {
        params.set(name, cm.getValue());
      } else if (params && name && Object.prototype.hasOwnProperty.call(params, name)) {
        params[name] = cm.getValue();
      }
    });
  });
  document.addEventListener("keydown", function (e) {
    if ((e.ctrlKey || e.metaKey) && !e.altKey && (e.key === "s" || e.key === "S")) {
      if (!document.querySelector("[data-script-save]")) return;
      e.preventDefault();
      saveNow();
    }
  });
  window.addEventListener("beforeunload", function (e) {
    var st = document.querySelector("[data-script-editor][data-dirty-status]");
    var el = st && document.querySelector(st.dataset.dirtyStatus);
    if (el && el.classList.contains("dirty")) {
      e.preventDefault();
      e.returnValue = "";
    }
  });
  if (document.readyState !== "loading") scan(document);
})();
