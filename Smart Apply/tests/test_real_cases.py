"""Every saved real case (tests/fixtures/cases, written by scripts/case_from_app.py) answered by the rules against
profile.yaml. Each repeat-mistake fix adds its failing case plus must-not-break cases of the same topic (2026-12-16);
a rule change that breaks an earlier real answer fails here."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from smartapply.answers import deterministic_answers
from smartapply.models import Question
from smartapply.paths import PROJECT_ROOT
from smartapply.profile import load_profile

CASES = sorted((Path(__file__).parent / "fixtures" / "cases").glob("*.json"))


@pytest.fixture(scope="module")
def profile():
    return load_profile(PROJECT_ROOT / "profile.yaml")


@pytest.mark.parametrize("path", CASES, ids=[p.stem for p in CASES])
def test_real_case(path, profile):
    case = json.loads(path.read_text(encoding="utf-8"))
    q = Question.from_dict(case["question"])
    got = deterministic_answers([q], profile, {}, case.get("job") or {}).get(q.id)
    assert (got.value if got else None) == case["expect"], f"{case['company']} ({case['app_id']}): {case['why']}"


def test_there_are_cases():
    assert len(CASES) >= 5
