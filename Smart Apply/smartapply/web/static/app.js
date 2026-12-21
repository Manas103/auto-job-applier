// Smart Apply dashboard (2026-12-15). Everything here is an enhancement: every form still works without it.
(function () {
  "use strict";

  // ------------------------------------------------------------ questions: save in place, then open the next one
  function cards() { return Array.from(document.querySelectorAll("details.qcard")); }
  function openCards() { return cards().filter(function (c) { return !c.classList.contains("done"); }); }

  function progress() {
    var all = cards().length, done = cards().filter(function (c) { return c.classList.contains("done"); }).length;
    var bar = document.querySelector(".qprogress .bar i");
    var txt = document.querySelector(".qprogress .ptext");
    if (bar && all) bar.style.width = (100 * done / all) + "%";
    if (txt) txt.textContent = done ? (done + " of " + all + " answered") : (all + " waiting");
    var badge = document.querySelector('.side nav a[href="/questions"] .count');
    if (badge && all) { var left = all - done; badge.textContent = left; badge.classList.toggle("hot", left > 0); }
  }

  function focusCard(card) {
    if (!card) return;
    card.open = true;
    card.scrollIntoView({ behavior: "smooth", block: "center" });
    var first = card.querySelector(".opt input, .answerbox");
    if (first) setTimeout(function () { first.focus({ preventScroll: true }); }, 250);
  }

  function nextAfter(card) {
    var list = cards(), i = list.indexOf(card);
    for (var j = 1; j <= list.length; j++) {
      var c = list[(i + j) % list.length];
      if (!c.classList.contains("done")) return c;
    }
    return null;
  }

  document.addEventListener("submit", function (ev) {
    var form = ev.target;
    if (!form.matches(".qform, .qskip") || !window.fetch) return;
    ev.preventDefault();
    var card = form.closest("details.qcard");
    var data = new FormData(form);
    if (ev.submitter && ev.submitter.name) data.append(ev.submitter.name, ev.submitter.value);
    var err = card.querySelector(".err");
    // a typed answer may be a note for Claude to turn into the form value (question_notes.py): that takes a moment
    if (err) err.textContent = form.querySelector("textarea, input[type=text], input:not([type])") ? "Saving..." : "";
    Array.from(card.querySelectorAll("button")).forEach(function (b) { b.disabled = true; });
    fetch(form.action, { method: "POST", body: new URLSearchParams(data), headers: { "X-Requested-With": "fetch" } })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (!res.ok) throw new Error(res.note || "Not saved");
        card.classList.add("done");
        var body = card.querySelector(".qbody");
        if (body) body.remove();
        var meta = card.querySelector(".qmeta") || card.querySelector("summary");
        var s = document.createElement("span");
        s.className = "savednote";
        s.textContent = "\u2713 " + res.note;
        meta.appendChild(s);
        card.open = false;
        var num = card.querySelector(".qnum");
        if (num) num.textContent = "\u2713";
        progress();
        var nxt = nextAfter(card);
        if (nxt) { card.open = false; focusCard(nxt); }
      })
      .catch(function (e) {
        Array.from(card.querySelectorAll("button")).forEach(function (b) { b.disabled = false; });
        if (err) err.textContent = e.message;
      });
  });

  // one card open at a time when clicked open by hand
  document.addEventListener("toggle", function (ev) {
    var c = ev.target;
    if (!(c.matches && c.matches("details.qcard")) || !c.open || c.classList.contains("done")) return;
    cards().forEach(function (o) { if (o !== c && o.open && !o.classList.contains("done")) o.open = false; });
  }, true);

  // keys: 1-9 pick an option of the open question, Enter saves it, n / p move between questions
  document.addEventListener("keydown", function (ev) {
    if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
    var t = ev.target, typing = t && (t.tagName === "TEXTAREA" || (t.tagName === "INPUT" && !/radio|checkbox/.test(t.type)));
    var card = (t && t.closest && t.closest("details.qcard")) || openCards().filter(function (c) { return c.open; })[0];
    if (!card || card.classList.contains("done")) return;
    if (!typing && /^[1-9]$/.test(ev.key)) {
      var opts = card.querySelectorAll(".opt input");
      var o = opts[parseInt(ev.key, 10) - 1];
      if (o) { ev.preventDefault(); o.click(); o.focus({ preventScroll: true }); }
    } else if (!typing && ev.key === "Enter" && t && t.matches && t.matches(".opt input")) {
      ev.preventDefault();
      var f = card.querySelector("form.qform");
      if (f) f.requestSubmit(f.querySelector("button.primary"));
    } else if (!typing && (ev.key === "n" || ev.key === "p")) {
      var list = openCards(), i = list.indexOf(card);
      var to = list[(i + (ev.key === "n" ? 1 : list.length - 1)) % list.length];
      if (to && to !== card) { ev.preventDefault(); card.open = false; focusCard(to); }
    }
  });

  // ------------------------------------------------------------ chart hover labels (data-tip on a mark group)
  var tip = null;
  function showTip(el, x, y) {
    if (!tip) { tip = document.createElement("div"); tip.className = "vtip"; document.body.appendChild(tip); }
    tip.textContent = el.getAttribute("data-tip");
    tip.style.display = "block";
    var w = tip.offsetWidth, h = tip.offsetHeight;
    tip.style.left = Math.min(window.innerWidth - w - 8, x + 12) + "px";
    tip.style.top = Math.max(8, y - h - 10) + "px";
  }
  document.addEventListener("mousemove", function (ev) {
    var el = ev.target.closest && ev.target.closest("[data-tip]");
    if (el) showTip(el, ev.clientX, ev.clientY); else if (tip) tip.style.display = "none";
  });
  document.addEventListener("focusin", function (ev) {
    var el = ev.target.closest && ev.target.closest("[data-tip]");
    if (el) { var r = el.getBoundingClientRect(); showTip(el, r.left + r.width / 2, r.top); }
  });
  document.addEventListener("focusout", function () { if (tip) tip.style.display = "none"; });

  // ------------------------------------------------------------ list search
  document.addEventListener("input", function (ev) {
    var box = ev.target;
    if (!box.matches || !box.matches("input[data-filter]")) return;
    var q = box.value.trim().toLowerCase(), shown = 0;
    document.querySelectorAll(box.getAttribute("data-filter")).forEach(function (row) {
      var hit = !q || (row.getAttribute("data-q") || row.textContent).toLowerCase().indexOf(q) >= 0;
      row.style.display = hit ? "" : "none";
      if (hit) shown++;
    });
    var n = document.querySelector("[data-filter-count]");
    if (n) n.textContent = shown + " shown";
  });

  // ------------------------------------------------------------ live panels (data-live="/api/...", every 30 s)
  function refresh() {
    document.querySelectorAll("[data-live]").forEach(function (el) {
      if (document.hidden) return;
      fetch(el.getAttribute("data-live"), { headers: { "X-Requested-With": "fetch" } })
        .then(function (r) { return r.ok ? r.text() : null; })
        .then(function (html) { if (html !== null) el.innerHTML = html; })
        .catch(function () {});
    });
  }
  if (document.querySelector("[data-live]")) setInterval(refresh, 30000);

  document.addEventListener("DOMContentLoaded", function () {
    progress();
    if (location.hash === "#questions" || location.pathname === "/questions") {
      var first = openCards().filter(function (c) { return c.open; })[0];
      if (first && location.pathname === "/questions") {
        var f = first.querySelector(".opt input, .answerbox");
        if (f) f.focus({ preventScroll: true });
      }
    }
  });
})();
