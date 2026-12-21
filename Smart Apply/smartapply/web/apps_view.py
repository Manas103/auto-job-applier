"""Applications (2026-12-15 redesign): one page with tabs instead of Queue / Review / Needs you / Applied. Every stopped
job is sorted by whose move it is (`tabs.cause_of`, the same rule that labels the tabs): "Your turn" only when it is
truly his (a CAPTCHA, an emailed code, a question), "Stuck on our side" for what Smart Apply or Claude in Chrome must
fix (retried by themselves or by me). Reasons are in plain words; the raw reason is the row's tooltip."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from ..home import friendly_reason
from ..models import Application
from . import views
from .views import action_button, e

TABS = (("yours", "Your turn"), ("working", "In progress"), ("checking", "Checking before Submit"),
        ("stuck", "Stuck on our side"), ("sent", "Sent"), ("closed", "Closed or skipped"))
TAB_ALIASES = {"/queue": "working", "/review": "checking", "/needs-human": "yours", "/done": "sent"}
SENT_SHOWN = 150
OLD_DAYS = 4                      # the fresh window; a form held longer than this has usually expired
WORKING = ("queued", "prefetched", "drafted", "filling")


def _ago(ts: str | None, now: datetime) -> str:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return ""
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    s = max(0.0, (now - d).total_seconds())
    if s < 90:
        return "just now"
    if s < 5400:
        return f"{s / 60:.0f} min ago"
    if s < 2 * 86400:
        return f"{s / 3600:.0f} h ago"
    return f"{s / 86400:.0f} days ago"


def _age_days(ts: str | None, now: datetime) -> float:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return 0.0
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return (now - d).total_seconds() / 86400


def sort_apps(conn: sqlite3.Connection, apps: list[Application]) -> dict[str, list[tuple[Application, str]]]:
    """tab -> [(application, plain reason)], newest first."""
    from .. import tabs
    out: dict[str, list[tuple[Application, str]]] = {k: [] for k, _ in TABS}
    for a in apps:
        st = a.state.value
        if st == "applied":
            out["sent"].append((a, ""))
            continue
        if st in ("skipped", "self_apply"):
            out["closed"].append((a, "do it yourself" if st == "self_apply" else friendly_reason(st, a.reason) or "skipped"))
            continue
        if st in WORKING:
            out["working"].append((a, "filling now" if st == "filling" else "waiting its turn"))
            continue
        try:
            c = tabs.cause_of(conn, a)
        except Exception:  # noqa: BLE001
            c = None
        kind = c.kind if c else "fix"
        what = (c.text if c else "") or friendly_reason(st, a.reason)
        if st == "failed" or (c and c.sub in ("crash", "rate", "closed")):
            what = friendly_reason(st, a.reason) or what
        if kind == "you":
            out["yours"].append((a, what))
        elif kind == "close":
            out["closed"].append((a, what))
        elif kind == "ok":
            out["checking"].append((a, what))
        else:
            out["checking" if st == "ready_for_review" and kind == "held" and c and c.sub == "paused" else "stuck"].append(
                (a, what))
    for k in out:
        out[k].sort(key=lambda t: t[0].updated_at or "", reverse=True)
    return out


def _actions(tab: str, a: Application) -> list[tuple[str, str, str]]:
    st = a.state.value
    if tab == "working":
        return ([("fill", "Fill now", "primary sm")] if st in ("queued", "prefetched", "drafted") else []) + [
            ("skip", "Skip", "danger sm")]
    if tab == "checking":
        return [("applied", "Mark applied", "sm"), ("refill", "Refill", "sm"), ("skip", "Skip", "danger sm")]
    if tab in ("yours", "stuck"):
        return [("fill", "Retry", "primary sm"), ("applied", "Mark applied", "sm"), ("skip", "Skip", "danger sm")]
    if tab == "closed" and st == "skipped":
        return [("requeue", "Requeue", "sm")]
    return []


def apps_page(groups: dict[str, list[tuple[Application, str]]], tab: str, token: str, counts: dict[str, Any], *,
              show_all: bool = False, daemon: bool = True, waiting_on_card: set[int] | None = None) -> str:
    """`waiting_on_card` = applications waiting on an open card of the Questions page (they get an Answer button)."""
    waiting_on_card = waiting_on_card or set()
    now = datetime.now(timezone.utc)
    tabs_html = "".join(f'<a href="/apps?tab={k}" class="{"active" if k == tab else ""}">{e(n)}'
                        f'<span class="count">{len(groups[k])}</span></a>' for k, n in TABS)
    rows = groups[tab]
    hidden = 0
    if tab == "sent" and not show_all and len(rows) > SENT_SHOWN:
        hidden, rows = len(rows) - SENT_SHOWN, rows[:SENT_SHOWN]
    trs = []
    divided = False
    for a, why in rows:
        if tab in ("yours", "stuck") and not divided and _age_days(a.updated_at, now) > OLD_DAYS:
            divided = True
            trs.append(f'<tr class="divider"><td colspan="5">Older than {OLD_DAYS} days: the form has most likely '
                       f'expired, so Retry starts it over</td></tr>')
        acts = "".join(action_button(a.id, k, l, token, cls=c) for k, l, c in _actions(tab, a))
        if tab == "yours" and a.id in waiting_on_card:
            acts = '<a class="button primary sm" href="/questions">Answer</a> ' + acts
        tab_link = (f' <a class="small" href="{e(a.tab_url)}" target="_blank" rel="noopener">tab</a>'
                    if a.tab_url and tab in ("yours", "checking") else "")
        q = f"{a.company} {a.title} {a.ats} {why}".lower()
        trs.append(f'<tr data-q="{e(q)}"><td><a class="t" href="/app/{a.id}">{e(a.company)}</a>'
                   f'<div class="s">{e(a.title)}</div></td><td class="nowrap">{e(a.ats or "unknown")}</td>'
                   f'<td class="why-line" title="{e(a.reason or "")}">{e(why)}{tab_link}</td>'
                   f'<td class="nowrap muted small">{e(_ago(a.updated_at, now))}</td><td class="acts">{acts}</td></tr>')
    intro = {
        "yours": "Only steps you can do: a CAPTCHA, an emailed code, a sign-in or a question. Questions are quickest on "
                 'the <a href="/questions">Questions</a> page.',
        "working": "Queued or filling right now. Nothing to do here.",
        "checking": "Filled to the last page; the double checks run, then it is sent by itself or held.",
        "stuck": "Stopped on something Smart Apply or Claude in Chrome should handle. Most retry by themselves "
                 "(site rate limits, sign-in hiccups); the rest are for me to fix, not you.",
        "sent": "Submitted, newest first.",
        "closed": "Postings that closed, duplicates, skipped jobs and do-it-yourself ones.",
    }[tab]
    more = (f'<p class="hint">{hidden} older ones hidden. <a href="/apps?tab=sent&all=1">Show all</a>.</p>'
            if hidden else "")
    table = (f'<div class="card flush"><table class="apps"><thead><tr><th>Job</th><th>Site</th><th>Status</th>'
             f'<th>Updated</th><th></th></tr></thead><tbody>{"".join(trs)}</tbody></table></div>' if trs else
             '<div class="card empty"><b>Nothing here.</b></div>')
    banner = ("" if daemon else '<div class="banner">Daemon not running: Fill and Retry are inactive. Start it with '
                                '`python -m smartapply serve`.</div>')
    tools = (f'<div class="toolbar"><input type="search" placeholder="Search company, role, site or reason" '
             f'data-filter="table.apps tbody tr" aria-label="Search"><span class="muted small" data-filter-count>'
             f'{len(rows)} shown</span><span style="flex:1"></span><a class="small" href="/candidates">Add jobs from '
             f'the pipeline</a></div>')
    body = f'{banner}<div class="tabs">{tabs_html}</div><p class="hint">{intro}</p>{tools}{table}{more}'
    return views.page("Applications", body, active="/apps", counts=counts,
                      refresh=30 if tab == "working" and any(a.state.value == "filling" for a, _ in rows) else None)
