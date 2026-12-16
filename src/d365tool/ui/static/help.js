/* User guide: search across pages and open the cheat-sheet tab a link points at. */
(function () {
  "use strict";
  var root = document.querySelector("[data-guide]");
  if (!root) return;
  var input = root.querySelector("[data-guide-search]");
  var pages = root.querySelector("[data-guide-pages]");
  var results = root.querySelector("[data-guide-results]");
  var index = null, loading = null;

  var TABS = { keys: "keys", shortcuts: "keys", sql: "sql", fetchxml: "fetchxml", about: "about" };
  function openTabFromHash() {
    var h = decodeURIComponent((location.hash || "").slice(1));
    if (!TABS[h]) return;
    if (root.dataset.current === "overview") {
      location.replace("/help/reference#" + h);
      return;
    }
    var tab = document.getElementById("htab-" + TABS[h]);
    if (tab) tab.click();
  }
  window.addEventListener("hashchange", openTabFromHash);
  openTabFromHash();

  function load() {
    if (index) return Promise.resolve(index);
    if (!loading) {
      loading = fetch("/help/search.json", { headers: { Accept: "application/json" } })
        .then(function (r) { return r.json(); })
        .then(function (j) { index = j.entries; return index; })
        .catch(function () { loading = null; index = []; return index; });
    }
    return loading;
  }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  function snippet(text, terms) {
    var low = text.toLowerCase(), at = -1, i;
    for (i = 0; i < terms.length; i++) {
      var p = low.indexOf(terms[i]);
      if (p >= 0 && (at < 0 || p < at)) at = p;
    }
    if (at < 0) return text.slice(0, 110);
    var from = Math.max(0, at - 40);
    return (from > 0 ? "…" : "") + text.slice(from, from + 120) + (from + 120 < text.length ? "…" : "");
  }

  function score(e, terms) {
    var head = (e.title + " " + e.heading).toLowerCase(), body = e.text.toLowerCase(), s = 0;
    for (var i = 0; i < terms.length; i++) {
      var t = terms[i], inHead = head.indexOf(t) >= 0, inBody = body.indexOf(t) >= 0;
      if (!inHead && !inBody) return 0;
      s += (inHead ? 5 : 0) + (inBody ? 1 : 0);
    }
    return s;
  }

  function show(q) {
    var terms = q.toLowerCase().split(/\s+/).filter(Boolean);
    if (!terms.length) {
      results.hidden = true;
      pages.hidden = false;
      return;
    }
    load().then(function () {
      if (input.value.trim().toLowerCase().split(/\s+/).join(" ") !== terms.join(" ")) return;
      var hits = [];
      index.forEach(function (e) {
        var s = score(e, terms);
        if (s) hits.push({ e: e, s: s });
      });
      hits.sort(function (a, b) { return b.s - a.s; });
      results.textContent = "";
      pages.hidden = true;
      results.hidden = false;
      if (!hits.length) {
        results.appendChild(el("p", "muted guide-none", "Nothing in the guide matches “" + q + "”."));
        return;
      }
      var list = el("ul", "guide-hits");
      hits.slice(0, 30).forEach(function (h) {
        var e = h.e, li = el("li"), a = el("a");
        a.href = e.url + (e.anchor ? "#" + e.anchor : "");
        a.appendChild(el("span", "guide-hit-title", e.heading || e.title));
        if (e.heading) a.appendChild(el("span", "guide-hit-page", e.title));
        a.appendChild(el("span", "guide-hit-text", snippet(e.text, terms)));
        li.appendChild(a);
        list.appendChild(li);
      });
      results.appendChild(list);
    });
  }

  var timer = null;
  input.addEventListener("input", function () {
    clearTimeout(timer);
    timer = setTimeout(function () { show(input.value.trim()); }, 120);
  });
  input.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape") { input.value = ""; show(""); }
    if (ev.key === "Enter") {
      var first = results.querySelector("a");
      if (first) { ev.preventDefault(); location.href = first.href; }
    }
  });
})();
