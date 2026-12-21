"""The home page (2026-12-15): due dates read from outcome mails, the monthly stats SQL on a seeded pipeline, the
to-do order, toast throttling (one daily questions toast, an immediate one only for S/A blocks), the hourly mail
scan, and the route itself."""

from __future__ import annotations

import http.client
import json
import sqlite3
import threading
import urllib.parse
from datetime import datetime, timedelta, timezone

import pytest

from smartapply import db, home, notify, outcomes, questions_inbox as qi
from smartapply.confirm_mail import Confirmation
from smartapply.models import Answer, Question
from smartapply.web.server import AppState_, make_server

NOW = datetime(2026, 12, 15, 12, 0)          # naive = local, as datetime.now()


def _utc(d: datetime) -> str:
    return d.astimezone().astimezone(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- due dates

@pytest.mark.parametrize("text, want", [
    ("Please complete the assessment within 3 days.", datetime(2026, 12, 13, 9, 0) + timedelta(days=3)),
    ("Your invite to Visa Beginner Coding Assessment (Intern)  expires in 1\r\n days", datetime(2026, 12, 14, 9, 0)),
    ("Kindly finish it by Friday, December 18 at 5 PM ET.", datetime(2026, 12, 18, 17, 0)),
    ("The link is due by Dec 20th, 2026.", datetime(2026, 12, 20, 23, 59)),
    ("Please submit by January 5", datetime(2027, 1, 5, 23, 59)),
    ("Assessment expires on 12/19/2026", datetime(2026, 12, 19, 23, 59)),
    ("Respond within 2 business days", datetime(2026, 12, 15, 9, 0)),     # Sat Dec 13 -> Mon, Tue
])
def test_parse_due(text, want):
    received = datetime(2026, 12, 13, 9, 0).astimezone()
    due, words = outcomes.parse_due(text, received)
    assert due is not None and words
    assert due.replace(tzinfo=None) == want


def test_parse_due_ignores_non_dates_and_past_dates():
    received = datetime(2026, 12, 13, 9, 0).astimezone()
    assert outcomes.parse_due("Step 1 is done by step 2 of the process", received) == (None, None)
    assert outcomes.parse_due("Nothing to see here", received) == (None, None)
    # a date before the mail ("by Dec 1") rolls to next year only when far back; two days back is not a deadline
    due, _ = outcomes.parse_due("applications received by Dec 12", received)
    assert due is None


def test_store_saves_due_at_for_an_assessment(conn):
    m = Confirmation(key="<abc@x>", received_at=datetime(2026, 12, 13, 14, 0, tzinfo=timezone.utc),
                     from_addr="Visa <support@hackerrankforwork.com>", subject="Your Visa coding assessment",
                     body="Please complete it within 48 hours.")
    row = outcomes._store(conn, {"id": 7, "company": "Visa"}, m, "assessment", "rule")
    assert row["due_text"] == "within 48 hours"
    stored = conn.execute("SELECT due_at, due_text FROM outcomes WHERE id=?", (row["id"],)).fetchone()
    assert datetime.fromisoformat(stored["due_at"]) == m.received_at + timedelta(hours=48)
    m2 = Confirmation(key="<r@x>", received_at=m.received_at, from_addr="a", subject="Update", body="by Dec 20")
    row2 = outcomes._store(conn, {"id": 8, "company": "Visa"}, m2, "rejection", "rule")
    assert row2["due_at"] is None and row2["due_text"] is None          # only action mails get a due date


def test_backfill_reads_older_rows_once(cfg, conn):
    recv = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    conn.execute("INSERT INTO outcomes(job_id, company, kind, received_at, msg_key, subject, ts) VALUES "
                 "(1,'HPE','assessment',?,'<k1@x>','Invitation','t'), (2,'Fed','interview',?,'<k2@x>','Video interview','t')",
                 (recv, recv))
    asked = []

    def fetch(cfg_, keys):
        asked.append(sorted(keys))
        return {"<k1@x>": "Invitation\nPlease complete it within 5 days."}
    assert outcomes.backfill_due(cfg, conn, fetch=fetch) == 2
    rows = {r["msg_key"]: dict(r) for r in conn.execute("SELECT msg_key, due_at, due_text FROM outcomes")}
    assert rows["<k1@x>"]["due_text"] == "within 5 days" and rows["<k1@x>"]["due_at"]
    assert rows["<k2@x>"]["due_text"] == "" and rows["<k2@x>"]["due_at"] is None       # read, nothing found
    assert outcomes.backfill_due(cfg, conn, fetch=fetch) == 0 and len(asked) == 1


def test_gmail_link():
    assert outcomes.gmail_link("<a+b@mail.x>").endswith("rfc822msgid%3Aa%2Bb%40mail.x")
    assert outcomes.gmail_link("imapuid:12") is None


# ---------------------------------------------------------------- hourly scan

def test_scan_runs_hourly_and_summary_once_a_day(cfg, conn, monkeypatch):
    scans: list[int] = []
    t0 = datetime(2026, 12, 15, 9, 0)
    fake = lambda cfg_, conn_, days=45, **kw: scans.append(days) or []
    assert outcomes.hourly(cfg, conn, now=t0, scan_fn=fake, backfill_fn=lambda c, k: 0)
    assert not outcomes.hourly(cfg, conn, now=t0 + timedelta(minutes=40), scan_fn=fake, backfill_fn=lambda c, k: 0)
    assert outcomes.hourly(cfg, conn, now=t0 + timedelta(minutes=61), scan_fn=fake, backfill_fn=lambda c, k: 0)
    assert scans == [3, 3]
    summaries = []
    monkeypatch.setattr(notify, "summary_toast", lambda cfg_, lines: summaries.append(lines) or True)
    assert not outcomes.daily(cfg, conn, now=t0, scan_fn=fake)                  # before 8 PM
    assert outcomes.daily(cfg, conn, now=t0.replace(hour=20, minute=5), scan_fn=fake)
    assert not outcomes.daily(cfg, conn, now=t0.replace(hour=22), scan_fn=fake)
    assert scans == [3, 3, 45] and len(summaries) == 1


# ---------------------------------------------------------------- seeded pipeline + tracker

def _pjob(p: sqlite3.Connection, jid: int, company: str, *, first_seen: datetime, applied: datetime | None,
          flags: str = '["applied"]', date_posted: str = "", url: str = "https://x/job") -> None:
    p.execute("INSERT INTO jobs(id, key, url, company, title, fuzzy_key, first_seen, last_seen, state, state_updated_at, "
              "flags, date_posted) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
              (jid, f"k{jid}", url, company, "SWE Intern", "fz", _utc(first_seen), _utc(first_seen), "done",
               _utc(first_seen), flags, date_posted))
    if applied is not None:
        p.execute("INSERT INTO job_events(job_id, ts, event) VALUES(?,?,'applied')", (jid, _utc(applied)))


def _app(conn, tmp_path, job_id: int, company: str, state: str = "applied", url: str = "https://x/job") -> int:
    wd = tmp_path / f"w{job_id}"
    wd.mkdir(exist_ok=True)
    return db.insert_application(conn, job_id=job_id, company=company, title="SWE Intern", url=url, ats="greenhouse",
                                 role_folder="r", slug="s", workdir=str(wd), state=state)


def _outcome(conn, job_id: int, company: str, kind: str, at: datetime, subject: str = "", due: datetime | None = None):
    conn.execute("INSERT INTO outcomes(job_id, company, kind, received_at, msg_key, subject, ts, due_at, due_text) "
                 "VALUES(?,?,?,?,?,?,?,?,?)", (job_id, company, kind, _utc(at), f"<{job_id}{kind}{at.day}@x>",
                                               subject or f"{kind} mail", "t",
                                               due.astimezone().isoformat() if due else None, "x" if due else None))


@pytest.fixture
def seeded(cfg, conn, pipeline, tmp_path):
    p = sqlite3.connect(pipeline)
    p.execute("CREATE TABLE company_scores (company TEXT PRIMARY KEY, score INTEGER NOT NULL, tier TEXT, reason TEXT, "
              "scored_at TEXT NOT NULL, model TEXT)")
    for company, tier in (("Acme Co", "S"), ("Beta", "B"), ("Gamma", "C"), ("Delta", "A"), ("Eps", "D"), ("Zeta", "B")):
        p.execute("INSERT INTO company_scores VALUES(?,?,?,?,?,?)", (company, 50, tier, "", "t", ""))
    # this month (December): S by Smart Apply within the hour, B by Claude in Chrome after 2 days, C by hand
    _pjob(p, 201, "Acme Co", first_seen=datetime(2026, 12, 10, 9, 30), applied=datetime(2026, 12, 10, 10, 0))
    _pjob(p, 202, "Beta", first_seen=datetime(2026, 12, 9, 10, 0), applied=datetime(2026, 12, 11, 10, 0))
    _pjob(p, 203, "Gamma", first_seen=datetime(2026, 12, 12, 8, 0), applied=datetime(2026, 12, 12, 9, 30))
    # last month (November): A he submitted on our fill, D by hand
    _pjob(p, 204, "Delta", first_seen=datetime(2026, 11, 19, 8, 0), applied=datetime(2026, 11, 20, 8, 0))
    _pjob(p, 205, "Eps", first_seen=datetime(2026, 11, 20, 8, 0), applied=datetime(2026, 11, 21, 8, 0))
    # marked applied once, then unapplied: not counted
    _pjob(p, 206, "Zeta", first_seen=datetime(2026, 12, 1, 8, 0), applied=datetime(2026, 12, 2, 8, 0), flags="[]")
    # a Initech job in the self pile, posted yesterday
    _pjob(p, 207, "Initech Global Corporation", first_seen=NOW - timedelta(days=1), applied=None, flags="[]",
          url="https://initech.wd5.myworkdayjobs.com/x")
    p.commit()
    p.close()
    a201, a202, a204 = _app(conn, tmp_path, 201, "Acme Co"), _app(conn, tmp_path, 202, "Beta"), _app(conn, tmp_path, 204, "Delta")
    db.add_event(conn, a201, "auto_submitted", detail={"url": "u"})
    db.add_event(conn, a202, "auto_submit_click", detail={"lane": "chrome", "button": "Submit"})
    db.add_event(conn, a204, "ready_for_review")
    _app(conn, tmp_path, 207, "Initech Global Corporation", state="self_apply", url="https://initech.wd5.myworkdayjobs.com/x")
    _outcome(conn, 201, "Acme Co", "rejection", datetime(2026, 12, 12, 9, 0))
    _outcome(conn, 202, "Beta", "confirmation", datetime(2026, 12, 11, 11, 0))
    _outcome(conn, 204, "Delta", "assessment", datetime(2026, 12, 2, 9, 0))
    _outcome(conn, 205, "Eps", "interview", datetime(2026, 11, 25, 9, 0))
    return pipeline


def _pconn(path):
    c = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def test_monthly_stats_on_a_seeded_db(conn, seeded):
    p = _pconn(seeded)
    m = home.monthly(conn, p, now=NOW)
    t, l = m["this"], m["last"]
    assert t["applied"] == 3 and l["applied"] == 2
    assert t["by_tier"] == {"S": 1, "A": 0, "B": 1, "C": 1, "D": 0}
    assert l["by_tier"] == {"S": 0, "A": 1, "B": 0, "C": 0, "D": 1}
    assert t["by_lane"] == {"smartapply": 1, "chrome": 1, "filled": 0, "you": 1}
    assert l["by_lane"] == {"smartapply": 0, "chrome": 0, "filled": 1, "you": 1}
    # replies received in the month: December has the rejection (201) and the assessment (204); November the interview
    assert (t["heard_back"], t["rejections"], t["assessments"], t["interviews"], t["offers"]) == (2, 1, 1, 0, 0)
    assert (l["heard_back"], l["interviews"]) == (1, 1)
    # response rate of the month's applications: 1 of 3 in December, both November ones answered
    assert t["response_rate"] == 33.3 and l["response_rate"] == 100.0
    assert t["within_1h"] == 1 and t["within_1h_pct"] == 33
    assert t["median_hours_to_apply"] == 1.5          # 0.5 h, 1.5 h, 48 h
    assert (m["this_label"], m["last_label"]) == ("December", "November")


def test_month_starts_across_new_year():
    last, this, nxt = home.month_starts(datetime(2027, 1, 3, 10, 0))
    assert (last.year, last.month, this.year, this.month, nxt.month) == (2026, 12, 2027, 1, 2)


# ---------------------------------------------------------------- to-dos

def test_todo_order_soonest_first_none_last():
    now = NOW.astimezone()
    items = [home.Todo("self", "c", due=None), home.Todo("question", "b", due=now + timedelta(days=2)),
             home.Todo("assessment", "a", due=now + timedelta(hours=3)), home.Todo("tab", "z", due=now - timedelta(days=1))]
    assert [t.title for t in home.order(items)] == ["z", "a", "b", "c"]


def test_todos_from_every_source_in_due_order(cfg, conn, seeded, tmp_path):
    now = NOW.astimezone()
    _outcome(conn, 201, "Acme Co", "assessment", NOW - timedelta(days=1), "Your HackerRank invite", due=NOW + timedelta(days=2))
    _outcome(conn, 203, "Gamma", "interview", NOW - timedelta(days=2), "Interview availability")
    _outcome(conn, 202, "Beta", "assessment", NOW - timedelta(days=3), "Coding challenge")
    _outcome(conn, 202, "Beta", "assessment", NOW - timedelta(days=2), "Thanks for taking the Beta assessment")
    app202 = conn.execute("SELECT id FROM applications WHERE job_id=202").fetchone()[0]
    conn.execute("UPDATE applications SET state='needs_human' WHERE id=?", (app202,))
    q = Question("q1", "Are you a college athlete?", "select", True, ["Yes", "No"])
    qi.record_packet(None, conn, app202, [q], {"q1": Answer("q1", None, "needs_human", needs_human="his", confidence=0.0)})
    cards = qi.open_questions(conn)
    items = home.todos(cfg, conn, _pconn(seeded), cards, pipeline_url="http://127.0.0.1:8765", now=NOW)
    kinds = [t.kind for t in items]
    # question: posting found Dec 9 + 4 days = overdue; OA due in 2 days; Initech: found yesterday + 4; interview: no
    # date in the mail, about a week after it came; the Beta assessment is done ("Thanks for taking")
    assert kinds == ["question", "assessment", "referral", "interview"]
    assert items[0].overdue(now) and not items[1].estimated and items[3].estimated
    assert items[2].badge == "Initech referral" and ("packet", f"/packet/{conn.execute('SELECT id FROM applications WHERE job_id=207').fetchone()[0]}") in items[2].links
    assert any(l == "mail" and h.startswith("https://mail.google.com/") for l, h in items[1].links)
    assert ("job", "http://127.0.0.1:8765/job/201") in items[1].links


def test_health_strip_reads_boards(cfg, conn, seeded):
    p = sqlite3.connect(seeded)
    p.executescript("""CREATE TABLE watchlist (id INTEGER PRIMARY KEY, company TEXT, enabled INTEGER, last_ok_at TEXT,
        consecutive_failures INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE source_runs (id INTEGER PRIMARY KEY, ts TEXT, source TEXT, count INTEGER, ok INTEGER, error TEXT);""")
    fresh, old = _utc(NOW - timedelta(hours=1)), _utc(NOW - timedelta(days=3))
    p.executemany("INSERT INTO watchlist(company, enabled, last_ok_at, consecutive_failures) VALUES(?,?,?,?)",
                  [("a", 1, fresh, 0), ("b", 1, old, 0), ("c", 1, old, 4), ("d", 0, old, 9)])
    p.execute("INSERT INTO source_runs(ts, source, count, ok) VALUES(?,?,?,1)", (fresh, "simplify", 10))
    p.commit()
    p.close()
    h = home.health_strip(cfg, conn, _pconn(seeded), now=NOW)
    assert h["boards"] == {"watched": 3, "blocked": 1, "stale": 1}
    assert h["last_source_run"] is not None and h["paused"] is False
    assert h["trial"]["n"] == 0


# ---------------------------------------------------------------- toasts

def _blocked(conn, tmp_path, job_id: int):
    aid = _app(conn, tmp_path, job_id, f"Co{job_id}", state="needs_human")
    q = Question("q1", "Will you need housing?", "select", True, ["Yes", "No"])
    qi.record_packet(None, conn, aid, [q], {"q1": Answer("q1", None, "needs_human", needs_human="his", confidence=0.0)})
    return aid


def test_blocked_toast_only_for_s_and_a_and_once_per_12h(cfg, conn, tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "blocked_question_toast", lambda cfg_, company, title, tier, label: sent.append((company, tier)) or True)
    s_app, b_app = _blocked(conn, tmp_path, 301), _blocked(conn, tmp_path, 302)
    tiers = {s_app: "S", b_app: "B"}
    tier_of = lambda cfg_, conn_, aid: tiers[aid]
    t0 = datetime.now()
    assert qi.maybe_toast_blocked(cfg, conn, s_app, now=t0, tier_of=tier_of)
    assert not qi.maybe_toast_blocked(cfg, conn, s_app, now=t0 + timedelta(hours=2), tier_of=tier_of)
    assert not qi.maybe_toast_blocked(cfg, conn, b_app, now=t0, tier_of=tier_of)
    assert qi.maybe_toast_blocked(cfg, conn, s_app, now=t0 + timedelta(hours=13), tier_of=tier_of)
    assert sent == [("Co301", "S"), ("Co301", "S")]
    # answered: no longer blocked, no toast
    qi.answer(conn, qi.norm_key("Will you need housing?"), "No", "always")
    assert not qi.maybe_toast_blocked(cfg, conn, s_app, now=t0 + timedelta(days=2), tier_of=tier_of)


def test_record_packet_toasts_an_s_tier_block_at_once(cfg, conn, seeded, tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "blocked_question_toast", lambda cfg_, company, title, tier, label: sent.append(tier) or True)
    aid = conn.execute("SELECT id FROM applications WHERE job_id=201").fetchone()[0]     # Acme Co: S in company_scores
    conn.execute("UPDATE applications SET state='needs_human' WHERE id=?", (aid,))
    q = Question("q1", "Are you a college athlete?", "select", True, ["Yes", "No"])
    qi.record_packet(cfg, conn, aid, [q], {"q1": Answer("q1", None, "needs_human", needs_human="his", confidence=0.0)})
    assert sent == ["S"]
    qi.record_packet(cfg, conn, aid, [q], {"q1": Answer("q1", None, "needs_human", needs_human="his", confidence=0.0)})
    assert sent == ["S"]                                       # the refill that stops again does not toast twice


def test_daily_toast_waits_for_the_hour_and_quiet_hours(cfg, conn, tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "questions_toast", lambda cfg_, n, minutes=None: sent.append((n, minutes)) or True)
    day = datetime(2026, 12, 15, 7, 0)
    assert not qi.daily_toast(cfg, conn, now=day)                              # nothing open
    _blocked(conn, tmp_path, 401)
    assert not qi.daily_toast(cfg, conn, now=day)                              # before 9 AM
    monkeypatch.setattr(notify, "in_quiet_hours", lambda cfg_, now=None: True)
    assert not qi.daily_toast(cfg, conn, now=day.replace(hour=10))
    monkeypatch.setattr(notify, "in_quiet_hours", lambda cfg_, now=None: False)
    assert qi.daily_toast(cfg, conn, now=day.replace(hour=10)) and sent == [(1, 1)]
    assert not qi.daily_toast(cfg, conn, now=day.replace(hour=15))


def test_minutes_estimate():
    assert qi.minutes_estimate([]) == 0
    assert qi.minutes_estimate([{"qtype": "select"}]) == 1
    assert qi.minutes_estimate([{"qtype": "textarea"}, {"qtype": "text"}, {"qtype": "radio"}]) == 4


# ---------------------------------------------------------------- the route

class _Runner:
    def __init__(self):
        self.filled = []

    def enqueue_fill(self, app_id):
        self.filled.append(app_id)


def _req(srv, method, path, data=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20)
    body = urllib.parse.urlencode(data, doseq=True) if data is not None else None
    c.request(method, path, body=body, headers={"Content-Type": "application/x-www-form-urlencoded"} if body else {})
    r = c.getresponse()
    text = r.read().decode("utf-8")
    c.close()
    return r.status, text, r.getheader("Location")


def test_home_route_with_seeded_data(cfg, conn, seeded, tmp_path, monkeypatch):
    monkeypatch.setattr(qi, "app_tier", lambda *a: "A")   # only S/A/B refill after an answer (2026-12-16)
    aid = _blocked(conn, tmp_path, 501)
    _outcome(conn, 201, "Acme Co", "assessment", datetime.now() - timedelta(days=1), "Your HackerRank invite",
             due=datetime.now() + timedelta(days=2))
    runner = _Runner()
    srv = make_server(AppState_(cfg, profile=None, runner=runner), "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        st, html, _ = _req(srv, "GET", "/")
        assert st == 200
        for part in ('id="questions"', "Will you need housing?", 'id="todo"', "Online assessment: Acme Co",
                     "Get the referral, then apply", "Initech referral", 'id="month"', "<svg", "Applied by company tier",
                     'id="health"', 'href="http://127.0.0.1:8765"', 'name="back" value="/"'):
            assert part in html, part
        assert "—" not in html                                       # no em dashes
        assert "$" not in html.split('id="month"')[1]                      # usage in percent, never dollars
        st, body, _ = _req(srv, "GET", "/api/home")
        assert st == 200 and json.loads(body)["monthly"]["this"]["applied"] >= 0
        key = qi.norm_key("Will you need housing?")
        token = db.get_setting(conn, "csrf_token")
        st, _, loc = _req(srv, "POST", "/questions/answer", {"csrf": token, "key": key, "value": "No", "scope": "always",
                                                             "back": "/"})
        assert st == 303 and loc.startswith("/?note=") and loc.endswith("#questions") and runner.filled == [aid]
        st, _, loc = _req(srv, "POST", "/questions/answer", {"csrf": token, "key": key, "value": "No"})
        assert st == 303 and loc.startswith("/questions?note=")
        initech = conn.execute("SELECT id FROM applications WHERE job_id=207").fetchone()[0]
        assert _req(srv, "GET", f"/packet/{initech}")[0] == 404
        from smartapply import selfapply, tracker
        d = selfapply.packet_dir(cfg, tracker.load(conn, initech))
        d.mkdir(parents=True)
        (d / "APPLY.md").write_text("# Initech\n- **Apply here:** https://x\n", encoding="utf-8")
        st, html, _ = _req(srv, "GET", f"/packet/{initech}")
        assert st == 200 and "Apply here" in html
    finally:
        srv.shutdown()


def test_home_route_without_pipeline_db(cfg, conn):
    srv = make_server(AppState_(cfg, profile=None, runner=None), "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        st, html, _ = _req(srv, "GET", "/")
        assert st == 200 and "Nothing waiting on you" in html and "This month and last" in html
    finally:
        srv.shutdown()
