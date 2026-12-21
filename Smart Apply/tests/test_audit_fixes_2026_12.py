"""Fixes from the 2026-12-14 audit (wrong answers that were submitted)."""

from __future__ import annotations

from smartapply.adapters.workday import skill_matches
from smartapply.submit import us_job


def test_skill_matches_bracketed_and_generic_names():
    assert skill_matches("Python (Programming Language)", "Python")
    assert skill_matches("Structured Query Language (SQL)", "SQL")
    assert skill_matches("Python Programming", "Python")
    assert not skill_matches("JavaScript", "Java")
    assert not skill_matches("C++", "C")


def test_posting_locations_gate():
    assert not us_job('["Toronto, Canada", "Remote", "Canada"]')      # NVIDIA 20576
    assert not us_job('["Remote", "Canada"]')                          # NVIDIA 22463
    assert us_job('["Remote"]')
    assert us_job('["Santa Clara, CA", "Toronto, Canada"]')
    assert us_job('["Paris, TX"]')
    assert not us_job('["London, UK"]')


def test_second_look_sends_rule_stops_to_the_writer(cfg, conn, pipeline, monkeypatch):
    """A rule that stopped on a question ('no degree option matches') used to send it straight to his Questions page;
    now the answer writer gets one look at it first (Alex, 2026-12-14)."""
    from smartapply import answers, intake
    from smartapply.models import Answer, Question
    from smartapply.profile import Profile, seed_from_assets
    p = seed_from_assets(None)
    with intake.open_pipeline_db(cfg) as pconn:
        job = intake.pipeline_job(pconn, 105)
    app = intake.enqueue_job(conn, cfg, job, profile_resume_name=p.resume_filename)
    q = Question("deg", "Degree Status - Please identify your highest degree.", "select", True,
                 ["Associates Degree received", "BS currently pursuing", "BS received"])
    monkeypatch.setattr(answers, "deterministic_answers", lambda qs, *a, **k: {
        "deg": Answer("deg", None, "needs_human", needs_human="no degree option matches", confidence=0.0)})
    seen = []

    def fake(cfg_, conn_, app_, profile_, qs, role, **kw):
        seen.append([x.id for x in qs])
        return {"deg": Answer("deg", "BS currently pursuing", "claude", confidence=0.95)}, 0.0
    monkeypatch.setattr(answers, "claude_answers", fake)
    packet = answers.build_packet(cfg, conn, app, p, [q], use_claude=True)
    assert seen == [["deg"]]
    assert packet.answers["deg"].value == "BS currently pursuing" and not packet.unanswered_required


def test_stay_awake_extends_while_busy_up_to_three_times():
    from smartapply import power
    clock = [0.0]
    busy_until = [25 * 60]

    def sleep(s):
        clock[0] += s
    held = power.stay_awake(10, busy=lambda: clock[0] < busy_until[0], sleep=sleep, now=lambda: clock[0])
    assert 25 <= held <= 26
    clock[0] = 0.0
    busy_until[0] = 10 ** 9
    assert power.stay_awake(10, busy=lambda: True, sleep=sleep, now=lambda: clock[0]) <= 31


def test_rate_limit_ladder_reaches_a_day():
    from smartapply.daemon import Runner
    assert Runner.RATE_LIMIT_RETRIES_MIN[-1] == 1440 and list(Runner.RATE_LIMIT_RETRIES_MIN) == sorted(Runner.RATE_LIMIT_RETRIES_MIN)


def test_ci_cd_stays_one_skill_and_two_letter_brackets_never_match(tmp_path):
    """17 Workday applications (2026-12-15/16) got "Collective Intelligence (CI)" and "Circular Dichroism (CD)" for the
    resume's "CI/CD": the split made "CI" and "CD", and the bracket match took any two-letter abbreviation."""
    from smartapply.intake import resume_skills
    tex = tmp_path / "r.tex"
    tex.write_text("\\section{Skills}\n"
                   "\\textbf{Languages}{: Python, TypeScript/JavaScript, C/C++, SQL} \\\\\n"
                   "\\textbf{Cloud \\& Systems}{: Git, CI/CD, Docker, UI/UX}\n\\end{document}", encoding="utf-8")
    skills = resume_skills(tex, limit=20)
    assert "CI/CD" in skills and "UI/UX" in skills
    assert not {"CI", "CD", "UI", "UX"} & set(skills)
    assert {"TypeScript", "JavaScript", "C", "C++"} <= set(skills)     # real pairs still split
    assert not skill_matches("Circular Dichroism (CD)", "CD")
    assert not skill_matches("Collective Intelligence (CI)", "CI")
    assert not skill_matches("Collective Intelligence (CI)", "CI/CD")
    assert skill_matches("Continuous Integration/Continuous Delivery (CI/CD)", "CI/CD")
    assert skill_matches("CI/CD", "CI/CD")
    assert skill_matches("Amazon Web Services (AWS)", "AWS")
    assert skill_matches("Structured Query Language (SQL)", "SQL")
