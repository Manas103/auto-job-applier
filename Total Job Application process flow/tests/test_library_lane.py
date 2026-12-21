"""Library lane: shortlist weighting, deterministic pick and the truth check on tailored bullets (offline)."""

from pathlib import Path

import pytest

from pipeline import keywords as K
from pipeline import library_lane as L

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def reg():
    return K.load_registry(ROOT)


def _first_active(reg):
    return sorted(reg.active(), key=lambda p: p.id)[0]


def test_generic_terms_count_a_quarter(reg):
    assert L.term_weight("Python") == L.GENERIC_WEIGHT
    assert L.term_weight("Kalman Filter") == 1.0


def test_shortlist_only_active_and_area_bonus(reg):
    jd = "Embedded real-time C++ role: Kalman filter tracking, multi-sensor fusion, radar."
    cands, area = L.shortlist(reg, jd, title="Embedded Software Intern")
    assert area == "systems"
    assert all(c.project.status == "active" for c in cands)
    assert cands[0].project.id == "multi-target-tracker"


def test_deterministic_pick_leads_with_the_overview_bullet(reg):
    sel = L.deterministic_pick(reg, "Backend Java Spring Boot PostgreSQL multi-tenant SaaS platform", title="Backend Intern")
    assert len(sel.projects) == 3 and sel.source == "deterministic"
    for pr in sel.projects:
        assert pr["bullets"][0] == L.plain(reg.projects[pr["id"]].bullets[0].text)
    assert L.check_selection(reg, {"projects": sel.projects, "skills": sel.skills}, sel.shortlist) == []


def _answer(reg, ids, mutate=None):
    projects = [{"id": i, "bullets": [L.plain(b.text) for b in reg.projects[i].bullets[:2]]} for i in ids]
    if mutate:
        mutate(projects)
    return {"projects": projects, "skills": {}}


def test_truth_check_rejects_new_numbers_terms_dashes_and_length(reg):
    sel = L.deterministic_pick(reg, "Backend Java Spring Boot PostgreSQL platform", title="Backend Intern")
    ids = sel.ids()

    def bad(projects):
        projects[0]["bullets"][1] = "Cut latency by 97,531 ms using Kubernetes autoscaling — really."
        projects[1]["bullets"].append(" ".join(["word"] * 31))
    fails = L.check_selection(reg, _answer(reg, ids, bad), sel.shortlist)
    text = "\n".join(fails)
    assert "numbers not in the bank: 97531" in text
    assert "em or en dash" in text
    assert "31 words" in text
    p0 = reg.projects[ids[0]]
    if "Kubernetes" not in L.allowed_terms(reg, p0):
        assert "no evidence for: " in text and "Kubernetes" in text


def test_truth_check_rejects_projects_outside_the_shortlist_and_wrong_count(reg):
    sel = L.deterministic_pick(reg, "Backend Java Spring Boot PostgreSQL platform", title="Backend Intern")
    outsider = next(p.id for p in reg.active() if p.id not in sel.shortlist[:3])
    fails = L.check_selection(reg, _answer(reg, sel.ids()[:2]), sel.shortlist[:3])
    assert any("exactly 3" in f for f in fails)
    fails = L.check_selection(reg, _answer(reg, sel.ids()[:2] + [outsider]), sel.ids())
    assert any("not one of the candidates" in f for f in fails)


def test_truth_check_rejects_unevidenced_skills(reg):
    sel = L.deterministic_pick(reg, "Backend Java Spring Boot PostgreSQL platform", title="Backend Intern")
    ans = _answer(reg, sel.ids())
    ans["skills"] = {"Languages": ["Python", "COBOL-9000"]}
    assert any("COBOL-9000" in f for f in L.check_selection(reg, ans, sel.shortlist))


def test_parse_answer_takes_fenced_or_bare_json():
    assert L.parse_answer('Here:\n```json\n{"projects": []}\n```') == {"projects": []}
    assert L.parse_answer('{"projects": [1]} trailing') == {"projects": [1]}
    assert L.parse_answer("no json") is None
