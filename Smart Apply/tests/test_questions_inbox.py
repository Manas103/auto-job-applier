"""Questions for you (questions_inbox.py, 2026-12-02): his questions are listed once across jobs, answered once on
the dashboard, and reused by later forms; system failures never reach the list."""

from __future__ import annotations

from datetime import datetime, timedelta

from smartapply import db, questions_inbox as qi, tracker
from smartapply.models import Answer, Question
from smartapply.web import views


def _app(conn, tmp_path, job_id, company="Acme"):
    wd = tmp_path / f"a{job_id}"
    wd.mkdir(parents=True, exist_ok=True)
    app_id = db.insert_application(conn, job_id=job_id, company=company, title="SWE Intern", url="https://x",
                                   ats="workday", ats_id="1", role_folder="r", slug="a", workdir=str(wd))
    return tracker.load(conn, app_id)


SPOUSE = "Has your spouse or domestic partner ever served in the U.S. Military?*"


def test_same_question_at_two_jobs_is_one_card_and_system_reasons_stay_out(conn, tmp_path):
    a, b = _app(conn, tmp_path, 1, "T-Mobile"), _app(conn, tmp_path, 2, "Verizon")
    q1 = Question("q1", SPOUSE, "select", True, ["Yes", "No", "I do not wish to answer"])
    q2 = Question("x9", "Has your spouse or domestic partner ever served in the U.S. military?", "select", True, ["Yes", "No"])
    sys_q = Question("q3", "Preferred communication channel", "select", True, ["Email", "SMS"])
    qi.record_packet(None, conn, a.id, [q1, sys_q], {
        "q1": Answer("q1", None, "needs_human", needs_human="knock-out question left to Alex", confidence=0.0),
        "q3": Answer("q3", None, "needs_human", needs_human="no option matches 'Yes'", confidence=0.0)})
    qi.record_packet(None, conn, b.id, [q2], {
        "x9": Answer("x9", None, "needs_human", needs_human="not answered", confidence=0.0)})
    cards = qi.open_questions(conn)
    assert len(cards) == 1 and {x["id"] for x in cards[0]["apps"]} == {a.id, b.id}
    assert qi.open_count(conn) == 1


def test_always_answer_is_reused_and_fitted_to_each_form(conn, tmp_path):
    a = _app(conn, tmp_path, 1)
    q = Question("q1", SPOUSE, "select", True, ["Yes", "No"])
    qi.record_packet(None, conn, a.id, [q], {"q1": Answer("q1", None, "needs_human", needs_human="his", confidence=0.0)})
    key = qi.norm_key(SPOUSE)
    assert qi.answer(conn, key, "No", "always") == [a.id]
    later = Question("z", SPOUSE.rstrip("*"), "select", True, ["Yes, served", "No, never served"])
    assert qi.standing_answer(conn, later) == "No, never served"
    assert qi.standing_answer(conn, Question("t", SPOUSE, "text", True)) == "No"
    assert qi.open_count(conn) == 0
    assert "No" in qi.standing_answers_text(conn)


def test_just_this_job_answer_only_applies_to_waiting_apps(conn, tmp_path):
    a, b = _app(conn, tmp_path, 1), _app(conn, tmp_path, 2)
    q = Question("q1", "Expected annual base salary", "number", True)
    qi.record_packet(None, conn, a.id, [q], {"q1": Answer("q1", None, "needs_human", needs_human="his", confidence=0.0)})
    qi.answer(conn, qi.norm_key(q.label), "45000", "job")
    assert qi.standing_answer(conn, q, a.id) == "45000"
    assert qi.standing_answer(conn, q, b.id) is None


def test_answered_question_closes_and_skip_jobs(conn, tmp_path):
    a = _app(conn, tmp_path, 1)
    q = Question("v", "Please include a shareable YouTube link to your Creative Project", "text", True)
    qi.record_packet(None, conn, a.id, [q], {"v": Answer("v", None, "needs_human", needs_human="his video", confidence=0.0)})
    assert qi.skip_jobs(conn, qi.norm_key(q.label)) == [a.id]
    assert qi.open_count(conn) == 0
    b = _app(conn, tmp_path, 2)
    q2 = Question("c", "Are you currently employed?", "select", True, ["Yes", "No"])
    qi.record_packet(None, conn, b.id, [q2], {"c": Answer("c", None, "needs_human", needs_human="his", confidence=0.0)})
    assert qi.open_count(conn) == 1
    qi.record_packet(None, conn, b.id, [q2], {"c": Answer("c", "No", "profile")})     # a later fill answered it
    assert qi.open_count(conn) == 0


def test_toast_once_a_day_with_minutes(cfg, conn, tmp_path, monkeypatch):
    """The hourly toast is gone (2026-12-15): one daily "N questions waiting, about M min" (tests in test_home.py)."""
    sent = []
    from smartapply import notify
    monkeypatch.setattr(notify, "questions_toast", lambda cfg, n, minutes=None: sent.append((n, minutes)) or True)
    a = _app(conn, tmp_path, 1)
    q = Question("q1", SPOUSE, "select", True, ["Yes", "No"])
    qi.record_packet(None, conn, a.id, [q], {"q1": Answer("q1", None, "needs_human", needs_human="his", confidence=0.0)})
    t0 = datetime(2026, 12, 2, 20, 0)
    assert qi.daily_toast(cfg, conn, now=t0) and sent == [(1, 1)]
    assert not qi.daily_toast(cfg, conn, now=t0 + timedelta(minutes=61))
    assert qi.daily_toast(cfg, conn, now=t0 + timedelta(days=1)) and len(sent) == 2


def test_page_lists_card_with_forms(conn, tmp_path):
    a = _app(conn, tmp_path, 1, "T-Mobile")
    q = Question("q1", SPOUSE, "select", True, ["Yes", "No"])
    qi.record_packet(None, conn, a.id, [q], {"q1": Answer("q1", None, "needs_human", needs_human="his", confidence=0.0)})
    html = views.questions_page(qi.open_questions(conn), "tok", {}, daemon=False)
    assert "spouse or domestic partner" in html and "T-Mobile" in html
    assert 'action="/questions/answer"' in html and 'action="/questions/skip"' in html and 'href="/questions"' in html


def test_short_label_card_carries_its_section():
    """2026-12-15: Emerson Collective's reference boxes showed as bare "Title" / "Email" cards."""
    from types import SimpleNamespace as NS
    from smartapply import questions_inbox as qi
    assert qi.card_label(NS(label="Relationship To You", section="Reference 2")) == "Reference 2: Relationship To You"
    assert qi.card_label(NS(label="Email", section="My Information")) == "Email"            # generic section: unchanged
    assert qi.card_label(NS(label="Why do you want to work here?", section="Reference 2")).startswith("Why")


def test_visa_branch_followups_are_not_his():
    from smartapply import questions_inbox as qi
    for why in ("Follow-up to 'Are you on an F-1 visa?' answered No (he is a green card holder)",
                "I-140 question in an H1-B branch that does not apply to a green card holder",
                "Optional I-485 filing date in an untriggered H1-B branch"):
        assert not qi.is_his(why), why
