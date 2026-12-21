"""Measuring trust (2026-11-10): what Alex changes on a [SUBMIT] tab before he submits it.

When a fill ends, `save_fill_snapshot` stores every visible form value of the tab (fill_snapshot.json). While the
application waits on Review, the daemon re-reads the tab every poll over its own CDP socket (`snapshot_tab`, a
read-only Runtime.evaluate; never activates the tab) and keeps the latest values per page (review_snapshot.json).
When the application is marked applied, `record_review` compares the two: every value he changed or cleared is a
correction (table `corrections`), and `review_outcomes` keeps one row per application. `trust_stats` turns that into
a clean streak per ATS, which is what the submit gate (submit.py) reads before it may submit without review.

Workday's last page is a read-only summary, so there the page's text lines are compared instead of inputs.
A snapshot taken after the form is gone (a thank-you page on the same URL) has far fewer fields and never replaces
the last real one.
"""

from __future__ import annotations

import difflib
import json
import re
import sqlite3
from typing import Any
from urllib.parse import urlparse

from . import db
from .log import get_logger
from .models import Application
from .util import now_iso, read_json, write_json

log = get_logger("review_watch")

SNAPSHOT_JS = r"""(() => {
 const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
   return (r.width > 0 || r.height > 0) && s.visibility !== 'hidden' && s.display !== 'none'; };
 const lab = e => { let t = '';
   if (e.id) { const l = document.querySelector(`label[for="${CSS.escape(e.id)}"]`); if (l) t = l.innerText; }
   if (!t && e.getAttribute('aria-labelledby')) t = e.getAttribute('aria-labelledby').split(' ').map(i => (document.getElementById(i) || {}).innerText || '').join(' ');
   if (!t) t = e.getAttribute('aria-label') || '';
   if (!t) { const l = e.closest('label, fieldset, [data-automation-id^=formField], .field, .application-question, .select__container, [class*=_fieldEntry]');
             if (l) t = (l.querySelector('legend, label') || l).innerText; }
   return (t || e.name || e.id || '').replace(/\s+/g, ' ').trim().slice(0, 200); };
 const out = [];
 const seen = {};
 document.querySelectorAll('input, select, textarea, [role=combobox], button[aria-haspopup=listbox], button[aria-pressed]').forEach(e => {
   const ty = (e.type || e.getAttribute('role') || e.tagName).toLowerCase();
   const nm = (e.name || e.id || '');
   if (['hidden', 'submit', 'button', 'search', 'password', 'reset', 'image'].includes(ty) && e.tagName !== 'BUTTON') return;
   if (/recaptcha|hcaptcha|captcha|csrf|token/i.test(nm)) return;
   if (!vis(e) && ty !== 'file' && ty !== 'radio' && ty !== 'checkbox') return;
   let v, key;
   if (e.tagName === 'BUTTON' && e.hasAttribute('aria-pressed')) {
     if (e.getAttribute('aria-pressed') !== 'true') return;
     key = 'pressed:' + lab(e.parentElement || e); v = e.innerText.trim();
   } else if (ty === 'checkbox') {
     if (!e.checked) return;
     key = (e.id || (e.name + '=' + (e.value || ''))); v = 'checked';
   } else if (ty === 'radio') {
     if (!e.checked) return;
     key = 'radio:' + (e.name || lab(e)); v = (e.labels && e.labels[0] ? e.labels[0].innerText : e.value) || 'checked';
   } else if (ty === 'file') { key = 'file:' + (e.id || e.name); v = Array.from(e.files || []).map(f => f.name).join(',');
   } else if (e.tagName === 'SELECT') { key = e.id || e.name; v = (e.selectedOptions[0] || {}).text;
   } else if (e.tagName === 'BUTTON') { key = e.id || ('btn:' + lab(e)); v = e.innerText;
   } else { key = e.id || e.name; v = e.value; }
   if (!v) { let p = e; for (let i = 0; i < 6 && p; i++) { p = p.parentElement; if (!p) break;
       if (p.querySelectorAll('input').length > 1) break;
       const sv = p.querySelectorAll('[class*=single-value], [class*=multi-value__label], [class*=singleValue]');
       if (sv.length) { v = Array.from(sv).map(x => x.innerText).join('; '); break; } } }
   key = key || ('label:' + lab(e));
   if (seen[key]) key = key + '#' + (seen[key]++); else seen[key] = 1;
   out.push([key, lab(e), ty, (v || '').toString().replace(/\s+/g, ' ').trim().slice(0, 400)]);
 });
 const main = document.querySelector('main, [data-automation-id=applyFlowPage], form, body') || document.body;
 const lines = (main.innerText || '').split('\n').map(x => x.replace(/\s+/g, ' ').trim()).filter(x => x).slice(0, 600);
 return JSON.stringify({url: location.href, title: document.title, fields: out, lines: lines});
})()"""


def _page_key(url: str) -> str:
    u = urlparse(url or "")
    return (u.netloc + u.path).rstrip("/")


def _parse(raw: Any) -> dict | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(raw, dict):
        return None
    fields = {}
    for row in raw.get("fields") or []:
        if isinstance(row, list) and len(row) >= 4:
            fields[str(row[0])] = {"label": str(row[1]), "type": str(row[2]), "value": str(row[3])}
    return {"url": raw.get("url", ""), "page": _page_key(raw.get("url", "")), "fields": fields,
            "lines": list(raw.get("lines") or []), "ts": now_iso()}


def snapshot_page(page) -> dict | None:
    """Snapshot through a Playwright page (at the end of a fill)."""
    return _parse(page.evaluate(SNAPSHOT_JS))


def snapshot_tab(chrome, target_id: str, *, timeout_s: float = 10.0) -> dict | None:
    """Snapshot over the tab's own CDP socket: read-only, no Playwright attach, never activates the tab."""
    t = chrome.tab(target_id)
    ws_url = (t or {}).get("webSocketDebuggerUrl")
    if not ws_url:
        return None
    from websockets.sync.client import connect
    with connect(ws_url, max_size=2 ** 24, open_timeout=timeout_s) as ws:
        ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                            "params": {"expression": SNAPSHOT_JS, "returnByValue": True}}))
        while True:
            msg = json.loads(ws.recv(timeout=timeout_s))
            if msg.get("id") == 1:
                break
    return _parse(((msg.get("result") or {}).get("result") or {}).get("value"))


def save_fill_snapshot(app: Application, snap: dict | None) -> None:
    if not snap:
        return
    write_json(app.workdir / "fill_snapshot.json", snap)
    p = app.workdir / "review_snapshot.json"
    if p.exists():
        p.unlink()          # a new fill starts a new review


def update_review_snapshot(app: Application, snap: dict | None) -> bool:
    """Keep the latest snapshot per page. A snapshot with far fewer fields than the fill left on that page (the form
    is gone: a thank-you page, an error page, a reload in progress) is ignored. Returns True when stored."""
    if not snap:
        return False
    fill = read_json(app.workdir / "fill_snapshot.json", None) or {}
    stored = read_json(app.workdir / "review_snapshot.json", None) or {"pages": {}}
    if fill.get("page") == snap["page"]:
        n_fill = len(fill.get("fields") or {})
        if n_fill and len(snap["fields"]) < max(1, n_fill // 2):
            return False
    stored.setdefault("pages", {})[snap["page"]] = snap
    stored["last_ts"] = snap["ts"]
    write_json(app.workdir / "review_snapshot.json", stored)
    return True


def _norm(v: str) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip().lower()


def diff(fill: dict, review: dict, ats: str | None) -> list[dict]:
    """Corrections between the end of the fill and the last review snapshot of the same page."""
    out: list[dict] = []
    if ats == "workday" and not fill.get("fields"):
        a, b = fill.get("lines") or [], review.get("lines") or []
        sm = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                continue
            out.append({"kind": "changed" if tag == "replace" else ("cleared" if tag == "delete" else "added"),
                        "key": f"line:{i1}", "label": (a[i1 - 1] if i1 > 0 else "")[:200],
                        "before": " | ".join(a[i1:i2])[:400], "after": " | ".join(b[j1:j2])[:400]})
        return out
    ff, rf = fill.get("fields") or {}, review.get("fields") or {}
    for key in sorted(set(ff) | set(rf)):
        before = (ff.get(key) or {}).get("value", "")
        after = (rf.get(key) or {}).get("value", "")
        if _norm(before) == _norm(after):
            continue
        label = (rf.get(key) or ff.get(key) or {}).get("label", "")
        kind = "added" if not before else ("cleared" if not after else "changed")
        out.append({"kind": kind, "key": key, "label": label[:200], "before": before[:400], "after": after[:400]})
    return out


def record_review(conn: sqlite3.Connection, app: Application, *, source: str) -> dict:
    """Called when an application is marked applied. Compares and stores; returns the outcome row."""
    fill = read_json(app.workdir / "fill_snapshot.json", None)
    review = read_json(app.workdir / "review_snapshot.json", None) or {}
    page = (review.get("pages") or {}).get((fill or {}).get("page", ""))
    measured = bool(fill and page and source != "auto_submit")
    corr = diff(fill, page, app.ats) if measured else []
    ts = now_iso()
    conn.execute("DELETE FROM corrections WHERE app_id=?", (app.id,))
    for c in corr:
        conn.execute("INSERT INTO corrections(app_id, ats, kind, field_key, label, before, after, ts) VALUES(?,?,?,?,?,?,?,?)",
                     (app.id, app.ats, c["kind"], c["key"], c["label"], c["before"], c["after"], ts))
    changed = sum(1 for c in corr if c["kind"] in ("changed", "cleared"))
    added = sum(1 for c in corr if c["kind"] == "added")
    conn.execute("INSERT INTO review_outcomes(app_id, ats, measured, changed, added, source, ts) VALUES(?,?,?,?,?,?,?) "
                 "ON CONFLICT(app_id) DO UPDATE SET measured=excluded.measured, changed=excluded.changed, "
                 "added=excluded.added, source=excluded.source, ts=excluded.ts",
                 (app.id, app.ats, int(measured), changed, added, source, ts))
    out = {"measured": measured, "changed": changed, "added": added, "corrections": corr[:10]}
    db.add_event(conn, app.id, "review_diff", detail=out)
    return out


def trust_stats(conn: sqlite3.Connection) -> dict[str, dict]:
    """Per ATS: measured reviews, clean streak (most recent measured reviews in a row with nothing changed),
    corrections, and auto-submitted count."""
    out: dict[str, dict] = {}
    rows = list(conn.execute("SELECT ats, measured, changed, added, source FROM review_outcomes ORDER BY ts DESC, app_id DESC"))
    for r in rows:
        ats = r["ats"] or "?"
        s = out.setdefault(ats, {"measured": 0, "clean_streak": 0, "streak_open": True, "changed": 0, "added": 0,
                                 "reviews_with_changes": 0, "auto_submitted": 0})
        if r["source"] == "auto_submit":
            s["auto_submitted"] += 1
            continue
        if not r["measured"]:
            continue
        s["measured"] += 1
        s["changed"] += r["changed"]
        s["added"] += r["added"]
        if r["changed"]:
            s["reviews_with_changes"] += 1
            s["streak_open"] = False
        elif s["streak_open"]:
            s["clean_streak"] += 1
    for s in out.values():
        s.pop("streak_open", None)
    return out


def poll_review_tabs(conn: sqlite3.Connection, chrome, tabs: dict[str, dict]) -> int:
    """Daemon hook: snapshot every live [SUBMIT] tab. Returns how many were stored."""
    n = 0
    for row in db.applications_in_states(conn, ("ready_for_review",)):
        app = Application.from_row(row)
        if not app.target_id or app.target_id not in tabs:
            continue
        if not (app.workdir / "fill_snapshot.json").exists():
            continue
        try:
            if update_review_snapshot(app, snapshot_tab(chrome, app.target_id)):
                n += 1
        except Exception as e:  # noqa: BLE001
            log.debug("review snapshot failed for app %s: %s", app.id, e)
    return n
