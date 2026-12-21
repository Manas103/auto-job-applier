"""The cleanup A/B test (Alex, 2026-12-03): sticky random arms, a full test falls back to arm A, arm B's wide
gate, its prompt, and the comparison report."""

from __future__ import annotations

from smartapply import db, rescue_ab
from smartapply.answers import AnswerPacket
from smartapply.models import Answer, FieldOutcome, FillReport
from smartapply.profile import Profile


def _app(conn, n: int) -> int:
    return db.insert_application(conn, job_id=1000 + n, company=f"C{n}", title="SWE Intern", url="https://x",
                                 ats="workday", ats_id=str(n), role_folder="r", slug=f"c{n}", workdir="w",
                                 state="needs_human", reason="unanswered_required")


def test_arms_are_sticky_balanced_and_stop_when_full(cfg, conn):
    cfg._data["rescue"]["ab"]["per_arm"] = 3
    ids = [_app(conn, i) for i in range(10)]
    arms = [rescue_ab.assign(cfg, conn, i) for i in ids]
    assert arms[:6].count("A") == 3 and arms[:6].count("B") == 3
    assert arms[6:] == ["A"] * 4                                  # full: everything runs as today
    assert rescue_ab.counts(conn) == {"A": 3, "B": 3}
    assert [rescue_ab.assign(cfg, conn, i) for i in ids[:6]] == arms[:6]      # refills keep their arm
    assert conn.execute("SELECT COUNT(*) FROM app_events WHERE event=?", (rescue_ab.DONE_EVENT,)).fetchone()[0] == 1


def test_off_means_arm_a_and_no_record(cfg, conn):
    cfg._data["rescue"]["ab"]["enabled"] = False
    i = _app(conn, 1)
    assert rescue_ab.assign(cfg, conn, i) == "A" and rescue_ab.counts(conn) == {"A": 0, "B": 0}


def test_wide_gate_takes_option_misses_and_check_flags_but_not_his():
    from smartapply.filler import rescue_items, rescue_items_wide
    pk = AnswerPacket({"grad": Answer("grad", "May 2028"), "phone": Answer("phone", "Home")}, [])
    rep = FillReport(status="needs_human", reason="unanswered_required", fields=[
        FieldOutcome("p", "grad", "Graduation Year", "May 2028", None, "left_for_human", "no graduation option matches 2028-05"),
        FieldOutcome("p", "phone", "phoneType", "Home", "Home", "failed", "check: Alex's phone is Mobile, not Home."),
        FieldOutcome("p", "visa", "Sponsorship?", None, None, "left_for_human", "knock-out question: answer it yourself"),
        FieldOutcome("p", "why", "Why us?", "x", "x", "left_for_human", "check: Essay answer is cut off mid-sentence"),
        FieldOutcome("p", "page", "page", None, None, "left_for_human", "Errors Found Degree required"),
        FieldOutcome("p", "name", "Name", "Alex", "Alex", "filled")])
    items, his = rescue_items(rep, pk)
    assert his                                                      # arm A: no run at all
    items, his, page_errors = rescue_items_wide(rep, pk)
    assert [i["label"] for i in items] == ["Graduation Year", "phoneType"]
    assert items[0]["wanted"] == "May 2028" and items[1]["wanted"] is None
    assert his == ["Sponsorship?", "Why us?"] and page_errors == ["Errors Found Degree required"]


def test_wide_prompt_carries_rules_and_hints(cfg, conn, monkeypatch):
    from smartapply.adapters import agent
    rules = agent._standing_rules()
    assert rules.startswith("## Rules Alex set") and "How did you hear" in rules
    assert "one row per" in agent.RESCUE_WIDE_INSTRUCTIONS


def test_report_counts_freed_per_arm(cfg, conn):
    from smartapply import tracker
    cfg._data["rescue"]["ab"]["per_arm"] = 5
    ids = [_app(conn, i) for i in range(4)]
    arms = {i: rescue_ab.assign(cfg, conn, i) for i in ids}
    for i in ids:
        if arms[i] == "B":
            tracker.note(conn, i, "rescue_done", {"status": "ready_for_review"})
            db.record_cost(conn, i, purpose="rescue", model="m", cost_usd=0.36, num_turns=20, session_id="s",
                           subtype="success", duration_s=120)
    r = rescue_ab.report(conn)
    nb = sum(1 for a in arms.values() if a == "B")
    assert r["summary"]["B"]["freed_without_him"] == nb and r["summary"]["A"]["freed_without_him"] == 0
    assert abs(r["summary"]["B"]["usage_pct"] - rescue_ab._usage_pct(nb * 0.36)) < 1e-3   # at the configured $ per 1% (the report rounds to 3 places)


def test_rescue_that_reached_review_clears_its_unanswered_questions(tmp_path):
    from types import SimpleNamespace
    from smartapply.filler import _clear_rescued_unanswered
    from smartapply.models import Question
    from smartapply.util import read_json, write_json
    p = tmp_path / "answers.json"
    write_json(p, {"answers": [], "unanswered_required": ["q1", "q2"], "claude_cost_usd": 0})
    app = SimpleNamespace(answers_path=p)
    qs = [Question("q1", "Are you willing to relocate?", "select", True, ["Yes", "No"]),
          Question("q2", "Sponsorship?", "select", True, ["Yes", "No"])]
    _clear_rescued_unanswered(app, qs, FillReport(status="needs_human", reason="unanswered_required"),
                              {"Are you willing to relocate?"})
    assert read_json(p, None)["unanswered_required"] == ["q2"]


def test_workday_rescue_on_review_clears_every_unanswered(tmp_path):
    from types import SimpleNamespace
    from smartapply.filler import _clear_rescued_unanswered
    from smartapply.models import FieldOutcome
    from smartapply.util import read_json, write_json
    p = tmp_path / "answers.json"
    write_json(p, {"answers": [], "unanswered_required": ["pq--1", "pq--2"], "claude_cost_usd": 0})
    rep = FillReport(status="needs_human", reason="unanswered_required")
    agent = [FieldOutcome("app", "x", "<textarea #pq--1> ''", "N/A", "N/A", "filled")]
    _clear_rescued_unanswered(SimpleNamespace(answers_path=p, ats="greenhouse"), [], rep, set(), agent)
    assert read_json(p, None)["unanswered_required"] == ["pq--2"]          # matched by the element id only
    _clear_rescued_unanswered(SimpleNamespace(answers_path=p, ats="workday"), [], rep, set(), agent)
    assert read_json(p, None)["unanswered_required"] == []
