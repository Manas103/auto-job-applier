"""Dashboard HTTP server: the home page (questions, to-dos, monthly stats, health), queue, review list, needs-human
list, applied list, costs, doctor, and the protocol-activation targets the toasts point at (open-review)."""

from __future__ import annotations

import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from .. import db, intake, tracker
from ..config import Config
from ..log import get_logger
from ..models import Application, AppState
from ..profile import Profile
from . import views

log = get_logger("web")
STATIC_DIR = Path(__file__).resolve().parent / "static"


class AppState_:
    """Shared server state. `runner` is set by the daemon (serve) so the dashboard can start fills."""

    def __init__(self, cfg: Config, *, profile: Profile | None = None, runner: Any = None):
        self.cfg = cfg
        self.profile = profile
        self.runner = runner        # object with enqueue_fill(app_id), open_review(), apply_marked(app_id)
        self.doctor: Callable[[], list[tuple[str, bool, str]]] | None = None

    def conn(self):
        return db.thread_conn(self.cfg.db_path)


Route = tuple[str, re.Pattern, Callable]


class Handler(BaseHTTPRequestHandler):
    state: AppState_
    server_version = "SmartApply/0.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug("%s " + fmt, self.address_string(), *args)

    def _send(self, body: str | bytes, status: int = 200, ctype: str = "text/html; charset=utf-8") -> None:
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _redirect(self, location: str) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _form(self) -> dict[str, list[str]]:
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8") if n else ""
        return urllib.parse.parse_qs(raw, keep_blank_values=True)

    def _token(self) -> str:
        return db.get_setting(self.state.conn(), "csrf_token") or ""

    def _check_csrf(self, form: dict[str, list[str]]) -> bool:
        return form.get("csrf", [""])[0] == self._token()

    def _trusted_origin(self) -> bool:
        """A cross-site form POST is accepted only from the pipeline dashboard (or this dashboard): the browser's
        Origin header is the CSRF check for the one route another local dashboard is allowed to call."""
        origin = (self.headers.get("Origin") or "").rstrip("/").lower()
        if not origin:
            return False
        cfg = self.state.cfg
        allowed = {_origin_of(str(cfg.pipeline_dashboard)), f"http://{cfg.dashboard.host}:{cfg.dashboard.port}",
                   f"http://localhost:{cfg.dashboard.port}"}
        return origin in allowed

    def _counts(self) -> dict[str, Any]:
        """What the sidebar shows on every page: open questions, work in flight, and the live status pills."""
        from .. import health, questions_inbox, submit
        conn = self.state.conn()
        c = db.count_by_state(conn)
        queued = c.get("queued", 0) + c.get("prefetched", 0) + c.get("drafted", 0)
        try:
            login = health.state(self.state.cfg).get("auth")
        except Exception:  # noqa: BLE001
            login = None
        return {"questions": questions_inbox.open_count(conn), "working": queued + c.get("filling", 0),
                "filling": c.get("filling", 0), "queued": queued, "review": c.get("ready_for_review", 0),
                "applied": c.get("applied", 0), "paused": submit.paused(), "daemon": self.state.runner is not None,
                "login": login}

    def _wants_json(self) -> bool:
        return (self.headers.get("X-Requested-With") or "").lower() == "fetch"

    def _json(self, obj: Any, status: int = 200) -> None:
        import json
        self._send(json.dumps(obj), status, "application/json")

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
        for m, pattern, fn in ROUTES:
            if m != method:
                continue
            mm = pattern.fullmatch(parsed.path)
            if mm:
                try:
                    fn(self, query, *mm.groups())
                except tracker.IllegalTransition as ex:
                    self._send(views.message_page("Not allowed", str(ex)), 409)
                except Exception as ex:  # noqa: BLE001
                    log.exception("handler error for %s %s", method, parsed.path)
                    self._send(views.message_page("Error", f"{type(ex).__name__}: {ex}"), 500)
                return
        self._send(views.message_page("Not found", parsed.path), 404)

    # ---------------------------------------------------------------- pages

    def page_root(self, q) -> None:
        """The home page (2026-12-15): questions, to-dos with due dates, this month vs last, health."""
        from .. import home
        from .home_view import home_page
        data = home.gather(self.state.cfg, self.state.conn(), pipeline_url=views.PIPELINE_URL)
        self._send(home_page(data, self._token(), self._counts(), daemon=self.state.runner is not None,
                             note=q.get("note", "")))

    def get_api_home(self, q) -> None:
        from .. import home
        data = home.gather(self.state.cfg, self.state.conn(), pipeline_url=views.PIPELINE_URL)
        data["cards"] = [{k: c[k] for k in ("key", "label", "qtype")} | {"apps": len(c["apps"])} for c in data["cards"]]
        self._send(home.as_json(data), 200, "application/json")

    def page_packet(self, q, app_id: str) -> None:
        """A do-it-yourself job's APPLY.md (selfapply.write_packet), so the home page can link to it."""
        from .. import selfapply
        app = tracker.load(self.state.conn(), int(app_id))
        folder = selfapply.packet_dir(self.state.cfg, app)
        p = folder / "APPLY.md"
        if not p.exists():
            self._send(views.message_page("No packet", f"{app.company}: no packet folder at {folder}. "
                                                       f"Run smartapply self {app.job_id} to write it."), 404)
            return
        files = "".join(f"<li>{views.e(f.name)}</li>" for f in sorted(folder.iterdir()) if f.is_file())
        body = (f'<div class="card"><p>Folder: <code>{views.e(folder)}</code></p><ul>{files}</ul>'
                f'<p><a href="{views.e(app.url)}" target="_blank" rel="noopener">Open the posting</a></p></div>'
                f'<pre>{views.e(p.read_text(encoding="utf-8", errors="replace")[:60000])}</pre>')
        self._send(views.page(f"Apply yourself: {app.company}", body, counts=self._counts()))

    def page_static(self, q, name: str) -> None:
        p = STATIC_DIR / name
        if ".." in name or not p.exists():
            self._send("not found", 404, "text/plain")
            return
        ctype = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8"}.get(p.suffix,
                                                                                               "application/octet-stream")
        self._send(p.read_bytes(), 200, ctype)

    def _apps(self, states: tuple[str, ...]) -> list[Application]:
        return [Application.from_row(r) for r in db.applications_in_states(self.state.conn(), states)]

    def page_apps(self, q, tab: str | None = None) -> None:
        """Applications (2026-12-15): one page with tabs; /queue, /review, /needs-human and /done open their tab."""
        from .apps_view import TAB_ALIASES, TABS, apps_page, sort_apps
        conn = self.state.conn()
        apps = [Application.from_row(r) for r in db.all_applications(conn)]
        groups = sort_apps(conn, apps)
        tab = tab or q.get("tab") or ""
        if tab not in dict(TABS):
            tab = "yours" if groups["yours"] else "working"
        from .. import questions_inbox
        waiting = {a["id"] for c in questions_inbox.open_questions(conn) for a in c["apps"]}
        self._send(apps_page(groups, tab, self._token(), self._counts(), show_all=bool(q.get("all")),
                             daemon=self.state.runner is not None, waiting_on_card=waiting))

    def page_queue(self, q) -> None:
        self.page_apps(q, "working")

    def page_review(self, q) -> None:
        self.page_apps(q, "checking")

    def page_needs_human(self, q) -> None:
        self.page_apps(q, "yours")

    def page_done(self, q) -> None:
        self.page_apps(q, "sent")

    def page_stats(self, q) -> None:
        from .. import stats
        from .stats_view import stats_page
        self._send(stats_page(stats.gather(self.state.cfg, self.state.conn()), self._counts()))

    def get_api_feed(self, q) -> None:
        """The home page's live activity list (the inner HTML), refreshed by app.js every 30 s."""
        from datetime import datetime
        from .. import home
        from .home_view import activity_items
        self._send(activity_items(home.activity(self.state.conn()), datetime.now().astimezone()))

    def page_candidates(self, q) -> None:
        conn = self.state.conn()
        queued = {r["job_id"] for r in db.all_applications(conn)}
        try:
            with intake.open_pipeline_db(self.state.cfg) as pconn:
                rows = [dict(r) for r in intake.candidate_jobs(pconn) if int(r["id"]) not in queued]
        except FileNotFoundError as ex:
            self._send(views.message_page("Pipeline DB missing", str(ex)), 500)
            return
        self._send(views.candidates_page(rows, self._token(), self._counts()))

    def page_app(self, q, app_id: str) -> None:
        conn = self.state.conn()
        app = tracker.load(conn, int(app_id))
        files: dict[str, str] = {}
        for name in ("questions.json", "answers.json", "fill_report.json", "agent_result.json"):
            p = app.workdir / name
            if p.exists():
                files[name] = p.read_text(encoding="utf-8", errors="replace")[:20000]
        acts = [("fill", "Fill", "primary"), ("applied", "Mark applied", ""), ("skip", "Skip", "danger"), ("requeue", "Requeue", "")]
        self._send(views.app_page(app, db.events_for_app(conn, app.id), [dict(r) for r in db.fields_for_app(conn, app.id)],
                                  self._token(), self._counts(), files, acts))

    def page_costs(self, q) -> None:
        self._send(views.costs_page(db.cost_totals(self.state.conn()), self._counts()))

    def page_memory(self, q) -> None:
        rows = [dict(r) for r in db.recall_answers(self.state.conn())]
        self._send(views.memory_page(rows, self._token(), self._counts()))

    def page_doctor(self, q) -> None:
        checks = self.state.doctor() if self.state.doctor else [("doctor", False, "not wired")]
        self._send(views.doctor_page(checks, self._counts()))

    def get_open_review(self, q) -> None:
        """Toast target: restore the SmartApply Chrome window. The only place a window is ever raised."""
        if self.state.runner is not None:
            try:
                self.state.runner.open_review()
            except Exception as ex:  # noqa: BLE001
                log.warning("open_review failed: %s", ex)
        self._redirect("/review")

    def get_api_status(self, q) -> None:
        import json
        self._send(json.dumps({"counts": db.count_by_state(self.state.conn()), "daemon": self.state.runner is not None}),
                   200, "application/json")

    # ---------------------------------------------------------------- actions

    def post_queue_add(self, q) -> None:
        form = self._form()
        if not self._check_csrf(form):
            self._send(views.message_page("Forbidden", "bad csrf"), 403)
            return
        job_id = int(form.get("job_id", ["0"])[0])
        conn = self.state.conn()
        with intake.open_pipeline_db(self.state.cfg) as pconn:
            job = intake.pipeline_job(pconn, job_id)
        if job is None:
            self._send(views.message_page("Not found", f"pipeline job {job_id}"), 404)
            return
        name = self.state.profile.resume_filename if self.state.profile else "Resume.pdf"
        intake.enqueue_job(conn, self.state.cfg, job, profile_resume_name=name)
        self._redirect("/queue")

    def post_fill_from_pipeline(self, q) -> None:
        """The pipeline dashboard's "Fill application" button: queue the pipeline job here (if it is not already)
        and start its fill. Trusted by Origin, not by our CSRF token, which the pipeline cannot know."""
        form = self._form()
        if not (self._trusted_origin() or self._check_csrf(form)):
            self._send(views.message_page("Forbidden", "fill requests are accepted only from the pipeline dashboard"), 403)
            return
        try:
            job_id = int(form.get("job_id", ["0"])[0])
        except ValueError:
            job_id = 0
        conn = self.state.conn()
        row = db.application_by_job(conn, job_id)
        if row is None:
            try:
                with intake.open_pipeline_db(self.state.cfg) as pconn:
                    job = intake.pipeline_job(pconn, job_id)
            except FileNotFoundError as ex:
                self._send(views.message_page("Pipeline DB missing", str(ex)), 500)
                return
            if job is None:
                self._send(views.message_page("Not found", f"pipeline job {job_id}"), 404)
                return
            name = self.state.profile.resume_filename if self.state.profile else "Resume.pdf"
            try:
                app = intake.enqueue_job(conn, self.state.cfg, job, profile_resume_name=name)
            except (ValueError, FileNotFoundError) as ex:
                self._send(views.message_page("Cannot queue", str(ex)), 400)
                return
        else:
            app = Application.from_row(row)
        if app.state in (AppState.APPLIED, AppState.FILLING):
            self._redirect(f"/app/{app.id}")
            return
        if self.state.runner is None:
            self._send(views.message_page("Queued, daemon not running",
                                          f"{app.company} is queued here; start `python -m smartapply serve` "
                                          f"(or `python -m smartapply fill {job_id}`) to fill it."), 503)
            return
        if app.state == AppState.READY_FOR_REVIEW:
            tracker.transition(conn, app.id, AppState.DRAFTED, "refill_requested")
        elif app.state == AppState.SKIPPED:
            tracker.transition(conn, app.id, AppState.QUEUED, "requeued_from_pipeline")
        self.state.runner.enqueue_fill(app.id)
        self._redirect(f"/app/{app.id}")

    def page_trial(self, q) -> None:
        from .. import chrome_trial, cic_test, trial_review
        conn = self.state.conn()
        if cic_test._members(conn):
            # the speed test (Alex, 2026-12-15): only the PDFs he reviews, nothing else
            cells = trial_review.test_cells(conn)
            ids = [i for c in cells for i in c["ids"]]
            self._send(views.speed_test_page(cells, self._token(), trial_review.test_key(),
                                             trial_review.missed(conn, ids), self._counts()))
            return
        rows = []
        ids = [r["app"] for r in chrome_trial.rows(conn)]
        for r in chrome_trial.rows(conn):
            it = trial_review.items(conn, r["app"])
            rows.append({**r, "n_fields": len(it["fields"]), "flagged": sum(1 for f in it["fields"] if f["flags"]),
                         "graded": sum(1 for f in it["fields"] if f["alex"]),
                         "wrong": sum(1 for f in it["fields"] if any((f[g] or {}).get("grade") == "wrong"
                                                                   for g in ("alex", "claude")))})
        self._send(views.trial_index_page(rows, trial_review.missed(conn, ids),
                                          int(chrome_trial.settings(self.state.cfg)["size"]), self._counts()))

    def page_trial_pdf(self, q) -> None:
        """Every trial question and answer as one PDF to read through (written to data/reports/ too)."""
        from .. import chrome_trial, trial_review
        conn = self.state.conn()
        out = trial_review.write_pdf(conn, [r["app"] for r in chrome_trial.rows(conn)], trial_review.DEFAULT_PDF)
        data = out.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Disposition", 'inline; filename="trial_questions_and_answers.pdf"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def page_daily_review(self, q) -> None:
        from datetime import datetime as _dt
        from .. import daily_review
        conn = self.state.conn()
        today = _dt.now().strftime("%Y-%m-%d")
        self._send(views.daily_review_page(daily_review.days(conn), today, len(daily_review.sent_on(conn, today)),
                                           self._counts()))

    def page_daily_review_pdf(self, q, day: str, so_far: str | None) -> None:
        """A day's review PDF; a saved day's file is reused and opening it marks it read."""
        from .. import daily_review
        conn = self.state.conn()
        path = daily_review.pdf_path(day)
        if so_far or not path.exists():
            if not so_far and daily_review.saved(conn, day) is None:
                self._send(views.message_page("Not made yet", "That day's review is made at 9 PM."), 404)
                return
            if not daily_review.sent_on(conn, day):
                self._send(views.message_page("Nothing sent", "Nothing was sent that day yet."), 404)
                return
            path, _ = daily_review.build(self.state.cfg, conn, day, so_far=bool(so_far))
        if not so_far:
            daily_review.mark_read(conn, day)
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Disposition", f'inline; filename="{path.name}"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def page_test_pdf(self, q, group: str, letter: str) -> None:
        from .. import trial_review
        try:
            out = trial_review.cell_pdf(self.state.conn(), group, letter)
        except KeyError:
            self._send(views.message_page("Not found", "no such test PDF"), 404)
            return
        data = out.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Disposition", f'inline; filename="speed_test_{group}_{letter}.pdf"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def post_test_reviewed(self, q, group: str, letter: str) -> None:
        form = self._form()
        if not self._check_csrf(form):
            self._send(views.message_page("Forbidden", "bad csrf"), 403)
            return
        from .. import trial_review
        trial_review.mark_reviewed(group, letter)
        self._redirect("/trial")

    def page_trial_app(self, q, app_id: str) -> None:
        from .. import trial_review
        try:
            it = trial_review.items(self.state.conn(), int(app_id))
        except (TypeError, KeyError):
            self._send(views.message_page("Not found", "no such application"), 404)
            return
        self._send(views.trial_app_page(it, self._token(), self._counts(), saved=bool(q.get("saved"))))

    def post_trial_grade(self, q, app_id: str) -> None:
        form = self._form()
        if not self._check_csrf(form):
            self._send(views.message_page("Forbidden", "bad csrf"), 403)
            return
        from .. import trial_review
        conn = self.state.conn()
        get = lambda k: form.get(k, [""])[0]  # noqa: E731
        for name in form:
            if not name.startswith("k_"):
                continue
            i = name[2:]
            g, note = get(f"g_{i}"), get(f"n_{i}").strip()
            if not g and not note:
                continue
            trial_review.save_grade(conn, int(app_id), get(name), get(f"l_{i}"), get(f"v_{i}"),
                                    g or "unsure", note, "alex")
        self._redirect(f"/trial/{int(app_id)}?saved=1")

    def page_control(self, q) -> None:
        from .. import presence, submit
        conn = self.state.conn()
        s = submit.settings(self.state.cfg)
        st = {"paused": submit.paused(), "mode": presence.mode(conn), "idle": presence.idle_seconds(),
              "idle_away": float(presence.settings(self.state.cfg)["idle_away_s"]),
              "ats": ", ".join(s["enabled_ats"]) or "off", "submit_mode": s.get("mode"), "cap": s["max_per_day"],
              "today": submit._today_count(conn),
              "waiting": [f"{tracker.load(conn, w.app_id).company} ({w.kind})" for w in presence.waiting(conn)]}
        self._send(views.control_page(st, self._token(), self._counts()))

    def post_control(self, q, action: str) -> None:
        form = self._form()
        if not self._check_csrf(form):
            self._send(views.message_page("Forbidden", "bad csrf"), 403)
            return
        from .. import presence, submit
        if action == "pause":
            submit.PAUSE_FILE.write_text("paused from the dashboard\n", encoding="utf-8")
        elif action == "resume":
            submit.PAUSE_FILE.unlink(missing_ok=True)
        elif action in ("here", "away"):
            presence.set_mode(self.state.conn(), action)
        self._redirect("/control")

    def page_questions(self, q) -> None:
        import sqlite3
        from datetime import datetime
        from .. import home, intake, questions_inbox
        cards = questions_inbox.open_questions(self.state.conn())
        now = datetime.now().astimezone()
        try:
            with intake.open_pipeline_db(self.state.cfg) as pconn:
                home.annotate_cards(cards, pconn, now)
        except (FileNotFoundError, sqlite3.Error):
            home.annotate_cards(cards, None, now)
        self._send(views.questions_page(cards, self._token(), self._counts(), daemon=self.state.runner is not None,
                                        note=q.get("note", ""), minutes=questions_inbox.minutes_estimate(cards),
                                        now=now))

    def _refill(self, app_ids: list[int]) -> int:
        """Refill the applications that waited on an answered question (as the Refill button does)."""
        conn = self.state.conn()
        n = 0
        for aid in app_ids:
            try:
                app = tracker.load(conn, aid)
            except Exception:  # noqa: BLE001
                continue
            if app.state not in (AppState.NEEDS_HUMAN, AppState.FAILED, AppState.READY_FOR_REVIEW, AppState.QUEUED,
                                 AppState.PREFETCHED, AppState.DRAFTED) or self.state.runner is None:
                continue
            from .. import questions_inbox
            retry, tier = questions_inbox.worth_retrying(self.state.cfg, conn, aid)
            if not retry:
                questions_inbox.close_unretried(conn, aid, tier)
                continue
            if app.state == AppState.READY_FOR_REVIEW:
                tracker.transition(conn, aid, AppState.DRAFTED, "refill_requested", detail={"why": "question answered"})
            db.add_event(conn, aid, "question_answered_refill")
            self.state.runner.enqueue_fill(aid)
            n += 1
        return n

    def post_questions(self, q, action: str) -> None:
        form = self._form()
        if not self._check_csrf(form):
            if self._wants_json():
                self._json({"ok": False, "note": "The page is out of date: reload it and try again."}, 403)
            else:
                self._send(views.message_page("Forbidden", "bad csrf"), 403)
            return
        from .. import questions_inbox
        conn = self.state.conn()
        key = form.get("key", [""])[0]
        if action == "answer":
            vals = [v.strip() for v in form.get("value", []) if v.strip()]
            row = conn.execute("SELECT qtype FROM inbox_questions WHERE key=?", (key,)).fetchone()
            multi = row is not None and row["qtype"] == "multiselect"
            # "None of these / leave blank", or a checkbox list saved with nothing ticked (Alex, 2026-12-15:
            # AstraZeneca's adjustments list, none of which he needs): the box stays empty on every form
            if form.get("blank", [""])[0] == "1" or (not vals and multi):
                vals, value = [], questions_inbox.LEAVE_BLANK
            elif not vals:
                self._back_to_questions(form, "No answer given. Use \"None of these / leave blank\" to leave it empty.")
                return
            else:
                value = vals if multi else vals[0]
            # a note to Claude ("I have a green card, this does not apply", "you choose", "just do August 16th")
            # becomes the value the box takes (question_notes.py, Alex 2026-12-16)
            heard = ""
            from .. import question_notes
            if not multi and value != questions_inbox.LEAVE_BLANK \
                    and question_notes.looks_like_note(value, row["qtype"] if row else None):
                got = question_notes.interpret(self.state.cfg, conn, key, value)
                if got is None:
                    self._back_to_questions(form, "No answer saved: I could not read that note just now. "
                                                  "Try again, or type the exact value.")
                    return
                if got["action"] == "unclear":
                    self._back_to_questions(form, "No answer saved: " + (got.get("explain") or "unclear note"))
                    return
                heard = f" (from your note: {got.get('explain', '')[:160]})"
                value = questions_inbox.LEAVE_BLANK if got["action"] == "leave_blank" else got["value"]
            scope = form.get("scope", ["always"])[0]
            apps = questions_inbox.answer(conn, key, value, "job" if scope == "job" else "always")
            n = self._refill(apps)
            shown = "left blank" if value == questions_inbox.LEAVE_BLANK else (
                "; ".join(map(str, value)) if isinstance(value, list) else str(value))
            note = (f"Saved \"{shown[:80]}\"" + (" for every job that asks" if scope != "job" else " for these jobs")
                    + heard + (f". {n} job{'s' if n != 1 else ''} refilling." if self.state.runner else "."))
        else:
            apps = questions_inbox.skip_jobs(conn, key)
            for aid in apps:
                try:
                    tracker.transition(conn, aid, AppState.SKIPPED, "skipped_by_human", detail={"why": "question skipped"})
                except Exception:  # noqa: BLE001
                    pass
            note = f"Skipped {len(apps)} job(s)."
        self._back_to_questions(form, note)

    def _back_to_questions(self, form: dict[str, list[str]], note: str) -> None:
        """Back to the page the answer came from: the home page's Questions section, or /questions (or, for the
        in-place save of app.js, a JSON {ok, note}; "No answer given" is the one not-ok note)."""
        if self._wants_json():
            self._json({"ok": not note.startswith(("No answer", "Not saved")), "note": note})
            return
        if form.get("back", [""])[0] == "/":
            self._redirect("/?note=" + urllib.parse.quote(note) + "#questions")
        else:
            self._redirect("/questions?note=" + urllib.parse.quote(note))

    def post_memory_forget(self, q, memory_id: str) -> None:
        form = self._form()
        if not self._check_csrf(form):
            self._send(views.message_page("Forbidden", "bad csrf"), 403)
            return
        db.forget_answer(self.state.conn(), int(memory_id))
        self._redirect("/memory")

    def post_app_action(self, q, app_id: str, action: str) -> None:
        form = self._form()
        if not self._check_csrf(form):
            self._send(views.message_page("Forbidden", "bad csrf"), 403)
            return
        conn = self.state.conn()
        aid = int(app_id)
        app = tracker.load(conn, aid)
        if action == "skip":
            tracker.transition(conn, aid, AppState.SKIPPED, "skipped_by_human")
        elif action == "requeue":
            tracker.transition(conn, aid, AppState.QUEUED, "requeued_by_human")
        elif action == "applied":
            if self.state.runner is not None:
                self.state.runner.mark_applied(aid, source="human")
            else:
                tracker.transition(conn, aid, AppState.APPLIED, "applied_by_human")
        elif action in ("fill", "refill"):
            if self.state.runner is None:
                self._send(views.message_page("Daemon not running", "Start `python -m smartapply serve` to fill."), 503)
                return
            if app.state == AppState.READY_FOR_REVIEW:
                tracker.transition(conn, aid, AppState.DRAFTED, "refill_requested")
            self.state.runner.enqueue_fill(aid)
        else:
            self._send(views.message_page("Unknown action", action), 404)
            return
        self._redirect(self.headers.get("Referer") or "/queue")


ROUTES: list[Route] = [
    ("GET", re.compile(r"/"), Handler.page_root),
    ("GET", re.compile(r"/static/([\w.-]+)"), Handler.page_static),
    ("GET", re.compile(r"/control"), Handler.page_control),
    ("GET", re.compile(r"/trial"), Handler.page_trial),
    ("GET", re.compile(r"/trial/pdf"), Handler.page_trial_pdf),
    ("GET", re.compile(r"/daily-review"), Handler.page_daily_review),
    ("GET", re.compile(r"/daily-review/(\d{4}-\d{2}-\d{2})(-so-far)?\.pdf"), Handler.page_daily_review_pdf),
    ("GET", re.compile(r"/trial/test/([a-z_]+)/([XYZ])\.pdf"), Handler.page_test_pdf),
    ("POST", re.compile(r"/trial/test/([a-z_]+)/([XYZ])/reviewed"), Handler.post_test_reviewed),
    ("GET", re.compile(r"/trial/(\d+)"), Handler.page_trial_app),
    ("POST", re.compile(r"/trial/(\d+)/grade"), Handler.post_trial_grade),
    ("POST", re.compile(r"/control/(pause|resume|here|away)"), Handler.post_control),
    ("GET", re.compile(r"/queue"), Handler.page_queue),
    ("GET", re.compile(r"/candidates"), Handler.page_candidates),
    ("GET", re.compile(r"/review"), Handler.page_review),
    ("GET", re.compile(r"/needs-human"), Handler.page_needs_human),
    ("GET", re.compile(r"/questions"), Handler.page_questions),
    ("POST", re.compile(r"/questions/(answer|skip)"), Handler.post_questions),
    ("GET", re.compile(r"/done"), Handler.page_done),
    ("GET", re.compile(r"/apps"), Handler.page_apps),
    ("GET", re.compile(r"/stats"), Handler.page_stats),
    ("GET", re.compile(r"/api/feed"), Handler.get_api_feed),
    ("GET", re.compile(r"/app/(\d+)"), Handler.page_app),
    ("GET", re.compile(r"/costs"), Handler.page_costs),
    ("GET", re.compile(r"/memory"), Handler.page_memory),
    ("POST", re.compile(r"/memory/(\d+)/forget"), Handler.post_memory_forget),
    ("POST", re.compile(r"/fill"), Handler.post_fill_from_pipeline),
    ("GET", re.compile(r"/doctor"), Handler.page_doctor),
    ("GET", re.compile(r"/open-review"), Handler.get_open_review),
    ("GET", re.compile(r"/api/status"), Handler.get_api_status),
    ("GET", re.compile(r"/api/home"), Handler.get_api_home),
    ("GET", re.compile(r"/packet/(\d+)"), Handler.page_packet),
    ("POST", re.compile(r"/queue/add"), Handler.post_queue_add),
    ("POST", re.compile(r"/app/(\d+)/(skip|requeue|applied|fill|refill)"), Handler.post_app_action),
]


def _origin_of(url: str) -> str:
    u = urllib.parse.urlsplit(url)
    return f"{u.scheme}://{u.netloc}".lower()


def make_server(state: AppState_, host: str, port: int) -> ThreadingHTTPServer:
    views.PIPELINE_URL = str(state.cfg.get("pipeline_dashboard") or views.PIPELINE_URL).rstrip("/")
    bound = type("BoundHandler", (Handler,), {"state": state})
    srv = ThreadingHTTPServer((host, port), bound)
    srv.daemon_threads = True
    return srv


def serve_in_thread(state: AppState_, host: str, port: int) -> ThreadingHTTPServer:
    srv = make_server(state, host, port)
    t = threading.Thread(target=srv.serve_forever, name="dashboard", daemon=True)
    t.start()
    log.info("dashboard on http://%s:%s", host, port)
    return srv
