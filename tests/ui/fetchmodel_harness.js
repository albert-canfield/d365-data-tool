/* Runs the FetchXML builder model (src/d365tool/ui/static/fetchmodel.js) outside a browser for
   tests: reads {"model": path, "operators": [...], "cases": [xml, ...]} as JSON on stdin and
   writes [{"xml": serialised, "again": serialised twice, "paths": {...}} | {"error": ...}].
   A small DOMParser / XMLSerializer stand-in covers what the model uses. */
"use strict";

function decode(s) {
  return s.replace(/&(#x[0-9a-fA-F]+|#\d+|amp|lt|gt|quot|apos);/g, function (_, e) {
    if (e[0] === "#") return String.fromCodePoint(e[1] === "x" ? parseInt(e.slice(2), 16) : parseInt(e.slice(1), 10));
    return { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'" }[e];
  });
}

function Node(type, name) {
  this.nodeType = type;
  this.nodeName = name;
  this.attributes = [];
  this.childNodes = [];
  this.text = "";
}
Node.prototype.getAttribute = function (n) {
  var a = this.attributes.filter(function (x) { return x.name === n; })[0];
  return a ? a.value : null;
};
Object.defineProperty(Node.prototype, "textContent", {
  get: function () {
    if (this.nodeType === 3) return this.text;
    return this.childNodes.map(function (c) { return c.textContent; }).join("");
  }
});

function parseXml(text) {
  var doc = { documentElement: null, errors: [] };
  var stack = [], i = 0, root = null;
  function fail(msg) { throw new Error(msg); }
  try {
    while (i < text.length) {
      if (text.startsWith("<?", i)) { i = text.indexOf("?>", i) + 2; continue; }
      if (text.startsWith("<!--", i)) { i = text.indexOf("-->", i) + 3; continue; }
      if (text.startsWith("<![CDATA[", i)) {
        var end = text.indexOf("]]>", i);
        var t = new Node(3, "#text"); t.text = text.slice(i + 9, end);
        if (stack.length) stack[stack.length - 1].childNodes.push(t);
        i = end + 3; continue;
      }
      if (text[i] === "<" && text[i + 1] === "/") {
        var close = text.indexOf(">", i);
        var name = text.slice(i + 2, close).trim();
        var top = stack.pop();
        if (!top || top.nodeName !== name) fail("mismatched </" + name + ">");
        i = close + 1; continue;
      }
      if (text[i] === "<") {
        var m = /^<([\w:.-]+)/.exec(text.slice(i));
        if (!m) fail("bad tag at " + i);
        var el = new Node(1, m[1]);
        i += m[0].length;
        var re = /\s*([\w:.-]+)\s*=\s*("([^"]*)"|'([^']*)')|\s*(\/?)>/y;
        for (;;) {
          re.lastIndex = i;
          var a = re.exec(text);
          if (!a) fail("bad attribute in <" + el.nodeName + ">");
          i = re.lastIndex;
          if (a[1]) { el.attributes.push({ name: a[1], value: decode(a[3] !== undefined ? a[3] : a[4]) }); continue; }
          if (stack.length) stack[stack.length - 1].childNodes.push(el);
          else if (root) fail("more than one root element"); else root = el;
          if (a[5] !== "/") stack.push(el);
          break;
        }
        continue;
      }
      var next = text.indexOf("<", i);
      if (next < 0) next = text.length;
      var chunk = text.slice(i, next);
      if (stack.length) { var tn = new Node(3, "#text"); tn.text = decode(chunk); stack[stack.length - 1].childNodes.push(tn); }
      else if (chunk.trim()) fail("text outside the root element");
      i = next;
    }
    if (stack.length) fail("unclosed <" + stack[stack.length - 1].nodeName + ">");
    if (!root) fail("no root element");
    doc.documentElement = root;
  } catch (e) {
    doc.errors.push(e.message);
  }
  doc.getElementsByTagName = function (n) {
    if (n !== "parsererror" || !doc.errors.length) return [];
    var p = new Node(1, "parsererror"); var t = new Node(3, "#text"); t.text = doc.errors[0]; p.childNodes.push(t);
    return [p];
  };
  return doc;
}

function esc(s) { return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"); }
function serializeNode(n) {
  if (n.nodeType === 3) return esc(n.text);
  var head = "<" + n.nodeName + n.attributes.map(function (a) { return " " + a.name + '="' + esc(a.value).replace(/"/g, "&quot;") + '"'; }).join("");
  if (!n.childNodes.length) return head + "/>";
  return head + ">" + n.childNodes.map(serializeNode).join("") + "</" + n.nodeName + ">";
}

var env = {
  DOMParser: function () { this.parseFromString = function (t) { return parseXml(t); }; },
  XMLSerializer: function () { this.serializeToString = serializeNode; }
};

var input = "";
process.stdin.on("data", function (d) { input += d; });
process.stdin.on("end", function () {
  var req = JSON.parse(input);
  var M = require(req.model);
  var model = M.create(req.operators, env);
  var out = req.cases.map(function (xml) {
    try {
      var st = model.parse(xml), paths = {};
      var once = model.serialize(st, paths);
      var again = model.serialize(model.parse(once));
      return { xml: once, again: again, paths: paths };
    } catch (e) {
      return { error: e.message };
    }
  });
  process.stdout.write(JSON.stringify(out));
});
