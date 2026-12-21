"""The home page (2026-12-15; redesigned the same night, Alex: "look a little bit nicer and feel more intuitive for me
to answer questions, as well as look at stats"). Top to bottom: what needs him right now (tiles), the questions
(answered in place, the next one opens), his to-dos beside a live activity feed, this month against last, health.
Charts are inline SVG (charts.py) with hover labels and a table under each."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..home import LANES, TIERS, Todo
from . import views
from .charts import bar_chart, meter
from .views import e

KIND_TAG = {"assessment": "OA", "interview": "Interview", "offer": "Offer", "tab": "Form", "question": "Question",
            "self": "Yourself", "referral": "Referral", "review": "Review"}


STATUS_TAG = {"came_back": "Came back", "open": "Fixing", "needs_you": "Needs you"}


def repeats_section(rep: dict | None) -> str:
    """Mistakes the checks caught on 2+ applications with the same cause (findings.py). I fix plain bugs in the rule
    with tests from the real cases; ones about his facts or preferences say "Needs you"."""
    rep = rep or {}
    groups = rep.get("groups") or []
    weeks = rep.get("weekly") or []
    measure = ""
    if weeks:
        bits = [f'week of {e(w["week"][5:])}: {w["held"]} held of {w["forms_checked"]} checked'
                + (f' ({w["held_per_100"]:.0f} per 100)' if w["held_per_100"] is not None else "") for w in weeks]
        measure = '<p class="hint">' + "; ".join(bits) + ". Lower is better.</p>"
    if not groups:
        body = ('<div class="card empty"><b>No repeat mistakes.</b>When the checks catch the same kind of mistake on '
                'two or more applications, it shows up here until its rule is fixed.</div>')
    else:
        items = []
        for g in groups[:8]:
            ex = (g.get("examples") or [{}])[0]
            tag = STATUS_TAG.get(g["status"], g["status"])
            cls = ' class="late"' if g["status"] in ("came_back", "needs_you") else ""
            items.append(
                f'<li><div class="when"><span{cls}>{e(tag)}</span><br>{g["apps"]} apps</div><div class="what">'
                f'<span class="kind">{e(g.get("topic_label") or g["topic"])}</span><br><b>{e(g["producer_label"])}</b>'
                f'<br><span class="muted">{e(ex.get("company", ""))}: {e(ex.get("field", "")[:70])} = '
                f'{e(ex.get("value", "")[:50])}. {e(ex.get("problem", "")[:140])}</span></div>'
                f'<div class="acts"><span class="small">fix passes {g["fix_usage_pct"]:.2f}% of week</span></div></li>')
        body = f'<div class="card flush"><ul class="list">{"".join(items)}</ul></div>'
    return (f'<section id="repeats"><h2>Repeat mistakes</h2><p class="hint">Mistakes the checks caught on two or more '
            f'applications with the same cause, last 14 days. Each gets fixed in its rule, not just on the form.</p>'
            f'{measure}{body}</section>')


# ---------------------------------------------------------------- formatting

def when(d: datetime | None, now: datetime, *, estimated: bool = False) -> str:
    """'Today 7:40 PM', 'Tomorrow 11:59 PM', 'Wed Dec 17, 11:59 PM'; local time."""
    if d is None:
        return '<span class="muted">no date</span>'
    d = d.astimezone()
    days = (d.date() - now.date()).days
    clock = d.strftime("%I:%M %p").lstrip("0")
    if days == 0:
        text = f"Today {clock}"
    elif days == 1:
        text = f"Tomorrow {clock}"
    elif days == -1:
        text = f"Yesterday {clock}"
    else:
        text = d.strftime("%a %b %d").replace(" 0", " ") + f", {clock}"
    if estimated:
        text = f"about {d.strftime('%a %b %d').replace(' 0', ' ')}"
    return e(text)


def ago(d: datetime | None, now: datetime) -> str:
    if d is None:
        return "never"
    s = max(0, (now - d.astimezone()).total_seconds())
    if s < 90:
        return "just now"
    if s < 5400:
        return f"{s / 60:.0f} min ago"
    if s < 2 * 86400:
        return f"{s / 3600:.0f} h ago"
    return f"{s / 86400:.0f} days ago"


def clock(d: datetime | None, now: datetime) -> str:
    if d is None:
        return ""
    d = d.astimezone()
    t = d.strftime("%I:%M %p").lstrip("0")
    return t if d.date() == now.date() else d.strftime("%a ") + t


def hours(h: float | None) -> str:
    if h is None:
        return "none yet"
    if h < 1:
        return f"{h * 60:.0f} min"
    if h < 48:
        return f"{h:.1f} h"
    return f"{h / 24:.1f} days"


def tile(label: str, value: str, sub: str = "", extra: str = "", *, href: str = "", cls: str = "") -> str:
    tag = "a" if href else "div"
    link = f' href="{e(href)}"' if href else ""
    return (f'<{tag} class="tile {cls}"{link}><div class="label">{e(label)}</div><div class="value">{value}</div>'
            f'{f"<div class=sub>{sub}</div>" if sub else ""}{extra}</{tag}>')


# ---------------------------------------------------------------- right now

def right_now(data: dict) -> str:
    rn, use, cards = data["right_now"], data["usage"], data["cards"]
    tabs_due = [t for t in data["todos"] if t.kind == "tab"]
    soon = [t for t in data["todos"] if t.kind in ("assessment", "interview", "offer") and not t.overdue(data["now"])]
    q = len(cards)
    tiles = [
        tile("Questions for you", f'{q}', f'about {data["minutes"]} min' if q else "nothing waiting",
             href="#questions" if q else "/questions", cls="hot" if q else ""),
        tile("Your turn on a form", f'{len(tabs_due)}', "CAPTCHA, emailed code or sign-in" if tabs_due else
             "no CAPTCHA or code waiting", href="#todo", cls="alert" if tabs_due else ""),
        tile("Assessments and interviews", f'{len(soon)}', "coming up, from your mail", href="#todo"),
        tile("Sent today", f'{rn["sent_today"]}', f'{rn["sent_week"]} this week', href="/stats"),
        tile("Working now", f'{rn["filling"]} <small>filling</small>', f'{rn["queued"]} more in the queue',
             href="/apps"),
    ]
    if use.get("today_pct") is not None and use.get("daily_cap"):
        tiles.append(tile("Claude usage today", f'{use["today_pct"]:.1f}%',
                          f'new non-S/A jobs wait past {use["daily_cap"]:.0f}%, until midnight',
                          meter(use["today_pct"], use["daily_cap"], scale=use["daily_cap"] * 1.5,
                                what="of the week used today", cap_label=f'{use["daily_cap"]:.0f}% a day'),
                          href="/stats"))
    tiles.append(tile("Claude usage this week", f'{use["week_pct"]:.0f}%' if use["week_pct"] is not None else "unknown",
                      "of the weekly limit", meter(use["week_pct"], use["cap_pct"]), href="/stats"))
    return f'<section id="now"><div class="tiles">{"".join(tiles)}</div></section>'


# ---------------------------------------------------------------- to-do and activity

def _todo_item(t: Todo, now: datetime) -> str:
    links = " ".join(f'<a href="{e(h)}"{"" if h.startswith(("/", "#")) else " target=_blank rel=noopener"}>{e(l)}</a>'
                     for l, h in t.links)
    badge = f' <span class="badge">{e(t.badge)}</span>' if t.badge else ""
    due = when(t.due, now, estimated=t.estimated)
    if t.overdue(now):
        due = f'<span class="late">Overdue</span>{due}'
    elif t.estimated:
        due += '<br><span class="small">(no date in the mail)</span>'
    return (f'<li><div class="when">{due}</div><div class="what"><span class="kind">{e(KIND_TAG.get(t.kind, t.kind))}'
            f'</span><br><b>{e(t.title)}</b>{badge}<br><span class="muted">{e(t.detail)}</span></div>'
            f'<div class="acts">{links}</div></li>')


def todo_section(items: list[Todo], now: datetime) -> str:
    items = [t for t in items if t.kind != "question"]        # the questions have their own section above
    upcoming = [t for t in items if not t.overdue(now)]
    late = sorted((t for t in items if t.overdue(now)), key=lambda t: t.due, reverse=True)
    body = (f'<div class="card flush"><ul class="list">{"".join(_todo_item(t, now) for t in upcoming)}</ul></div>'
            if upcoming else '<div class="card empty"><b>Nothing coming up.</b>Assessments, interviews and form steps '
                             'only you can do show up here.</div>')
    if late:
        body += (f'<details class="card"><summary>Past due, still open ({len(late)})</summary>'
                 f'<ul class="list">{"".join(_todo_item(t, now) for t in late)}</ul></details>')
    return (f'<section id="todo"><h2>To do</h2><p class="hint">Soonest first: online assessments and interviews from '
            f'your mail (checked every hour), steps only you can do on a form (before it expires), and do-it-yourself '
            f'jobs (4 days after posting).</p>{body}</section>')


def activity_items(items: list[dict], now: datetime) -> str:
    if not items:
        return '<li class="empty">Nothing in the last two days.</li>'
    out = []
    for a in items:
        title = (a["title"] or "")[:60]
        det = f' <span class="muted">({e(a["detail"])})</span>' if a["detail"] else ""
        out.append(f'<li><div class="when">{e(clock(a["at"], now))}</div><div class="dot {e(a["tone"])}">{e(a["icon"])}</div>'
                   f'<div class="what"><b>{e(a["text"])}</b>{det}<br><a href="/app/{a["app"]}">{e(a["company"])}</a> '
                   f'<span class="muted">{e(title)}</span></div></li>')
    return "".join(out)


def activity_section(items: list[dict], now: datetime) -> str:
    return (f'<section id="activity"><h2>Live activity <span class="more"><a href="/apps">All applications</a></span>'
            f'</h2><p class="hint">Updates every 30 seconds.</p><div class="card flush"><ul class="list feed" '
            f'data-live="/api/feed">{activity_items(items, now)}</ul></div></section>')


# ---------------------------------------------------------------- this month vs last

def month_section(m: dict, use: dict) -> str:
    t, l = m["this"], m["last"]
    this_label, last_label = f'{m["this_label"]} so far', m["last_label"]
    tiles = "".join([
        tile("Applied this month", f'{t["applied"]}', f'{l["applied"]} in {e(m["last_label"])}'),
        tile("Heard back", f'{t["heard_back"]}', f'jobs with a reply beyond the receipt; {l["heard_back"]} in '
                                                 f'{e(m["last_label"])}'),
        tile("Response rate", f'{t["response_rate"]:.0f}%' if t["response_rate"] is not None else "none yet",
             f'of this month\'s applications so far; {l["response_rate"] or 0:.0f}% for {e(m["last_label"])}'),
        tile("Applied within 1 h of discovery", f'{t["within_1h_pct"]}%' if t["within_1h_pct"] is not None else "none yet",
             f'{t["within_1h"]} of {t["applied"]}; {l["within_1h_pct"] or 0}% in {e(m["last_label"])}'),
        tile("Median posting to applied", hours(t["median_hours_to_apply"]),
             f'{hours(l["median_hours_to_apply"])} in {e(m["last_label"])}'),
    ])
    charts = "".join([
        bar_chart("Applied by company tier", [(f"{k} tier", t["by_tier"][k], l["by_tier"][k]) for k in TIERS],
                  this_label, last_label),
        bar_chart("Applied by who sent it", [(name, t["by_lane"][k], l["by_lane"][k]) for k, name in LANES],
                  this_label, last_label,
                  note="Smart Apply and Claude in Chrome submit on their own; \"on our fill\" = you clicked Submit "
                       "on a form one of them filled."),
        bar_chart("Replies received", [("Heard back", t["heard_back"], l["heard_back"]),
                                       ("Rejections", t["rejections"], l["rejections"]),
                                       ("Online assessments", t["assessments"], l["assessments"]),
                                       ("Interviews", t["interviews"], l["interviews"]),
                                       ("Offers", t["offers"], l["offers"])], this_label, last_label,
                  note="Jobs with a mail of that kind received in the month."),
    ])
    return (f'<section id="month"><h2>This month and last <span class="more"><a href="/stats">More stats</a></span>'
            f'</h2><div class="tiles">{tiles}</div><div class="charts">{charts}</div></section>')


# ---------------------------------------------------------------- health

def health_section(h: dict, now: datetime, *, daemon: bool) -> str:
    pf = views.PIPELINE_URL.rstrip("/")

    def item(label: str, value: str, ok: bool | None = None) -> str:
        pill = "" if ok is None else (' class="pill good"' if ok else ' class="pill bad"')
        return f'<span class="hitem"><span class="muted">{e(label)}</span> <b{pill}>{value}</b></span>'
    b = h.get("boards")
    boards = (f'{b["watched"]} watched, {b["blocked"]} blocked, {b["stale"]} stale' if b else "unknown")
    login = h.get("login") or "unknown"
    trial = h["trial"]
    items = [
        item("Applying", "paused" if h["paused"] else "running", not h["paused"]),
        item("Daemon", "running" if daemon else "not running", daemon),
        item("Claude login", "signed in" if login == "ok" else e(f"{login} since {h.get('login_since') or '?'}"), login == "ok"),
        item("Boards", f'<a href="{e(pf)}/watchlist">{e(boards)}</a>' if pf else e(boards)),
        item("Last new posting", e(ago(h.get("last_found"), now))),
        item("Last source run", e(ago(h.get("last_source_run"), now))),
        item(trial.get("label") or "Claude in Chrome trial", e(f'{trial["n"]}/{trial["size"]}' + ("" if trial["enabled"] else " (off)"))),
    ]
    return (f'<section id="health"><h2>Health</h2><div class="card hstrip">{"".join(items)}</div>'
            f'<p class="hint">Blocked = the pipeline backed the board off after 3 failures in a row; stale = no '
            f'good poll in 24 h. More on the <a href="{e(pf)}/">pipeline dashboard</a>, the '
            f'<a href="/control">Control</a> page (pause, here/away) and <a href="/doctor">Doctor</a>.</p></section>')


# ---------------------------------------------------------------- the page

def _greeting(now: datetime) -> str:
    h = now.hour
    return "Good morning" if 5 <= h < 12 else "Good afternoon" if 12 <= h < 18 else "Good evening"


def home_page(data: dict, token: str, counts: dict[str, Any], *, daemon: bool, note: str = "") -> str:
    now = data["now"]
    h = data["health"]
    alerts = []
    if h["paused"]:
        alerts.append(f'<div class="banner bad">Applying is PAUSED{": " + e(h["pause_note"]) if h["pause_note"] else ""}. '
                      f'Resume on the <a href="/control">Control</a> page.</div>')
    if (h.get("login") or "ok") == "down":
        alerts.append('<div class="banner bad">Claude login expired: open a terminal, run claude, then /login. '
                      'Stuck work retries itself.</div>')
    banner = "".join(alerts)
    banner += views._daemon_banner(daemon) if data["cards"] else ""
    if note:
        banner += f'<div class="banner ok">{e(note)}</div>'
    cards = data["cards"]
    if cards:
        qbody = (views.questions_progress(cards, data["minutes"]) + views.QUESTIONS_INTRO
                 + "".join(views.question_cards(cards, token, back="/", open_first=1, now=now)))
    else:
        qbody = ('<div class="card empty"><b>Nothing waiting on you.</b>New questions show up here when an '
                 'application needs an answer only you can give.</div>')
    questions = f'<section id="questions"><h2>Questions for you</h2>{qbody}</section>'
    two = (f'<div class="charts" style="grid-template-columns:repeat(auto-fit,minmax(380px,1fr));align-items:start">'
           f'{todo_section(data["todos"], now)}{activity_section(data.get("activity") or [], now)}</div>')
    body = (banner + right_now(data) + questions + two + repeats_section(data.get("repeats"))
            + month_section(data["monthly"], data["usage"])
            + health_section(h, now, daemon=daemon))
    sub = e(now.strftime("%A, %B %d").replace(" 0", " "))
    return views.page(_greeting(now), body, active="/", counts=counts, sub=sub)
