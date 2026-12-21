"""Review sheet for the Claude in Chrome trial (Alex, 2026-12-15: "record all the questions and answers that you put
for these 30 trial jobs, and a way for me to review that document and see which questions and answers that you did
wrong that even the double checker did not find").

For every trial application: each field as it last stood on the form (the session's full report,
chrome_snapshot.json, with the independent page read where it had one), where the answer came from (answers.json),
and which check flagged it (form_check, the answer checks before and after typing, final_check). Alex and Claude
grade each field ok / wrong / unsure (table trial_grades, page /trial). `missed()` = fields someone graded wrong
that no check flagged: the measure of whether Claude in Chrome needs the double checker.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from .util import read_json

GRADES = ("ok", "wrong", "unsure")


def _norm(s: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def _checks(conn: sqlite3.Connection, app_id: int, workdir: Path) -> list[dict]:
    """Every problem any check raised on this application: {check, field, value, problem}."""
    out: list[dict] = []
    for r in conn.execute("SELECT event, detail FROM app_events WHERE app_id=? AND event IN "
                          "('precheck_form','precheck_model','needs_human') ORDER BY id", (app_id,)):
        try:
            d = json.loads(r["detail"] or "{}") or {}
        except (ValueError, TypeError):
            continue
        check = d.get("check") or {"precheck_form": "form check", "precheck_model": "final check"}.get(r["event"], "hold")
        for p in d.get("problems") or []:
            if isinstance(p, dict):
                out.append({"check": check, "field": p.get("field"), "value": p.get("value"),
                            "problem": p.get("problem"), "severity": p.get("severity")})
    for name, label in (("audit.json", "answer check before typing"), ("audit_fill.json", "answer check after typing")):
        a = read_json(workdir / name, None) or {}
        for p in (a.get("flagged") or []) + (a.get("fixed") or []):
            if isinstance(p, dict):
                out.append({"check": label, "field": p.get("label") or p.get("field") or p.get("question_id"),
                            "value": p.get("value") or p.get("old"), "problem": p.get("problem") or p.get("why"),
                            "severity": "fixed" if p in (a.get("fixed") or []) else "flagged"})
    return out


def _sources(workdir: Path) -> dict[str, dict]:
    """Normalized question label -> {source, needs_human} from answers.json (+ questions.json labels)."""
    qs = {q.get("id"): q for q in (read_json(workdir / "questions.json", None) or []) if isinstance(q, dict)}
    pk = read_json(workdir / "answers.json", None) or {}
    ans = pk.get("answers") or {}
    items = ans.items() if isinstance(ans, dict) else [(a.get("question_id") or a.get("id"), a) for a in ans]
    out = {}
    for qid, a in items:
        lab = (qs.get(qid) or {}).get("label") or qid
        out[_norm(lab)] = {"source": a.get("source"), "drafted": a.get("value"), "needs_human": a.get("needs_human")}
    return out


def _smartapply_rows(wd: Path) -> list[list]:
    """A Smart Apply fill's every field (fill_report.json: each page's filled / left / failed fields), for the speed
    test's setup C. Its fill_snapshot.json holds only the last page (Workday's Review is a text summary)."""
    rep = read_json(wd / "fill_report.json", None) or {}
    if rep.get("lane") == "chrome":
        return []
    out = []
    for f in rep.get("fields") or []:
        if not isinstance(f, dict) or (f.get("label") or f.get("name")) == "page":
            continue
        st = f.get("status")
        if st == "skipped" and f.get("observed") in (None, "", []):
            continue
        val = f.get("observed") if f.get("observed") not in (None, "", []) else (f.get("intended") if st == "filled" else None)
        val = "; ".join(map(str, val)) if isinstance(val, list) else ("" if val is None else str(val))
        if st in ("failed", "left_for_human"):
            val = (val + " " if val else "") + f"[{'not filled' if st == 'left_for_human' else 'failed'}: {f.get('note') or ''}]"
        out.append([f"{f.get('page')}:{f.get('name')}", f.get("label") or f.get("name"), st, val])
    return out


def items(conn: sqlite3.Connection, app_id: int) -> dict:
    app = conn.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone()
    wd = Path(app["workdir"])
    snap = read_json(wd / "chrome_snapshot.json", None) or {}
    if snap:
        from types import SimpleNamespace
        from .chrome_lane import with_split_rows
        snap = with_split_rows(SimpleNamespace(workdir=wd), snap)      # split runs: Smart Apply's part too
    else:
        sa_rows = _smartapply_rows(wd)
        snap = {"fields": sa_rows, "status": None} if sa_rows else (read_json(wd / "fill_snapshot.json", None) or {})
    raw = snap.get("fields") or []
    rows = raw.items() if isinstance(raw, dict) else []
    fields = [[k, v.get("label"), v.get("type"), v.get("value")] for k, v in rows] if isinstance(raw, dict) else \
        [r for r in raw if isinstance(r, (list, tuple)) and len(r) >= 4]
    checks = _checks(conn, app_id, wd)
    src = _sources(wd)
    grades: dict[tuple[str, str], dict] = {}
    for g in conn.execute("SELECT * FROM trial_grades WHERE app_id=?", (app_id,)):
        grades[(g["field_key"], g["grader"])] = dict(g)
    out = []
    for i, r in enumerate(fields):
        key, label, typ, value = str(r[0]), str(r[1] or ""), str(r[2] or ""), r[3]
        nl = _norm(label)
        hits = [c for c in checks if c.get("field") and (_norm(c["field"]) in nl or (nl and nl in _norm(c["field"])))]
        s = src.get(nl) or next((v for k, v in src.items() if k and nl and (k in nl or nl in k)), {})
        out.append({"i": i, "key": key or f"#{i}", "label": label, "type": typ, "value": value,
                    "source": s.get("source"), "drafted": s.get("drafted"), "flags": hits,
                    "alex": grades.get((key or f"#{i}", "alex")), "claude": grades.get((key or f"#{i}", "claude"))})
    return {"app": dict(app), "fields": out, "checks": checks, "status": snap.get("status"),
            "left": snap.get("left_for_human") or []}


def save_grade(conn: sqlite3.Connection, app_id: int, key: str, label: str, value: Any, grade: str, note: str,
               grader: str) -> None:
    if grade not in GRADES:
        conn.execute("DELETE FROM trial_grades WHERE app_id=? AND field_key=? AND grader=?", (app_id, key, grader))
        return
    conn.execute("INSERT INTO trial_grades(app_id, field_key, label, value, grade, note, grader) VALUES (?,?,?,?,?,?,?) "
                 "ON CONFLICT(app_id, field_key, grader) DO UPDATE SET grade=excluded.grade, note=excluded.note, "
                 "label=excluded.label, value=excluded.value, ts=strftime('%Y-%m-%dT%H:%M:%SZ','now')",
                 (app_id, key, label[:500], str(value if not isinstance(value, list) else "; ".join(map(str, value)))[:4000],
                  grade, note[:1000], grader))


def missed(conn: sqlite3.Connection, app_ids: list[int]) -> list[dict]:
    """Fields graded wrong (by either grader) that no check flagged."""
    out = []
    for aid in app_ids:
        it = items(conn, aid)
        for f in it["fields"]:
            wrong_by = [g for g in ("alex", "claude") if (f[g] or {}).get("grade") == "wrong"]
            if wrong_by and not f["flags"]:
                out.append({"app": aid, "company": it["app"]["company"], "label": f["label"], "value": f["value"],
                            "by": wrong_by, "notes": [(f[g] or {}).get("note") for g in wrong_by]})
    return out


# ---------------------------------------------------------------- read-through document (Alex, 2026-12-15: "more
# like a PDF ... all the questions and all the answers that you put down ... I can just read through it and tell you
# if anything looks wrong")

SOURCE_WORDS = {"profile": "your profile", "standing": "your saved answer", "claude": "written by Claude",
                "memory": "earlier answer", "audit": "corrected by check", "policy": "your standing rule",
                "skip": "left blank", "needs_human": "left for you", "rule": "rule", "resume": "resume"}


def _drafted_rows(workdir: Path) -> list[dict]:
    qs = [q for q in (read_json(workdir / "questions.json", None) or []) if isinstance(q, dict)]
    pk = read_json(workdir / "answers.json", None) or {}
    ans = pk.get("answers") or []
    by = ans if isinstance(ans, dict) else {a.get("question_id"): a for a in ans if isinstance(a, dict)}
    out = []
    for q in qs:
        if q.get("type") == "hidden":
            continue
        a = by.get(q.get("id")) or {}
        out.append({"label": q.get("label") or "", "value": a.get("value"), "source": a.get("source"),
                    "why": a.get("needs_human"), "required": q.get("required"), "flags": []})
    return out


def _status(conn: sqlite3.Connection, app: sqlite3.Row) -> str:
    if conn.execute("SELECT 1 FROM app_events WHERE app_id=? AND event IN ('auto_submitted','chrome_lane_submitted') "
                    "LIMIT 1", (app["id"],)).fetchone() or app["state"] == "applied":
        return "Submitted"
    return {"needs_human": "Stopped, waiting", "ready_for_review": "Filled, held before Submit",
            "filling": "Still filling", "queued": "Queued", "failed": "Failed", "skipped": "Skipped",
            "self_apply": "Moved to your do-it-yourself pile"}.get(app["state"], app["state"]) + \
        (f" ({app['reason']})" if app["reason"] else "")


def document_html(conn: sqlite3.Connection, app_ids: list[int], *,
                  title: str = "Claude in Chrome trial: questions and answers", blind: bool = False) -> str:
    import html as _h
    esc = lambda s: _h.escape("" if s is None else str(s))  # noqa: E731
    parts = []
    for n, aid in enumerate(app_ids, 1):
        it = items(conn, aid)
        app = conn.execute("SELECT * FROM applications WHERE id=?", (aid,)).fetchone()
        wd = Path(app["workdir"])
        if it["fields"]:
            rows = [{"label": f["label"], "value": f["value"], "source": f["source"], "why": None, "flags": f["flags"]}
                    for f in it["fields"]]
            basis = "Answers as they stood on the form at the end of the fill."
        else:
            rows = _drafted_rows(wd)
            names = {_norm(c.get("field")) for c in it["checks"] if c.get("field")}
            for r in rows:
                nl = _norm(r["label"])
                r["flags"] = [c for c in it["checks"] if c.get("field") and nl and
                              (_norm(c["field"]) in nl or nl in _norm(c["field"]))] if names else []
            basis = ("The fill did not report the form, so these are the answers drafted for it." if blind else
                     "The session did not report the form, so these are the answers Smart Apply drafted for it.")
        trs = []
        for i, r in enumerate(rows, 1):
            v = r["value"]
            v = "; ".join(map(str, v)) if isinstance(v, list) else ("" if v is None else str(v))
            src = SOURCE_WORDS.get(str(r["source"]), r["source"] or "")
            if v in ("__resume__", "__transcript__", "__cover_letter__"):
                v = {"__resume__": "(file) the role's resume PDF", "__transcript__": "(file) unofficial transcript",
                     "__cover_letter__": "(file) cover letter"}[v]
            if not v:
                v = f'<i>blank</i>{" (" + esc(r["why"]) + ")" if r.get("why") else ""}'
            else:
                v = esc(v)
            flag = "".join(f'<div class="flag">{esc(c["check"])}: {esc(str(c.get("problem") or "")[:300])}</div>'
                           for c in r["flags"])
            trs.append(f'<tr><td class="n">{n}.{i}</td><td>{esc(r["label"])}</td><td>{v}{flag}</td>'
                       f'<td class="src">{esc(src)}</td></tr>')
        parts.append(
            f'<section><h2>{n}. {esc(app["company"])}: {esc(app["title"])}</h2>'
            f'<p class="meta">{esc(app["ats"])} · {esc(_status(conn, app))} · app {aid} · '
            f'<a href="{esc(app["url"])}">posting</a></p><p class="meta">{basis}</p>'
            f'<table><tr><th></th><th>Question</th><th>Answer</th><th>From</th></tr>{"".join(trs)}</table></section>')
    from datetime import datetime
    css = ("body{font:10.5pt/1.35 Segoe UI,Arial,sans-serif;margin:24px;color:#111}h1{font-size:17pt}"
           "h2{font-size:13pt;margin:22px 0 2px;border-bottom:1px solid #999}section{page-break-inside:auto}"
           "table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:4px 6px;vertical-align:top;"
           "text-align:left}td:nth-child(2){width:47%}td:nth-child(3){width:38%}th{font-size:9pt;color:#555}td.n{color:#777;font-size:9pt;width:34px}td.src{color:#555;"
           "font-size:9pt;width:110px}.meta{color:#555;margin:2px 0}.flag{color:#a40000;font-size:9pt;margin-top:2px}"
           "tr{page-break-inside:avoid}a{color:#174ea6}")
    intro = ("<p>Every question and the answer put down, job by job. Red lines are what a double check flagged. "
             "Tell Claude the number of anything that looks wrong (for example \"3.12 is wrong, should be May 2028\").</p>")
    return (f'<!doctype html><html><head><meta charset="utf-8"><title>{esc(title)}'
            f'</title><style>{css}</style></head><body><h1>{esc(title)}</h1>'
            f'<p class="meta">{len(app_ids)} application(s), made {datetime.now():%b %d %Y, %I:%M %p}</p>{intro}'
            f'{"".join(parts)}</body></html>')


DEFAULT_PDF = Path(__file__).resolve().parent.parent / "data" / "reports" / "trial_questions_and_answers.pdf"


def write_pdf(conn: sqlite3.Connection, app_ids: list[int], out: Path) -> Path:
    """The document as a PDF (headless Chrome, a throwaway profile; never the SmartApply browser)."""
    from playwright.sync_api import sync_playwright
    out.parent.mkdir(parents=True, exist_ok=True)
    html_path = out.with_suffix(".html")
    html_path.write_text(document_html(conn, app_ids), encoding="utf-8")
    with sync_playwright() as p:
        b = p.chromium.launch(channel="chrome", headless=True)
        try:
            pg = b.new_page()
            pg.goto(html_path.resolve().as_uri())
            pg.pdf(path=str(out), format="Letter", margin={"top": "0.5in", "bottom": "0.5in", "left": "0.4in",
                                                             "right": "0.4in"}, print_background=True)
        finally:
            b.close()
    return out


# ---------------------------------------------------------------- speed test review (Alex, 2026-12-15: "I should only
# be able to see those PDFs that I need to review ... the four jobs that you do for Claude in Chrome alone, the split,
# SmartApply alone")

KEY_FILE = DEFAULT_PDF.parent / "cic_test_key.json"
LETTERS = "XYZ"


def test_key(path: Path | None = None) -> dict:
    """{"letters": {group: {setup: letter}}, "reviewed": ["group/letter", ...]}: made once with a random order per
    group, so a PDF's letter does not say which setup made it. Kept in data/reports/ (git-ignored)."""
    import random
    from .cic_test import GROUP_SETUPS
    from .util import write_json
    path = path or KEY_FILE
    key = read_json(path, None) or {}
    letters = key.get("letters") or {}
    changed = not path.exists()
    for g, ss in GROUP_SETUPS.items():
        if g not in letters:
            order = list(LETTERS[:len(ss)])
            random.SystemRandom().shuffle(order)
            letters[g] = dict(zip(ss, order))
            changed = True
    key = {"letters": letters, "reviewed": list(key.get("reviewed") or [])}
    if changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, key)
    return key


def mark_reviewed(group: str, letter: str, path: Path | None = None) -> dict:
    from .util import write_json
    path = path or KEY_FILE
    key = test_key(path)
    tag = f"{group}/{letter}"
    if tag not in key["reviewed"]:
        key["reviewed"].append(tag)
    write_json(path, key)
    return key


_OPEN_STATES = ("queued", "prefetched", "drafted", "filling")


def test_cells(conn: sqlite3.Connection, path: Path | None = None) -> list[dict]:
    """One entry per (group, setup) cell that has jobs, in group order, then by blind letter."""
    from . import cic_test
    key = test_key(path)
    cells: dict[tuple[str, str], list[int]] = {}
    for aid, d, _ in cic_test.counted_members(conn):
        cells.setdefault((d.get("group"), d.get("setup")), []).append(aid)
    out = []
    for g, ss in cic_test.GROUP_SETUPS.items():
        for s in ss:
            ids = cells.get((g, s)) or []
            if not ids:
                continue
            letter = key["letters"][g][s]
            states = [r[0] for r in conn.execute(
                f"SELECT state FROM applications WHERE id IN ({','.join('?' * len(ids))})", ids)]
            out.append({"group": g, "group_name": cic_test.GROUP_NAMES[g], "setup": s, "letter": letter,
                        "ids": ids, "running": sum(1 for x in states if x in _OPEN_STATES),
                        "reviewed": f"{g}/{letter}" in key["reviewed"]})
    order = list(cic_test.GROUP_SETUPS)
    out.sort(key=lambda c: (order.index(c["group"]), c["letter"]))
    return out


def cell_html(conn: sqlite3.Connection, group: str, letter: str, path: Path | None = None) -> str:
    from . import cic_test
    cell = next((c for c in test_cells(conn, path) if c["group"] == group and c["letter"] == letter), None)
    if cell is None:
        raise KeyError(f"{group}/{letter}")
    title = f"{cic_test.GROUP_NAMES[group]}, setup {letter}: questions and answers"
    return document_html(conn, cell["ids"], title=title, blind=True)


def cell_pdf(conn: sqlite3.Connection, group: str, letter: str, path: Path | None = None) -> Path:
    out = DEFAULT_PDF.parent / f"speed_test_{group}_{letter}.pdf"
    return _html_to_pdf(cell_html(conn, group, letter, path), out)


def _html_to_pdf(html: str, out: Path) -> Path:
    from playwright.sync_api import sync_playwright
    out.parent.mkdir(parents=True, exist_ok=True)
    html_path = out.with_suffix(".html")
    html_path.write_text(html, encoding="utf-8")
    with sync_playwright() as p:
        b = p.chromium.launch(channel="chrome", headless=True)
        try:
            pg = b.new_page()
            pg.goto(html_path.resolve().as_uri())
            pg.pdf(path=str(out), format="Letter", margin={"top": "0.5in", "bottom": "0.5in", "left": "0.4in",
                                                             "right": "0.4in"}, print_background=True)
        finally:
            b.close()
    return out
