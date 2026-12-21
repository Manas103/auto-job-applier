"""Email codes entered by Smart Apply (Alex, 2026-12-16: "I have a little bit of an issue with the security codes. For
right now stop them because they're kind of irritating me. I want you to fill out the security codes yourself because
most of the time I cannot").

Before this, a code step (a security code after Submit, a verification code in the middle of a form) popped the
window onto his side monitor with the code on his clipboard. Now, while config `auto_code.enabled` is on,
`presence.request` puts a code step on this module's list instead (no window, no toast), and the daemon's
`_code_tick` works the list in the background:

- the newest code mail for that company since the click (or the fill's start) is read from Gmail (read-only,
  `mail.find_code`), tried every `try_every_s` for up to `max_wait_min`;
- SmartApply browser: the code is typed into the page's code box (one box, or one character per box), then the one
  button that sends it is clicked (after Submit: the form's own submit button again, `submit._submit_button`;
  mid-form: a single Verify / Confirm / Continue button), and the outcome is read as after any Submit;
- Claude in Chrome tabs: the lane's session is resumed with the code (`chrome_lane.enter_code`, guard phase "code":
  it may type only that code and click at most three times);
- no mail in time, no code box, or a code refused twice: the step stays an ordinary waiting tab, still no pop-up.

The code itself is never written to the DB or the log (events say only that one was entered).
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime
from typing import Any, Callable

from . import db, tracker
from .config import Config
from .log import get_logger

log = get_logger("auto_code")

DEFAULTS = {"enabled": True, "max_wait_min": 20, "try_every_s": 60, "max_entries": 2}
KEY = "auto_codes"

# visible text boxes that hold a one-time code (never a zip / postal / phone / promo "code"), tagged data-sa-code=i
TAG_JS = r"""() => {
  document.querySelectorAll('[data-sa-code]').forEach(e => e.removeAttribute('data-sa-code'));
  const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
                     return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const words = i => [i.name, i.id, i.placeholder, i.getAttribute('aria-label'), i.getAttribute('autocomplete'),
                      (i.labels && i.labels[0] && i.labels[0].innerText) || ''].join(' ');
  const ok = /otp|one.?time|passcode|verif|security|\bcode\b|^code|code$/i, no = /zip|postal|country|phone|promo|area|dial|coupon|referr|discount|post code/i;
  const all = [...document.querySelectorAll('input')].filter(i => vis(i) && !i.disabled && !i.readOnly &&
      !['hidden','checkbox','radio','submit','button','file','email','password'].includes((i.type || 'text').toLowerCase()));
  let c = all.filter(i => ok.test(words(i)) && !no.test(words(i)));
  const single = c.filter(i => i.maxLength === 1);
  if (single.length >= 4) c = single;
  else if (c.length > 1) { const strong = c.filter(i => /otp|one.?time|passcode|verif|security/i.test(words(i)));
                           c = strong.length ? strong : c; }
  c.forEach((e, k) => e.setAttribute('data-sa-code', String(k)));
  return {n: c.length, single: c.length > 1 && c.every(i => i.maxLength === 1)};
}"""
VALUES_JS = r"""() => [...document.querySelectorAll('[data-sa-code]')].map(e => e.value).join('')"""
# a mid-form code page: the one button that sends the code
VERIFY_JS = r"""() => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const b = [...document.querySelectorAll('button, input[type=submit], [role=button]')].filter(vis)
      .filter(e => /^\s*(verify|confirm|continue|submit( code)?|next|validate|sign in)\b/i.test(e.innerText || e.value || ''));
  b.forEach(e => e.removeAttribute('data-sa-verify'));
  if (b.length !== 1) return b.length;
  b[0].setAttribute('data-sa-verify', '1');
  return 1;
}"""


def settings(cfg: Config) -> dict:
    d = dict(DEFAULTS)
    sec = cfg.get("auto_code")
    if sec is not None:
        d.update(sec.to_dict() if hasattr(sec, "to_dict") else dict(sec))
    return d


def enabled(cfg: Config) -> bool:
    return bool(settings(cfg)["enabled"])


def pending(conn: sqlite3.Connection) -> list[dict]:
    try:
        return [d for d in json.loads(db.get_setting(conn, KEY) or "[]") if isinstance(d, dict)]
    except ValueError:
        return []


def _save(conn: sqlite3.Connection, items: list[dict]) -> None:
    db.set_setting(conn, KEY, json.dumps(items))


def add(conn: sqlite3.Connection, app_id: int, since: float, lane: str = "smartapply") -> None:
    items = [d for d in pending(conn) if int(d["app_id"]) != int(app_id)]
    items.append({"app_id": int(app_id), "since": float(since), "lane": lane, "added": time.time(), "tried": 0.0,
                  "entries": 0})
    _save(conn, items)
    db.add_event(conn, app_id, "code_auto_queued", detail={"lane": lane})


def remove(conn: sqlite3.Connection, app_id: int) -> None:
    _save(conn, [d for d in pending(conn) if int(d["app_id"]) != int(app_id)])


def _update(conn: sqlite3.Connection, app_id: int, **kw: Any) -> None:
    _save(conn, [{**d, **kw} if int(d["app_id"]) == int(app_id) else d for d in pending(conn)])


def due(cfg: Config, conn: sqlite3.Connection, now: float | None = None) -> list[dict]:
    now = now or time.time()
    every = float(settings(cfg)["try_every_s"])
    return [d for d in pending(conn) if now - float(d.get("tried") or 0) >= every]


def submitted_since_fill(conn: sqlite3.Connection, app_id: int) -> bool:
    row = conn.execute("SELECT MAX(id) FROM app_events WHERE app_id=? AND event='filling'", (app_id,)).fetchone()
    start = row[0] or 0
    return bool(conn.execute("SELECT 1 FROM app_events WHERE app_id=? AND id>? AND event='auto_submit_click' LIMIT 1",
                             (app_id, start)).fetchone())


def still_waits(conn: sqlite3.Connection, app_id: int) -> bool:
    """The application is still stopped on a code (not applied, not refilled, not closed)."""
    from . import tabs
    from .models import AppState
    try:
        app = tracker.load(conn, app_id)
    except KeyError:
        return False
    if app.state != AppState.NEEDS_HUMAN:
        return False
    return app.reason in ("email_code", "verification_pending") or tabs.cause_of(conn, app).sub == "code"


# ---------------------------------------------------------------- the page work (SmartApply browser)

def type_code(page, code: str) -> bool:
    """Put `code` into the page's code box(es). True when the boxes read back exactly the code."""
    info = page.evaluate(TAG_JS)
    n = int(info.get("n") or 0)
    if n == 0:
        return False
    if n == 1:
        box = page.locator('[data-sa-code="0"]')
        box.click(timeout=5000)
        box.fill("", timeout=5000)
        box.press_sequentially(code, delay=60, timeout=15000)
    elif n == len(code):
        page.locator('[data-sa-code="0"]').click(timeout=5000)
        page.keyboard.type(code, delay=80)
        if page.evaluate(VALUES_JS) != code:            # no auto-advance: one character per box
            for k, ch in enumerate(code):
                page.locator(f'[data-sa-code="{k}"]').fill(ch, timeout=5000)
    else:
        return False
    time.sleep(0.5)
    return page.evaluate(VALUES_JS).replace(" ", "") == code


def _send_button(page, ats: str, after_submit: bool):
    if after_submit:
        from .submit import _submit_button
        btn = _submit_button(page, ats)
        if btn is not None:
            return btn
    if page.evaluate(VERIFY_JS) == 1:
        return page.locator('[data-sa-verify="1"]')
    return None


def enter_on_tab(cfg: Config, conn: sqlite3.Connection, chrome, app, code: str, after_submit: bool) -> str:
    """Type the code and click the button that sends it. Returns confirmed | code | captcha | error | unconfirmed |
    sent (mid-form, the code box is gone) | no_box | no_button | no_tab."""
    from playwright.sync_api import sync_playwright

    from . import submit
    with sync_playwright() as pw:
        browser = chrome.attach(pw)
        try:
            page = chrome.page_for_target(browser, app.target_id) if app.target_id else None
            if page is None:
                return "no_tab"
            if not type_code(page, code):
                return "no_box"
            btn = _send_button(page, app.ats or "", after_submit)
            if btn is None:
                return "no_button"
            if after_submit and submit.paused():
                return "paused"
            tracker.note(conn, app.id, "code_entered_auto", {"after_submit": after_submit})
            btn.click(timeout=10000)
            if after_submit:
                outcome, detail = submit._await_outcome(page, app.ats or "",
                                                        float(submit.settings(cfg)["confirm_timeout_s"]))
                if outcome == "confirmed":
                    import re

                    from . import applied, notify
                    from .filler import _label_tab
                    db.add_event(conn, app.id, "auto_submitted", detail={**detail, "after_code": True})
                    applied.mark_applied(conn, cfg, app.id, source="auto_submit")
                    _label_tab(page, f"[APPLIED] {app.company} {re.sub(r'[-(,].*$', '', app.title or '')[:40]}")
                    notify.submitted_toast(cfg, app)
                return outcome
            time.sleep(6)
            from .daemon import CODE_BOX_JS
            return "code" if page.evaluate(CODE_BOX_JS) else "sent"
        finally:
            browser.close()


# ---------------------------------------------------------------- the tick

def tick(cfg: Config, conn: sqlite3.Connection, chrome, enqueue_fill: Callable[[int], None], *,
         find_code: Callable | None = None, enter: Callable | None = None, enter_chrome: Callable | None = None,
         now: float | None = None) -> list[tuple[int, str]]:
    """Work the due items once. Returns (app id, what happened) per item tried."""
    from . import mail
    s = settings(cfg)
    find_code = find_code or (lambda company, since: mail.find_code(cfg, company, since=since, timeout_s=15, poll_s=5))
    enter = enter or (lambda app, code, after: enter_on_tab(cfg, conn, chrome, app, code, after))
    if enter_chrome is None:
        from . import chrome_lane
        enter_chrome = lambda app, code: chrome_lane.enter_code(cfg, conn, app, code)   # noqa: E731
    done: list[tuple[int, str]] = []
    for item in due(cfg, conn, now):
        aid = int(item["app_id"])
        t = now or time.time()
        if not still_waits(conn, aid):
            remove(conn, aid)
            done.append((aid, "resolved"))
            continue
        _update(conn, aid, tried=t)
        app = tracker.load(conn, aid)
        if item.get("lane") != "chrome" and not app.target_id:
            # the page is gone (closed, or Chrome restarted): a refill reaches the code step again with a fresh code,
            # which comes back to this list
            remove(conn, aid)
            db.add_event(conn, aid, "code_auto_refill", detail={"why": "tab gone"})
            enqueue_fill(aid)
            done.append((aid, "refill"))
            continue
        got = find_code(app.company, datetime.fromtimestamp(float(item["since"])).astimezone())
        if not got:
            if t - float(item["added"]) > float(s["max_wait_min"]) * 60:
                remove(conn, aid)
                db.add_event(conn, aid, "code_auto_gave_up", detail={"why": "no code mail"})
                done.append((aid, "no_mail"))
            continue
        after = submitted_since_fill(conn, aid)
        try:
            if item.get("lane") == "chrome":
                out = enter_chrome(app, got[0])
            else:
                out = enter(app, got[0], after)
        except Exception as e:  # noqa: BLE001
            log.warning("code entry for app %s failed: %s", aid, e)
            out = "error_raised"
        entries = int(item.get("entries") or 0) + 1
        log.info("code entry app %s (%s): %s", aid, app.company, out)
        db.add_event(conn, aid, "code_auto_result", detail={"outcome": out, "lane": item.get("lane"),
                                                           "after_submit": after, "mail": got[1].subject[:100]})
        if out in ("sent", "no_tab"):           # mid-form: the form goes on with a refill; a lost tab starts over
            remove(conn, aid)
            if out == "no_tab":
                db.add_event(conn, aid, "code_auto_refill", detail={"why": "tab gone"})
            enqueue_fill(aid)
        elif out == "code" and entries < int(s["max_entries"]):
            _update(conn, aid, entries=entries, since=t)          # refused or expired: wait for a newer mail
        else:
            remove(conn, aid)
            if out != "confirmed":
                db.add_event(conn, aid, "code_auto_gave_up", detail={"why": out})
        done.append((aid, out))
    return done
