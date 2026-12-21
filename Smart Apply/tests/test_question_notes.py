"""Notes to Claude saved as answers (Alex, 2026-12-16: "most of the time I'm talking to you and not actually filling
out the answer") and visa-process questions answered from his permanent residence ("are you not able to infer ...
'Are you a beneficiary of an approved I-140 petition,' based on my profile?")."""

from __future__ import annotations

import http.client
import json
import urllib.parse

import pytest

from smartapply import db, question_notes as qn, questions_inbox as qi
from smartapply.answers import deterministic_answers
from smartapply.models import Answer, Question

from test_dashboard_redesign import _blocked, _server  # noqa: F401
from test_home import _app, _Runner  # noqa: F401


@pytest.fixture
def profile():
    from smartapply.config import load_config
    from smartapply.profile import load_profile
    return load_profile(load_config().profile_path)


@pytest.mark.parametrize("value,qtype,note", [
    ("I have a green card. This question does not apply to me.", "date", True),
    ("You choose this number as the best that you think for these types of questions.", "number", True),
    ("Just do August 16th.", "textarea", True),
    ("08/16/2027", "date", False),
    ("20", "number", False),
    ("Computing Club, SU Open Source Club", "textarea", False),
    ("No leadership role.", "textarea", False),
    ("Yes", "text", False),
    ("Day", "select", False),
])
def test_looks_like_note(value, qtype, note):
    assert qn.looks_like_note(value, qtype) is note


def _ask(profile, label, typ="select", opts=("Yes", "No"), req=True, title="Software Engineer Intern"):
    q = Question("x", label, typ, req, list(opts))
    return deterministic_answers([q], profile, {}, {"title": title, "company": "X"}).get("x")


def test_visa_process_questions_from_permanent_residence(profile):
    profile.work_auth.status = "U.S. permanent resident (green card)"
    profile.work_auth.sponsorship_required = False
    assert _ask(profile, "Are you the beneficiary of an approved I-140 petition?").value == "No"
    assert _ask(profile, "Are you currently employed by the H-1B petitioner?").value == "No"
    assert _ask(profile, "Do you expect to use Curricular Practical Training (CPT) or Optional Practical Training "
                         "(OPT) for this role?").value == "No"
    months = ["0 - 6 months", "7 - 11 months", "12 - 18 months", "19 - 23 months", "24+ months"]
    assert _ask(profile, "How many months of work authorization time do you have remaining? If you hold H1B status, "
                         "list the months remaining", opts=months).value == "24+ months"
    assert _ask(profile, "What is your current visa status?",
                opts=["U.S. Citizen", "Permanent Resident", "F-1 OPT"]).value == "Permanent Resident"
    # an OPT end date stays empty: skipped when optional, ours (never his card) when required
    opt = "What is the maximum end date on your authorized period for optional practical training?"
    assert _ask(profile, opt, typ="date", opts=(), req=False).source == "skip"
    held = _ask(profile, opt, typ="date", opts=())
    assert held.value is None and not qi.is_his(held.needs_human)
    # never a citizenship claim, and plain authorized / sponsorship questions keep their own rules
    assert _ask(profile, "Which work authorization do you hold?", opts=["U.S. Citizen", "F-1 OPT", "H-1B"]).value is None
    assert _ask(profile, "Are you legally authorized to work in the United States (citizen, green card, OPT)?").value == "Yes"
    assert _ask(profile, "Will you require sponsorship for employment visa status (e.g., H-1B)?").value == "No"


def test_hours_per_week_by_term(profile):
    assert _ask(profile, "How many hours per week can you work?", typ="number", opts=(),
                title="Spring Semester Undergraduate Intern").value == "20"
    assert _ask(profile, "How many hours per week can you work?", typ="number", opts=(),
                title="Software Engineer Intern, Summer 2027").value == "40"


def test_note_is_turned_into_the_form_value(cfg, conn, tmp_path, monkeypatch):
    aid = _blocked(conn, tmp_path, 501, label="When do you need your internship to end?")
    conn.execute("UPDATE inbox_questions SET qtype='textarea', options='[]'")
    seen = []
    def fake(cfg_, conn_, key, note):
        seen.append(note)
        return {"action": "answer", "value": "08/16/2027", "explain": "August 16th, next one is 2027."}
    monkeypatch.setattr(qn, "interpret", fake)
    runner = _Runner()
    srv = _server(cfg, runner)
    try:
        tok = db.get_setting(conn, "csrf_token")
        key = qi.norm_key("When do you need your internship to end?")
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20)
        c.request("POST", "/questions/answer", body=urllib.parse.urlencode({"csrf": tok, "key": key,
                                                                            "value": "Just do August 16th."}),
                  headers={"Content-Type": "application/x-www-form-urlencoded", "X-Requested-With": "fetch"})
        res = json.loads(c.getresponse().read())
        assert res["ok"] and '"08/16/2027"' in res["note"] and "from your note" in res["note"]
        assert seen == ["Just do August 16th."] and runner.filled == [aid]
        assert json.loads(conn.execute("SELECT answer FROM inbox_questions WHERE key=?", (key,)).fetchone()[0]) == "08/16/2027"
        c.close()
    finally:
        srv.shutdown()


def test_unclear_note_is_not_saved(cfg, conn, tmp_path, monkeypatch):
    _blocked(conn, tmp_path, 502, label="Date you could start")
    conn.execute("UPDATE inbox_questions SET qtype='date', options='[]'")
    monkeypatch.setattr(qn, "interpret", lambda *a: {"action": "unclear", "value": "", "explain": "No date given."})
    srv = _server(cfg, _Runner())
    try:
        tok = db.get_setting(conn, "csrf_token")
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20)
        c.request("POST", "/questions/answer",
                  body=urllib.parse.urlencode({"csrf": tok, "key": qi.norm_key("Date you could start"),
                                               "value": "whenever works for you"}),
                  headers={"Content-Type": "application/x-www-form-urlencoded", "X-Requested-With": "fetch"})
        res = json.loads(c.getresponse().read())
        assert res["ok"] is False and "No date given" in res["note"]
        assert conn.execute("SELECT answer FROM inbox_questions").fetchone()[0] is None
        c.close()
    finally:
        srv.shutdown()


def test_only_s_a_b_jobs_are_retried_after_an_answer(cfg, conn, tmp_path, monkeypatch):
    """Alex, 2026-12-16: a C/D job whose question he answered is closed, not refilled; S/A/B ones refill."""
    good = _blocked(conn, tmp_path, 601, company="Good")
    low = _blocked(conn, tmp_path, 602, company="Low")
    tiers = {good: "A", low: "C"}
    monkeypatch.setattr(qi, "app_tier", lambda cfg_, conn_, aid: tiers.get(aid))
    runner = _Runner()
    srv = _server(cfg, runner)
    try:
        tok = db.get_setting(conn, "csrf_token")
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20)
        c.request("POST", "/questions/answer",
                  body=urllib.parse.urlencode({"csrf": tok, "key": qi.norm_key("Will you need housing?"), "value": "No"}),
                  headers={"Content-Type": "application/x-www-form-urlencoded", "X-Requested-With": "fetch"})
        res = json.loads(c.getresponse().read())
        assert res["ok"] and runner.filled == [good]
        assert conn.execute("SELECT state FROM applications WHERE id=?", (low,)).fetchone()[0] == "skipped"
        c.close()
    finally:
        srv.shutdown()


def test_closed_eightfold_posting_is_caught_before_a_session(monkeypatch):
    """NVIDIA 2026-12-16: short links to closed Eightfold postings; the position API answers 404 for them."""
    import io
    import urllib.request
    from smartapply.chrome_lane import posting_closed

    class R(io.BytesIO):
        def __init__(self, url, body=b"<html></html>"):
            super().__init__(body)
            self._url = url
        def geturl(self):
            return self._url
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def fake(req, timeout=0):
        u = req.full_url
        if "go.example" in u:
            return R("https://jobs.nvidia.com/careers/job/893398824101")
        if "position_details" in u:
            open_ = "893398919649" in u
            return R(u, json.dumps({"status": 200 if open_ else 404,
                                    "error": {"message": "" if open_ else "Position not found"}}).encode())
        return R(u)
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert "not found" in posting_closed("https://go.example/1Im")
    assert posting_closed("https://jobs.nvidia.com/careers/job/893398919649") is None
    assert posting_closed("https://boards.greenhouse.io/x/jobs/1") is None
