"""The Stats page (2026-12-15): Claude usage against the caps, applications sent per day, this month's funnel, how
each site type is doing, and the Smart Apply to Claude in Chrome fallback he asked to keep track of."""

from __future__ import annotations

from typing import Any

from ..home import friendly_reason
from ..stats import SENT_LANES
from . import views
from .charts import columns, funnel, meter
from .home_view import tile
from .views import e

LANE_CLASS = {"smartapply": "c1", "chrome": "c2", "you": "c3"}


def usage_section(u: dict) -> str:
    tiles = []
    if u["today"] is not None and u["daily_cap"]:
        tiles.append(tile("This project today", f'{u["today"]:.1f}%', f'of the week; non-S/A jobs wait past '
                          f'{u["daily_cap"]:.0f}% until midnight',
                          meter(u["today"], u["daily_cap"], scale=u["daily_cap"] * 1.5, what="of the week used today",
                                cap_label=f'{u["daily_cap"]:.0f}% a day')))
    if u["project_week"] is not None and u["project_cap"]:
        tiles.append(tile("This project this week", f'{u["project_week"]:.0f}%', "of the weekly limit, estimated from "
                          "run costs", meter(u["project_week"], u["project_cap"], what="of the week used by this project")))
    tiles.append(tile("Whole account this week", f'{u["week_pct"]:.0f}%' if u["week_pct"] is not None else "unknown",
                      "the weekly limit's own reading; every Claude call stops at the cap",
                      meter(u["week_pct"], u["hard_cap"])))
    chart = ""
    if u["per_day"]:
        pts = [{"day": d, "pct": v} for d, v in u["per_day"]]
        chart = columns("This project's usage per day", pts, [("pct", "Usage", "this")], unit="%",
                        ref=(u["daily_cap"], f'{u["daily_cap"]:.0f}% daily cap') if u["daily_cap"] else None,
                        label_every=1, note="Percent of the weekly limit, estimated from the cost each run reports.")
    return (f'<section id="usage"><h2>Claude usage <span class="more"><a href="/costs">By run</a></span></h2>'
            f'<div class="tiles">{"".join(tiles)}</div>{chart}</section>')


def sites_section(rows: list[dict], days: int) -> str:
    trs = []
    for r in rows:
        pct = r["sent_pct"]
        ups = "" if r["usage_per_sent"] is None else f'{r["usage_per_sent"]:.2f}%'
        bar = (f'<div class="inbar"><span class="track"><span class="fill" style="width:{pct or 0}%;display:block">'
               f'</span></span><span>{pct}%</span></div>' if pct is not None else '<span class="muted">none yet</span>')
        trs.append(f'<tr><td><b>{e(r["name"])}</b></td><td class="num">{r["released"]}</td><td class="num">{r["sent"]}</td>'
                   f'<td>{bar}</td><td class="num">{r["working"]}</td><td class="num">{r["his"]}</td>'
                   f'<td class="num">{r["ours"]}</td><td class="num">{r["closed"]}</td>'
                   f'<td class="num">{ups}</td></tr>')
    head = ("<tr><th>Site type</th><th class=num>Started</th><th class=num>Sent</th><th>Sent share</th>"
            "<th class=num>Still going</th><th class=num>Your turn</th><th class=num>Stuck on our side</th>"
            "<th class=num>Closed or skipped</th><th class=num>Usage per sent</th></tr>")
    return (f'<section id="sites"><h2>How each site type is doing</h2><p class="hint">Jobs released in the last {days} '
            f'days. "Stuck on our side" = stopped on something Smart Apply or Claude in Chrome should handle (retried '
            f'or fixed by me), "your turn" = a CAPTCHA, code or question only you can do. Usage per sent = all the '
            f'usage of the type divided by the jobs sent.</p><div class="card flush"><table><thead>{head}</thead>'
            f'<tbody>{"".join(trs)}</tbody></table></div></section>')


def _route_table(rows: list[dict], *, with_why: bool) -> str:
    trs = []
    for r in rows:
        result = ('<span class="pill good">sent</span>' if r["sent"] else
                  '<span class="pill warn">stopped</span>' if r["state"] in ("needs_human", "failed") else
                  '<span class="pill">closed</span>' if r["state"] in ("skipped", "self_apply") else
                  '<span class="pill accent">working</span>')
        why = f'<td>{e(friendly_reason("needs_human", r["sa_reason"]))}</td>' if with_why else ""
        trs.append(f'<tr><td><a href="/app/{r["app"]}">{e(r["company"])}</a><div class="muted small">'
                   f'{e((r["title"] or "")[:60])}</div></td><td>{e(r["ats"] or "other")}</td>{why}'
                   f'<td>{result}<div class="muted small">{e(friendly_reason(r["state"], r["reason"]))}</div></td>'
                   f'<td class="num">{(r["usage_pct"] or 0):.2f}%</td></tr>')
    head = ("<tr><th>Job</th><th>Site</th>" + ("<th>Why Smart Apply stopped</th>" if with_why else "")
            + "<th>Claude in Chrome</th><th class=num>Usage</th></tr>")
    return f'<div class="card flush"><table><thead>{head}</thead><tbody>{"".join(trs)}</tbody></table></div>'


def fallback_section(f: dict) -> str:
    """The two Claude in Chrome routes Alex approved for every tier on 2026-12-15, tracked job by job."""
    if not f["n"] and not f["direct"]["n"]:
        return ""
    d = f["direct"]

    def line(x: dict) -> str:
        return (f'{x["n"]} so far, {x["finished"]} finished, <b>{x["sent"]} sent</b>'
                + (f' ({100 * x["sent"] / x["finished"]:.0f}% of finished)' if x["finished"] else "")
                + f', {x["usage"]:.2f}% of the week in all.')
    out = '<section id="fallback"><h2>Claude in Chrome routes</h2>'
    out += (f'<p class="hint"><b>Smart Apply first, then Claude in Chrome</b> (Workday, Greenhouse and Ashby): '
            f'{line(f)}</p>' + (_route_table(f["rows"], with_why=True) if f["n"] else ""))
    out += (f'<p class="hint" style="margin-top:16px"><b>Straight to Claude in Chrome</b> (every other site, newest '
            f'first): {line(d)}</p>' + (_route_table(d["rows"], with_why=False) if d["n"] else
                                         '<div class="card empty">None yet.</div>'))
    return out + "</section>"


def checks_section(rows: list[dict]) -> str:
    """Pre-submit checks per week: forms checked, held, findings per 100 forms, and the usage of the model check and
    of the fix passes. As repeat mistakes get fixed in their rules, held and findings per 100 should fall."""
    if not rows:
        return ""
    def n(x: Any) -> str:
        return "-" if x is None else f"{x:.0f}"
    body = "".join(f'<tr><td>{e(r["week"])}</td><td class="num">{r["forms_checked"]}</td><td class="num">{r["held"]}</td>'
                   f'<td class="num">{n(r["held_per_100"])}</td><td class="num">{n(r["findings_per_100"])}</td>'
                   f'<td class="num">{r["check_usage_pct"]:.2f}%</td><td class="num">{r["fix_usage_pct"]:.2f}%</td></tr>'
                   for r in rows)
    return ('<section id="checks"><h2>Checks before Submit, per week <span class="more"><a href="/#repeats">Repeat '
            'mistakes</a></span></h2><p class="hint">Held and findings per 100 checked forms; lower is better. Usage '
            'is the model check and the fix passes, in percent of the weekly limit.</p><div class="card flush">'
            '<table><thead><tr><th>Week of</th><th>Checked</th><th>Held</th><th>Held / 100</th><th>Findings / 100</th>'
            f'<th>Check usage</th><th>Fix usage</th></tr></thead><tbody>{body}</tbody></table></div></section>')


def stats_page(d: dict, counts: dict[str, Any]) -> str:
    sent = columns("Applications sent per day", d["per_day"],
                   [(k, n, LANE_CLASS[k]) for k, n in SENT_LANES],
                   note="Last 30 days, by who clicked Submit (you = by hand, or on a form one of them filled).")
    body = (usage_section(d["usage"])
            + f'<section id="sent"><h2>Applications</h2>{sent}<div class="charts">'
            + funnel(f'{d["month"]} so far: how far applications get', d["funnel"],
                     note="Jobs first released this month; each step counts those that got that far.")
            + '</div></section>'
            + checks_section(d.get("checks") or [])
            + sites_section(d["sites"], 14) + fallback_section(d["fallback"]))
    return views.page("Stats", body, active="/stats", counts=counts,
                      sub="Usage is in percent of the weekly limit. Hover any bar for its numbers.")
