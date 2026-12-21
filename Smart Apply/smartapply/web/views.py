"""HTML rendering for the dashboard. f-strings plus html.escape, like the pipeline's views."""

from __future__ import annotations

import html
import json
from typing import Any, Iterable

from ..models import Application

# Navigation (redesign 2026-12-15): the four places he uses, then the tools. The old list pages (/queue, /review,
# /needs-human, /done) are tabs of Applications now.
NAV_MAIN = [("/", "Home", None), ("/questions", "Questions", "questions"), ("/apps", "Applications", "working"),
            ("/stats", "Stats", None)]
NAV_TOOLS = [("/control", "Control"), ("/daily-review", "Daily review"), ("/trial", "Speed test review"), ("/memory", "Answer memory"),
             ("/costs", "Usage by run"), ("/doctor", "Doctor")]
APP_PATHS = ("/apps", "/queue", "/review", "/needs-human", "/done")
NAV = [(p, label) for p, label, _ in NAV_MAIN] + NAV_TOOLS       # kept for older callers


def e(s: Any) -> str:
    return html.escape("" if s is None else str(s), quote=True)


# the pipeline dashboard (config `pipeline_dashboard`), linked from every page's header; set by make_server
PIPELINE_URL = "http://127.0.0.1:8765"


def _live_pills(counts: dict[str, Any]) -> str:
    out = []
    if "paused" in counts:
        out.append('<span class="pill bad">Paused</span>' if counts["paused"] else '<span class="pill good">Applying</span>')
    if counts.get("daemon") is False:
        out.append('<span class="pill bad">Daemon off</span>')
    if counts.get("login") == "down":
        out.append('<span class="pill bad">Login expired</span>')
    if counts.get("filling"):
        out.append(f'<span class="pill accent">Filling {int(counts["filling"])}</span>')
    return f'<div class="live">{"".join(out)}</div>' if out else ""


def page(title: str, body: str, *, active: str = "", counts: dict[str, Any] | None = None, refresh: int | None = None,
         sub: str = "", head_extra: str = "") -> str:
    counts = counts or {}
    act = "/apps" if active in APP_PATHS else active
    links = []
    for p, label, key in NAV_MAIN:
        n = counts.get(key) if key else None
        badge = (f'<span class="count{" hot" if key == "questions" and n else ""}">{int(n)}</span>'
                 if isinstance(n, int) and (n or key == "questions") else "")
        links.append(f'<a href="{p}" class="{"active" if p == act else ""}"><span>{e(label)}</span>{badge}</a>')
    links.append('<div class="group">Tools</div>')
    links += [f'<a href="{p}" class="{"active" if p == act else ""}"><span>{e(label)}</span></a>' for p, label in NAV_TOOLS]
    if PIPELINE_URL:
        links.append(f'<a href="{e(PIPELINE_URL)}" title="The job pipeline dashboard"><span>Pipeline</span>'
                     f'<span class="muted small">&#8599;</span></a>')
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    foot = (f'<div class="foot">{int(counts["applied"])} applied in all</div>' if isinstance(counts.get("applied"), int)
            else "")
    head = (f'<div class="pagehead"><div><h1>{e(title)}</h1>{f"<div class=sub>{sub}</div>" if sub else ""}</div>'
            f'{head_extra}</div>')
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{e(title)} | Smart Apply</title>{meta}'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<link rel="stylesheet" href="/static/style.css"><script src="/static/app.js" defer></script></head>'
            f'<body><div class="layout"><aside class="side"><a class="brand" href="/"><span class="logo">SA</span>'
            f'Smart Apply</a>{_live_pills(counts)}<nav>{"".join(links)}</nav>{foot}</aside>'
            f'<main>{head}{body}</main></div></body></html>')


def state_html(state: str) -> str:
    return f'<span class="state {e(state)}">{e(state)}</span>'


def csrf_field(token: str) -> str:
    return f'<input type="hidden" name="csrf" value="{e(token)}">'


def action_button(app_id: int, action: str, label: str, token: str, *, cls: str = "") -> str:
    return (f'<form class="inline" method="post" action="/app/{app_id}/{action}">{csrf_field(token)}'
            f'<button class="{cls}" type="submit">{e(label)}</button></form> ')


def app_row(app: Application, token: str, *, actions: Iterable[tuple[str, str, str]] = ()) -> str:
    acts = "".join(action_button(app.id, a, l, token, cls=c) for a, l, c in actions)
    tab = f'<a href="{e(app.tab_url or app.url)}" target="_blank">tab</a>' if app.tab_url else ""
    return (f'<tr><td><a href="/app/{app.id}">{e(app.company)}</a><br><span class="muted">{e(app.title)}</span></td>'
            f'<td>{e(app.ats or "unknown")}<br><span class="muted">{tab}</span></td>'
            f'<td>{state_html(app.state.value)}<br><span class="muted">{e(app.reason or "")}</span></td>'
            f'<td><span class="muted">{e(app.updated_at[:16].replace("T", " "))}</span></td><td>{acts}</td></tr>')


def table(rows: Iterable[str], headers: Iterable[str]) -> str:
    rows = list(rows)
    if not rows:
        return '<div class="card empty">Nothing here.</div>'
    th = "".join(f"<th>{e(h)}</th>" for h in headers)
    return f'<div class="card flush"><table><thead><tr>{th}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'


def list_page(title: str, apps: list[Application], token: str, *, active: str, counts: dict[str, int],
              actions_for: Any, banner: str = "", refresh: int | None = None, footer: str = "") -> str:
    rows = [app_row(a, token, actions=actions_for(a)) for a in apps]
    body = ((f'<div class="banner">{e(banner)}</div>' if banner else "")
            + table(rows, ["Job", "ATS", "State", "Updated", "Actions"]) + footer)
    return page(title, body, active=active, counts=counts, refresh=refresh)


def candidates_page(rows: list[dict], token: str, counts: dict[str, int]) -> str:
    trs = []
    for r in rows:
        trs.append(f'<tr><td>{e(r["company"])}<br><span class="muted">{e(r["title"])}</span></td><td>{e(r.get("ats") or "?")}</td>'
                   f'<td><a href="{e(r["url"])}" target="_blank">posting</a></td>'
                   f'<td><form class="inline" method="post" action="/queue/add">{csrf_field(token)}'
                   f'<input type="hidden" name="job_id" value="{r["id"]}"><button type="submit">Queue</button></form></td></tr>')
    body = ('<p class="muted">Pipeline jobs with a finished role folder that are not yet applied or queued here.</p>'
            + table(trs, ["Job", "ATS", "Link", ""]))
    return page("Candidates from the pipeline", body, active="/queue", counts=counts)


def app_page(app: Application, events: list[dict], fields: list[Any], token: str, counts: dict[str, int],
             files: dict[str, str], actions: Iterable[tuple[str, str, str]]) -> str:
    acts = "".join(action_button(app.id, a, l, token, cls=c) for a, l, c in actions)
    ev = "".join(f'<tr><td class="muted">{e(x["ts_local"][:19].replace("T", " "))}</td><td>{e(x["event"])}</td>'
                 f'<td>{e(x.get("from_state") or "")} → {e(x.get("to_state") or "")}</td>'
                 f'<td><span class="muted">{e(json.dumps(x["detail"], ensure_ascii=False) if x.get("detail") else "")}</span></td></tr>'
                 for x in reversed(events))
    fl = "".join(f'<tr><td>{e(f["page"])}</td><td>{e(f["label"] or f["name"])}</td><td>{e(f["intended"])}</td>'
                 f'<td>{e(f["observed"])}</td><td>{e(f["status"])}</td><td class="muted">{e(f["note"] or "")}</td></tr>'
                 for f in fields)
    fsec = "".join(f"<h2>{e(name)}</h2><pre>{e(text)}</pre>" for name, text in files.items())
    body = (f'<div class="card"><p>{state_html(app.state.value)} {e(app.reason or "")}<br>'
            f'<a href="{e(app.url)}" target="_blank">{e(app.url)}</a><br>'
            f'<span class="muted">ATS {e(app.ats)} | folder {e(app.role_folder)} | workdir {e(app.workdir)}</span></p>'
            f'<p>{acts}</p></div>'
            f'<h2>Fields</h2>{table([fl], ["Page", "Field", "Intended", "Observed", "Status", "Note"]) if fl else "<p class=muted>No fields recorded yet.</p>"}'
            f'<h2>Events</h2>{table([ev], ["When", "Event", "Transition", "Detail"])}{fsec}')
    return page(f"{app.company}: {app.title}", body, active="", counts=counts)


def costs_page(totals: dict, counts: dict[str, Any]) -> str:
    """Every claude -p run, in percent of the weekly limit (never dollars, Alex 2026-10), at the pipeline config's
    `usage.dollars_per_percent`."""
    from ..rescue_ab import _usage_pct as pct

    def u(c: float | None) -> str:
        return f"{pct(c or 0):.2f}%"
    days = "".join(f'<tr><td>{e(r["day"])}</td><td class="num">{u(r["c"])}</td><td class="num">{r["n"]}</td></tr>'
                   for r in totals["per_day"])
    apps = "".join(f'<tr><td><a href="/app/{r["app_id"]}">{e(r["company"] or r["app_id"])}</a> '
                   f'<span class="muted">{e(r["job_id"] or "")}</span></td><td>{e(r["ats"] or "")}</td>'
                   f'<td class="num">{u(r["c"])}</td><td class="num">{r["n"]}</td><td class="num">{r["turns"] or 0}</td></tr>'
                   for r in totals["per_app"])
    kinds = "".join(f'<tr><td>{e(r["purpose"])}</td><td>{e(r["model"])}</td><td class="num">{u(r["c"])}</td>'
                    f'<td class="num">{r["n"]}</td><td class="num">{u((r["c"] / r["n"]) if r["n"] else 0)}</td>'
                    f'<td class="num">{r["turns"] or 0}</td><td class="num">{(r["secs"] or 0) / 60:.0f}</td></tr>'
                    for r in totals.get("per_purpose", []))
    body = (f'<div class="tiles"><div class="tile"><div class="label">All runs, all time</div><div class="value">'
            f'{u(totals["total_usd"])}</div><div class="sub">of one week\'s limit</div></div><div class="tile"><div '
            f'class="label">Claude runs</div><div class="value">{totals["runs"]}</div></div></div>'
            f'<h2>By purpose</h2>{table([kinds] if kinds else [], ["Purpose", "Model", "Usage", "Runs", "Per run", "Turns", "Minutes"])}'
            f'<h2>Per day</h2>{table([days] if days else [], ["Day", "Usage", "Runs"])}'
            f'<h2>Per application</h2>{table([apps] if apps else [], ["Application", "Site", "Usage", "Runs", "Turns"])}')
    return page("Usage by run", body, active="/costs", counts=counts,
                sub="Every Claude run, in percent of the weekly limit, estimated from the cost each run reports.")


def memory_page(rows: list[dict], token: str, counts: dict[str, int]) -> str:
    trs = "".join(f'<tr><td>{e(r["question"])}</td><td>{e(r["answer"])}</td><td>{e(r["kind"])}</td>'
                  f'<td class="muted">{e(r["created_at"][:10])}</td>'
                  f'<td><form class="inline" method="post" action="/memory/{r["id"]}/forget">{csrf_field(token)}'
                  f'<button class="danger" type="submit">Forget</button></form></td></tr>' for r in rows)
    body = ('<p class="muted">Answers Claude wrote that you confirmed by submitting an application. The next application '
            'that asks the same question takes the stored answer before Claude is asked, and the browser agent sees the '
            'list too. Forget anything you would not want reused.</p>'
            + table([trs] if trs else [], ["Question", "Answer", "Kind", "Since", ""]))
    return page("Answer memory", body, active="/memory", counts=counts)


def doctor_page(checks: list[tuple[str, bool, str]], counts: dict[str, int]) -> str:
    rows = "".join(f'<tr><td>{e(n)}</td><td class="{"status-ok" if ok else "status-bad"}">{"ok" if ok else "FAIL"}</td><td class="muted">{e(d)}</td></tr>'
                   for n, ok, d in checks)
    return page("Doctor", table([rows], ["Check", "Status", "Detail"]), active="/doctor", counts=counts)


def daily_review_page(rows: list[dict], today: str, sent_today: int, counts: dict[str, Any] | None = None) -> str:
    """Every day's random review PDF (daily_review.py, 2026-12-16)."""
    body = (f'<p>Each evening at 9 PM a few of the applications sent that day are picked at random, one from each part of '
            f'the day, and every question and answer is put in one PDF to read. Opening a PDF marks it read.</p>'
            f'<p><a class="button" href="/daily-review/{e(today)}-so-far.pdf" target="_blank">Today so far '
            f'({sent_today} sent)</a></p>')
    trs = "".join(f'<tr><td><a href="/daily-review/{e(r["day"])}.pdf" target="_blank">{e(r["day"])}</a></td>'
                  f'<td>{len(r.get("ids") or [])} of {e(r.get("sent", "?"))}</td>'
                  f'<td>{"read" if r.get("read") else "<b>not read</b>"}</td></tr>'
                  for r in rows if r.get("ids"))
    table = (f'<table><tr><th>Day</th><th>Picked</th><th></th></tr>{trs}</table>' if trs else
             '<p class="muted">No daily review yet. The first one is made tonight at 9 PM.</p>')
    return page("Daily review", body + table, active="/daily-review", counts=counts)


def message_page(title: str, text: str) -> str:
    return page(title, f"<p>{e(text)}</p>")


def control_page(st: dict, token: str, counts: dict[str, int]) -> str:
    """Apply-on-release switches (2026-12-02): kill switch and at-the-computer mode."""
    def btn(action: str, label: str, cls: str = "") -> str:
        return (f'<form class="inline" method="post" action="/control/{action}">{csrf_field(token)}'
                f'<button class="{cls}" type="submit">{e(label)}</button></form> ')
    pause = btn("resume", "Resume applying", "primary") if st["paused"] else btn("pause", "Pause everything", "danger")
    here = btn("away", "I'm leaving") if st["mode"] == "here" else btn("here", "I'm at the computer", "primary")
    waiting = "".join(f"<li>{e(w)}</li>" for w in st["waiting"]) or "<li class='muted'>nothing</li>"
    body = (f'<div class="card"><p><b>Applying:</b> {"PAUSED" if st["paused"] else "running"} {pause}</p>'
            f'<p><b>You are:</b> {e(st["mode"])} (idle {st["idle"]:.0f} s; away after {st["idle_away"]:.0f} s) {here}</p>'
            f'<p><b>Auto submit:</b> {e(st["ats"])}, mode {e(st["submit_mode"])}, {st["today"]} of {st["cap"]} today</p>'
            f'<p><b>Waiting for you</b> (CAPTCHA / email code):</p><ul>{waiting}</ul></div>')
    return page("Control", body, active="/control", counts=counts, refresh=30)


def _due_html(due: Any, now: Any = None) -> str:
    """'due Fri Dec 18' from a card's due (the posting's fresh window); amber within a day, red once past."""
    if due is None:
        return ""
    from datetime import datetime
    now = now or datetime.now().astimezone()
    d = due.astimezone()
    hours_left = (d - now).total_seconds() / 3600
    days = (d.date() - now.date()).days
    text = ("today" if days == 0 else "tomorrow" if days == 1 else d.strftime("%a %b %d").replace(" 0", " "))
    if hours_left < 0:
        return f'<span class="due late">past the 4-day window ({e(text if days < -1 else "yesterday")})</span>'
    return f'<span class="due{" soon" if hours_left < 24 else ""}">answer by {e(text)}</span>'


def question_cards(cards: list[dict], token: str, *, back: str = "", open_first: int | None = 1,
                   now: Any = None) -> list[str]:
    """One card per question only Alex can answer (questions_inbox.py), however many jobs ask it (redesign
    2026-12-15: options are big buttons with number keys, "every job" vs "only these jobs" is a switch, the save
    happens in place and the next card opens; without script each form still posts and comes back). `back` = the
    page the answer form returns to ("/" for the home page); the first `open_first` cards start open."""
    out = []
    back_field = f'<input type="hidden" name="back" value="{e(back)}">' if back else ""
    from datetime import datetime
    when = now or datetime.now().astimezone()
    late_shown = False
    for i, c in enumerate(cards):
        if not late_shown and c.get("due") is not None and c["due"] < when and i:
            late_shown = True
            out.append('<div class="qdivider">Older postings, past the 4-day window. Still worth answering: an '
                       '"every job" answer is reused later.</div>')
        key = e(c["key"])
        n_jobs = len(c["apps"])
        jobs = "".join(f'<li><a href="/app/{a["id"]}">{e(a["company"])}</a> <span class="muted">{e(a["title"])}</span>'
                       f'</li>' for a in c["apps"])
        opts = [o for o in c["options"] if str(o).strip() and not str(o).strip().lower().startswith("select")]
        multi = c["qtype"] == "multiselect"
        if c["qtype"] == "file":
            field = '<p class="muted">This asks for a file. Upload it in the tab yourself, or skip these jobs.</p>'
        elif opts:
            kind = "checkbox" if multi else "radio"
            field = ('<div class="opts">' + "".join(
                f'<label class="opt"><input type="{kind}" name="value" value="{e(o)}"{"" if multi or j else " required"}>'
                f'<span>{e(o)}</span>{f"<kbd>{j + 1}</kbd>" if j < 9 else ""}</label>' for j, o in enumerate(opts))
                + '</div>')
        elif c["qtype"] == "textarea":
            field = '<textarea class="answerbox" name="value" rows="3" required placeholder="Type your answer"></textarea>'
        else:
            field = '<input class="answerbox" name="value" required placeholder="Type your answer" autocomplete="off">'
        scope = (f'<div class="seg" role="radiogroup" aria-label="Use this answer for">'
                 f'<label><input type="radio" name="scope" value="always" checked><span>Every job that asks</span></label>'
                 f'<label><input type="radio" name="scope" value="job"><span>Only {"this job" if n_jobs == 1 else f"these {n_jobs} jobs"}'
                 f'</span></label></div>')
        answer_form = "" if c["qtype"] == "file" else (
            f'<form class="qform" method="post" action="/questions/answer">{csrf_field(token)}'
            f'<input type="hidden" name="key" value="{key}">{back_field}{field}{scope}'
            f'<div class="qactions"><button class="primary" type="submit">Save answer</button>'
            f'<button class="ghost" type="submit" name="blank" value="1" formnovalidate title="None of the options '
            f'apply: the box stays empty on every form that asks this">None of these / leave blank</button>'
            f'<span class="err" role="alert"></span></div></form>')
        skip = (f'<div class="qactions" style="margin-top:8px"><details class="confirm"><summary>Skip '
                f'{"this job" if n_jobs == 1 else "these jobs"} instead</summary>'
                f'<form class="qskip inline" method="post" action="/questions/skip">{csrf_field(token)}'
                f'<input type="hidden" name="key" value="{key}">{back_field}<span class="ask">'
                f'<button class="danger sm" type="submit">Yes, skip {n_jobs} job{"s" if n_jobs != 1 else ""}</button>'
                f'</span></form></details></div>')
        answer_form += skip
        companies = sorted({a["company"] for a in c["apps"]})
        who = ", ".join(companies[:3]) + (f" and {len(companies) - 3} more" if len(companies) > 3 else "")
        tier = f'<span class="tier {e(c["tier"])}">{e(c["tier"])}</span>' if c.get("tier") else ""
        meta = (f'<div class="qmeta">{tier}<span>{e(who)}</span><span>{n_jobs} job{"s" if n_jobs != 1 else ""} '
                f'waiting</span>{_due_html(c.get("due"), now)}</div>')
        label = c["label"] if len(c["label"]) <= 260 else c["label"][:260] + "..."
        full = f'<p>{e(c["label"])}</p>' if len(c["label"]) > 260 else ""
        why = f'<p class="why"><b>Why you:</b> {e(c["why"])}</p>' if c.get("why") else ""
        body = (f'<div class="qbody">{full}{why}{answer_form}'
                f'<details class="jobs"><summary>Jobs waiting on this ({n_jobs})</summary><ul>{jobs}</ul></details></div>')
        opened = " open" if open_first and i < open_first else ""
        out.append(f'<details class="qcard" id="q-{i}"{opened}><summary><span class="qnum">{i + 1}</span>'
                   f'<div><div class="qtitle">{e(label)}</div>{meta}</div></summary>{body}</details>')
    return out


QUESTIONS_INTRO = ('<p class="hint">Only questions you can answer. "Every job that asks" becomes a standing answer for '
                   'later applications too; the waiting jobs refill by themselves and go through the usual checks. '
                   'Keys: <kbd>1</kbd> to <kbd>9</kbd> pick an option, <kbd>Enter</kbd> saves, <kbd>n</kbd> / '
                   '<kbd>p</kbd> move to the next or previous question.</p>')


def _daemon_banner(daemon: bool) -> str:
    return "" if daemon else ('<div class="banner">Daemon not running: answers are saved, and the jobs refill once '
                              '`python -m smartapply serve` runs.</div>')


def questions_progress(cards: list[dict], minutes: int | None = None) -> str:
    n = len(cards)
    mins = f", about {minutes} min" if minutes else ""
    return (f'<div class="qprogress"><b class="ptext">{n} waiting</b><span class="bar"><i></i></span>'
            f'<span class="muted small">{n} question{"s" if n != 1 else ""}{mins}</span></div>')


def questions_page(cards: list[dict], token: str, counts: dict[str, Any], *, daemon: bool, note: str = "",
                   minutes: int | None = None, now: Any = None) -> str:
    """Questions only Alex can answer (questions_inbox.py): one card per question, however many jobs ask it."""
    msg = f'<div class="banner ok">{e(note)}</div>' if note else ""
    if cards:
        body = (_daemon_banner(daemon) + msg + questions_progress(cards, minutes) + QUESTIONS_INTRO
                + "".join(question_cards(cards, token, now=now)))
    else:
        body = msg + ('<div class="card empty"><b>Nothing waiting on you.</b>New questions show up here when an '
                      'application needs an answer only you can give.</div>')
    return page("Questions for you", body, active="/questions", counts=counts,
                sub="Answer once; every job waiting on it refills.")


# ---------------------------------------------------------------- Claude in Chrome trial review (2026-12-15)

def _val(v: Any) -> str:
    return "; ".join(map(str, v)) if isinstance(v, list) else ("" if v is None else str(v))


def trial_index_page(rows: list[dict], missed: list[dict], size: int, counts: dict[str, int] | None = None) -> str:
    graded = sum(1 for r in rows if r.get("graded"))
    head = (f'<p><a class="button primary" href="/trial/pdf" target="_blank">Questions and answers (PDF)</a> '
            f'every question and answer of every trial job, to read through.</p>'
            f'<p>{len(rows)} of {size} trial applications. Grade each answer as it stood on the form; '
            f'"missed by the checks" lists the answers graded wrong that no double check flagged.</p>')
    miss = "".join(f'<tr><td><a href="/trial/{m["app"]}">{e(m["company"])}</a></td><td>{e(m["label"][:120])}</td>'
                   f'<td>{e(_val(m["value"])[:160])}</td><td>{e(", ".join(m["by"]))}</td>'
                   f'<td>{e(" / ".join(n for n in m["notes"] if n))}</td></tr>' for m in missed)
    miss_html = (f'<h2>Wrong answers the checks missed ({len(missed)})</h2>'
                 + (f'<table><tr><th>Job</th><th>Question</th><th>Answer</th><th>Graded wrong by</th><th>Note</th></tr>'
                    f'{miss}</table>' if missed else '<p class="muted">None graded yet.</p>'))
    body = "".join(f'<tr><td><a href="/trial/{r["app"]}">{e(r["company"])}</a></td><td>{e(str(r["title"])[:60])}</td>'
                   f'<td>{e(r["ats"])}</td><td>{e(r["state"])}{" (sent)" if r["submitted"] else ""}</td>'
                   f'<td>{r["n_fields"]}</td><td>{r["flagged"]}</td><td>{r["graded"]}/{r["n_fields"]}</td>'
                   f'<td>{r["wrong"]}</td></tr>' for r in rows)
    table = (f'<h2>Applications ({graded} with grades)</h2><table><tr><th>Company</th><th>Role</th><th>Site</th>'
             f'<th>State</th><th>Fields</th><th>Flagged by checks</th><th>Graded by you</th><th>Wrong</th></tr>{body}</table>')
    return page("Claude in Chrome trial review", head + miss_html + table, active="/trial", counts=counts)


def speed_test_page(cells: list[dict], token: str, key: dict, missed: list[dict],
                    counts: dict[str, int] | None = None) -> str:
    """The Trial page during and after the speed test: only the PDFs Alex reviews, one per setup per site type,
    labelled X / Y / Z without naming the setup (the key shows once every ready PDF is marked reviewed)."""
    from ..cic_test import GROUP_NAMES, SETUP_NAMES
    if not cells:
        return page("Speed test review", '<p class="muted">No test jobs yet.</p>', active="/trial", counts=counts)
    ready = [c for c in cells if not c["running"]]
    all_done = bool(ready) and len(ready) == len(cells) and all(c["reviewed"] for c in cells)
    rows, last = [], None
    for c in cells:
        if c["group"] != last:
            rows.append(f'<tr><th colspan="4">{e(GROUP_NAMES[c["group"]])}</th></tr>')
            last = c["group"]
        n = len(c["ids"])
        state = (f'{c["running"]} of {n} still running' if c["running"] else
                 ("reviewed" if c["reviewed"] else "ready to review"))
        link = (f'<a class="button primary" href="/trial/test/{e(c["group"])}/{e(c["letter"])}.pdf" target="_blank">'
                f'Setup {e(c["letter"])} (PDF)</a>')
        btn = ("" if c["reviewed"] or c["running"] else
               f'<form method="post" action="/trial/test/{e(c["group"])}/{e(c["letter"])}/reviewed" style="display:inline">'
               f'<input type="hidden" name="csrf" value="{e(token)}"><button>I have read it</button></form>')
        who = f' = {e(SETUP_NAMES[c["setup"]])}' if all_done else ""
        rows.append(f'<tr><td>{link}{who}</td><td>{n} job(s)</td><td>{e(state)}</td><td>{btn}</td></tr>')
    head = ('<p>One PDF per setup for each kind of site. Read each one and tell Claude the numbers of any answer that '
            'looks wrong (for example "X 2.14 is wrong"). The setups are labelled X, Y and Z so the letter does not '
            'say which one made it; which is which shows here once every PDF is marked read.</p>')
    miss = "".join(f'<li>{e(m["company"])}: {e(m["label"][:100])} = {e(str(m["value"])[:80])}</li>' for m in missed)
    tail = (f'<h2>Wrong answers no check caught ({len(missed)})</h2><ul>{miss}</ul>' if missed and all_done else "")
    return page("Speed test review", head + f'<table>{"".join(rows)}</table>' + tail, active="/trial", counts=counts)


def trial_app_page(it: dict, token: str, counts: dict[str, int] | None = None, saved: bool = False) -> str:
    app = it["app"]
    rows = []
    for f in it["fields"]:
        mine = (f["alex"] or {}).get("grade", "")
        note = (f["alex"] or {}).get("note", "")
        cl = f["claude"] or {}
        flags = "<br>".join(f'<span class="flag">{e(c["check"])}: {e(str(c.get("problem") or "")[:160])}</span>'
                            for c in f["flags"])
        radios = "".join(f'<label><input type="radio" name="g_{f["i"]}" value="{g}"{" checked" if mine == g else ""}> {g}</label> '
                         for g in ("ok", "wrong", "unsure"))
        drafted = _val(f["drafted"])
        shown = _val(f["value"])
        rows.append(
            f'<tr class="{"wrong" if mine == "wrong" else ""}"><td>{e(f["label"])}<div class="muted">{e(f["type"])}'
            f'{" · source " + e(f["source"]) if f["source"] else ""}</div></td>'
            f'<td style="white-space:pre-wrap">{e(shown)}'
            + (f'<div class="muted">drafted: {e(drafted[:300])}</div>' if drafted and _val(drafted).strip() != shown.strip() else "")
            + f'</td><td>{flags or "<span class=muted>none</span>"}</td>'
            f'<td>{e(cl.get("grade", ""))}<div class="muted">{e(cl.get("note", ""))}</div></td>'
            f'<td>{radios}<br><input type="text" name="n_{f["i"]}" value="{e(note)}" placeholder="what is wrong / right answer" size="28">'
            f'<input type="hidden" name="k_{f["i"]}" value="{e(f["key"])}"><input type="hidden" name="l_{f["i"]}" value="{e(f["label"][:500])}">'
            f'<input type="hidden" name="v_{f["i"]}" value="{e(shown[:4000])}"></td></tr>')
    left = "".join(f'<li>{e(x.get("label"))}: {e(x.get("why"))}</li>' for x in it["left"] if isinstance(x, dict))
    body = (f'<p><a href="/trial">All trial applications</a> · {e(app["company"])}: {e(app["title"])} · '
            f'{e(app["ats"])} · state {e(app["state"])} {("· " + e(app["reason"])) if app["reason"] else ""} · '
            f'<a href="{e(app["url"])}" target="_blank" rel="noopener">posting</a></p>'
            + ('<p class="ok">Saved.</p>' if saved else "")
            + (f'<p>Left for you by the session:</p><ul>{left}</ul>' if left else "")
            + f'<form method="post" action="/trial/{app["id"]}/grade">{csrf_field(token)}'
            f'<table><tr><th>Question</th><th>Answer on the form</th><th>Checks flagged</th><th>Claude\'s grade</th>'
            f'<th>Your grade</th></tr>{"".join(rows)}</table>'
            f'<p><button type="submit">Save grades</button></p></form>')
    return page(f"Trial review: {app['company']}", body, active="/trial", counts=counts)
