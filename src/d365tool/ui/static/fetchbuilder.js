/* FetchXML builder: the query is a tree kept in `state`, serialised to FetchXML on every
   change. Elements and attributes the builder doesn't model are kept and written back. */
(function () {
  "use strict";
  var D = window.D365Editor;
  var root = document.getElementById("fb");
  if (!D || !root) return;
  var el = D.el;
  var profile = root.dataset.profile || "";
  var meta = D.meta(profile);
  var OPS = JSON.parse(document.getElementById("fb-operators").textContent || "[]");
  var OPMAP = {};
  OPS.forEach(function (o) { OPMAP[o.op] = o; });
  var INIT = JSON.parse(document.getElementById("fb-init").textContent || "{}");
  var SAVE_KEY = "d365.fetch." + profile;
  var AGGS = [["", "Group by"], ["count", "Count rows"], ["countcolumn", "Count values"], ["sum", "Sum"], ["avg", "Average"], ["min", "Min"], ["max", "Max"]];
  var DATEGROUPS = ["", "day", "week", "month", "quarter", "year", "fiscal-period", "fiscal-year"];
  var LINK_TYPES = D.FX.values["link-type"];
  var BADGE = { String: "text", Memo: "text", Integer: "int", BigInt: "int", Decimal: "dec", Double: "num", Money: "money", Boolean: "bool", DateTime: "date", Lookup: "lookup", Customer: "lookup", Owner: "owner", Picklist: "choice", State: "state", Status: "status", MultiSelectPicklist: "choices", Uniqueidentifier: "id" };

  /* model */
  var seq = 0;
  function nid() { return "n" + (++seq); }
  function newEntity(kind, name) {
    return { id: nid(), kind: kind, name: name || "", alias: "", from: "", to: "", linkType: "inner", intersect: false,
      allAttrs: false, attrs: [], filter: newFilter("and"), orders: [], links: [], extra: {}, unknown: [], open: true };
  }
  function newFilter(type) { return { id: nid(), kind: "filter", type: type || "and", items: [], extra: {}, unknown: [], open: true }; }
  function newCondition(attr, entityname) {
    return { id: nid(), kind: "condition", attribute: attr || "", entityname: entityname || "", operator: "eq", values: [""], valueAttrs: [], valueof: "", extra: {}, unknown: [] };
  }
  function newState() {
    return { fetch: { id: "fetch", top: "", count: "", page: "", distinct: false, nolock: false, aggregate: false, total: false, extra: {}, unknown: [] }, entity: newEntity("entity") };
  }
  var state = newState();
  var selected = "fetch";
  var lastSql = null, lastRunXml = null;

  /* FetchXML text */
  function esc(v) { return String(v).replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;").replace(/>/g, "&gt;"); }
  function escText(v) { return String(v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"); }
  function attrs(pairs, extra) {
    var out = "";
    pairs.forEach(function (p) { if (p[1] !== "" && p[1] !== null && p[1] !== undefined && p[1] !== false) out += " " + p[0] + '="' + esc(p[1]) + '"'; });
    Object.keys(extra || {}).forEach(function (k) { out += " " + k + '="' + esc(extra[k]) + '"'; });
    return out;
  }
  function pad(n) { return new Array(n + 1).join("  "); }
  function raw(lines, text, depth) {
    text.split("\n").forEach(function (l) { lines.push(pad(depth) + l.replace(/^\s+/, "")); });
  }
  function arity(op) { return (OPMAP[op] || {}).values || null; }

  function serialize(st) {
    st = st || state;
    var f = st.fetch, lines = [];
    lines.push("<fetch" + attrs([["top", f.top], ["count", f.count], ["page", f.page], ["distinct", f.distinct && "true"],
      ["no-lock", f.nolock && "true"], ["aggregate", f.aggregate && "true"], ["returntotalrecordcount", f.total && "true"]], f.extra) + ">");
    entityXml(st.entity, 1, lines, f.aggregate);
    f.unknown.forEach(function (u) { raw(lines, u, 1); });
    lines.push("</fetch>");
    return lines.join("\n");
  }
  function entityXml(e, depth, lines, agg) {
    var tag = e.kind === "entity" ? "entity" : "link-entity";
    var a = [["name", e.name]];
    if (e.kind === "link") {
      a.push(["from", e.from], ["to", e.to], ["alias", e.alias], ["link-type", e.linkType !== "inner" && e.linkType], ["intersect", e.intersect && "true"]);
    }
    var body = [];
    if (e.allAttrs) body.push(pad(depth + 1) + "<all-attributes />");
    else e.attrs.forEach(function (c) {
      body.push(pad(depth + 1) + "<attribute" + attrs([["name", c.name], ["alias", c.alias],
        ["groupby", agg && c.groupby && "true"], ["aggregate", agg && !c.groupby && c.aggregate],
        ["distinct", agg && c.aggregate === "countcolumn" && c.distinct && "true"],
        ["dategrouping", agg && c.groupby && c.dategrouping]], c.extra) + " />");
    });
    e.orders.forEach(function (o) {
      var useAlias = agg && o.alias;
      body.push(pad(depth + 1) + "<order" + attrs([["attribute", !useAlias && o.attribute], ["alias", useAlias && o.alias],
        ["entityname", o.entityname], ["descending", o.descending && "true"]], o.extra) + " />");
    });
    filterXml(e.filter, depth + 1, body, true);
    e.links.forEach(function (l) { entityXml(l, depth + 1, body, agg); });
    e.unknown.forEach(function (u) { raw(body, u, depth + 1); });
    var open = pad(depth) + "<" + tag + attrs(a, e.extra);
    if (!body.length) { lines.push(open + " />"); return; }
    lines.push(open + ">");
    body.forEach(function (l) { lines.push(l); });
    lines.push(pad(depth) + "</" + tag + ">");
  }
  function filterXml(f, depth, lines, top) {
    var body = [];
    f.items.forEach(function (it) {
      if (it.kind === "filter") filterXml(it, depth + 1, body, false);
      else conditionXml(it, depth + 1, body);
    });
    f.unknown.forEach(function (u) { raw(body, u, depth + 1); });
    if (!body.length) return;
    lines.push(pad(depth) + "<filter" + attrs([["type", f.type]], f.extra) + ">");
    body.forEach(function (l) { lines.push(l); });
    lines.push(pad(depth) + "</filter>");
  }
  function conditionXml(c, depth, lines) {
    var ar = arity(c.operator), vals = c.values || [];
    var children = !c.valueof && (ar === "many" || ar === "two" || (ar === null && (vals.length > 1 || c.valueAttrs.length > 0)));
    var single = !c.valueof && !children && ar !== "none" ? (vals[0] || "") : null;
    var head = pad(depth) + "<condition" + attrs([["entityname", c.entityname], ["attribute", c.attribute], ["operator", c.operator]]) +
      (single !== null ? ' value="' + esc(single) + '"' : "") + attrs([["valueof", c.valueof]], c.extra);
    var inner = [];
    if (children) {
      vals.forEach(function (v, i) { inner.push(pad(depth + 1) + "<value" + attrs([], c.valueAttrs[i] || {}) + ">" + escText(v) + "</value>"); });
    }
    c.unknown.forEach(function (u) { raw(inner, u, depth + 1); });
    if (!inner.length) { lines.push(head + " />"); return; }
    lines.push(head + ">");
    inner.forEach(function (l) { lines.push(l); });
    lines.push(pad(depth) + "</condition>");
  }

  function parse(text) {
    var doc = new DOMParser().parseFromString(text, "application/xml");
    var perr = doc.getElementsByTagName("parsererror")[0];
    if (perr) throw new Error("Not well-formed XML: " + (perr.textContent || "").trim().split("\n")[0]);
    var r = doc.documentElement;
    if (r.nodeName !== "fetch") throw new Error("The root element must be <fetch>.");
    var st = newState(), f = st.fetch;
    f.top = "";
    var known = { top: "top", count: "count", page: "page" };
    Array.prototype.forEach.call(r.attributes, function (a) {
      var v = a.value, n = a.name;
      if (known[n]) f[known[n]] = v;
      else if (n === "distinct") f.distinct = isTrue(v);
      else if (n === "no-lock") f.nolock = isTrue(v);
      else if (n === "aggregate") f.aggregate = isTrue(v);
      else if (n === "returntotalrecordcount") f.total = isTrue(v);
      else f.extra[n] = v;
    });
    var ent = null;
    kids(r).forEach(function (c) {
      if (c.nodeName === "entity" && !ent) ent = c;
      else f.unknown.push(xml(c));
    });
    if (!ent) throw new Error("The query has no <entity>.");
    st.entity = parseEntity(ent, "entity");
    return st;
  }
  function isTrue(v) { return /^(true|1)$/i.test(v || ""); }
  function kids(n) { return Array.prototype.filter.call(n.childNodes, function (c) { return c.nodeType === 1; }); }
  function xml(n) { return new XMLSerializer().serializeToString(n).replace(/ xmlns="[^"]*"/, ""); }
  function parseEntity(n, kind) {
    var e = newEntity(kind);
    Array.prototype.forEach.call(n.attributes, function (a) {
      var k = a.name, v = a.value;
      if (k === "name") e.name = v;
      else if (kind === "link" && k === "from") e.from = v;
      else if (kind === "link" && k === "to") e.to = v;
      else if (kind === "link" && k === "alias") e.alias = v;
      else if (kind === "link" && k === "link-type") e.linkType = v;
      else if (kind === "link" && k === "intersect") e.intersect = isTrue(v);
      else e.extra[k] = v;
    });
    var filters = [];
    kids(n).forEach(function (c) {
      switch (c.nodeName) {
        case "attribute": e.attrs.push(parseAttribute(c)); break;
        case "all-attributes": e.allAttrs = true; break;
        case "order": e.orders.push(parseOrder(c)); break;
        case "filter": filters.push(parseFilter(c)); break;
        case "link-entity": e.links.push(parseEntity(c, "link")); break;
        default: e.unknown.push(xml(c));
      }
    });
    if (filters.length === 1) e.filter = filters[0];
    else if (filters.length > 1) { e.filter = newFilter("and"); e.filter.items = filters; }
    return e;
  }
  function parseAttribute(n) {
    var c = { name: "", alias: "", aggregate: "", groupby: false, distinct: false, dategrouping: "", extra: {} };
    Array.prototype.forEach.call(n.attributes, function (a) {
      if (a.name === "name") c.name = a.value;
      else if (a.name === "alias") c.alias = a.value;
      else if (a.name === "aggregate") c.aggregate = a.value;
      else if (a.name === "groupby") c.groupby = isTrue(a.value);
      else if (a.name === "distinct") c.distinct = isTrue(a.value);
      else if (a.name === "dategrouping") c.dategrouping = a.value;
      else c.extra[a.name] = a.value;
    });
    return c;
  }
  function parseOrder(n) {
    var o = { attribute: "", alias: "", entityname: "", descending: false, extra: {} };
    Array.prototype.forEach.call(n.attributes, function (a) {
      if (a.name === "attribute") o.attribute = a.value;
      else if (a.name === "alias") o.alias = a.value;
      else if (a.name === "entityname") o.entityname = a.value;
      else if (a.name === "descending") o.descending = isTrue(a.value);
      else o.extra[a.name] = a.value;
    });
    return o;
  }
  function parseFilter(n) {
    var f = newFilter((n.getAttribute("type") || "and").toLowerCase());
    Array.prototype.forEach.call(n.attributes, function (a) { if (a.name !== "type") f.extra[a.name] = a.value; });
    kids(n).forEach(function (c) {
      if (c.nodeName === "condition") f.items.push(parseCondition(c));
      else if (c.nodeName === "filter") f.items.push(parseFilter(c));
      else f.unknown.push(xml(c));
    });
    return f;
  }
  function parseCondition(n) {
    var c = newCondition();
    c.values = [];
    var single = null;
    Array.prototype.forEach.call(n.attributes, function (a) {
      if (a.name === "attribute") c.attribute = a.value;
      else if (a.name === "operator") c.operator = a.value;
      else if (a.name === "value") single = a.value;
      else if (a.name === "entityname") c.entityname = a.value;
      else if (a.name === "valueof") c.valueof = a.value;
      else c.extra[a.name] = a.value;
    });
    kids(n).forEach(function (v) {
      if (v.nodeName === "value") {
        c.values.push(v.textContent);
        var ex = {};
        Array.prototype.forEach.call(v.attributes, function (a) { ex[a.name] = a.value; });
        c.valueAttrs.push(ex);
      } else c.unknown.push(xml(v));
    });
    if (single !== null) c.values.unshift(single);
    if (!c.values.length) c.values = [""];
    return c;
  }

  /* index of nodes for the tree and the properties panel */
  var nodes = {};
  function indexNodes() {
    nodes = { fetch: { type: "fetch" } };
    walkEntity(state.entity, null);
  }
  function walkEntity(e, parent) {
    nodes[e.id] = { type: "entity", node: e, parent: parent };
    nodes[e.id + ".cols"] = { type: "cols", node: e };
    nodes[e.id + ".sort"] = { type: "sort", node: e };
    walkFilter(e.filter, e, null);
    e.links.forEach(function (l) { walkEntity(l, e); });
    e.unknown.forEach(function (u, i) { nodes[e.id + ".u" + i] = { type: "unknown", text: u, node: e }; });
  }
  function walkFilter(f, owner, parent) {
    nodes[f.id] = { type: "filter", node: f, owner: owner, parent: parent };
    f.items.forEach(function (it) {
      if (it.kind === "filter") walkFilter(it, owner, f);
      else nodes[it.id] = { type: "condition", node: it, owner: owner, parent: f };
    });
  }
  function allLinks(e, out) {
    out = out || [];
    e.links.forEach(function (l) { out.push(l); allLinks(l, out); });
    return out;
  }
  function entityLabel(name) {
    if (!name) return "Choose a table";
    var m = meta.loaded(name);
    return m && m.display_name ? m.display_name + " (" + name + ")" : name;
  }
  function attrLabel(ent, name) {
    var m = meta.loaded(ent), a = m && m.byName[(name || "").toLowerCase()];
    return a && a.display ? a.display : name;
  }
  function condSummary(c, owner) {
    if (!c.attribute) return "New condition";
    var ar = arity(c.operator), v = "";
    if (c.valueof) v = " " + c.valueof;
    else if (ar === "one" || ar === "int") v = " " + (c.values[0] || "?");
    else if (ar === "two") v = " " + (c.values[0] || "?") + " and " + (c.values[1] || "?");
    else if (ar === "many") v = " (" + c.values.filter(Boolean).length + " values)";
    return (c.entityname ? c.entityname + "." : "") + c.attribute + " " + c.operator + v;
  }

  /* tree */
  var treeBox = document.getElementById("fb-tree");
  function ti(id, label, opts, children) {
    opts = opts || {};
    var li = el("li", { role: "treeitem", "data-id": id, "aria-selected": selected === id ? "true" : "false", tabindex: "-1", class: "ti " + (opts.cls || "") });
    var row = el("div", { class: "trow" }, [
      children && children.length ? el("span", { class: "twisty", "aria-hidden": "true", text: opts.open === false ? "▸" : "▾" }) : el("span", { class: "twisty", "aria-hidden": "true" }),
      el("span", { class: "tlabel", text: label }),
      opts.note ? el("span", { class: "tnote", text: opts.note }) : null
    ]);
    li.appendChild(row);
    if (children && children.length) {
      li.setAttribute("aria-expanded", opts.open === false ? "false" : "true");
      var ul = el("ul", { role: "group" }, children);
      if (opts.open === false) ul.hidden = true;
      li.appendChild(ul);
    }
    return li;
  }
  function filterItems(f, owner) {
    return f.items.map(function (it) {
      if (it.kind === "filter") {
        return ti(it.id, "Group: " + (it.type === "or" ? "any (or)" : "all (and)"), { open: it.open, cls: "t-filter", note: it.items.length + "" }, filterItems(it, owner));
      }
      return ti(it.id, condSummary(it, owner), { cls: "t-cond" });
    }).concat(f.unknown.map(function (u, i) { return ti(f.id + ".u" + i, firstTag(u) + " (kept as written)", { cls: "t-unknown" }); }));
  }
  function firstTag(u) { var m = /^<([\w-]+)/.exec(u.trim()); return m ? "<" + m[1] + ">" : "element"; }
  function entityItem(e) {
    var children = [
      ti(e.id + ".cols", e.allAttrs ? "Columns: all" : "Columns", { cls: "t-cols", note: e.allAttrs ? "" : String(e.attrs.length) }),
      ti(e.filter.id, "Filter: " + (e.filter.type === "or" ? "any (or)" : "all (and)"), { open: e.filter.open, cls: "t-filter", note: String(e.filter.items.length) }, filterItems(e.filter, e)),
      ti(e.id + ".sort", "Sort", { cls: "t-sort", note: String(e.orders.length) })
    ];
    e.links.forEach(function (l) { children.push(entityItem(l)); });
    e.unknown.forEach(function (u, i) { children.push(ti(e.id + ".u" + i, firstTag(u) + " (kept as written)", { cls: "t-unknown" })); });
    var label = e.kind === "entity" ? entityLabel(e.name) : "→ " + entityLabel(e.name) + (e.alias ? " as " + e.alias : "");
    return ti(e.id, label, { open: e.open, cls: e.kind === "entity" ? "t-entity" : "t-link", note: e.kind === "link" ? e.linkType : "" }, children);
  }
  function renderTree(focus) {
    indexNodes();
    if (!nodes[selected]) selected = "fetch";
    var f = state.fetch, bits = [];
    if (f.top) bits.push("top " + f.top);
    if (f.count) bits.push("count " + f.count);
    if (f.distinct) bits.push("distinct");
    if (f.aggregate) bits.push("aggregate");
    var fetchItem = ti("fetch", "Query", { cls: "t-fetch", note: bits.join(", ") },
      [entityItem(state.entity)].concat(f.unknown.map(function (u, i) { return ti("fetch.u" + i, firstTag(u) + " (kept as written)", { cls: "t-unknown" }); })));
    f.unknown.forEach(function (u, i) { nodes["fetch.u" + i] = { type: "unknown", text: u }; });
    var tree = el("ul", { role: "tree", "aria-label": "Query structure", class: "tree" }, [fetchItem]);
    treeBox.textContent = "";
    treeBox.appendChild(tree);
    var sel = tree.querySelector('[data-id="' + cssEsc(selected) + '"]') || fetchItem;
    sel.tabIndex = 0;
    if (focus) sel.focus();
    else if (sel.scrollIntoView) sel.scrollIntoView({ block: "nearest" });
  }
  function cssEsc(s) { return window.CSS && CSS.escape ? CSS.escape(s) : s.replace(/"/g, '\\"'); }
  function visibleItems() {
    return Array.prototype.filter.call(treeBox.querySelectorAll("[role=treeitem]"), function (li) {
      var p = li.parentElement;
      while (p && p !== treeBox) { if (p.hidden) return false; p = p.parentElement; }
      return true;
    });
  }
  function toggleNode(id, open) {
    var n = id === "fetch" ? null : nodes[id] && nodes[id].node;
    if (!n || !("open" in n)) return false;
    if (n.open === open) return false;
    n.open = open;
    renderTree(true);
    return true;
  }
  function select(id, focusTree) {
    selected = id;
    renderTree(focusTree);
    renderProps();
  }
  treeBox.addEventListener("click", function (ev) {
    var li = ev.target.closest("[role=treeitem]");
    if (!li) return;
    var id = li.dataset.id;
    if (ev.target.closest(".twisty") && li.hasAttribute("aria-expanded")) {
      toggleNode(id, li.getAttribute("aria-expanded") !== "true");
      return;
    }
    select(id, true);
  });
  treeBox.addEventListener("keydown", function (ev) {
    var li = ev.target.closest("[role=treeitem]");
    if (!li) return;
    var items = visibleItems(), i = items.indexOf(li), id = li.dataset.id, target = null;
    switch (ev.key) {
      case "ArrowDown": target = items[Math.min(i + 1, items.length - 1)]; break;
      case "ArrowUp": target = items[Math.max(i - 1, 0)]; break;
      case "Home": target = items[0]; break;
      case "End": target = items[items.length - 1]; break;
      case "ArrowRight":
        if (li.getAttribute("aria-expanded") === "false") { if (!toggleNode(id, true)) return; ev.preventDefault(); return; }
        if (li.getAttribute("aria-expanded") === "true") target = items[i + 1];
        break;
      case "ArrowLeft":
        if (li.getAttribute("aria-expanded") === "true" && id !== "fetch") { toggleNode(id, false); ev.preventDefault(); return; }
        target = li.parentElement.closest("[role=treeitem]");
        break;
      case "Enter":
        ev.preventDefault();
        if (selected !== id) select(id, false);
        var first = propsBox.querySelector("input, select, textarea, button");
        if (first) first.focus();
        return;
      case " ":
        ev.preventDefault();
        select(id, true);
        return;
      case "Delete":
      case "Backspace":
        if (removeNode(id)) ev.preventDefault();
        return;
      default: return;
    }
    ev.preventDefault();
    if (target) select(target.dataset.id, true);
  });
  function removeNode(id) {
    var info = nodes[id];
    if (!info) return false;
    if (info.type === "entity" && info.parent) {
      info.parent.links.splice(info.parent.links.indexOf(info.node), 1);
      selected = info.parent.id;
    } else if ((info.type === "filter" && info.parent) || info.type === "condition") {
      info.parent.items.splice(info.parent.items.indexOf(info.node), 1);
      selected = info.parent.id;
    } else return false;
    changed(true, true);
    return true;
  }

  /* combobox: an input with a filtered listbox (aria-activedescendant) */
  var comboSeq = 0;
  function combo(opts) {
    var listId = "cb" + (++comboSeq), items = [], active = -1, picked = opts.value || "";
    var input = el("input", { type: "text", role: "combobox", "aria-expanded": "false", "aria-controls": listId, "aria-autocomplete": "list",
      "aria-label": opts.label, autocomplete: "off", spellcheck: "false", placeholder: opts.placeholder || "", class: "combo-input", "data-focus": opts.focusKey || null });
    input.value = opts.value || "";
    var list = el("ul", { role: "listbox", id: listId, class: "combo-list", "aria-label": opts.label });
    list.hidden = true;
    var wrap = el("div", { class: "combo" + (opts.cls ? " " + opts.cls : "") }, [input, list]);
    var token = 0;
    function refresh() {
      var q = input.value === picked ? "" : input.value.trim(), my = ++token;
      Promise.resolve(opts.source(q)).then(function (res) {
        if (my !== token) return;
        items = (res || []).slice(0, opts.max || 60);
        if (active >= items.length) active = items.length - 1;
        if (active < 0 && items.length) active = 0;
        draw();
      }).catch(function (e) { items = []; draw(); D365Fetch.message(String(e.message || e), "err"); });
    }
    function draw() {
      list.textContent = "";
      items.forEach(function (it, i) {
        list.appendChild(el("li", { role: "option", id: listId + "-" + i, "aria-selected": i === active ? "true" : "false", class: i === active ? "active" : "",
          onmousedown: function (e) { e.preventDefault(); pick(i); } }, [
          el("span", { class: "c-label", text: it.label }),
          it.detail ? el("span", { class: "c-detail", text: it.detail }) : null,
          it.badge ? el("span", { class: "c-badge", text: it.badge }) : null
        ]));
      });
      var open = items.length > 0 && document.activeElement === input;
      list.hidden = !open;
      input.setAttribute("aria-expanded", open ? "true" : "false");
      if (open && active >= 0) {
        input.setAttribute("aria-activedescendant", listId + "-" + active);
        var a = list.children[active];
        if (a && a.scrollIntoView) a.scrollIntoView({ block: "nearest" });
      } else input.removeAttribute("aria-activedescendant");
    }
    function close() { items = []; active = -1; draw(); }
    function pick(i) {
      var it = items[i];
      if (!it) return;
      picked = it.text !== undefined ? it.text : it.label;
      input.value = picked;
      close();
      opts.onPick(it);
    }
    input.addEventListener("input", D.debounce(function () { active = 0; refresh(); }, 70));
    input.addEventListener("focus", function () { if (opts.openOnFocus) refresh(); });
    input.addEventListener("click", function () { if (list.hidden) refresh(); });
    input.addEventListener("keydown", function (e) {
      var open = !list.hidden;
      if (e.key === "ArrowDown") {
        e.preventDefault();
        if (!open) { active = 0; refresh(); } else { active = Math.min(active + 1, items.length - 1); draw(); }
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        if (open) { active = Math.max(active - 1, 0); draw(); }
      } else if (e.key === "PageDown" && open) {
        e.preventDefault(); active = Math.min(active + 10, items.length - 1); draw();
      } else if (e.key === "PageUp" && open) {
        e.preventDefault(); active = Math.max(active - 10, 0); draw();
      } else if (e.key === "Enter") {
        if (open && active >= 0) { e.preventDefault(); pick(active); }
      } else if (e.key === "Escape") {
        if (open) { e.preventDefault(); e.stopPropagation(); close(); input.value = picked; }
      } else if (e.key === "Tab") {
        if (open && active >= 0 && input.value !== picked) pick(active);
      }
    });
    input.addEventListener("blur", function () {
      setTimeout(function () {
        if (document.activeElement !== input) { close(); if (!opts.free) input.value = picked; else if (opts.onFree && input.value !== picked) opts.onFree(input.value); }
      }, 120);
    });
    wrap.input = input;
    return wrap;
  }
  function rank(items, q, keys) {
    return items.map(function (it) { return [D.score(q, keys(it)), it]; })
      .filter(function (p) { return p[0] > 0; })
      .sort(function (a, b) { return b[0] - a[0]; })
      .map(function (p) { return p[1]; });
  }
  function entitySource(q) {
    return meta.entities().then(function (rows) {
      return rank(rows, q, function (r) { return [r.logical, r.display, r.set]; }).map(function (r) {
        return { text: r.logical, label: r.display ? r.display : r.logical, detail: r.logical, value: r.logical, row: r };
      });
    });
  }
  function attrSource(entity, filterFn) {
    return function (q) {
      return meta.entity(entity).then(function (m) {
        return rank(m.attributes.filter(filterFn || function (a) { return a.read !== false; }), q, function (a) { return [a.name, a.display]; })
          .map(function (a) { return { text: a.name, label: a.display || a.name, detail: a.name, badge: BADGE[a.type] || a.type, attr: a }; });
      });
    };
  }

  /* properties panel */
  var propsBox = document.getElementById("fb-props");
  function field(label, control, help) {
    return el("label", { class: "fld" }, [label, control, help ? el("small", { class: "help", text: help }) : null]);
  }
  function checkbox(label, checked, onchange, key) {
    var c = el("input", { type: "checkbox", "data-focus": key || null });
    c.checked = !!checked;
    c.addEventListener("change", function () { onchange(c.checked); });
    return el("label", { class: "check inline" }, [c, " " + label]);
  }
  function textInput(value, oninput, attrs2) {
    var i = el("input", Object.assign({ type: "text" }, attrs2 || {}));
    i.value = value || "";
    i.addEventListener("input", function () { oninput(i.value); });
    return i;
  }
  function selectBox(options, value, onchange, attrs2) {
    var s = el("select", attrs2 || {});
    options.forEach(function (o) {
      var opt = el("option", { value: o[0], text: o[1] });
      if (String(o[0]) === String(value)) opt.selected = true;
      s.appendChild(opt);
    });
    s.addEventListener("change", function () { onchange(s.value); });
    return s;
  }
  function btn(text, onclick, cls, attrs2) {
    return el("button", Object.assign({ type: "button", class: cls || "secondary small", text: text, onclick: onclick }, attrs2 || {}));
  }
  function heading(text, sub) {
    return el("div", { class: "phead" }, [el("h2", { class: "flush", text: text }), sub ? el("span", { class: "muted", text: sub }) : null]);
  }

  var propsFor = null;
  function renderProps(focusKey) {
    var info = nodes[selected] || nodes.fetch;
    var active = document.activeElement, key = focusKey || (active && propsBox.contains(active) && active.dataset ? active.dataset.focus : null);
    var keepScroll = propsFor === selected ? propsBox.scrollTop : 0;
    propsFor = selected;
    propsBox.textContent = "";
    switch (info.type) {
      case "fetch": propsFetch(); break;
      case "entity": propsEntity(info.node, info.parent); break;
      case "cols": propsCols(info.node); break;
      case "filter": propsFilter(info.node, info.owner, info.parent); break;
      case "condition": propsFilter(info.parent, info.owner, nodes[info.parent.id].parent, info.node.id); break;
      case "sort": propsSort(info.node); break;
      default:
        propsBox.appendChild(heading("Kept as written", "The builder doesn't edit this element; it stays in the FetchXML."));
        propsBox.appendChild(el("pre", { text: info.text || "" }));
    }
    propsBox.scrollTop = keepScroll;
    if (key) {
      var t = propsBox.querySelector('[data-focus="' + cssEsc(key) + '"]');
      if (t) t.focus({ preventScroll: keepScroll > 0 });
    }
  }

  function tableCombo(e) {
    return combo({
      label: "Table", value: e.name, placeholder: "Type to search tables", focusKey: "table", openOnFocus: false,
      source: entitySource,
      onPick: function (it) {
        if (it.value === e.name) return;
        var had = e.attrs.length || e.filter.items.length || e.links.length || e.orders.length;
        e.name = it.value;
        e.attrs = [];
        e.allAttrs = false;
        e.filter = newFilter("and");
        e.orders = [];
        e.links = [];
        meta.entity(e.name).then(function (m) {
          if (!e.attrs.length && m.primary_name && !state.fetch.aggregate) e.attrs.push(newAttr(m.primary_name));
          changed(true, false);
        }).catch(function (err) { D365Fetch.message(err.message, "err"); });
        if (had) D365Fetch.message("Table changed: columns, filters, sorts and related tables were cleared.", "warn");
        if (e.kind === "entity") selected = e.id + ".cols";
        changed(true, true, "colsearch");
      }
    });
  }
  function newAttr(name) { return { name: name, alias: "", aggregate: "", groupby: false, distinct: false, dategrouping: "", extra: {} }; }

  function propsFetch() {
    var f = state.fetch, e = state.entity;
    propsBox.appendChild(heading("Query"));
    propsBox.appendChild(field("Table", tableCombo(e), "Type part of a display or logical name; arrow keys and Enter pick."));
    var opts = el("div", { class: "grid2" }, [
      field("Top (max rows)", textInput(f.top, function (v) { f.top = v.replace(/\D/g, ""); changed(false); }, { inputmode: "numeric", "data-focus": "top", placeholder: "none" })),
      field("Page size (count)", textInput(f.count, function (v) { f.count = v.replace(/\D/g, ""); changed(false); }, { inputmode: "numeric", "data-focus": "count", placeholder: "none" }))
    ]);
    propsBox.appendChild(opts);
    propsBox.appendChild(el("div", { class: "row" }, [
      checkbox("Distinct", f.distinct, function (v) { f.distinct = v; changed(true); }, "distinct"),
      checkbox("No lock", f.nolock, function (v) { f.nolock = v; changed(true); }, "nolock"),
      checkbox("Aggregate", f.aggregate, function (v) { f.aggregate = v; setAggregate(v); changed(true, true); }, "aggregate"),
      checkbox("Total row count", f.total, function (v) { f.total = v; changed(true); }, "total")
    ]));
    if (f.page) propsBox.appendChild(field("Page", textInput(f.page, function (v) { f.page = v.replace(/\D/g, ""); changed(false); }, { "data-focus": "page" })));
    extraList(f.extra);
    propsBox.appendChild(el("div", { class: "row" }, [
      btn("Refresh table list", function () {
        meta.refresh().then(function () { D365Fetch.message("Table list refreshed.", "ok"); }).catch(function (err) { D365Fetch.message(err.message, "err"); });
      }, "ghost small")
    ]));
    if (e.name) propsBox.appendChild(el("p", { class: "muted" }, ["Next: pick columns, filters and related tables in the tree on the left (arrow keys move, Enter edits)."]));
  }
  function setAggregate(on) {
    function walk(e) {
      e.attrs.forEach(function (c) {
        if (on && !c.groupby && !c.aggregate) { c.groupby = true; }
        if (on && !c.alias) c.alias = c.name;
      });
      if (on) e.allAttrs = false;
      e.links.forEach(walk);
    }
    walk(state.entity);
  }
  function extraList(extra) {
    var keys = Object.keys(extra || {});
    if (!keys.length) return;
    propsBox.appendChild(el("p", { class: "muted", text: "Kept as written: " + keys.map(function (k) { return k + '="' + extra[k] + '"'; }).join(" ") }));
  }

  function aliases() {
    var out = {};
    allLinks(state.entity).forEach(function (l) { if (l.alias) out[l.alias.toLowerCase()] = l; });
    return out;
  }
  function uniqueAlias(name) {
    var parts = name.split("_"), base = parts.length > 1 ? parts.map(function (p) { return p.charAt(0); }).join("") : name.charAt(0);
    base = (base || "t").toLowerCase();
    var used = aliases(), a = base, i = 2;
    while (used[a] || a === state.entity.name) a = base + i++;
    return a;
  }

  function relationshipCombo(e) {
    return combo({
      label: "Add related table", placeholder: "Search relationships", focusKey: "rel", openOnFocus: true, max: 200,
      source: function (q) {
        if (!e.name) return [];
        return Promise.all([meta.entity(e.name), meta.entities().catch(function () { return []; })]).then(function (res) {
          var m = res[0], disp = {};
          res[1].forEach(function (r) { disp[r.logical] = r; });
          var items = [];
          m.many_to_one.forEach(function (r) {
            var a = m.byName[r.to];
            items.push({ kind: "n1", rel: r, label: (a && a.display ? a.display : r.to) + " → " + ((disp[r.entity] || {}).display || r.entity),
              detail: "N:1 " + r.entity + " via " + r.to, badge: "lookup", keys: [r.to, r.entity, (disp[r.entity] || {}).display, r.schema] });
          });
          m.one_to_many.forEach(function (r) {
            items.push({ kind: "1n", rel: r, label: ((disp[r.entity] || {}).display || r.entity) + " (by " + r.from + ")",
              detail: "1:N " + r.entity + "." + r.from, badge: "children", keys: [r.entity, (disp[r.entity] || {}).display, r.from, r.schema] });
          });
          m.many_to_many.forEach(function (r) {
            items.push({ kind: "nn", rel: r, label: ((disp[r.entity] || {}).display || r.entity) + " (many-to-many)",
              detail: "N:N via " + (r.intersect || r.schema), badge: "N:N", keys: [r.entity, (disp[r.entity] || {}).display, r.schema, r.intersect] });
          });
          return rank(items, q, function (it) { return it.keys; }).map(function (it) { it.text = ""; return it; });
        });
      },
      onPick: function (it) { addLink(e, it); }
    });
  }
  function addLink(e, it) {
    var r = it.rel, link;
    if (it.kind === "nn") {
      var cur = meta.loaded(e.name), pid = cur ? cur.primary_id : e.name + "id";
      link = newEntity("link", r.intersect);
      link.from = pid; link.to = pid; link.intersect = true; link.linkType = "inner";
      var other = newEntity("link", r.entity);
      other.alias = uniqueAlias(r.entity);
      link.links.push(other);
      meta.entities().then(function (rows) {
        var row = rows.filter(function (x) { return x.logical === r.entity; })[0];
        other.from = other.to = (row && row.primary_id) || r.entity + "id";
        changed(true, false);
      }).catch(function () { other.from = other.to = r.entity + "id"; changed(true, false); });
      selected = other.id;
    } else {
      link = newEntity("link", r.entity);
      link.from = r.from; link.to = r.to;
      link.alias = uniqueAlias(r.entity);
      link.linkType = it.kind === "n1" ? "outer" : "inner";
      selected = link.id;
    }
    e.links.push(link);
    e.open = true;
    meta.entity(r.entity).then(function () { changed(true, true); }).catch(function () { /* columns load later */ });
    changed(true, true);
    D365Fetch.message("Added " + r.entity + (link.alias ? " as " + link.alias : "") + ". Pick its columns under it in the tree.", "ok");
  }

  function propsEntity(e, parent) {
    if (e.kind === "entity") {
      propsBox.appendChild(heading("Table"));
      propsBox.appendChild(field("Table", tableCombo(e)));
    } else {
      propsBox.appendChild(heading("Related table", entityLabel(e.name)));
      var linkAttrs = meta.loaded(e.name), parentAttrs = meta.loaded(parent.name);
      var attrOpts = function (m) {
        return [["", "(choose)"]].concat(m ? m.attributes.map(function (a) { return [a.name, a.name + (a.display ? " - " + a.display : "")]; }) : []);
      };
      propsBox.appendChild(el("div", { class: "grid2" }, [
        field("Alias", textInput(e.alias, function (v) { e.alias = v.replace(/[^\w]/g, ""); changed(false); }, { "data-focus": "alias" })),
        field("Join type", selectBox(LINK_TYPES.map(function (t) { return [t, t === "inner" ? "inner (only matches)" : t === "outer" ? "outer (keep all rows)" : t]; }), e.linkType,
          function (v) { e.linkType = v; changed(true); }, { "data-focus": "linktype" })),
        field("Column on " + e.name + " (from)", selectBox(withCurrent(attrOpts(linkAttrs), e.from), e.from, function (v) { e.from = v; changed(true); }, { "data-focus": "from" })),
        field("Column on " + parent.name + " (to)", selectBox(withCurrent(attrOpts(parentAttrs), e.to), e.to, function (v) { e.to = v; changed(true); }, { "data-focus": "to" }))
      ]));
      propsBox.appendChild(el("div", { class: "row" }, [
        checkbox("Intersect table (many-to-many)", e.intersect, function (v) { e.intersect = v; changed(true); }, "intersect"),
        btn("Remove this related table", function () { removeNode(e.id); }, "secondary danger small")
      ]));
      if (!linkAttrs || !parentAttrs) loadThen([e.name, parent.name]);
    }
    if (e.name) {
      propsBox.appendChild(el("h3", { text: "Add related table" }));
      propsBox.appendChild(relationshipCombo(e));
      propsBox.appendChild(el("small", { class: "help", text: "Lookups (N:1) add the row a column points to; 1:N adds child rows; N:N goes through the intersect table." }));
      var shortcuts = el("div", { class: "row" }, [
        btn("Columns (" + (e.allAttrs ? "all" : e.attrs.length) + ")", function () { select(e.id + ".cols", false); }),
        btn("Filter (" + e.filter.items.length + ")", function () { select(e.filter.id, false); }),
        btn("Sort (" + e.orders.length + ")", function () { select(e.id + ".sort", false); })
      ]);
      propsBox.appendChild(shortcuts);
    }
    extraList(e.extra);
  }
  function withCurrent(opts, cur) {
    if (cur && !opts.some(function (o) { return o[0] === cur; })) opts.push([cur, cur]);
    return opts;
  }
  function loadThen(names) {
    Promise.all(names.filter(Boolean).map(function (n) { return meta.entity(n).catch(function () { return null; }); }))
      .then(function () { renderTree(false); renderProps(); });
  }

  function propsCols(e) {
    var agg = state.fetch.aggregate;
    propsBox.appendChild(heading("Columns", entityLabel(e.name)));
    if (!e.name) { propsBox.appendChild(el("p", { class: "muted", text: "Choose a table first." })); return; }
    var m = meta.loaded(e.name);
    if (!m) { propsBox.appendChild(el("p", { class: "muted", text: "Loading columns..." })); loadThen([e.name]); return; }
    if (!agg) {
      propsBox.appendChild(el("div", { class: "row" }, [
        checkbox("All columns", e.allAttrs, function (v) { e.allAttrs = v; changed(true, true); }, "allattrs")
      ]));
    }
    if (e.allAttrs) { propsBox.appendChild(el("p", { class: "muted", text: "Every column is returned (all-attributes). Untick to choose columns." })); return; }
    // chosen columns, in order
    var chosen = el("ol", { class: "chosen" });
    e.attrs.forEach(function (c, i) {
      var a = m.byName[c.name];
      var row = el("li", { class: "chosenrow" }, [
        el("span", { class: "cname" }, [el("strong", { text: a && a.display ? a.display : c.name }), " ", el("code", { text: c.name })]),
        textInput(c.alias, function (v) { c.alias = v.replace(/[^\w]/g, ""); changed(false); }, { placeholder: agg ? "alias (required)" : "alias", "aria-label": "Alias for " + c.name, class: "alias", "data-focus": "alias-" + i })
      ]);
      if (agg) {
        row.appendChild(selectBox(AGGS, c.groupby ? "" : c.aggregate, function (v) {
          c.groupby = v === "";
          c.aggregate = v;
          if (!c.alias) c.alias = v ? v + "_" + c.name : c.name;
          changed(true, true);
        }, { "aria-label": "Aggregate for " + c.name, "data-focus": "agg-" + i }));
        if (c.groupby && a && a.group === "date") {
          row.appendChild(selectBox(DATEGROUPS.map(function (d) { return [d, d || "(exact value)"]; }), c.dategrouping, function (v) { c.dategrouping = v; changed(true); },
            { "aria-label": "Date grouping for " + c.name, "data-focus": "dg-" + i }));
        }
        if (c.aggregate === "countcolumn") row.appendChild(checkbox("distinct", c.distinct, function (v) { c.distinct = v; changed(true); }, "dist-" + i));
      }
      row.appendChild(el("span", { class: "rowbtns" }, [
        btn("↑", function () { move(e.attrs, i, -1); changed(true, true, "up-" + (i - 1)); }, "ghost small", { "aria-label": "Move " + c.name + " up", disabled: i === 0, "data-focus": "up-" + i }),
        btn("↓", function () { move(e.attrs, i, 1); changed(true, true, "down-" + (i + 1)); }, "ghost small", { "aria-label": "Move " + c.name + " down", disabled: i === e.attrs.length - 1, "data-focus": "down-" + i }),
        btn("✕", function () { e.attrs.splice(i, 1); changed(true, true, "colsearch"); }, "ghost small", { "aria-label": "Remove " + c.name })
      ]));
      chosen.appendChild(row);
    });
    propsBox.appendChild(el("h3", { text: "Chosen (" + e.attrs.length + ")" }));
    propsBox.appendChild(e.attrs.length ? chosen : el("p", { class: "muted", text: "None yet: tick columns below. With no columns only the primary key is returned." }));
    // available columns
    var search = el("input", { type: "search", placeholder: "Search columns", "aria-label": "Search columns", "data-focus": "colsearch" });
    var list = el("div", { class: "checklist", role: "group", "aria-label": "Available columns" });
    var have = {};
    e.attrs.forEach(function (c) { have[c.name] = true; });
    var boxes = [];
    m.attributes.forEach(function (a) {
      if (a.read === false) return;
      var cb = el("input", { type: "checkbox", "data-name": a.name });
      cb.checked = !!have[a.name];
      cb.addEventListener("change", function () {
        if (cb.checked) { var c = newAttr(a.name); if (agg) { c.groupby = true; c.alias = a.name; } e.attrs.push(c); }
        else e.attrs = e.attrs.filter(function (c) { return c.name !== a.name; });
        changed(true, true, "colsearch");
      });
      var lab = el("label", { class: "check crow", "data-keys": (a.name + " " + (a.display || "")).toLowerCase() }, [cb, " ",
        el("span", { text: a.display || a.name }), " ", el("code", { text: a.name }), el("span", { class: "badge", text: BADGE[a.type] || a.type }),
        a.primary_id ? el("span", { class: "badge ok", text: "key" }) : null, a.primary_name ? el("span", { class: "badge ok", text: "name" }) : null]);
      boxes.push(lab);
      list.appendChild(lab);
    });
    search.addEventListener("input", function () {
      var q = search.value.trim().toLowerCase();
      boxes.forEach(function (b) { b.hidden = !!q && D.score(q, b.dataset.keys.split(" ")) === 0 && b.dataset.keys.indexOf(q) < 0; });
    });
    propsBox.appendChild(el("h3", { text: "Available" }));
    propsBox.appendChild(el("div", { class: "row" }, [search,
      btn("Tick shown", function () {
        boxes.forEach(function (b) {
          var n = b.querySelector("input").dataset.name;
          if (!b.hidden && !have[n]) { var c = newAttr(n); if (agg) { c.groupby = true; c.alias = n; } e.attrs.push(c); }
        });
        changed(true, true, "colsearch");
      }),
      btn("Primary only", function () {
        e.attrs = [m.primary_id, m.primary_name].filter(Boolean).map(function (n) { var c = newAttr(n); if (agg) { c.groupby = true; c.alias = n; } return c; });
        changed(true, true, "colsearch");
      }),
      btn("Clear", function () { e.attrs = []; changed(true, true, "colsearch"); })
    ]));
    propsBox.appendChild(list);
  }
  function move(arr, i, d) {
    var j = i + d;
    if (j < 0 || j >= arr.length) return;
    var t = arr[i]; arr[i] = arr[j]; arr[j] = t;
  }

  /* filters */
  function opsFor(group) {
    return OPS.filter(function (o) { return o.types.indexOf(group) >= 0 || o.types.indexOf("any") >= 0; });
  }
  function condAttr(c, owner) {
    var ent = owner.name;
    if (c.entityname) { var l = aliases()[c.entityname.toLowerCase()]; ent = l ? l.name : null; }
    var m = ent && meta.loaded(ent);
    return { ent: ent, meta: m, attr: m ? m.byName[(c.attribute || "").toLowerCase()] : null };
  }
  function propsFilter(f, owner, parentGroup, focusCond) {
    var isRoot = owner === state.entity && !parentGroup;
    propsBox.appendChild(heading(parentGroup ? "Filter group" : "Filter", entityLabel(owner.name)));
    if (!owner.name) { propsBox.appendChild(el("p", { class: "muted", text: "Choose a table first." })); return; }
    var need = [owner.name];
    if (owner === state.entity) allLinks(owner).forEach(function (l) { need.push(l.name); });
    if (need.some(function (n) { return n && !meta.loaded(n); })) {
      propsBox.appendChild(el("p", { class: "muted", text: "Loading columns..." }));
      loadThen(need);
      return;
    }
    var radios = el("div", { class: "row", role: "radiogroup", "aria-label": "Match" }, [el("span", { class: "muted", text: "Match" })]);
    [["and", "all conditions (and)"], ["or", "any condition (or)"]].forEach(function (t) {
      var r = el("input", { type: "radio", name: "ftype-" + f.id, value: t[0], "data-focus": "ftype-" + t[0] });
      r.checked = f.type === t[0];
      r.addEventListener("change", function () { if (r.checked) { f.type = t[0]; changed(true); } });
      radios.appendChild(el("label", { class: "check inline" }, [r, " " + t[1]]));
    });
    propsBox.appendChild(radios);
    var listBox = el("div", { class: "conds" });
    f.items.forEach(function (it, i) {
      if (it.kind === "filter") {
        listBox.appendChild(el("div", { class: "condgroup" }, [
          el("span", { text: "Group: " + (it.type === "or" ? "any" : "all") + " of " + it.items.length + " condition" + (it.items.length === 1 ? "" : "s") }),
          btn("Edit group", function () { select(it.id, false); renderProps("ftype-" + it.type); }),
          btn("✕", function () { f.items.splice(i, 1); changed(true, true); }, "ghost small", { "aria-label": "Remove group" })
        ]));
      } else listBox.appendChild(condRow(it, f, owner, isRoot, i));
    });
    if (!f.items.length) listBox.appendChild(el("p", { class: "muted", text: "No conditions yet." }));
    propsBox.appendChild(listBox);
    f.unknown.forEach(function (u) { propsBox.appendChild(el("pre", { class: "kept", text: u })); });
    propsBox.appendChild(el("div", { class: "row" }, [
      btn("+ Condition", function () { var c = newCondition(); f.items.push(c); f.open = true; changed(true, true, "cattr-" + c.id); }, "small", { "data-focus": "addcond" }),
      btn("+ Group (or)", function () { var g = newFilter("or"); g.items.push(newCondition()); f.items.push(g); f.open = true; selected = g.id; changed(true, true); }),
      btn("+ Group (and)", function () { var g = newFilter("and"); g.items.push(newCondition()); f.items.push(g); f.open = true; selected = g.id; changed(true, true); }),
      parentGroup ? btn("Remove group", function () { removeNode(f.id); }, "secondary danger small") : null
    ]));
    if (focusCond) {
      var t = propsBox.querySelector('[data-focus="cattr-' + focusCond + '"]');
      if (t) setTimeout(function () { t.focus(); }, 0);
    }
  }
  function condRow(c, f, owner, isRoot, i) {
    var info = condAttr(c, owner);
    var row = el("div", { class: "condrow", "data-cond": c.id });
    var label = c.attribute ? ((c.entityname ? c.entityname + "." : "") + c.attribute) : "";
    var src = function (q) {
      var lists = [attrSource(owner.name)(q).then(function (items) { return items.map(function (x) { x.entityname = ""; return x; }); })];
      if (isRoot) {
        allLinks(owner).forEach(function (l) {
          if (!l.alias) return;
          lists.push(attrSource(l.name)(q).then(function (items) {
            return items.map(function (x) { x.entityname = l.alias; x.text = l.alias + "." + x.attr.name; x.detail = l.alias + "." + x.attr.name; return x; });
          }));
        });
      }
      return Promise.all(lists).then(function (parts) {
        var all = [].concat.apply([], parts);
        return rank(all, q, function (x) { return [x.attr.name, x.attr.display, x.text]; });
      });
    };
    var cmb = combo({
      label: "Column", value: label, placeholder: "Column", focusKey: "cattr-" + c.id, cls: "cattr", source: src, max: 80,
      onPick: function (it) {
        c.attribute = it.attr.name;
        c.entityname = it.entityname || "";
        var ops = opsFor(it.attr.group);
        if (!ops.some(function (o) { return o.op === c.operator; }) || (c.operator === "eq" && it.attr.group === "date")) {
          c.operator = it.attr.group === "date" ? "on" : ops[0] ? ops[0].op : "eq";
        }
        c.values = [""];
        c.valueAttrs = [];
        changed(true, true, "cop-" + c.id);
      }
    });
    row.appendChild(cmb);
    var group = info.attr ? info.attr.group : "any";
    var ops = opsFor(group);
    if (!ops.some(function (o) { return o.op === c.operator; })) ops = ops.concat([{ op: c.operator, text: c.operator }]);
    row.appendChild(selectBox(ops.map(function (o) { return [o.op, o.op + " – " + (o.text || "")]; }), c.operator, function (v) {
      var before = arity(c.operator);
      c.operator = v;
      var now = arity(v);
      if (now !== before) { c.values = now === "two" ? ["", ""] : [""]; c.valueAttrs = []; }
      changed(true, true, "cval-" + c.id);
    }, { "aria-label": "Operator", class: "cop", "data-focus": "cop-" + c.id }));
    row.appendChild(valueEditor(c, info));
    row.appendChild(btn("✕", function () { f.items.splice(i, 1); changed(true, true, "addcond"); }, "ghost small", { "aria-label": "Remove condition " + (label || "") }));
    return row;
  }
  function valueEditor(c, info) {
    var a = info.attr, group = a ? a.group : "any", ar = arity(c.operator) || "one", box = el("div", { class: "cval" });
    var key = "cval-" + c.id;
    function set(i, v) { c.values[i] = v; changed(false); }
    if (c.valueof) {
      box.appendChild(textInput(c.valueof, function (v) { c.valueof = v; changed(false); }, { "aria-label": "Compare with column", "data-focus": key }));
      return box;
    }
    if (ar === "none") { box.appendChild(el("span", { class: "muted", text: "no value" })); return box; }
    if (ar === "int") {
      box.appendChild(textInput(c.values[0], function (v) { set(0, v.replace(/[^\d-]/g, "")); }, { inputmode: "numeric", "aria-label": "Number", "data-focus": key, class: "num" }));
      return box;
    }
    var opts = a && a.options ? a.options : null;
    if (ar === "many") {
      if (opts) {
        var have = {};
        c.values.forEach(function (v) { have[v] = true; });
        var g = el("div", { class: "optlist", role: "group", "aria-label": "Values" });
        opts.forEach(function (o, k) {
          var cb = el("input", { type: "checkbox", "data-focus": k === 0 ? key : null });
          cb.checked = !!have[String(o.value)];
          cb.addEventListener("change", function () {
            var vals = c.values.filter(function (v) { return v !== "" && v !== String(o.value); });
            if (cb.checked) vals.push(String(o.value));
            c.values = vals.length ? vals : [""];
            c.valueAttrs = [];
            changed(true);
          });
          g.appendChild(el("label", { class: "check inline" }, [cb, " " + o.label + " (" + o.value + ")"]));
        });
        box.appendChild(g);
        return box;
      }
      var ta = el("textarea", { rows: "3", "aria-label": "Values, one per line", "data-focus": key, placeholder: "one value per line" });
      ta.value = c.values.filter(function (v) { return v !== ""; }).join("\n");
      ta.addEventListener("input", function () {
        var vals = ta.value.split(/\n/).map(function (s) { return s.trim(); }).filter(Boolean);
        c.values = vals.length ? vals : [""];
        c.valueAttrs = [];
        changed(false);
      });
      box.appendChild(ta);
      if (group === "lookup" || group === "id") box.appendChild(lookupPicker(a, info, function (id, name, type) {
        c.values = c.values.filter(Boolean).concat([id]);
        c.valueAttrs = [];
        changed(true, true, key);
      }));
      return box;
    }
    var count = ar === "two" ? 2 : 1;
    while (c.values.length < count) c.values.push("");
    for (var i = 0; i < count; i++) (function (i) {
      var k = i === 0 ? key : key + "-" + i, ctl;
      if (opts && ar !== "two") {
        ctl = selectBox([["", "(choose)"]].concat(opts.map(function (o) { return [String(o.value), o.label + " (" + o.value + ")"]; })), c.values[i], function (v) { set(i, v); renderTree(false); },
          { "aria-label": "Value", "data-focus": k });
      } else if (group === "date" && !/fiscal/.test(c.operator)) {
        ctl = textInput(c.values[i], function (v) { set(i, v); }, { type: "date", "aria-label": i ? "To date" : "Date", "data-focus": k });
      } else if (group === "number" || /fiscal/.test(c.operator)) {
        ctl = textInput(c.values[i], function (v) { set(i, v); }, { inputmode: "decimal", "aria-label": i ? "To value" : "Value", "data-focus": k, class: "num" });
      } else {
        ctl = textInput(c.values[i], function (v) { set(i, v); }, { "aria-label": i ? "To value" : "Value", "data-focus": k,
          placeholder: group === "lookup" || group === "id" ? "GUID" : group === "string" && /like/.test(c.operator) ? "%text%" : "" });
      }
      if (i === 1) box.appendChild(el("span", { class: "muted", text: "and" }));
      box.appendChild(ctl);
    })(i);
    if (ar === "one" && (group === "lookup" || group === "id")) {
      if (c.extra.uiname) box.appendChild(el("span", { class: "muted", text: c.extra.uiname }));
      box.appendChild(lookupPicker(a, info, function (id, name, type) {
        c.values = [id];
        if (name) c.extra.uiname = name; else delete c.extra.uiname;
        if (type) c.extra.uitype = type;
        changed(true, true, key);
      }));
    }
    return box;
  }
  function lookupPicker(a, info, onPick) {
    var targets = a && a.targets && a.targets.length ? a.targets : (a && a.group === "id" && info.ent ? [info.ent] : []);
    if (!targets.length) return el("span");
    var wrap = el("details", { class: "pop pick" });
    var target = targets[0];
    var sel = targets.length > 1 ? selectBox(targets.map(function (t) { return [t, t]; }), target, function (v) { target = v; }, { "aria-label": "Table to search" }) : null;
    var lookupCtl = null;
    var cmb = combo({
      label: "Search " + targets.join(" / "), placeholder: "Type a name", openOnFocus: true, max: 25,
      source: function (q) {
        if (lookupCtl) lookupCtl.abort();
        lookupCtl = window.AbortController ? new AbortController() : null;
        return D.getJSON("/api/fetch/lookup?profile=" + encodeURIComponent(profile) + "&entity=" + encodeURIComponent(target) + "&q=" + encodeURIComponent(q), lookupCtl && lookupCtl.signal)
          .then(function (j) {
            if (j.error) throw new Error(j.error);
            return j.items.map(function (r) { return { label: r.name || r.id, detail: r.id, id: r.id, name: r.name, text: r.name || r.id }; });
          });
      },
      onPick: function (it) { wrap.open = false; onPick(it.id, it.name, target); }
    });
    wrap.appendChild(el("summary", { class: "btn secondary small", text: "Pick..." }));
    wrap.appendChild(el("div", { class: "popform" }, [sel, cmb]));
    wrap.addEventListener("toggle", function () { if (wrap.open) cmb.input.focus(); });
    return wrap;
  }

  /* sort */
  function propsSort(e) {
    var agg = state.fetch.aggregate;
    propsBox.appendChild(heading("Sort", entityLabel(e.name)));
    if (!e.name) { propsBox.appendChild(el("p", { class: "muted", text: "Choose a table first." })); return; }
    if (!agg && !meta.loaded(e.name)) { propsBox.appendChild(el("p", { class: "muted", text: "Loading columns..." })); loadThen([e.name]); return; }
    var colAliases = [];
    if (agg) {
      (function walk(x) { x.attrs.forEach(function (c) { if (c.alias) colAliases.push(c.alias); }); x.links.forEach(walk); })(state.entity);
    }
    var box = el("div", { class: "conds" });
    e.orders.forEach(function (o, i) {
      var ctl;
      if (agg) {
        ctl = selectBox([["", "(column alias)"]].concat(colAliases.map(function (x) { return [x, x]; })), o.alias, function (v) { o.alias = v; changed(true); },
          { "aria-label": "Sort by", "data-focus": "oattr-" + i });
      } else {
        ctl = combo({ label: "Sort by", value: o.attribute, placeholder: "Column", focusKey: "oattr-" + i, source: attrSource(e.name),
          onPick: function (it) { o.attribute = it.attr.name; changed(true); } });
      }
      box.appendChild(el("div", { class: "condrow" }, [ctl,
        checkbox("Descending", o.descending, function (v) { o.descending = v; changed(true); }, "odesc-" + i),
        btn("↑", function () { move(e.orders, i, -1); changed(true, true); }, "ghost small", { "aria-label": "Move up", disabled: i === 0 }),
        btn("✕", function () { e.orders.splice(i, 1); changed(true, true, "addorder"); }, "ghost small", { "aria-label": "Remove sort" })
      ]));
    });
    if (!e.orders.length) box.appendChild(el("p", { class: "muted", text: "No sorting yet." }));
    propsBox.appendChild(box);
    propsBox.appendChild(el("div", { class: "row" }, [
      btn("+ Sort", function () { e.orders.push({ attribute: "", alias: "", entityname: "", descending: false, extra: {} }); changed(true, true, "oattr-" + (e.orders.length - 1)); }, "small", { "data-focus": "addorder" })
    ]));
    if (e.kind === "link" && !agg) propsBox.appendChild(el("small", { class: "help", text: "Sorting on a related table applies after the main table's sort." }));
  }

  /* outputs */
  var xmlPre = document.getElementById("fb-xml"), sqlPre = document.getElementById("fb-sql"), sqlMsg = document.getElementById("fb-sql-msg");
  var checksList = document.getElementById("fb-checks"), checkCount = document.getElementById("fb-check-count");
  var editTa = document.getElementById("fb-edit"), editStatus = document.getElementById("fb-edit-status");
  var editCm = null, applyingEdit = false, ctlSql = null, ctlCheck = null;

  var refreshRemote = D.debounce(function () {
    var x = serialize();
    if (!state.entity.name) {
      lastSql = null;
      sqlPre.textContent = "";
      sqlMsg.textContent = "Choose a table to see the SQL.";
      showChecks({ errors: [], warnings: [] });
      return;
    }
    if (ctlSql) ctlSql.abort();
    ctlSql = window.AbortController ? new AbortController() : null;
    D.post("/api/fetch/to-sql", { profile: profile, fetchxml: x }, ctlSql && ctlSql.signal).then(function (r) {
      if (r.ok) { lastSql = r.sql; sqlPre.textContent = prettySql(r.sql); sqlMsg.textContent = r.page_size ? "Page size " + r.page_size + " (no SQL equivalent)." : ""; }
      else { lastSql = null; sqlPre.textContent = ""; sqlMsg.textContent = "No SQL equivalent: " + (r.error || "unknown error"); }
    }).catch(function () { /* superseded */ });
    if (ctlCheck) ctlCheck.abort();
    ctlCheck = window.AbortController ? new AbortController() : null;
    D.post("/api/fetch/validate", { profile: profile, fetchxml: x }, ctlCheck && ctlCheck.signal).then(showChecks).catch(function () { /* superseded */ });
  }, 350);
  function prettySql(sql) {
    return sql.replace(/ (FROM|WHERE|GROUP BY|ORDER BY|LEFT JOIN|JOIN) /g, "\n$1 ").replace(/ (AND|OR) /g, "\n  $1 ");
  }
  function showChecks(r) {
    checksList.textContent = "";
    (r.errors || []).forEach(function (m) { checksList.appendChild(el("li", { class: "msg err", text: m })); });
    (r.warnings || []).forEach(function (m) { checksList.appendChild(el("li", { class: "msg warn", text: m })); });
    if (r.error) checksList.appendChild(el("li", { class: "msg err", text: r.error }));
    var n = (r.errors || []).length, w = (r.warnings || []).length;
    if (!n && !w && !r.error) checksList.appendChild(el("li", { class: "msg ok", text: state.entity.name ? "No problems found." : "Choose a table to start." }));
    checkCount.textContent = String(n + w);
    checkCount.className = "badge" + (n ? " bad" : w ? " on" : "");
  }

  function changed(structure, props, focusKey) {
    var x = serialize();
    xmlPre.textContent = x;
    if (editCm && !applyingEdit && !editCm.hasFocus()) {
      if (editCm.getValue() !== x) { editCm.setValue(x); editTouched = false; }
    } else if (!editCm && editTa && document.activeElement !== editTa && !applyingEdit) editTa.value = x;
    if (structure) renderTree(false);
    if (props) renderProps(focusKey);
    D.local.set(SAVE_KEY, x);
    refreshRemote();
  }

  function load(st, keepSelection) {
    state = st;
    if (!keepSelection) selected = state.entity.name ? state.entity.id : "fetch";
    var names = [state.entity.name].concat(allLinks(state.entity).map(function (l) { return l.name; })).filter(Boolean);
    names.forEach(function (n) { meta.entity(n).then(function () { renderTree(false); }).catch(function () { /* unknown table: the checks say so */ }); });
    changed(true, true);
  }
  function loadXml(text, keepSelection) {
    var st = parse(text);
    load(st, keepSelection);
  }

  /* actions */
  var msgBox = document.getElementById("fb-msg");
  var D365Fetch = (window.D365Fetch = {
    message: function (text, kind) {
      if (kind !== "err" && window.D365 && window.D365.toast) return window.D365.toast(text, kind || "ok");
      var m = el("div", { class: "msg " + (kind || "ok"), role: kind === "err" ? "alert" : "status" }, [text]);
      msgBox.textContent = "";
      msgBox.appendChild(m);
      if (kind !== "err") setTimeout(function () { if (m.parentNode) m.parentNode.removeChild(m); }, 5000);
      return m;
    },
    serialize: serialize,
    parse: parse,
    load: loadXml
  });

  function run(page) {
    var x = page && lastRunXml ? lastRunXml : serialize();
    if (!state.entity.name && !page) { D365Fetch.message("Choose a table first.", "warn"); return; }
    lastRunXml = x;
    var out = document.getElementById("fout");
    out.textContent = "";
    out.appendChild(el("div", { class: "card muted", text: "Running..." }));
    htmx.ajax("POST", "/fetch/run", {
      source: "#fb-run", target: "#fout", swap: "innerHTML",
      values: { fetchxml: x, profile: profile, page: page || 1, count: document.getElementById("fb-count").value, background: "1" },
      headers: { "X-CSRF-Token": D.csrf() }
    });
  }
  document.getElementById("fb-run").addEventListener("click", function () { run(0); });
  document.addEventListener("click", function (ev) {
    var b = ev.target.closest && ev.target.closest("[data-fetch-page]");
    if (b && !b.disabled) run(parseInt(b.dataset.fetchPage, 10) || 1);
  });
  root.addEventListener("keydown", function (ev) {
    if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") { ev.preventDefault(); run(0); }
  });
  function flash(b, text) {
    if (window.D365 && window.D365.toast) { window.D365.toast(text === "Copied" ? "Copied to the clipboard." : text, "ok"); return; }
    var old = b.textContent;
    b.textContent = text;
    setTimeout(function () { b.textContent = old; }, 1200);
  }
  document.getElementById("fb-copy-xml").addEventListener("click", function (ev) {
    var b = ev.currentTarget;
    D.copy(serialize()).then(function () { flash(b, "Copied"); });
  });
  document.getElementById("fb-copy-sql").addEventListener("click", function (ev) {
    var b = ev.currentTarget;
    if (!lastSql) { D365Fetch.message(sqlMsg.textContent || "No SQL for this query yet.", "warn"); return; }
    D.copy(lastSql).then(function () { flash(b, "Copied"); });
  });
  document.getElementById("fb-download").addEventListener("click", function () {
    var blob = new Blob([serialize() + "\n"], { type: "application/xml" });
    var a = el("a", { href: URL.createObjectURL(blob), download: (state.entity.name || "query") + ".fetch.xml" });
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
  });
  document.getElementById("fb-to-query").addEventListener("click", function () {
    if (!lastSql) { D365Fetch.message(sqlMsg.textContent || "No SQL for this query yet.", "warn"); return; }
    window.location.href = "/query?profile=" + encodeURIComponent(profile) + "&sql=" + encodeURIComponent(prettySql(lastSql));
  });
  document.getElementById("fb-new").addEventListener("click", function () {
    load(newState());
    document.getElementById("fout").textContent = "";
    D365Fetch.message("Started a new query.", "ok");
  });
  var jobForm = document.getElementById("fb-job-form");
  if (jobForm) {
    if (jobForm.elements.source) jobForm.elements.source.addEventListener("focus", function () {
      if (!jobForm.elements.source.value && state.entity.name) jobForm.elements.source.value = "fetch_" + state.entity.name.replace(/[^\w]/g, "_");
    });
    jobForm.addEventListener("submit", function (ev) {
      ev.preventDefault();
      if (!jobForm.elements.job) return;
      D.post("/fetch/use-in-job", { job: jobForm.elements.job.value, source: jobForm.elements.source.value, fetchxml: serialize() }).then(function (r) {
        if (r.ok) {
          var m = D365Fetch.message("Added source '" + r.source + "' to " + r.job + ". ", "ok");
          m.appendChild(el("a", { href: r.url, text: "Open the job" }));
          document.getElementById("fb-job-pop").open = false;
        } else D365Fetch.message(r.error || "Could not add the source.", "err");
      });
    });
  }
  document.getElementById("fb-import-form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    var ta = ev.currentTarget.elements.xml;
    try {
      loadXml(ta.value.trim());
      ta.value = "";
      document.getElementById("fb-import-pop").open = false;
      D365Fetch.message("FetchXML loaded.", "ok");
    } catch (e) {
      D365Fetch.message(e.message, "err");
    }
  });

  /* editable XML with two-way sync */
  editTa.value = serialize();
  editCm = D.mountFetchXml(editTa, { profile: profile, operators: OPS, run: function () { run(0); } });
  var applyEdit = D.debounce(function () {
    var text = editCm ? editCm.getValue() : editTa.value;
    try {
      var st = parse(text);
      applyingEdit = true;
      var keep = selected;
      state = st;
      selected = keep;
      changed(true, true);
      applyingEdit = false;
      editStatus.textContent = "In sync with the tree.";
      editStatus.className = "muted small-note";
      var names = [state.entity.name].concat(allLinks(state.entity).map(function (l) { return l.name; })).filter(Boolean);
      names.forEach(function (n) { meta.entity(n).then(function () { renderTree(false); }).catch(function () { /* checks report it */ }); });
    } catch (e) {
      applyingEdit = false;
      editStatus.textContent = "Not applied to the tree: " + e.message;
      editStatus.className = "small-note warn-text";
    }
  }, 450);
  var editTouched = false;
  if (editCm) {
    editCm.on("mousedown", function () { editTouched = true; });
    editCm.on("keydown", function () { editTouched = true; });
    editCm.on("change", function (cm, ch) { if (ch.origin !== "setValue") applyEdit(); });
    editCm.on("blur", function () {
      if (editStatus.textContent.indexOf("Not applied") < 0) {
        var x = serialize();
        if (editCm.getValue() !== x) editCm.setValue(x);
      }
    });
    document.getElementById("fbtab-edit").addEventListener("click", function () { setTimeout(function () { editCm.refresh(); }, 0); });
  } else editTa.addEventListener("input", applyEdit);

  D.initHelp({
    insert: {
      fetchxml: function (snippet) {
        document.getElementById("fbtab-edit").click();
        if (!editCm) return;
        setTimeout(function () {
          editCm.refresh();
          if (!editTouched) {
            // Not placed by the user yet: insert before the closing </entity>.
            var line = -1;
            editCm.eachLine(function (h) { if (/<\/entity>/.test(h.text)) line = editCm.getLineNumber(h); });
            if (line < 0) line = Math.max(0, editCm.lineCount() - 1);
            editCm.setCursor({ line: line, ch: 0 });
            editCm.replaceSelection("\n");
            editCm.setCursor({ line: line, ch: 0 });
            editCm.replaceSelection("    ");
          }
          D.insertSnippet(editCm, snippet);
        }, 0);
      }
    }
  });

  /* start: ?xml=, ?sql=, the last query for this profile, or a new one */
  function start() {
    var saved = D.local.get(SAVE_KEY);
    if (INIT.xml) {
      try { loadXml(INIT.xml); return; } catch (e) { D365Fetch.message(e.message, "err"); }
    }
    if (INIT.sql) {
      load(newState());
      D.post("/api/sql/to-fetch", { profile: profile, sql: INIT.sql }).then(function (r) {
        if (r.ok) { try { loadXml(r.fetchxml); D365Fetch.message("Converted the SQL to FetchXML.", "ok"); } catch (e) { D365Fetch.message(e.message, "err"); } }
        else D365Fetch.message("Could not convert the SQL: " + (r.error || ""), "err");
      });
      return;
    }
    if (saved) {
      try { loadXml(saved); return; } catch (e) { /* start over */ }
    }
    load(newState());
    var t = propsBox.querySelector("[data-focus=table]");
    if (t) t.focus();
  }
  start();
})();
