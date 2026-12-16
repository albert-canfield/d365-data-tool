/* FetchXML builder model: the query as a tree of plain objects, parsed from and serialised to
   FetchXML. Elements and attributes the model doesn't know are kept and written back as is.
   Used by fetchbuilder.js in the page; the tests load it on its own. */
(function (global) {
  "use strict";

  // Link types that only filter the parent rows: they return no columns.
  var FILTER_LINKS = ["any", "not any", "all", "not all", "exists", "in"];
  // Link types a link-entity inside a <filter> may use.
  var IN_FILTER_LINKS = ["any", "not any", "all", "not all"];
  var LINK_TYPES = ["inner", "outer", "any", "not any", "all", "not all", "exists", "in", "matchfirstrowusingcrossapply"];

  function create(operators, env) {
    env = env || {};
    var OPMAP = {};
    (operators || []).forEach(function (o) { OPMAP[o.op] = o; });
    var seq = 0;
    function nid() { return "n" + (++seq); }

    function newEntity(kind, name) {
      return { id: nid(), kind: kind, name: name || "", alias: "", from: "", to: "", linkType: "inner", intersect: false, visible: "",
        allAttrs: false, attrs: [], filter: newFilter("and"), orders: [], links: [], extra: {}, unknown: [], open: true };
    }
    function newFilter(type) { return { id: nid(), kind: "filter", type: type || "and", items: [], extra: {}, unknown: [], open: true }; }
    function newCondition(attr, entityname) {
      return { id: nid(), kind: "condition", attribute: attr || "", entityname: entityname || "", operator: "eq", values: [""], valueAttrs: [], valueof: "", extra: {}, unknown: [] };
    }
    function newAttr(name) {
      return { name: name, alias: "", aggregate: "", groupby: false, distinct: false, dategrouping: "", usertimezone: "", extra: {} };
    }
    function newOrder() { return { attribute: "", alias: "", entityname: "", descending: false, extra: {} }; }
    function newState() {
      return { fetch: { id: "fetch", top: "", count: "", page: "", distinct: false, nolock: false, aggregate: false, total: false, extra: {}, unknown: [] }, entity: newEntity("entity") };
    }
    function isFilterLink(e) { return e && e.kind === "link" && FILTER_LINKS.indexOf(normType(e.linkType)) >= 0; }
    function normType(t) { return String(t || "inner").toLowerCase().replace(/\s+/g, " ").trim(); }
    function arity(op) { return (OPMAP[op] || {}).values || null; }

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
    function child(path, i) { return path === "" ? String(i) : path + "." + i; }

    /* serialise; `paths` (optional) receives node id -> element path (child-element indices
       from <fetch>, as the checker reports them) */
    function serialize(st, paths) {
      paths = paths || {};
      var f = st.fetch, lines = [];
      lines.push("<fetch" + attrs([["top", f.top], ["count", f.count], ["page", f.page], ["distinct", f.distinct && "true"],
        ["no-lock", f.nolock && "true"], ["aggregate", f.aggregate && "true"], ["returntotalrecordcount", f.total && "true"]], f.extra) + ">");
      paths.fetch = "";
      entityXml(st.entity, 1, lines, f.aggregate, "0", paths);
      f.unknown.forEach(function (u) { raw(lines, u, 1); });
      lines.push("</fetch>");
      return lines.join("\n");
    }
    function entityXml(e, depth, lines, agg, path, paths) {
      var tag = e.kind === "entity" ? "entity" : "link-entity";
      var a = [["name", e.name]];
      paths[e.id] = path;
      if (e.kind === "link") {
        a.push(["from", e.from], ["to", e.to], ["alias", e.alias], ["link-type", normType(e.linkType) !== "inner" && e.linkType],
          ["intersect", e.intersect && "true"], ["visible", e.visible]);
      }
      var body = [], k = 0;
      if (e.allAttrs) { paths[e.id + ".cols"] = child(path, k++); body.push(pad(depth + 1) + "<all-attributes />"); }
      else e.attrs.forEach(function (c) {
        var p = child(path, k++);
        if (!paths[e.id + ".cols"]) paths[e.id + ".cols"] = p;
        paths[e.id + ".cols." + c.name] = p;
        body.push(pad(depth + 1) + "<attribute" + attrs([["name", c.name], ["alias", c.alias],
          ["groupby", agg && c.groupby && "true"], ["aggregate", agg && !c.groupby && c.aggregate],
          ["distinct", agg && c.aggregate === "countcolumn" && c.distinct && "true"],
          ["dategrouping", agg && c.groupby && c.dategrouping],
          ["usertimezone", agg && c.groupby && c.dategrouping && c.usertimezone]], c.extra) + " />");
      });
      e.orders.forEach(function (o) {
        var p = child(path, k++);
        if (!paths[e.id + ".sort"]) paths[e.id + ".sort"] = p;
        var useAlias = agg && o.alias;
        body.push(pad(depth + 1) + "<order" + attrs([["attribute", !useAlias && o.attribute], ["alias", useAlias && o.alias],
          ["entityname", o.entityname], ["descending", o.descending && "true"]], o.extra) + " />");
      });
      if (filterXml(e.filter, depth + 1, body, agg, child(path, k), paths)) k++;
      e.links.forEach(function (l) { entityXml(l, depth + 1, body, agg, child(path, k++), paths); });
      e.unknown.forEach(function (u) { paths[e.id + ".u" + e.unknown.indexOf(u)] = child(path, k++); raw(body, u, depth + 1); });
      var open = pad(depth) + "<" + tag + attrs(a, e.extra);
      if (!body.length) { lines.push(open + " />"); return; }
      lines.push(open + ">");
      body.forEach(function (l) { lines.push(l); });
      lines.push(pad(depth) + "</" + tag + ">");
    }
    function filterXml(f, depth, lines, agg, path, paths) {
      var body = [], k = 0;
      f.items.forEach(function (it) {
        if (it.kind === "filter") { if (filterXml(it, depth + 1, body, agg, child(path, k), paths)) k++; }
        else if (it.kind === "link") entityXml(it, depth + 1, body, agg, child(path, k++), paths);
        else conditionXml(it, depth + 1, body, child(path, k++), paths);
      });
      f.unknown.forEach(function (u) { raw(body, u, depth + 1); k++; });
      if (!body.length) return false;
      paths[f.id] = path;
      lines.push(pad(depth) + "<filter" + attrs([["type", f.type]], f.extra) + ">");
      body.forEach(function (l) { lines.push(l); });
      lines.push(pad(depth) + "</filter>");
      return true;
    }
    function conditionXml(c, depth, lines, path, paths) {
      paths[c.id] = path;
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

    /* parse */
    function domParse(text) {
      var P = env.DOMParser || (typeof DOMParser !== "undefined" ? DOMParser : null);
      if (!P) throw new Error("No XML parser available.");
      return new P().parseFromString(text, "application/xml");
    }
    function xml(n) {
      var S = env.XMLSerializer || (typeof XMLSerializer !== "undefined" ? XMLSerializer : null);
      return new S().serializeToString(n).replace(/ xmlns="[^"]*"/, "");
    }
    function parse(text) {
      var doc = domParse(text);
      var perr = doc.getElementsByTagName("parsererror")[0];
      if (perr) throw new Error("Not well-formed XML: " + (perr.textContent || "").trim().split("\n")[0]);
      var r = doc.documentElement;
      if (!r || r.nodeName !== "fetch") throw new Error("The root element must be <fetch>.");
      var st = newState(), f = st.fetch;
      var known = { top: "top", count: "count", page: "page" };
      each(r.attributes, function (a) {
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
    function each(list, fn) { for (var i = 0; i < list.length; i++) fn(list[i]); }
    function isTrue(v) { return /^(true|1)$/i.test(v || ""); }
    function kids(n) {
      var out = [];
      each(n.childNodes, function (c) { if (c.nodeType === 1) out.push(c); });
      return out;
    }
    function parseEntity(n, kind) {
      var e = newEntity(kind);
      each(n.attributes, function (a) {
        var k = a.name, v = a.value;
        if (k === "name") e.name = v;
        else if (kind === "link" && k === "from") e.from = v;
        else if (kind === "link" && k === "to") e.to = v;
        else if (kind === "link" && k === "alias") e.alias = v;
        else if (kind === "link" && k === "link-type") e.linkType = v;
        else if (kind === "link" && k === "intersect") e.intersect = isTrue(v);
        else if (kind === "link" && k === "visible") e.visible = v;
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
      var c = newAttr("");
      each(n.attributes, function (a) {
        if (a.name === "name") c.name = a.value;
        else if (a.name === "alias") c.alias = a.value;
        else if (a.name === "aggregate") c.aggregate = a.value;
        else if (a.name === "groupby") c.groupby = isTrue(a.value);
        else if (a.name === "distinct") c.distinct = isTrue(a.value);
        else if (a.name === "dategrouping") c.dategrouping = a.value;
        else if (a.name === "usertimezone") c.usertimezone = a.value;
        else c.extra[a.name] = a.value;
      });
      return c;
    }
    function parseOrder(n) {
      var o = newOrder();
      each(n.attributes, function (a) {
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
      each(n.attributes, function (a) { if (a.name !== "type") f.extra[a.name] = a.value; });
      kids(n).forEach(function (c) {
        if (c.nodeName === "condition") f.items.push(parseCondition(c));
        else if (c.nodeName === "filter") f.items.push(parseFilter(c));
        else if (c.nodeName === "link-entity") f.items.push(parseEntity(c, "link"));
        else f.unknown.push(xml(c));
      });
      return f;
    }
    function parseCondition(n) {
      var c = newCondition();
      c.values = [];
      var single = null;
      each(n.attributes, function (a) {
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
          each(v.attributes, function (a) { ex[a.name] = a.value; });
          c.valueAttrs.push(ex);
        } else c.unknown.push(xml(v));
      });
      if (single !== null) c.values.unshift(single);
      if (!c.values.length) c.values = [""];
      return c;
    }

    /* walking */
    // Links joined into an entity's rows (not filtering links, not links inside filters).
    function joinedLinks(e, out) {
      out = out || [];
      e.links.forEach(function (l) { if (!isFilterLink(l)) { out.push(l); joinedLinks(l, out); } });
      return out;
    }
    function filterLinks(f, out) {
      out = out || [];
      f.items.forEach(function (it) {
        if (it.kind === "link") out.push(it);
        else if (it.kind === "filter") filterLinks(it, out);
      });
      return out;
    }
    // Every link-entity in the query, wherever it sits.
    function everyLink(e, out) {
      out = out || [];
      e.links.concat(filterLinks(e.filter)).forEach(function (l) { out.push(l); everyLink(l, out); });
      return out;
    }

    return {
      FILTER_LINKS: FILTER_LINKS, IN_FILTER_LINKS: IN_FILTER_LINKS, LINK_TYPES: LINK_TYPES,
      newState: newState, newEntity: newEntity, newFilter: newFilter, newCondition: newCondition, newAttr: newAttr, newOrder: newOrder,
      serialize: serialize, parse: parse, arity: arity, isFilterLink: isFilterLink, normType: normType,
      joinedLinks: joinedLinks, filterLinks: filterLinks, everyLink: everyLink
    };
  }

  var api = { create: create, FILTER_LINKS: FILTER_LINKS, IN_FILTER_LINKS: IN_FILTER_LINKS, LINK_TYPES: LINK_TYPES };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else global.D365FetchModel = api;
})(this);
