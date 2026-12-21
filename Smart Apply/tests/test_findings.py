"""findings.py: check findings traced to their cause and grouped into repeat mistakes (2026-12-16)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from smartapply import db, findings


@pytest.fixture()
def conn(tmp_path):
    c = db.connect(tmp_path / "t.sqlite3")
    c.row_factory = __import__("sqlite3").Row
    return c


def _app(conn, tmp_path: Path, n: int, *, company: str, ats: str, lane: str = "smartapply",
         questions: list[dict] | None = None, answers: list[dict] | None = None) -> int:
    wd = tmp_path / f"w{n}"
    wd.mkdir()
    (wd / "questions.json").write_text(json.dumps(questions or []), encoding="utf-8")
    (wd / "answers.json").write_text(json.dumps({"answers": answers or []}), encoding="utf-8")
    aid = db.insert_application(conn, job_id=n, company=company, title="Intern", url="https://x", ats=ats,
                                role_folder="r", slug=f"s{n}", workdir=str(wd), state="needs_human")
    db.add_event(conn, aid, "release_queued", detail={"lane": lane})
    return aid


RACE_Q = [{"id": "q1", "label": "Voluntary Self-Identification: Please identify your race if not Hispanic / Latino",
           "type": "select", "required": False, "options": ["Asian", "Decline to Self Identify"]}]
RACE_A = [{"question_id": "q1", "value": "Decline to Self Identify", "source": "profile", "confidence": 1.0}]
RACE_P = {"field": "Voluntary Self-Identification: Please identify your race if not Hispanic / Latino",
          "value": "Decline to Self Identify", "severity": "wrong", "problem": "South Asian maps to Asian"}


def test_topics_follow_the_label_first():
    assert findings.topic_of(RACE_P["field"]) == "race"           # not the Hispanic question
    assert findings.topic_of("Are you Hispanic / Latino?") == "hispanic"
    assert findings.topic_of("How Did You Hear About Us?") == "how_heard"
    assert findings.topic_of("* Sub Source Type") == "how_heard"
    assert findings.topic_of("Email Address: *") == "email"
    assert findings.topic_of("Domestic Travel Frequency") == "travel"
    assert findings.topic_of("Skills") == "skills"
    assert findings.topic_of("page") == "page_error"
    assert findings.topic_of("Answer", "the salary is above the posted range") == "salary"


def test_same_cause_on_two_applications_is_one_repeat_and_the_fix_pass_outcome_counts(conn, tmp_path):
    a = _app(conn, tmp_path, 1, company="iCapital", ats="greenhouse", questions=RACE_Q, answers=RACE_A)
    b = _app(conn, tmp_path, 2, company="iCapital", ats="greenhouse", questions=RACE_Q, answers=RACE_A)
    c = _app(conn, tmp_path, 3, company="Crocs", ats="oracle_hcm", lane="chrome")
    for aid in (a, b):
        db.add_event(conn, aid, "precheck_model", detail={"status": "problems", "problems": [RACE_P]})
    db.add_event(conn, a, "precheck_fix_done", detail={"status": "ready_for_review"})
    db.add_event(conn, a, "precheck_model", detail={"status": "clean", "problems": []})
    db.add_event(conn, b, "precheck_fix_done", detail={"status": "ready_for_review"})
    db.add_event(conn, b, "precheck_model", detail={"status": "problems", "problems": [RACE_P]})
    db.add_event(conn, c, "precheck_form", detail={"problems": [
        {"field": "Domestic Travel Frequency", "value": "25%", "problem": "check: highest option", "severity": "wrong"}],
        "check": "audit_fill"})
    fs = findings.findings(conn)
    race = [f for f in fs if f.topic == "race"]
    assert {f.producer for f in race} == {"rule"}                      # our answer rule wrote it
    assert {f.outcome for f in race if f.app_id == a} == {"fixed_by_fix_pass"}
    assert "held_again" in {f.outcome for f in race if f.app_id == b}
    travel = [f for f in fs if f.topic == "travel"]
    assert travel[0].producer == "cic_own" and travel[0].check == "answer_check"
    reps = findings.repeats(conn)
    assert [g["key"] for g in reps] == ["race|rule"]                   # travel was one application only
    assert reps[0]["apps"] == 2 and reps[0]["producer_label"] == "Smart Apply answer rule"


def test_a_fixed_group_comes_back_when_it_shows_up_after_the_fix(conn, tmp_path):
    ids = [_app(conn, tmp_path, n, company="X", ats="greenhouse", questions=RACE_Q, answers=RACE_A) for n in (1, 2)]
    for aid in ids:
        db.add_event(conn, aid, "precheck_model", detail={"problems": [RACE_P]})
    findings.set_status(conn, "race|rule", "fixed", commit="abc123")
    assert findings.repeats(conn) == []                                 # closed groups hidden by default
    assert findings.repeats(conn, include_closed=True)[0]["status"] == "fixed"
    conn.execute("UPDATE repeat_fixes SET ts='2000-01-01T00:00:00+00:00'")   # fixed before the findings
    assert findings.repeats(conn)[0]["status"] == "came_back"
    with pytest.raises(ValueError):
        findings.set_status(conn, "race|rule", "done")


def test_weekly_counts_held_per_100_forms(conn, tmp_path):
    aid = _app(conn, tmp_path, 1, company="X", ats="greenhouse")
    db.add_event(conn, aid, "precheck_model", detail={"status": "problems", "problems": [RACE_P], "cost_usd": 0.2})
    db.add_event(conn, aid, "needs_human", detail={"reason": "precheck"})
    w = findings.weekly(conn, weeks=1)[0]
    assert w["forms_checked"] == 1 and w["held"] == 1 and w["held_per_100"] == 100.0
