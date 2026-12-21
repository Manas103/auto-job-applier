"""The long-running process: dashboard + a single fill worker + periodic applied detection.

One Chrome, one worker thread (Playwright sync API is single-threaded per connection), a queue of application ids.
Nothing here ever raises a window; `open_review` is called only from the dashboard route the toast points at.
"""

from __future__ import annotations

import queue
import threading
import time
from typing import Any

from playwright.sync_api import sync_playwright

from . import applied, db, review_watch, tracker
from .browser.chrome import Chrome
from .config import Config
from .log import get_logger
from .models import Application, AppState
from .notify import batch_ready_toast
from .profile import Profile
from .util import HttpError

log = get_logger("daemon")

# is a one-time-code box still on the page (read only; submit.FOCUS_CODE_JS also focuses it)
CODE_BOX_JS = r"""() => [...document.querySelectorAll('input')].some(i => { const r = i.getBoundingClientRect();
  return r.width > 0 && r.height > 0 && i.type !== 'hidden' &&
    /code|otp|one.?time|passcode|verif|security/i.test([i.name, i.id, i.placeholder, i.getAttribute('aria-label'),
      i.getAttribute('autocomplete'), (i.labels && i.labels[0] && i.labels[0].innerText) || ''].join(' ')); })"""


def _submitted_since_fill(conn, app_id: int) -> bool:
    """A Submit click after the last fill started: a code then belongs to the submission, never to a refill."""
    row = conn.execute("SELECT MAX(id) FROM app_events WHERE app_id=? AND event='filling'", (app_id,)).fetchone()
    start = row[0] or 0
    return bool(conn.execute("SELECT 1 FROM app_events WHERE app_id=? AND id>? AND event='auto_submit_click' LIMIT 1",
                             (app_id, start)).fetchone())


class Runner:
    def __init__(self, cfg: Config, profile: Profile):
        self.cfg = cfg
        self.profile = profile
        self.chrome = Chrome(cfg)
        self.q: "queue.Queue[int]" = queue.Queue()
        self.active: int | None = None
        self.stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="filler", daemon=True)
        self._poll = threading.Thread(target=self._poll_loop, name="applied-poll", daemon=True)
        self._seen_tabs: set[str] = set()
        self._tab_closed = False
        # apply-on-release (2026-12-02): the Claude in Chrome lane runs beside the SmartApply worker (another
        # browser, so it never fights over the SmartApply Chrome), one application at a time
        self.chrome_q: "queue.Queue[int]" = queue.Queue()
        self.chrome_running: set[int] = set()
        self.chrome_hosts: dict[int, str] = {}
        self._chrome_lock = threading.Lock()
        from .chrome_lane import settings as _lane_settings
        self.chrome_workers = max(1, int(_lane_settings(cfg).get("workers") or 1))
        self._chrome_threads = [threading.Thread(target=self._chrome_loop, name=f"chrome-lane-{i}", daemon=True)
                                for i in range(self.chrome_workers)]
        self._last_release = 0.0
        self._last_tabs = 0.0
        self._mail_scan: threading.Thread | None = None   # outcomes.hourly (home page to-dos, 2026-12-15)
        self._code_thread: threading.Thread | None = None  # auto_code.tick (email codes entered by us, 2026-12-16)
        self._pres_refill: int | None = None   # the one waiting app refilled because he is here (tabs.py, 2026-12-02)
        from .health import Ticker
        self._health = Ticker()
        self.fill_fn = None   # set by phase 1: callable(cfg, conn, app, profile, chrome) -> FillReport

    def conn(self):
        return db.thread_conn(self.cfg.db_path)

    def start(self) -> None:
        self._thread.start()
        self._poll.start()
        for t in self._chrome_threads:
            t.start()
        try:
            from . import release
            release.requeue_after_restart(self.conn(), self.enqueue_fill, self.enqueue_chrome)
        except Exception as e:  # noqa: BLE001
            log.warning("release requeue failed: %s", e)

    # ---------------------------------------------------------------- dashboard hooks

    def enqueue_fill(self, app_id: int) -> None:
        """Every refill (an answered question, a presence refill, the dashboard) goes back to the lane the
        application was released on: a Claude in Chrome job is never refilled by the SmartApply worker."""
        from . import health
        try:
            lane = health.lane_of(self.conn(), app_id)
        except Exception:  # noqa: BLE001
            lane = "smartapply"
        (self.chrome_q if lane == "chrome" else self.q).put(app_id)

    def enqueue_chrome(self, app_id: int) -> None:
        self.chrome_q.put(app_id)

    def _host_of(self, app_id: int) -> str:
        """The site an application runs on (company + ATS host), for one-session-per-site."""
        import urllib.parse
        try:
            r = self.conn().execute("SELECT url FROM applications WHERE id=?", (app_id,)).fetchone()
            return urllib.parse.urlsplit(str(r["url"] or "")).netloc.lower() if r else ""
        except Exception:  # noqa: BLE001
            return "?"      # a failed lookup never skips the one-session-per-site rule: unknown sites take turns

    @property
    def chrome_active(self) -> int | None:
        """One running Chrome-lane application (any), for callers that only ask "is the lane busy"."""
        return next(iter(self.chrome_running), None)

    def _chrome_loop(self) -> None:
        from . import chrome_lane
        while not self.stop.is_set():
            try:
                app_id = self.chrome_q.get(timeout=1.0)
            except queue.Empty:
                continue
            host = self._host_of(app_id)
            with self._chrome_lock:
                # never one application on two workers, and never two on one site at once: they share the login
                # (AMETEK SuccessFactors 2026-12-15: one session created the account while the other's sign-in failed)
                if app_id in self.chrome_running or (host and host in self.chrome_hosts.values()):
                    dup = True
                else:
                    dup = False
                    self.chrome_running.add(app_id)
                    self.chrome_hosts[app_id] = host
            if dup:
                self.chrome_q.put(app_id)
                self.stop.wait(15.0)
                continue
            try:
                from . import power, usage
                from .release import caps_exempt_for
                with power.hold(f"chrome lane {app_id}"), \
                        usage.caps_exempt(caps_exempt_for(self.conn(), app_id)):  # fresh S/A: as when released
                    chrome_lane.run_one(self.cfg, self.conn(), self.profile, app_id)
            except Exception as e:  # noqa: BLE001
                log.exception("chrome lane %s crashed: %s", app_id, e)
                try:
                    tracker.fail(self.conn(), app_id, f"chrome lane crash: {type(e).__name__}: {e}")
                except Exception:  # noqa: BLE001
                    pass
            finally:
                with self._chrome_lock:
                    self.chrome_running.discard(app_id)
                    self.chrome_hosts.pop(app_id, None)

    def open_review(self) -> None:
        """Restore the SmartApply window. The one place a window is raised, and only because Alex clicked."""
        if not self.chrome.is_running():
            return
        with sync_playwright() as pw:
            browser = self.chrome.attach(pw)
            tids = self.chrome.unpark_all(browser)
            if tids:
                page = self.chrome.page_for_target(browser, tids[0])
                if page is not None:
                    page.bring_to_front()
            browser.close()

    def mark_applied(self, app_id: int, *, source: str) -> bool:
        return applied.mark_applied(self.conn(), self.cfg, app_id, source=source)

    # ---------------------------------------------------------------- worker

    def _loop(self) -> None:
        while not self.stop.is_set():
            try:
                app_id = self.q.get(timeout=1.0)
            except queue.Empty:
                continue
            self.active = app_id
            try:
                from . import power
                with power.hold(f"fill {app_id}"):      # night wake: never cut by sleep
                    self._fill_one(app_id)
            except Exception as e:  # noqa: BLE001
                if self._retry_later(app_id, e):
                    continue
                log.exception("fill %s crashed: %s", app_id, e)
                try:
                    tracker.fail(self.conn(), app_id, f"crash: {type(e).__name__}: {e}")
                except Exception:  # noqa: BLE001
                    pass
                self._maybe_fallback(app_id)
            else:
                self._maybe_fallback(app_id)
            finally:
                self.active = None
                if self.q.empty():
                    self._maybe_toast()

    def _maybe_fallback(self, app_id: int) -> None:
        """Smart Apply stopped: the next few such applications go to Claude in Chrome from the start (sa_fallback.py)."""
        try:
            from . import sa_fallback
            sa_fallback.maybe_hand_over(self.cfg, self.conn(), app_id, self.enqueue_chrome)
        except Exception as e:  # noqa: BLE001
            log.warning("sa_fallback for %s: %s", app_id, e)

    RATE_LIMIT_RETRIES_MIN = (10, 30, 90, 240, 720, 1440)   # to 24 h (2026-12-15 plan): a 429 is never a broken app

    def _retry_later(self, app_id: int, e: Exception) -> bool:
        """Workday answers "429 Too Many Requests" per client IP across all tenants (the pipeline polls from the same
        IP). 15 fills failed on it on 2026-12-02 after the in-call retries; a 429 is not a broken application, so it
        goes back to the queue after 10, 30, 90 minutes, 4, 12 and 24 hours, and only fails after that."""
        if not (isinstance(e, HttpError) and e.status == 429):
            return False
        conn = self.conn()
        tries = conn.execute("SELECT COUNT(*) FROM app_events WHERE app_id=? AND event='rate_limited'", (app_id,)).fetchone()[0]
        if tries >= len(self.RATE_LIMIT_RETRIES_MIN):
            return False
        wait = self.RATE_LIMIT_RETRIES_MIN[tries]
        try:
            tracker.transition(conn, app_id, AppState.QUEUED, "rate_limited", detail={"retry_in_min": wait, "try": tries + 1})
        except Exception:  # noqa: BLE001
            return False
        db.add_event(conn, app_id, "rate_limited", detail={"retry_in_min": wait, "url": getattr(e, "url", "")[:200]})
        db.add_event(conn, app_id, "release_queued", detail={"lane": "smartapply", "after": "rate_limited"})
        t = threading.Timer(wait * 60, lambda: self.q.put(app_id))
        t.daemon = True
        t.start()
        log.info("fill %s: Workday 429, back in the queue in %s min (try %s)", app_id, wait, tries + 1)
        return True

    def _fill_one(self, app_id: int) -> None:
        conn = self.conn()
        app = tracker.load(conn, app_id)
        if app.state in (AppState.APPLIED, AppState.SKIPPED):
            return
        if self.fill_fn is None:
            tracker.needs_human(conn, app_id, "adapter_error", {"note": "no filler wired (phase 0)"})
            return
        from .workday_busy import mark as workday_busy_mark, clear as workday_busy_clear
        busy = workday_busy_mark() if (app.ats or "") == "workday" else None
        from . import usage
        from .release import caps_exempt_for
        try:
            with usage.caps_exempt(caps_exempt_for(conn, app_id)):
                self.fill_fn(self.cfg, conn, app, self.profile, self.chrome)
        finally:
            if busy:
                workday_busy_clear(busy)

    def _maybe_toast(self) -> None:
        c = db.count_by_state(self.conn())
        ready, nh = c.get("ready_for_review", 0), c.get("needs_human", 0)
        if ready or nh:
            batch_ready_toast(self.cfg, ready, nh)

    # ---------------------------------------------------------------- applied detection (no CDP attach: /json only)

    def _poll_loop(self) -> None:
        last_mail = 0.0
        while not self.stop.is_set():
            try:
                self._poll_once()
            except Exception as e:  # noqa: BLE001
                log.debug("poll error: %s", e)
            # confirmation mails (2026-11-12: the tab URL caught 4 of 21 submits): every few minutes, and a minute
            # after a [SUBMIT] tab closes (he closes each one right after submitting)
            every = float(self.cfg.get("applied_mail_check_s", 180) or 0)
            now = time.time()
            if every > 0 and (now - last_mail >= every or (self._tab_closed and now - last_mail >= 60)):
                last_mail, self._tab_closed = now, False
                try:
                    from . import confirm_mail
                    confirm_mail.check(self.conn(), self.cfg)
                except Exception as e:  # noqa: BLE001
                    log.debug("confirmation mail check error: %s", e)
            if now - getattr(self, "_last_status_md", 0.0) >= 120:   # the speed test's live status file (temporary)
                self._last_status_md = now
                try:
                    from . import cic_test
                    if cic_test._members(self.conn()):
                        cic_test.write_status(self.cfg, self.conn())
                except Exception as e:  # noqa: BLE001
                    log.debug("speed test status file: %s", e)
            self.stop.wait(10.0)     # review snapshots: an edit made seconds before Submit still counts

    def _release_tick(self) -> None:
        from . import release
        every = float(release.settings(self.cfg)["interval_s"])
        if time.time() - self._last_release < every:
            return
        self._last_release = time.time()
        busy = self.q.qsize() + (1 if self.active is not None else 0)
        chrome_busy = self.chrome_q.qsize() + len(self.chrome_running)
        slots = self.chrome_workers + 1          # every worker busy plus one waiting
        release.tick(self.cfg, self.conn(), self.profile, busy=busy, enqueue_fill=self.enqueue_fill,
                     enqueue_chrome=self.enqueue_chrome if chrome_busy < slots else None, chrome_busy=chrome_busy,
                     chrome_slots=slots)

    def _presence_tick(self) -> None:
        """Pop the next application waiting for Alex (CAPTCHA / email code) while he is at the computer."""
        from . import chrome_lane, presence, submit
        conn = self.conn()
        if not presence.waiting(conn) and not presence.current(conn):
            return
        with sync_playwright() as pw:
            browser = self.chrome.attach(pw) if self.chrome.is_running() else None
            try:
                sa_pop = submit.popper_in(self.cfg, conn, self.chrome, browser, code_wait_s=15) if browser else None
                ch_pop = chrome_lane.popper(self.cfg, conn, code_wait_s=15)

                def pop(need) -> bool:
                    if need.lane == "chrome":
                        return ch_pop(need)
                    return bool(sa_pop and sa_pop(need))

                def resolved(app_id: int) -> bool:
                    try:
                        app = tracker.load(conn, app_id)
                    except KeyError:
                        return True
                    if app.state not in (AppState.NEEDS_HUMAN, AppState.FILLING):     # FILLING: the fill is still wrapping up
                        return True
                    lane = next((n.lane for n in presence.waiting(conn) if n.app_id == app_id),
                                (presence.current(conn) or {}).get("lane", "smartapply"))
                    if lane == "chrome":
                        return False          # only a confirmation (mail) or the give-up timer clears it
                    if not app.target_id or self.chrome.tab(app.target_id) is None:
                        return True
                    if app.reason in ("email_code", "verification_pending") and browser is not None                             and not _submitted_since_fill(conn, app_id):
                        # a code in the middle of a fill: once the code box is gone he entered it, so the fill goes on
                        page = self.chrome.page_for_target(browser, app.target_id)
                        try:
                            box = bool(page is not None and page.evaluate(CODE_BOX_JS))
                        except Exception:  # noqa: BLE001
                            box = True
                        if not box:
                            tracker.note(conn, app_id, "code_entered")
                            self.enqueue_fill(app_id)
                            return True
                    if app.reason == "captcha" and browser is not None:
                        page = self.chrome.page_for_target(browser, app.target_id)
                        try:
                            visible = bool(page is not None and page.evaluate(submit.ERROR_JS).get("captcha"))
                        except Exception:  # noqa: BLE001
                            visible = True
                        if not visible:
                            # the CAPTCHA that stopped the fill is gone: he solved it, so the fill continues
                            tracker.note(conn, app_id, "captcha_cleared")
                            self.enqueue_fill(app_id)
                            return True
                    return False

                presence.tick(self.cfg, conn, pop, resolved)
            finally:
                if browser is not None:
                    browser.close()

    def _tabs_tick(self) -> None:
        """Close tabs nobody needs any more (tabs.lifecycle_tick), once a minute."""
        from . import tabs
        if time.time() - self._last_tabs < 60:
            return
        self._last_tabs = time.time()
        prot = {a for a in (self.active, self._pres_refill) if a is not None} | set(self.chrome_running)
        tabs.lifecycle_tick(self.cfg, self.conn(), self.chrome, protected=prot)

    def _presence_refill_tick(self) -> None:
        """While he is here and nothing is on his screen: the next job that only he can finish is refilled fresh (its
        tab has usually expired) and then brought to the side monitor, one at a time (Alex, 2026-12-02 night)."""
        from . import presence, tabs
        conn = self.conn()
        if not presence.is_here(self.cfg, conn) or presence.current(conn) or presence.waiting(conn):
            return
        if self._pres_refill is not None:
            try:
                app = tracker.load(conn, self._pres_refill)
            except KeyError:
                self._pres_refill = None
                return
            if app.state in (AppState.QUEUED, AppState.PREFETCHED, AppState.DRAFTED, AppState.FILLING)                     or self.active == app.id:
                return
            self._pres_refill = None
            already = conn.execute(
                "SELECT 1 FROM app_events WHERE app_id=? AND event IN ('popped_for_alex','waiting_for_alex','pop_up_given_up') "
                "AND id > (SELECT COALESCE(MAX(id), 0) FROM app_events WHERE app_id=? AND event='presence_refill') LIMIT 1",
                (app.id, app.id)).fetchone()
            if already:
                return                  # the fill's own CAPTCHA/code pop-up took it
            if app.state == AppState.NEEDS_HUMAN and app.target_id:
                cause = tabs.cause_of(conn, app)
                if cause.kind == "you" and cause.sub in tabs.POP_SUBS:
                    self._pop_for(app, cause)
            return
        if not self.q.empty() or self.active is not None:
            return                      # never ahead of a fill already running
        app, cause = tabs.next_for_presence(conn, self.chrome)
        if app is None:
            return
        if app.target_id and self.chrome.tab(app.target_id) is not None:
            self._pop_for(app, cause)
            return
        tracker.note(conn, app.id, "presence_refill", {"cause": cause.sub})
        self._pres_refill = app.id
        self.enqueue_fill(app.id)

    def _pop_for(self, app: Application, cause) -> None:
        from . import presence, submit
        conn = self.conn()
        kind = {"captcha": "captcha", "code": "code"}.get(cause.sub, "you")
        since = time.time() - 1800
        with sync_playwright() as pw:
            browser = self.chrome.attach(pw)
            try:
                presence.request(self.cfg, conn, presence.Need(app.id, kind, since),
                                 submit.popper_in(self.cfg, conn, self.chrome, browser, code_wait_s=20))
            finally:
                browser.close()

    def _health_tick(self) -> None:
        """Claude login probe + infrastructure retries (health.py, 2026-12-15)."""
        self._health.tick(self.cfg, self.conn(), self.enqueue_fill, self.enqueue_chrome)

    def _code_tick(self) -> None:
        """Email codes Smart Apply enters itself (auto_code.py, Alex 2026-12-16), in their own thread: reading the
        mail and waiting for the page take up to a minute."""
        from . import auto_code
        if self._code_thread is not None and self._code_thread.is_alive():
            return
        if not auto_code.enabled(self.cfg) or not auto_code.due(self.cfg, self.conn()):
            return
        self._code_thread = threading.Thread(
            target=lambda: auto_code.tick(self.cfg, self.conn(), self.chrome, self.enqueue_fill),
            name="auto-code", daemon=True)
        self._code_thread.start()

    def _daily_tick(self) -> None:
        """Mail scan with due dates every hour, the evening summary once a day, and the one daily "questions
        waiting" toast (home page, 2026-12-15)."""
        from . import outcomes, questions_inbox
        conn = self.conn()
        # the IMAP scan takes seconds: its own thread, so pop-ups and applied detection never wait for it
        if outcomes.hourly_due(conn) and not (self._mail_scan is not None and self._mail_scan.is_alive()):
            self._mail_scan = threading.Thread(target=lambda: outcomes.hourly(self.cfg, self.conn()),
                                               name="outcome-scan", daemon=True)
            self._mail_scan.start()
        outcomes.daily(self.cfg, conn)
        questions_inbox.daily_toast(self.cfg, conn)
        from . import daily_review
        daily_review.tick(self.cfg, conn)            # the day's random review PDF (2026-12-16)

    def _poll_once(self) -> None:
        conn = self.conn()
        applied.retry_pending_pipeline_marks(conn, self.cfg)
        for step in (self._health_tick, self._release_tick, self._presence_tick, self._presence_refill_tick, self._tabs_tick, self._daily_tick, self._code_tick):
            try:
                step()
            except Exception as e:  # noqa: BLE001
                log.warning("%s failed: %s", step.__name__, e)
        if not self.chrome.is_running():
            return
        tabs = {t["id"]: t for t in self.chrome.list_tabs()}
        for row in db.applications_in_states(conn, ("ready_for_review", "needs_human")):
            app = Application.from_row(row)
            if not app.target_id or app.target_id not in tabs:
                if app.target_id and app.target_id in self._seen_tabs:
                    self._seen_tabs.discard(app.target_id)
                    self._tab_closed = True
                continue
            self._seen_tabs.add(app.target_id)
            url = tabs[app.target_id].get("url", "")
            if url != app.tab_url:
                db.update_application(conn, app.id, tab_url=url)
            if applied.url_confirms(app.ats, url):
                log.info("confirmation URL seen for app %s: %s", app.id, url)
                applied.mark_applied(conn, self.cfg, app.id, source="confirmation_url")
        # what the [SUBMIT] tabs hold now, to compare with what he submits (review_watch, 2026-11-10)
        try:
            review_watch.poll_review_tabs(conn, self.chrome, tabs)
        except Exception as e:  # noqa: BLE001
            log.debug("review snapshots failed: %s", e)
