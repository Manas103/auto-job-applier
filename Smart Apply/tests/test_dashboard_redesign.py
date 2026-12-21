"""The dashboard redesign (2026-12-15): question order and answer-by dates, the in-place answer save (JSON), the
Applications tabs by whose move it is, the Stats page and its numbers, the activity feed, charts, and the old list
URLs still answering."""

from __future__ import annotations

import json
import threading
from datetime import date, datetime, timedelta, timezone

import pytest

from smartapply import db, home, stats, questions_inbox as qi
from smartapply.models import Answer, Question
from smartapply.web import charts, views
from smartapply.web.server import AppState_, make_server

from test_home import _app, _req, _Runner, seeded  # noqa: F401  (fixtures and helpers)


def _blocked(conn, tmp_path, job_id: int, label: str = "Will you need housing?", company: str | None = None) -> int:
    aid = _app(conn, tmp_path, job_id, company or f"Co{job_id}", state="needs_human")
    conn.execute("UPDATE applications SET reason='unanswered_required' WHERE id=?", (aid,))
    q = Question("q1", label, "select", True, ["Yes", "No"])
    qi.record_packet(None, conn, aid, [q], {"q1": Answer("q1", None, "needs_human", needs_human="his", confidence=0.0)})
    return aid


def _server(cfg, runner=None):
    srv = make_server(AppState_(cfg, profile=None, runner=runner), "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_cards_ordered_by_answer_by_date_then_late_ones(conn, tmp_path):
    now = datetime(2026, 12, 15, 12, 0).astimezone()
    cards = [{"key": "late", "apps": [{"id": 1, "job_id": 1, "company": "A", "title": "T"}]},
             {"key": "soon", "apps": [{"id": 2, "job_id": 2, "company": "B", "title": "T"}]},
             {"key": "later", "apps": [{"id": 3, "job_id": 3, "company": "C", "title": "T"}]},
             {"key": "nodate", "apps": [{"id": 4, "job_id": 4, "company": "D", "title": "T"}]}]
    posted = {1: now - timedelta(days=9), 2: now - timedelta(days=3), 3: now - timedelta(days=1)}
    orig = home._job_info
    home._job_info = lambda p, ids: {i: {"posted_at": posted[i]} for i in ids if i in posted}
    try:
        home.annotate_cards(cards, None, now)
    finally:
        home._job_info = orig
    assert [c["key"] for c in cards] == ["soon", "later", "nodate", "late"]
    assert cards[0]["due"] == posted[2] + timedelta(days=4)
    shown = [dict(c, label=c["key"], qtype="text", options=[], why="w") for c in cards]
    html = "".join(views.question_cards(shown, "tok", now=now))
    assert "answer by tomorrow" in html and "Older postings, past the 4-day window" in html
    assert html.index("Older postings") > html.index('id="q-2"')


def test_question_card_markup(conn, tmp_path):
    _blocked(conn, tmp_path, 301)
    html = "".join(views.question_cards(qi.open_questions(conn), "tok", back="/"))
    for part in ('class="qform"', 'class="opt"', "<kbd>1</kbd>", 'value="always" checked', "Only this job",
                 'action="/questions/skip"', "Yes, skip 1 job", 'name="back" value="/"', " open>"):
        assert part in html, part
    assert html.count("<form") == 2 and "—" not in html


def test_answer_saved_in_place_returns_json(cfg, conn, tmp_path):
    aid = _blocked(conn, tmp_path, 302)
    runner = _Runner()
    srv = _server(cfg, runner)
    try:
        tok = db.get_setting(conn, "csrf_token")
        key = qi.norm_key("Will you need housing?")
        import http.client
        import urllib.parse
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20)
        c.request("POST", "/questions/answer", body=urllib.parse.urlencode({"csrf": tok, "key": key, "value": "No"}),
                  headers={"Content-Type": "application/x-www-form-urlencoded", "X-Requested-With": "fetch"})
        r = c.getresponse()
        res = json.loads(r.read())
        assert r.status == 200 and res["ok"] and '"No"' in res["note"] and "1 job refilling" in res["note"]
        assert runner.filled == [aid]
        c.request("POST", "/questions/answer", body=urllib.parse.urlencode({"csrf": "bad", "key": key, "value": "No"}),
                  headers={"Content-Type": "application/x-www-form-urlencoded", "X-Requested-With": "fetch"})
        r = c.getresponse()
        assert r.status == 403 and json.loads(r.read())["ok"] is False
        c.close()
    finally:
        srv.shutdown()


def test_applications_tabs_by_whose_move_it_is(cfg, conn, tmp_path):
    from smartapply.web.apps_view import sort_apps
    from smartapply.models import Application
    mine = _app(conn, tmp_path, 401, "Cap", state="needs_human")
    conn.execute("UPDATE applications SET reason='captcha' WHERE id=?", (mine,))
    ours = _app(conn, tmp_path, 402, "Rate", state="failed")
    conn.execute("UPDATE applications SET reason='crash: HttpError: HTTP 429 (https://x.wd5.myworkdayjobs.com/a)' "
                 "WHERE id=?", (ours,))
    gone = _app(conn, tmp_path, 403, "Gone", state="failed")
    conn.execute("UPDATE applications SET reason='crash: PostingGone: /wday/x not found' WHERE id=?", (gone,))
    sent = _app(conn, tmp_path, 404, "Sent", state="applied")
    q = _app(conn, tmp_path, 405, "Queued", state="queued")
    groups = sort_apps(conn, [Application.from_row(r) for r in db.all_applications(conn)])
    ids = {k: [a.id for a, _ in v] for k, v in groups.items()}
    assert ids["yours"] == [mine] and ids["stuck"] == [ours] and gone in ids["closed"]
    assert ids["sent"] == [sent] and ids["working"] == [q]
    assert dict((a.id, w) for a, w in groups["stuck"])[ours] == "site rate limit, retries by itself"
    srv = _server(cfg)
    try:
        for path, tab in (("/apps", "yours"), ("/queue", "working"), ("/review", "checking"),
                          ("/needs-human", "yours"), ("/done", "sent"), ("/apps?tab=stuck", "stuck")):
            st, html, _ = _req(srv, "GET", path)
            assert st == 200 and f'href="/apps?tab={tab}" class="active"' in html, path
    finally:
        srv.shutdown()


def test_friendly_reasons():
    f = home.friendly_reason
    assert f("failed", "crash: HttpError: HTTP 429 (https://a)") == "site rate limit, retries by itself"
    assert f("failed", "crash: PostingGone: /x") == "posting closed"
    assert f("needs_human", "unanswered_required") == "a required question had no answer"
    assert f("needs_human", "captcha") == "solve the CAPTCHA"
    assert "https" not in f("failed", "crash: ValueError: bad thing (https://x/y)")


def test_stats_numbers_and_page(cfg, conn, seeded, tmp_path):
    jobs = [{"applied_at": datetime(2026, 12, 14, 10).astimezone(), "lane": "smartapply"},
            {"applied_at": datetime(2026, 12, 14, 11).astimezone(), "lane": "chrome"},
            {"applied_at": datetime(2026, 12, 15, 9).astimezone(), "lane": "filled"},
            {"applied_at": datetime(2026, 10, 1, 9).astimezone(), "lane": "you"}]
    days = stats.sent_per_day(jobs, datetime(2026, 12, 15, 12).astimezone(), days=3)
    assert [d["day"] for d in days] == [date(2026, 12, 13), date(2026, 12, 14), date(2026, 12, 15)]
    assert (days[1]["smartapply"], days[1]["chrome"], days[2]["you"]) == (1, 1, 1)
    a = _app(conn, tmp_path, 501, "Rel", state="applied", url="https://x.wd5.myworkdayjobs.com/j")
    conn.execute("UPDATE applications SET ats='workday' WHERE id=?", (a,))
    db.add_event(conn, a, "release_queued", detail={"lane": "smartapply"})
    db.add_event(conn, a, "ready_for_review")
    db.add_event(conn, a, "applied", detail={"source": "auto_submit"})
    b = _app(conn, tmp_path, 502, "Rel2", state="needs_human")
    conn.execute("UPDATE applications SET reason='captcha', ats='icims' WHERE id=?", (b,))
    db.add_event(conn, b, "release_queued", detail={"lane": "chrome"})
    f = stats.funnel(conn, datetime.now().astimezone() - timedelta(days=1))
    assert [n for _, n, _ in f][:3] == [2, 1, 1]
    sites = {r["key"]: r for r in stats.by_site(conn)}
    assert sites["workday"]["sent"] == 1 and sites["workday"]["sent_pct"] == 100 and sites["other"]["his"] == 1
    srv = _server(cfg)
    try:
        st, html, _ = _req(srv, "GET", "/stats")
        assert st == 200
        for part in ("Claude usage", "Applications sent per day", "how far applications get",
                     "How each site type is doing", "data-tip=", "<svg"):
            assert part in html, part
        assert "$" not in html and "—" not in html
        st, html, _ = _req(srv, "GET", "/costs")
        assert st == 200 and "$" not in html and "Usage by run" in html
        st, feed, _ = _req(srv, "GET", "/api/feed")
        assert st == 200 and "Sent" in feed and "Rel" in feed
        st, js, _ = _req(srv, "GET", "/static/app.js")
        assert st == 200 and "X-Requested-With" in js
    finally:
        srv.shutdown()


def test_columns_chart_marks_and_reference_line():
    pts = [{"day": date(2026, 12, d), "a": d % 3, "b": 1} for d in range(1, 8)]
    svg = charts.columns("T", pts, [("a", "A", "c1"), ("b", "B", "c2")], ref=(2.5, "cap"), label_every=1)
    assert svg.count('class="col"') == 7 and 'class="ref"' in svg and "Total: " in svg and "<details" in svg
    assert 'class="legend"' in svg            # two series: a legend
    one = charts.columns("T", pts, [("a", "A", "this")])
    assert 'class="legend"' not in one        # one series: none
    assert charts.nice_max(37) == (60, 20) and charts.nice_max(0)[0] == 1.0


def test_sidebar_counts_and_status(cfg, conn, tmp_path):
    _blocked(conn, tmp_path, 601)
    srv = _server(cfg)
    try:
        st, html, _ = _req(srv, "GET", "/memory")
        assert st == 200 and '<span class="count hot">1</span>' in html and "Daemon off" in html
    finally:
        srv.shutdown()
