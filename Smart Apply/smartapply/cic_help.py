"""Smart Apply helping Claude in Chrome on the one step it cannot do (Alex, 2026-12-15: "If there's a way that you
could use Smart Apply to sign in first ... and then use Claude in Chrome to do the rest, then do that ... but you
should only do this when Claude in Chrome really can't do whatever specific task it is").

The Chrome-lane session stops with status "blocked" and `blocked: {"kind": ..., "detail": ...}` in its snapshot
(playbooks/CHROME_LANE.md). `help_once` runs the matching helper, and chrome_lane resumes the same session with what
was done. Helpers that touch the page need the tab in the SmartApply Chrome (debug port); in his own Chrome only the
mail helper works.

- login:  Workday: the adapter's own `account_step` (vault password, account creation, verification mail).
          Other sites: the email box and the password box(es) are filled from the profile and the vault (key
          `agent:<host>`, his default password for a new account); Claude in Chrome then clicks Sign in / Create.
          Neither the model nor any log ever sees the password.
- upload: the role resume (or the transcript) set on the page's file input through CDP `DOM.setFileInputFiles`,
          which reaches inputs inside closed shadow roots (SmartRecruiters' dropzone).
- code:   the verification code from Gmail (`mail.find_code`), handed to the session to type.
- captcha and anything else: not a helper's job; the lane pops the tab up for him (CAPTCHA) or holds it.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import tracker
from .config import Config
from .log import get_logger
from .profile import Profile

log = get_logger(__name__)

KINDS = ("login", "upload", "code", "prefill")
# the speed test's split (setup B): Smart Apply's Workday adapter stops when it reaches one of these pages
WORKDAY_HANDOFF = {"questions_primary", "questions_secondary", "questions_supplementary", "voluntary_disclosures",
                   "self_identify", "review"}


def _find_page(browser, title_part: str, url_hint: str = ""):
    for ctx in browser.contexts:
        for p in ctx.pages:
            try:
                if title_part in (p.title() or ""):
                    return p
            except Exception:  # noqa: BLE001
                continue
    if url_hint:
        host = urlparse(url_hint).netloc
        for ctx in browser.contexts:
            for p in ctx.pages:
                if host and host in (p.url or ""):
                    return p
    return None


def with_tab(cfg: Config, app, fn, url_hint: str = ""):
    """Run fn(page) on the lane's tab in the SmartApply Chrome (found by its "[SA-<id>]" title). None if not found."""
    from playwright.sync_api import sync_playwright
    from .browser.chrome import Chrome
    chrome = Chrome(cfg)
    if not chrome.is_running():
        return None
    with sync_playwright() as pw:
        browser = chrome.attach(pw)
        try:
            page = _find_page(browser, f"[SA-{app.id}]", url_hint)
            if page is None:
                return None
            return fn(page)
        finally:
            browser.close()


# ---------------------------------------------------------------- helpers

def _login_workday(cfg: Config, conn: sqlite3.Connection, app, profile: Profile, page) -> tuple[bool, str]:
    from .adapters.workday import WorkdayAdapter
    from .browser.actions import Actions
    from .browser.guard import Guard
    guard = Guard(page, app.ats, ttl_ms=int(cfg.guard.ttl_ms))
    guard.arm()
    try:
        ad = WorkdayAdapter(cfg, conn, app, profile, page, Actions(page, ats=app.ats, guard=guard, upload_dir=app.workdir))
        if not ad.tenant:
            m = re.search(r"https?://([^.]+)\.wd\d+\.myworkday", page.url or app.url)
            ad.tenant = m.group(1) if m else ""
        ok, why = ad.account_step()
        return ok, why or "signed in"
    finally:
        guard.disarm()


_EMAIL_JS = """() => [...document.querySelectorAll('input')].filter(i => { const r = i.getBoundingClientRect();
  return r.width > 0 && r.height > 0 && !i.disabled && (i.type === 'email' || /e-?mail|user(name)?|login/i.test(
  (i.name || '') + ' ' + (i.id || '') + ' ' + (i.getAttribute('autocomplete') || '') + ' ' + (i.getAttribute('aria-label') || '')));
}).length"""


def _login_generic(cfg: Config, app, profile: Profile, page) -> tuple[bool, str]:
    from . import vault
    host = urlparse(page.url or app.url).netloc.lower()
    pw_boxes = page.locator("input[type=password]:visible")
    n = pw_boxes.count()
    if n == 0:
        return False, "no password box on the page"
    pw = vault.get_password("agent", host)
    created = False
    if not pw:
        pw = vault.new_account_password(None)
        vault.set_password("agent", host, pw)
        created = True
    if page.evaluate(_EMAIL_JS):
        email = page.locator("input[type=email]:visible, input[name*=mail i]:visible, input[id*=mail i]:visible, "
                             "input[autocomplete=username]:visible, input[name*=user i]:visible, input[id*=user i]:visible").first
        try:
            if not (email.input_value() or "").strip():
                email.fill(profile.email)
        except Exception as e:  # noqa: BLE001
            log.info("email box not filled on %s: %s", host, e)
    for i in range(min(n, 2)):      # the password and its confirmation
        pw_boxes.nth(i).fill(pw)
    return True, (f"filled the email and {min(n, 2)} password box(es) for {host} "
                  f"({'new account password stored' if created else 'password from the vault'})")


def _upload(app, profile: Profile, page, what: str) -> tuple[bool, str]:
    """Set the file on every file input of the page, closed shadow roots included (CDP pierce)."""
    if re.search(r"transcript", what or "", re.I):
        import shutil
        src = Path(profile.transcript_path)
        path = Path(app.workdir) / src.name
        if src.exists() and (not path.exists() or path.stat().st_mtime < src.stat().st_mtime):
            shutil.copy2(src, path)
    else:
        path = Path(app.workdir) / profile.resume_filename
    if not path.exists():
        return False, f"{path.name} is not in the application folder"
    cdp = page.context.new_cdp_session(page)
    try:
        cdp.send("DOM.enable")
        cdp.send("DOM.getDocument", {"depth": -1, "pierce": True})
        nodes = cdp.send("DOM.getFlattenedDocument", {"depth": -1, "pierce": True}).get("nodes") or []
        inputs = [nd for nd in nodes if nd.get("nodeName") == "INPUT"
                  and "file" in [str(x).lower() for x in (nd.get("attributes") or [])[1::2]]]
        if not inputs:
            return False, "no file input on the page, not even in shadow roots"
        target = inputs
        if len(inputs) > 1:     # several: the one whose attributes name what is wanted
            want = "transcript" if re.search(r"transcript", what or "", re.I) else r"resume|cv"
            named = [nd for nd in inputs if re.search(want, " ".join(map(str, nd.get("attributes") or [])), re.I)]
            target = named[:1] or inputs[:1]
        for nd in target:
            cdp.send("DOM.setFileInputFiles", {"files": [str(path.resolve())], "backendNodeId": nd["backendNodeId"]})
        return True, f"set {path.name} on {len(target)} file input(s)"
    finally:
        cdp.detach()


def _prefill(cfg: Config, conn: sqlite3.Connection, app, profile: Profile, page, questions, packet) -> tuple[bool, str]:
    """Split (speed test setup B): Smart Apply's own adapter fills its part on the session's tab, then hands back.
    Workday: sign-in, My Information, My Experience (stops on reaching the first question page). Greenhouse / Ashby:
    its whole one-page fill. Returns (True, what to tell the resumed session) even when Smart Apply's part broke:
    Claude in Chrome then goes on from wherever the page is (counted as a failure of Smart Apply's part)."""
    from .adapters import for_ats
    from .browser.actions import Actions
    from .browser.guard import Guard
    from .util import write_json
    cls = for_ats(app.ats)
    guard = Guard(page, app.ats, ttl_ms=int(cfg.guard.ttl_ms))
    guard.arm()
    report = None
    crashed = ""
    try:
        want = cls.start_url(app, questions or [])
        if app.ats != "workday" and want and (page.url or "").split("?")[0].rstrip("/") != want.split("?")[0].rstrip("/"):
            page.goto(want, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(2000)
        ad = cls(cfg, conn, app, profile, page, Actions(page, ats=app.ats, guard=guard, review_reached=None,
                                                         upload_dir=app.workdir))
        ad.act.review_reached = ad.review_reached
        if app.ats == "workday":
            if not ad.tenant:
                m = re.search(r"https?://([^.]+)\.wd\d+\.myworkday", page.url or app.url)
                ad.tenant = m.group(1) if m else ""
            report = ad.fill(questions or [], packet, stop_before=WORKDAY_HANDOFF)
        else:
            report = ad.fill(questions or [], packet)
    except Exception as e:  # noqa: BLE001
        log.warning("split prefill crashed on app %s: %s", app.id, e)
        crashed = f"{type(e).__name__}: {str(e)[:200]}"
    finally:
        guard.disarm()
        try:
            page.evaluate(f"document.title = {json.dumps(f'[SA-{app.id}] {app.company}'[:80])}")
        except Exception:  # noqa: BLE001
            pass
    write_json(Path(app.workdir) / "prefill_report.json", {**(report.to_dict() if report else {}), "crashed": crashed})
    part_ok, msg, counts = split_handoff(app.ats, report, crashed)
    tracker.note(conn, app.id, "cic_split", {"ok": part_ok, "status": report.status if report else "crashed",
                                             "at": report.reason if report else None, **counts,
                                             "crashed": crashed[:160]})
    return True, msg


STOPPED_EARLY = ("login", "captcha", "adapter_error", "posting_gone", "code")


def split_handoff(ats: str, report, crashed: str) -> tuple[bool, str, dict]:
    """(Smart Apply's part ok, what to tell the resumed session, counts). A part that stopped before its pages (a
    sign-in it could not pass, a crash) is a failure of the part, said plainly (Workday 1030, 2026-12-15: stuck on
    the sign-in page, and the session was told "Smart Apply filled its part")."""
    rows = [f.__dict__ for f in (report.fields if report else [])]
    filled = [r for r in rows if r.get("status") == "filled"]
    left = [{"label": r.get("label") or r.get("name"), "page": r.get("page"), "wanted": r.get("intended"),
             "what_went_wrong": r.get("note")} for r in rows if r.get("status") in ("failed", "left_for_human")
            and (r.get("label") or r.get("name")) != "page"]
    errors = [r.get("note") for r in rows if (r.get("label") or r.get("name")) == "page" and r.get("note")]
    status = report.status if report else ""
    reason = (report.reason if report else "") or ""
    early = bool(crashed) or report is None or (status not in ("handoff", "ready_for_review") and (
        reason in STOPPED_EARLY or (ats == "workday" and not getattr(report, "pages_completed", 0))))
    part_ok = not early and (status in ("handoff", "ready_for_review") or not left)
    if early:
        why = crashed or (reason or "no report")
        notes = [n for n in (getattr(report, "notes", None) or []) if n][:1]
        done = (f"Smart Apply's part stopped early ({why}" + (f": {str(notes[0])[:200]}" if notes else "")
                + "); nothing after that was filled and the tab shows wherever it got to.")
        rest = "Do the whole application yourself from the current page, as in the playbook (helpers as usual)."
    elif ats == "workday":
        done = (f"Smart Apply filled its part of this Workday application ({len(filled)} fields: sign-in, My "
                f"Information, My Experience) and the tab is now on the page after it"
                + (f" ({reason})" if status == "handoff" else "") + ".")
        rest = ("Continue from the CURRENT page: the questions, Voluntary Disclosures, Self Identify, then Review. "
                "Never go Back into the pages Smart Apply did.")
    else:
        done = f"Smart Apply filled this form ({len(filled)} fields)."
        rest = ("Read the whole form once (SA_READ_FORM), fill the items listed below and every field still empty "
                "that the PAGE PLAN or ANSWERS covers, and check the rest against the PAGE PLAN.")
    msg = (done + " " + rest
           + (f" Items Smart Apply could not do: {json.dumps(left[:25], ensure_ascii=False, default=str)}." if left else "")
           + (f" Page errors it saw: {json.dumps(errors[:6], ensure_ascii=False)}." if errors else "")
           + " In your chrome_snapshot.json list only the fields YOU filled or changed; Smart Apply's rows are kept.")
    return part_ok, msg, {"filled": len(filled), "left": len(left)}


def help_once(cfg: Config, conn: sqlite3.Connection, app, profile: Profile, blocked: dict, *, where: str,
              since: float, questions=None, packet=None) -> tuple[bool, str]:
    """Run the helper for one blocker. Returns (done, what happened: put into the resumed session's prompt)."""
    kind = str((blocked or {}).get("kind") or "").lower()
    detail = str((blocked or {}).get("detail") or "")
    if kind not in KINDS:
        return False, f"no helper for {kind or 'this blocker'}"
    t0 = time.time()
    try:
        if kind == "code":
            from . import mail
            got = mail.find_code(cfg, app.company, since=datetime.fromtimestamp(since).astimezone(), timeout_s=150)
            ok, msg = (True, f"the verification code from the email is {got[0]}") if got else \
                (False, "no verification code mail arrived in 150 s")
        elif where != "sa":
            ok, msg = False, f"{kind}: the tab is in Alex's own Chrome, where Smart Apply cannot reach it"
        elif kind == "prefill":
            res = with_tab(cfg, app, lambda p: _prefill(cfg, conn, app, profile, p, questions, packet), app.url)
            ok, msg = res if res is not None else (False, "the lane's tab was not found in the SmartApply Chrome")
        elif kind == "login":
            if (app.ats or "") == "workday":
                res = with_tab(cfg, app, lambda p: _login_workday(cfg, conn, app, profile, p), app.url)
            else:
                res = with_tab(cfg, app, lambda p: _login_generic(cfg, app, profile, p), app.url)
            ok, msg = res if res is not None else (False, "the lane's tab was not found in the SmartApply Chrome")
        else:
            res = with_tab(cfg, app, lambda p: _upload(app, profile, p, detail), app.url)
            ok, msg = res if res is not None else (False, "the lane's tab was not found in the SmartApply Chrome")
    except Exception as e:  # noqa: BLE001
        log.warning("cic help %s for app %s failed: %s", kind, app.id, e)
        ok, msg = False, f"{kind} helper failed: {type(e).__name__}: {str(e)[:160]}"
    shown = re.sub(r"\b\d{4,8}\b", "<code>", msg) if kind == "code" else msg
    tracker.note(conn, app.id, "cic_help", {"kind": kind, "ok": ok, "what": shown[:200], "s": round(time.time() - t0, 1)})
    return ok, msg


def independent_read(cfg: Config, app) -> dict | None:
    """The form as the page itself shows it (review_watch.SNAPSHOT_JS over CDP), not as the session reported it."""
    from .review_watch import snapshot_page
    try:
        return with_tab(cfg, app, snapshot_page, app.url)
    except Exception as e:  # noqa: BLE001
        log.info("independent read failed for app %s: %s", app.id, e)
        return None


def lane_device(conn: sqlite3.Connection, app_id: int) -> dict[str, Any]:
    """The trial's (or the speed test's, the Smart Apply fallback's, or the direct route's) routing for this app
    (device, where), or {}."""
    import json
    r = conn.execute("SELECT detail FROM app_events WHERE app_id=? AND event IN ('chrome_trial','cic_test','sa_fallback','cic_direct') "
                     "AND detail LIKE '%\"device\"%' ORDER BY id DESC LIMIT 1", (app_id,)).fetchone()
    if r is None:
        return {}
    try:
        return json.loads(r[0]) or {}
    except (ValueError, TypeError):
        return {}

