/* Code editors for the query pages: CodeMirror set-up, metadata-driven completion for SQL
   (context from /api/sql/complete) and FetchXML (context worked out here), snippets with
   placeholders, and the syntax help drawer. Without CodeMirror the plain textareas still
   work (Ctrl/Cmd+Enter runs). */
(function () {
  "use strict";
  var D = (window.D365Editor = {});
  var isMac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
  D.mod = isMac ? "Cmd" : "Ctrl";

  /* small helpers */
  D.csrf = function () {
    try {
      return JSON.parse(document.body.getAttribute("hx-headers") || "{}")["X-CSRF-Token"] || "";
    } catch (e) {
      return "";
    }
  };
  D.post = function (url, data, signal) {
    return fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-CSRF-Token": D.csrf(), "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams(data).toString(),
      signal: signal
    }).then(function (r) {
      return r.json().catch(function () { return { error: "HTTP " + r.status }; });
    });
  };
  D.getJSON = function (url, signal) {
    return fetch(url, { credentials: "same-origin", signal: signal }).then(function (r) {
      return r.json().catch(function () { return { error: "HTTP " + r.status }; }).then(function (j) {
        if (!r.ok && !j.error) j.error = "HTTP " + r.status;
        return j;
      });
    });
  };
  D.debounce = function (fn, ms) {
    var t = null;
    var f = function () {
      var args = arguments, self = this;
      clearTimeout(t);
      t = setTimeout(function () { fn.apply(self, args); }, ms);
    };
    f.cancel = function () { clearTimeout(t); };
    return f;
  };
  D.el = function (tag, attrs, children) {
    var e = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        var v = attrs[k];
        if (v === null || v === undefined || v === false) return;
        if (k === "text") e.textContent = v;
        else if (k === "class") e.className = v;
        else if (k.slice(0, 2) === "on") e.addEventListener(k.slice(2), v);
        else if (v === true) e.setAttribute(k, "");
        else e.setAttribute(k, v);
      });
    }
    (children || []).forEach(function (c) {
      if (c === null || c === undefined || c === false) return;
      e.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    });
    return e;
  };
  D.copy = function (text) {
    if (navigator.clipboard && window.isSecureContext !== false) {
      return navigator.clipboard.writeText(text).catch(function () { return fallbackCopy(text); });
    }
    return Promise.resolve(fallbackCopy(text));
  };
  function fallbackCopy(text) {
    var ta = D.el("textarea", { style: "position:fixed;left:-9999px", "aria-hidden": "true" });
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand("copy"); } catch (e) { /* ignore */ }
    document.body.removeChild(ta);
  }
  D.store = {
    get: function (k) { try { return window.sessionStorage.getItem(k); } catch (e) { return null; } },
    set: function (k, v) { try { window.sessionStorage.setItem(k, v); } catch (e) { /* full or private */ } },
    del: function (k) { try { window.sessionStorage.removeItem(k); } catch (e) { /* ignore */ } }
  };
  D.local = {
    get: function (k) { try { return window.localStorage.getItem(k); } catch (e) { return null; } },
    set: function (k, v) { try { window.localStorage.setItem(k, v); } catch (e) { /* ignore */ } }
  };

  /* fuzzy match: prefix > word start > substring > subsequence; 0 = no match */
  D.score = function (q, texts) {
    q = (q || "").toLowerCase();
    if (!q) return 1;
    var best = 0;
    texts.forEach(function (raw) {
      if (!raw) return;
      var t = String(raw).toLowerCase(), s = 0;
      if (t === q) s = 1000;
      else if (t.indexOf(q) === 0) s = 800 - Math.min(t.length, 200);
      else if (t.split(/[\s_\-.()]+/).some(function (w) { return w && w.indexOf(q) === 0; })) s = 600 - Math.min(t.length, 200);
      else if (t.indexOf(q) >= 0) s = 400 - t.indexOf(q);
      else {
        var i = 0, last = -1, gaps = 0, ok = true;
        for (var k = 0; k < q.length; k++) {
          var j = t.indexOf(q[k], i);
          if (j < 0) { ok = false; break; }
          if (last >= 0) gaps += j - last - 1;
          last = j;
          i = j + 1;
        }
        if (ok) s = Math.max(1, 200 - gaps * 5 - t.length);
      }
      if (s > best) best = s;
    });
    return best;
  };

  /* metadata, fetched lazily and kept for the browser session */
  var metaClients = {};
  D.meta = function (profile) {
    profile = profile || "";
    if (metaClients[profile]) return metaClients[profile];
    var prefix = "d365.meta." + profile + ".", q = "?profile=" + encodeURIComponent(profile);
    var entityList = null, entities = {};
    function rowsToObjects(j) {
      return (j.entities || []).map(function (r) {
        return { logical: r[0], set: r[1], display: r[2], primary_id: r[3], primary_name: r[4] };
      });
    }
    var api = {
      profile: profile,
      entities: function () {
        if (entityList) return entityList;
        var cached = D.store.get(prefix + "entities");
        if (cached) {
          try { entityList = Promise.resolve(rowsToObjects(JSON.parse(cached))); return entityList; } catch (e) { /* refetch */ }
        }
        entityList = D.getJSON("/api/meta/entities" + q).then(function (j) {
          if (j.error) { entityList = null; throw new Error(j.error); }
          D.store.set(prefix + "entities", JSON.stringify(j));
          return rowsToObjects(j);
        });
        return entityList;
      },
      entity: function (name) {
        var key = (name || "").toLowerCase();
        if (!key) return Promise.reject(new Error("No table"));
        if (entities[key]) return entities[key];
        var cached = D.store.get(prefix + "e." + key);
        if (cached) {
          try { entities[key] = Promise.resolve(index(JSON.parse(cached))); return entities[key]; } catch (e) { /* refetch */ }
        }
        entities[key] = D.getJSON("/api/meta/entity/" + encodeURIComponent(key) + q).then(function (j) {
          if (j.error) { delete entities[key]; throw new Error(j.error); }
          D.store.set(prefix + "e." + key, JSON.stringify(j));
          return index(j);
        });
        return entities[key];
      },
      loaded: function (name) { return loadedNow[(name || "").toLowerCase()] || null; },
      refresh: function () {
        entityList = null;
        entities = {};
        loadedNow = {};
        try {
          Object.keys(window.sessionStorage).forEach(function (k) { if (k.indexOf(prefix) === 0) D.store.del(k); });
        } catch (e) { /* ignore */ }
        return D.post("/api/meta/entities" + q, {}).then(function () { return api.entities(); });
      }
    };
    var loadedNow = {};
    function index(j) {
      j.byName = {};
      (j.attributes || []).forEach(function (a) { j.byName[a.name] = a; });
      loadedNow[j.logical_name] = j;
      return j;
    }
    metaClients[profile] = api;
    return api;
  };

  /* snippets: ${placeholder} marks; the first is selected, Tab moves to the next */
  D.parseSnippet = function (snippet) {
    var out = "", marks = [], re = /\$\{([^}]*)\}/g, last = 0, m;
    snippet = snippet.replace(/\n+$/, "");
    while ((m = re.exec(snippet))) {
      out += snippet.slice(last, m.index);
      marks.push([out.length, out.length + m[1].length]);
      out += m[1];
      last = re.lastIndex;
    }
    return { text: out + snippet.slice(last), marks: marks };
  };
  D.insertSnippet = function (cm, snippet) {
    var p = D.parseSnippet(snippet);
    var from = cm.getCursor("from"), indent = cm.getLine(from.line).match(/^\s*/)[0];
    var text = p.text.replace(/\n/g, "\n" + indent), shift = [];
    p.marks.forEach(function (mk) {
      var before = p.text.slice(0, mk[0]).split("\n").length - 1;
      shift.push([mk[0] + before * indent.length, mk[1] + before * indent.length]);
    });
    var base = cm.indexFromPos(from);
    cm.replaceSelection(text);
    clearSnippet(cm);
    var marks = shift.map(function (mk) {
      return cm.markText(cm.posFromIndex(base + mk[0]), cm.posFromIndex(base + mk[1]), {
        className: "cm-ph", clearWhenEmpty: false, inclusiveLeft: true, inclusiveRight: true
      });
    });
    if (marks.length) {
      cm.state.d365snippet = { marks: marks, i: 0 };
      var r = marks[0].find();
      if (r) cm.setSelection(r.from, r.to);
    }
    cm.focus();
  };
  function clearSnippet(cm) {
    var s = cm.state.d365snippet;
    if (s) s.marks.forEach(function (m) { m.clear(); });
    cm.state.d365snippet = null;
  }
  function nextPlaceholder(cm) {
    var s = cm.state.d365snippet;
    if (!s) return false;
    while (++s.i < s.marks.length) {
      var r = s.marks[s.i].find();
      if (r) { cm.setSelection(r.from, r.to); return true; }
    }
    clearSnippet(cm);
    return false;
  }

  function commonKeys(extra) {
    var keys = {
      "Ctrl-Space": function (cm) { cm.showHint({ completeSingle: false }); },
      Tab: function (cm) {
        if (nextPlaceholder(cm)) return;
        if (cm.somethingSelected()) cm.indentSelection("add");
        else cm.replaceSelection("  ");
      },
      "Shift-Tab": function (cm) { cm.indentSelection("subtract"); },
      Esc: function (cm) { clearSnippet(cm); return CodeMirror.Pass; }
    };
    keys[D.mod + "-/"] = "toggleComment";
    Object.keys(extra || {}).forEach(function (k) { keys[k] = extra[k]; });
    return keys;
  }

  function labelInput(cm, label) {
    var inp = cm.getInputField();
    inp.setAttribute("aria-label", label);
    inp.setAttribute("aria-autocomplete", "list");
    inp.setAttribute("aria-haspopup", "listbox");
  }

  function renderItem(el, self, d) {
    el.appendChild(D.el("span", { class: "h-label", text: d.displayText || d.text }));
    if (d.detail) el.appendChild(D.el("span", { class: "h-detail", text: d.detail }));
    if (d.badge) el.appendChild(D.el("span", { class: "h-type", text: d.badge }));
  }

  function autoTrigger(cm, test, hint) {
    var go = D.debounce(function () {
      if (cm.state.completionActive || !cm.hasFocus()) return;
      cm.showHint({ hint: hint, completeSingle: false });
    }, 140);
    cm.on("inputRead", function (cm2, change) {
      if (change.origin !== "+input") return;
      var line = cm2.getLine(change.to.line).slice(0, cm2.getCursor().ch);
      if (test(change.text.join("\n"), line)) go();
    });
    cm.on("blur", function () { go.cancel(); });
  }

  /* SQL */
  var sqlCtl = null;
  var BADGE = {
    String: "text", Memo: "text", Integer: "int", BigInt: "int", Decimal: "dec", Double: "num",
    Money: "money", Boolean: "bool", DateTime: "date", Lookup: "lookup", Customer: "lookup",
    Owner: "owner", Picklist: "choice", State: "state", Status: "status",
    MultiSelectPicklist: "choices", Uniqueidentifier: "id", Virtual: "virtual", EntityName: "name"
  };

  D.sqlHint = function (profile) {
    var hint = function (cm, callback) {
      var text = cm.getValue(), pos = cm.indexFromPos(cm.getCursor()), offset = 0;
      if (text.length > 6000) {
        // Send only the statement around the cursor.
        var a = text.lastIndexOf(";", pos - 1) + 1, b = text.indexOf(";", pos);
        if (b < 0) b = text.length;
        a = Math.max(a, pos - 5000);
        b = Math.min(b, pos + 3000);
        offset = a;
        text = text.slice(a, b);
        pos -= a;
      }
      if (sqlCtl) sqlCtl.abort();
      sqlCtl = window.AbortController ? new AbortController() : null;
      D.post("/api/sql/complete", { profile: profile, sql: text, pos: pos }, sqlCtl && sqlCtl.signal)
        .then(function (r) {
          var items = (r.items || []).map(function (i) {
            return {
              text: i.text, displayText: i.label, detail: i.detail,
              badge: i.type ? (BADGE[i.type] || i.type.toLowerCase()) : (i.kind === "entity" ? "table" : i.kind === "keyword" || i.kind === "function" ? null : i.kind),
              kind: i.kind, render: renderItem
            };
          });
          if (!items.length) return callback(null);
          var data = { list: items, from: cm.posFromIndex(r.from + offset), to: cm.posFromIndex(r.to + offset) };
          CodeMirror.on(data, "pick", function (c) {
            if (/\.$/.test(c.text)) setTimeout(function () { cm.showHint({ hint: hint, completeSingle: false }); }, 10);
          });
          callback(data);
        })
        .catch(function () { callback(null); });
    };
    hint.async = true;
    return hint;
  };

  D.mountSql = function (ta, opts) {
    opts = opts || {};
    if (!window.CodeMirror) {
      ta.addEventListener("keydown", function (ev) {
        if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") {
          ev.preventDefault();
          if (ev.shiftKey) { if (opts.explain) opts.explain(); } else if (opts.run) opts.run();
        }
      });
      return null;
    }
    var hint = D.sqlHint(opts.profile);
    var extra = {};
    extra[D.mod + "-Enter"] = function () { if (opts.run) opts.run(); };
    extra["Shift-" + D.mod + "-Enter"] = function () { if (opts.explain) opts.explain(); };
    var cm = CodeMirror.fromTextArea(ta, {
      mode: "text/x-mssql",
      lineNumbers: true,
      lineWrapping: false,
      matchBrackets: true,
      autoCloseBrackets: "()[]''\"\"",
      tabSize: 2,
      indentUnit: 2,
      inputStyle: "contenteditable",
      spellcheck: false,
      placeholder: ta.getAttribute("placeholder") || "",
      hintOptions: { hint: hint, completeSingle: false, closeOnUnfocus: true },
      extraKeys: commonKeys(extra)
    });
    labelInput(cm, ta.getAttribute("aria-label") || "SQL");
    cm.on("change", function () { cm.save(); });
    autoTrigger(cm, function (typed, line) {
      return /^[\w.']$/.test(typed) || (/^\s$/.test(typed) && /\b(from|join)\s$/i.test(line));
    }, hint);
    return cm;
  };

  /* FetchXML: completion from metadata, worked out from the text before the cursor */
  var FX_CHILDREN = {
    "": ["fetch"],
    fetch: ["entity"],
    entity: ["attribute", "all-attributes", "order", "filter", "link-entity"],
    "link-entity": ["attribute", "all-attributes", "order", "filter", "link-entity"],
    filter: ["condition", "filter", "link-entity"],
    condition: ["value"]
  };
  var FX_ATTRS = {
    fetch: ["top", "count", "page", "paging-cookie", "distinct", "no-lock", "aggregate", "returntotalrecordcount", "version", "mapping", "output-format", "datasource", "latematerialize", "useraworderby"],
    entity: ["name"],
    "link-entity": ["name", "from", "to", "alias", "link-type", "intersect", "visible"],
    attribute: ["name", "alias", "aggregate", "groupby", "distinct", "dategrouping", "usertimezone"],
    order: ["attribute", "alias", "descending", "entityname"],
    filter: ["type", "isquickfindfields"],
    condition: ["attribute", "operator", "value", "valueof", "entityname", "uiname", "uitype"]
  };
  var FX_VALUES = {
    "link-type": ["inner", "outer", "any", "not any", "all", "not all", "exists", "in", "matchfirstrowusingcrossapply"],
    aggregate: ["count", "countcolumn", "sum", "avg", "min", "max"],
    dategrouping: ["day", "week", "month", "quarter", "year", "fiscal-period", "fiscal-year"],
    type: ["and", "or"]
  };
  var FX_BOOL = ["distinct", "no-lock", "returntotalrecordcount", "descending", "groupby", "intersect", "visible", "latematerialize", "useraworderby", "usertimezone"];
  D.FX = { children: FX_CHILDREN, attrs: FX_ATTRS, values: FX_VALUES, bools: FX_BOOL };

  function parseAttrs(s) {
    var out = {}, re = /([\w:-]+)\s*=\s*("([^"]*)"|'([^']*)')/g, m;
    while ((m = re.exec(s))) out[m[1]] = m[3] !== undefined ? m[3] : m[4];
    return out;
  }
  D.xmlContext = function (before) {
    var src = before.replace(/<!--[\s\S]*?-->/g, function (c) { return c.replace(/[^\n]/g, " "); });
    if (/<!--(?![\s\S]*-->)/.test(src)) return { kind: "none" };
    var lt = src.lastIndexOf("<"), gt = src.lastIndexOf(">");
    var stack = [], re = /<(\/?)([\w-]+)([^<>]*?)(\/?)>/g, m;
    var head = lt > gt ? src.slice(0, lt) : src;
    while ((m = re.exec(head))) {
      if (m[1]) {
        for (var i = stack.length - 1; i >= 0; i--) if (stack[i].name === m[2]) { stack.length = i; break; }
      } else if (!m[4]) stack.push({ name: m[2], attrs: parseAttrs(m[3]) });
    }
    var parent = stack.length ? stack[stack.length - 1] : null;
    if (lt <= gt) {
      var tail = src.slice(gt + 1);
      if (parent && parent.name === "value" && !/</.test(tail)) {
        return { kind: "text", stack: stack, prefix: tail.trim(), from: before.length - tail.replace(/^\s+/, "").length };
      }
      return { kind: "none", stack: stack };
    }
    var inTag = src.slice(lt + 1);
    if (/^\/?[\w-]*$/.test(inTag)) {
      var closing = inTag.charAt(0) === "/";
      return { kind: "tag", stack: stack, closing: closing, prefix: inTag.replace(/^\//, ""), from: lt + 1 + (closing ? 1 : 0) };
    }
    var nm = /^([\w-]+)/.exec(inTag), elem = nm ? nm[1] : "";
    var attrs = parseAttrs(inTag);
    var av = /([\w:-]+)\s*=\s*(["'])([^"']*)$/.exec(inTag);
    if (av) return { kind: "value", stack: stack, elem: elem, attr: av[1], attrs: attrs, prefix: av[3], from: before.length - av[3].length };
    var an = /\s([\w:-]*)$/.exec(inTag);
    if (an) return { kind: "attr", stack: stack, elem: elem, attrs: attrs, prefix: an[1], from: before.length - an[1].length };
    return { kind: "none", stack: stack };
  };

  // The entity an element at the top of `stack` belongs to (for attribute names).
  function owner(stack, skipSelf) {
    for (var i = stack.length - 1 - (skipSelf ? 1 : 0); i >= 0; i--) {
      if (stack[i].name === "entity" || stack[i].name === "link-entity") return stack[i].attrs.name || null;
    }
    return null;
  }
  function aliasMap(text) {
    var out = {}, re = /<link-entity\b([^>]*)>/g, m;
    while ((m = re.exec(text))) {
      var a = parseAttrs(m[1]);
      if (a.alias && a.name) out[a.alias.toLowerCase()] = a.name;
    }
    return out;
  }

  D.fetchHint = function (profile, operators) {
    var meta = D.meta(profile);
    var hint = function (cm, callback) {
      var cur = cm.getCursor(), idx = cm.indexFromPos(cur), full = cm.getValue();
      var ctx = D.xmlContext(full.slice(0, idx));
      var finish = function (list, from) {
        if (!list || !list.length) return callback(null);
        var data = { list: list.slice(0, 150), from: cm.posFromIndex(from), to: cur };
        CodeMirror.on(data, "pick", function (c) {
          if (c.reopen) setTimeout(function () { cm.showHint({ hint: hint, completeSingle: false }); }, 10);
        });
        callback(data);
      };
      var ranked = function (items, prefix, keys) {
        return items.map(function (it) { return [D.score(prefix, keys(it)), it]; })
          .filter(function (p) { return p[0] > 0; })
          .sort(function (a, b) { return b[0] - a[0]; })
          .map(function (p) { return p[1]; });
      };
      var attrItems = function (ent, prefix) {
        if (!ent) return finish([], 0);
        meta.entity(ent).then(function (m) {
          finish(ranked(m.attributes, prefix, function (a) { return [a.name, a.display]; }).map(function (a) {
            return { text: a.name, displayText: a.name, detail: a.display || "", badge: BADGE[a.type] || a.type, render: renderItem };
          }), ctx.from);
        }).catch(function () { callback(null); });
      };
      if (ctx.kind === "tag") {
        var parent = ctx.stack.length ? ctx.stack[ctx.stack.length - 1].name : "";
        var names = ctx.closing ? (parent ? [parent + ">"] : []) : (FX_CHILDREN[parent] || []);
        return finish(names.filter(function (n) { return n.indexOf(ctx.prefix) === 0; }).map(function (n) {
          return { text: n, displayText: n, render: renderItem, detail: ctx.closing ? "close" : "element" };
        }), ctx.from);
      }
      if (ctx.kind === "attr") {
        var have = ctx.attrs || {};
        return finish((FX_ATTRS[ctx.elem] || []).filter(function (a) { return !(a in have) && a.indexOf(ctx.prefix) === 0; }).map(function (a) {
          return {
            text: a + '=""', displayText: a, detail: "attribute", reopen: true, render: renderItem,
            hint: function (cm2, data, c) {
              cm2.replaceRange(c.text, data.from, data.to, "complete");
              var p = cm2.getCursor();
              cm2.setCursor({ line: p.line, ch: p.ch - 1 });
            }
          };
        }), ctx.from);
      }
      if (ctx.kind === "text") {
        // <value> inside a condition: the column's choices
        var cond = ctx.stack[ctx.stack.length - 2];
        if (!cond || cond.name !== "condition") return callback(null);
        return optionItems(cond.attrs, ctx.stack.slice(0, -2), ctx.prefix);
      }
      if (ctx.kind !== "value") return callback(null);
      var a = ctx.attr, e = ctx.elem, p = ctx.prefix;
      if ((e === "entity" || e === "link-entity") && a === "name") {
        return meta.entities().then(function (rows) {
          finish(ranked(rows, p, function (r) { return [r.logical, r.display]; }).map(function (r) {
            return { text: r.logical, displayText: r.display || r.logical, detail: r.logical, badge: "table", render: renderItem };
          }), ctx.from);
        }).catch(function () { callback(null); });
      }
      if ((e === "attribute" && a === "name") || ((e === "order" || e === "condition") && a === "attribute")) {
        var ent = owner(ctx.stack.concat([{ name: e, attrs: ctx.attrs }]), true);
        if (ctx.attrs.entityname) ent = aliasMap(full)[ctx.attrs.entityname.toLowerCase()] || ent;
        return attrItems(ent, p);
      }
      if (e === "link-entity" && a === "from") return attrItems(ctx.attrs.name, p);
      if (e === "link-entity" && a === "to") return attrItems(owner(ctx.stack, false), p);
      if (e === "condition" && a === "valueof") return attrItems(owner(ctx.stack, false), p);
      if ((e === "condition" || e === "order") && a === "entityname") {
        var aliases = Object.keys(aliasMap(full));
        return finish(aliases.filter(function (x) { return x.indexOf(p.toLowerCase()) === 0; }).map(function (x) {
          return { text: x, displayText: x, detail: "alias", render: renderItem };
        }), ctx.from);
      }
      if (e === "condition" && a === "operator") {
        var ent2 = owner(ctx.stack.concat([{ name: e, attrs: ctx.attrs }]), true);
        if (ctx.attrs.entityname) ent2 = aliasMap(full)[ctx.attrs.entityname.toLowerCase()] || ent2;
        var listOps = function (group) {
          finish(operators.filter(function (o) {
            return o.op.indexOf(p) >= 0 && (!group || o.types.indexOf(group) >= 0 || o.types.indexOf("any") >= 0);
          }).map(function (o) {
            return { text: o.op, displayText: o.op, detail: o.text, render: renderItem };
          }), ctx.from);
        };
        if (!ent2 || !ctx.attrs.attribute) return listOps(null);
        return meta.entity(ent2).then(function (m) {
          var at = m.byName[ctx.attrs.attribute.toLowerCase()];
          listOps(at ? at.group : null);
        }).catch(function () { listOps(null); });
      }
      if (e === "condition" && a === "value") return optionItems(ctx.attrs, ctx.stack, p);
      if (FX_VALUES[a] && !(e === "fetch" && a === "aggregate")) {
        return finish(FX_VALUES[a].filter(function (v) { return v.indexOf(p) === 0; }).map(function (v) {
          return { text: v, displayText: v, render: renderItem };
        }), ctx.from);
      }
      if (FX_BOOL.indexOf(a) >= 0 || (e === "fetch" && a === "aggregate")) {
        return finish(["true", "false"].filter(function (v) { return v.indexOf(p) === 0; }).map(function (v) {
          return { text: v, displayText: v, render: renderItem };
        }), ctx.from);
      }
      callback(null);

      function optionItems(attrs, stack, prefix) {
        var ent3 = owner(stack, false);
        if (attrs.entityname) ent3 = aliasMap(full)[attrs.entityname.toLowerCase()] || ent3;
        if (!ent3 || !attrs.attribute) return callback(null);
        meta.entity(ent3).then(function (m) {
          var at = m.byName[attrs.attribute.toLowerCase()];
          if (!at || !at.options) return callback(null);
          finish(ranked(at.options, prefix, function (o) { return [String(o.value), o.label]; }).map(function (o) {
            return { text: String(o.value), displayText: o.label, detail: String(o.value), render: renderItem };
          }), ctx.from);
        }).catch(function () { callback(null); });
      }
    };
    hint.async = true;
    return hint;
  };

  D.mountFetchXml = function (ta, opts) {
    opts = opts || {};
    if (!window.CodeMirror) return null;
    var hint = D.fetchHint(opts.profile, opts.operators || []);
    var extra = {};
    if (opts.run) extra[D.mod + "-Enter"] = function () { opts.run(); };
    var cm = CodeMirror.fromTextArea(ta, {
      mode: "application/xml",
      lineNumbers: true,
      matchBrackets: true,
      autoCloseTags: true,
      autoCloseBrackets: "\"\"''",
      tabSize: 2,
      indentUnit: 2,
      inputStyle: "contenteditable",
      spellcheck: false,
      placeholder: ta.getAttribute("placeholder") || "",
      hintOptions: { hint: hint, completeSingle: false, closeCharacters: /[\s()\[\]{};:>,]/ },
      extraKeys: commonKeys(extra)
    });
    labelInput(cm, ta.getAttribute("aria-label") || "FetchXML");
    cm.on("change", function () { cm.save(); });
    autoTrigger(cm, function (typed, line) {
      return /^[\w<"-]$/.test(typed) || (typed === " " && /<[\w-]+[^>]*$/.test(line));
    }, hint);
    return cm;
  };

  /* syntax help drawer */
  var helpData = {};
  D.initHelp = function (opts) {
    var box = document.getElementById("help");
    var toggle = document.getElementById("help-toggle");
    if (!box || !toggle) return;
    var body = box.querySelector("[data-help-body]"), search = box.querySelector("[data-help-search]");
    var topic = box.dataset.topic || "sql";
    function setOpen(on) {
      box.hidden = !on;
      toggle.setAttribute("aria-expanded", on ? "true" : "false");
      D.local.set("d365.help.open", on ? "1" : "0");
      if (on) { load(topic); search.focus(); }
    }
    toggle.addEventListener("click", function () { setOpen(box.hidden); });
    box.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") { setOpen(false); toggle.focus(); }
    });
    box.querySelector("[data-help-close]").addEventListener("click", function () { setOpen(false); toggle.focus(); });
    Array.prototype.forEach.call(box.querySelectorAll("[data-help-topic]"), function (b) {
      b.addEventListener("click", function () {
        topic = b.dataset.helpTopic;
        Array.prototype.forEach.call(box.querySelectorAll("[data-help-topic]"), function (x) {
          x.setAttribute("aria-pressed", x === b ? "true" : "false");
        });
        load(topic);
      });
    });
    search.addEventListener("input", D.debounce(function () { render(); }, 100));
    function load(t) {
      if (helpData[t]) return render();
      body.textContent = "Loading...";
      D.getJSON("/api/help/" + t).then(function (j) { helpData[t] = j; render(); })
        .catch(function () { body.textContent = "Help could not be loaded."; });
    }
    function render() {
      var data = helpData[topic];
      if (!data) return;
      var q = search.value.trim().toLowerCase(), shown = 0;
      body.textContent = "";
      data.sections.forEach(function (sec) {
        var items = sec.items.filter(function (it) {
          return !q || [sec.title, it.title, it.text, it.snippet].join(" ").toLowerCase().indexOf(q) >= 0;
        });
        if (!items.length) return;
        var det = D.el("details", { class: "helpsec", open: !!q || sec === data.sections[0] || undefined });
        det.appendChild(D.el("summary", { text: sec.title + " (" + items.length + ")" }));
        items.forEach(function (it) {
          shown++;
          var row = D.el("div", { class: "helpitem" }, [
            D.el("div", { class: "helptitle" }, [D.el("strong", { text: it.title }),
              it.where ? D.el("span", { class: "badge where-" + it.where, text: it.where === "server" ? "server" : it.where === "local" ? "local" : "server or local" }) : null]),
            it.text ? D.el("p", { text: it.text }) : null
          ]);
          if (it.snippet) {
            var code = D.parseSnippet(it.snippet).text;
            row.appendChild(D.el("pre", { text: code }));
            var canInsert = opts.insert && opts.insert[topic];
            row.appendChild(D.el("div", { class: "row" }, [
              canInsert ? D.el("button", { type: "button", class: "small", text: "Insert", onclick: function () { opts.insert[topic](it.snippet); } }) : null,
              D.el("button", { type: "button", class: "secondary small", text: "Copy", onclick: function (ev) {
                var b = ev.currentTarget;
                D.copy(code).then(function () { b.textContent = "Copied"; setTimeout(function () { b.textContent = "Copy"; }, 1200); });
              } })
            ]));
          }
          det.appendChild(row);
        });
        body.appendChild(det);
      });
      if (!shown) body.appendChild(D.el("p", { class: "muted", text: "Nothing matches." }));
    }
    if (D.local.get("d365.help.open") === "1") setOpen(true);
  };

  /* Query page */
  D.initQueryPage = function () {
    var ta = document.getElementById("sql");
    if (!ta) return;
    var profile = ta.dataset.profile || "";
    var run = function () { htmx.trigger("#run-btn", "click"); };
    var explain = function () { htmx.trigger("#explain-btn", "click"); };
    var cm = D.mountSql(ta, { profile: profile, run: run, explain: explain });
    if (cm) {
      document.body.addEventListener("htmx:configRequest", function () { cm.save(); });
      var form = document.getElementById("qf");
      if (form) form.addEventListener("submit", function () { cm.save(); });
      cm.focus();
      cm.setCursor(cm.lineCount(), 0);
    }
    var toFetch = document.getElementById("to-fetch");
    if (toFetch) {
      toFetch.addEventListener("click", function () {
        if (cm) cm.save();
        var sql = ta.value.trim(), msg = document.getElementById("qmsg");
        if (!sql) return;
        D.post("/api/sql/to-fetch", { profile: profile, sql: sql }).then(function (r) {
          if (r.ok) {
            window.location.href = "/fetch?profile=" + encodeURIComponent(profile) + "&xml=" + encodeURIComponent(r.fetchxml);
          } else if (msg) {
            msg.textContent = r.error || "Could not convert.";
            msg.hidden = false;
          }
        });
      });
    }
    D.initHelp({ insert: cm ? { sql: function (s) { D.insertSnippet(cm, s); } } : null });
  };
})();
