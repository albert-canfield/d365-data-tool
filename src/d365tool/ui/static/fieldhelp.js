/* Field help popovers (templates/_fieldhelp.html): the "?" next to a label opens a small
   dialog with the accepted format and examples. Click or Enter opens, Esc or a click
   outside closes, Tab stays inside, focus returns to the "?" button. "Use this" puts an
   example into the field (asks first when the field isn't empty). While open, the dialog
   is moved to <body> so labels and scrolling panels don't interfere. */
(function () {
  "use strict";
  var open = null; // {pop, btn, home}

  function focusables(el) {
    return Array.prototype.filter.call(
      el.querySelectorAll("button, [href], input, textarea, select, [tabindex]:not([tabindex='-1'])"),
      function (x) { return !x.disabled && !x.closest("[hidden]") && x.offsetParent !== null; }
    );
  }

  function place() {
    if (!open) return;
    var r = open.btn.getBoundingClientRect();
    var pop = open.pop;
    var w = pop.offsetWidth, h = pop.offsetHeight;
    var vw = document.documentElement.clientWidth, vh = window.innerHeight;
    var left = Math.min(Math.max(8, r.left - 12), Math.max(8, vw - w - 8));
    var top = r.bottom + 6;
    if (top + h > vh - 8 && r.top - h - 6 > 8) top = r.top - h - 6;
    pop.style.left = left + "px";
    pop.style.top = Math.max(8, top) + "px";
  }

  function close(returnFocus) {
    if (!open) return;
    var o = open;
    open = null;
    o.pop.hidden = true;
    var confirm = o.pop.querySelector(".fh-confirm");
    if (confirm) confirm.hidden = true;
    o.btn.setAttribute("aria-expanded", "false");
    if (o.home.parentNode) o.home.parentNode.replaceChild(o.pop, o.home);
    else o.pop.remove();
    if (returnFocus && o.btn.isConnected) o.btn.focus();
  }

  function show(btn) {
    var next = btn.nextElementSibling;
    var pop = next && next.classList.contains("fh-pop") ? next : document.getElementById(btn.getAttribute("aria-controls"));
    if (!pop) return;
    close(false);
    var home = document.createComment("fh");
    pop.parentNode.replaceChild(home, pop);
    document.body.appendChild(pop);
    open = { pop: pop, btn: btn, home: home };
    pop.hidden = false;
    btn.setAttribute("aria-expanded", "true");
    place();
    pop.focus();
  }

  function setValue(target, text) {
    target.value = text;
    target.dispatchEvent(new Event("input", { bubbles: true }));
    target.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function use(btn) {
    var pop = btn.closest(".fh-pop");
    var target = document.getElementById(pop.dataset.fhTarget || "");
    var pre = btn.closest(".fh-ex").querySelector("pre");
    if (!target || !pre) return;
    var text = pre.textContent;
    if (!target.value.trim() || target.value === text) {
      setValue(target, text);
      close(false);
      target.focus();
      return;
    }
    var confirm = pop.querySelector(".fh-confirm");
    confirm.hidden = false;
    confirm.fhText = text;
    confirm.fhFrom = btn;
    btn.parentNode.parentNode.after(confirm);
    confirm.querySelector("[data-fh-replace]").focus();
  }

  document.addEventListener("click", function (ev) {
    var t = ev.target;
    var opener = t.closest && t.closest("[data-fh-open]");
    if (opener) {
      ev.preventDefault();
      if (open && open.btn === opener) close(true);
      else show(opener);
      return;
    }
    if (!open) return;
    if (!open.pop.contains(t)) { close(false); return; }
    if (t.closest("[data-fh-close]")) { close(true); return; }
    var u = t.closest("[data-fh-use]");
    if (u) { use(u); return; }
    var confirm = t.closest(".fh-confirm");
    if (confirm && t.closest("[data-fh-replace]")) {
      var target = document.getElementById(open.pop.dataset.fhTarget || "");
      if (target) {
        setValue(target, confirm.fhText || "");
        close(false);
        target.focus();
      }
      return;
    }
    if (confirm && t.closest("[data-fh-cancel]")) {
      confirm.hidden = true;
      if (confirm.fhFrom) confirm.fhFrom.focus();
    }
  });

  document.addEventListener("keydown", function (ev) {
    if (!open) return;
    if (ev.key === "Escape") {
      ev.preventDefault();
      ev.stopPropagation();
      close(true);
      return;
    }
    if (ev.key === "Tab" && open.pop.contains(document.activeElement)) {
      var items = focusables(open.pop);
      if (!items.length) { ev.preventDefault(); return; }
      var first = items[0], last = items[items.length - 1];
      if (ev.shiftKey && (document.activeElement === first || document.activeElement === open.pop)) {
        ev.preventDefault();
        last.focus();
      } else if (!ev.shiftKey && document.activeElement === last) {
        ev.preventDefault();
        first.focus();
      }
    }
  }, true);

  window.addEventListener("resize", place);
  document.addEventListener("scroll", function (ev) {
    if (open && !open.pop.contains(ev.target)) place();
  }, true);
  document.addEventListener("htmx:beforeSwap", function () { close(false); });

  /* /help#sql and similar: open that tab */
  document.addEventListener("DOMContentLoaded", function () {
    var id = window.location.hash.slice(1);
    if (!id || !/^[\w-]+$/.test(id)) return;
    var tab = document.getElementById("htab-" + id);
    if (tab && tab.getAttribute("role") === "tab") tab.click();
  });
})();
