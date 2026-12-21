"""Repeat mistakes the pre-submit checks kept catching (2026-12-15/16), each fixed with its real case and the cases
the fix must not break."""

from __future__ import annotations

from smartapply.answers import deterministic_answers, job_context
from smartapply.intake import posted_pay
from smartapply.models import Question
from smartapply.profile import Profile, seed_from_assets


def _p() -> Profile:
    p = seed_from_assets(None)
    p.address.city, p.address.state, p.address.state_name = "Springfield", "IL", "Illinois"
    return p


ICAPITAL_JD = ("iCapital has $1.2 trillion of assets serviced globally on its platform, including $327 billion in "
               "alternative platform assets.\nPay Rate: $55.00 per hour + relocation stipend and transportation stipend\n")


def test_pay_from_the_posting_text_when_the_pay_field_is_empty():
    """iCapital 714: `pay` was empty, the JD said $55.00 per hour; the fill wrote our estimate and the check flagged it."""
    assert posted_pay({"pay": "", "jd_text": ICAPITAL_JD}) == "$55.00 per hour"
    assert posted_pay({"pay": "$40/hr", "jd_text": ICAPITAL_JD}) == "$40/hr"          # the pipeline's pay wins
    q = Question("s", "What are your salary expectations?", "text", True, [])
    out = deterministic_answers([q], _p(), {}, {"pay": None, "jd_text": ICAPITAL_JD})
    assert out["s"].value == "In line with the posted range ($55.00 per hour)"
    assert "Posted pay: $55.00 per hour" in job_context({"jd_text": ICAPITAL_JD}, _p())


def test_pay_in_the_posting_text_is_never_an_asset_size_stipend_or_placeholder():
    assert posted_pay({"jd_text": "We manage $40 billion in assets. Base pay is competitive."}) == ""
    assert posted_pay({"jd_text": "Interns receive a $5,000 relocation stipend."}) == ""
    assert posted_pay({"jd_text": "Salary Range $0.00 - $10,000,000.00 This is the pay range"}) == ""
    assert posted_pay({"pay": "00-95,702", "jd_text": ""}) == ""
    assert posted_pay({"jd_text": "The minimum and maximum salary for this position is $11,000 monthly."}) == "$11,000 monthly"
    assert posted_pay({"jd_text": "The expected pay range for this role is $25–45/hr, depending on experience."}) == "$25–45/hr"
    assert posted_pay({"jd_text": "Base Salary Range: $2500 bi-weekly - $4500 bi-weekly"}) == "$2500 bi-weekly - $4500 bi-weekly"


def test_race_if_not_hispanic_is_the_race_question():
    """iCapital 802 and 714: "Please identify your race if not Hispanic / Latino" was answered by the Hispanic rule
    ("No"), matched no option, and the EEO fallback picked "Decline to Self Identify"."""
    p = _p()
    p.eeo.ethnicity, p.eeo.hispanic_latino = "South Asian", "No"
    race = Question("r", "Voluntary Self-Identification: Please identify your race if not Hispanic / Latino", "select",
                    False, ["American Indian or Alaskan Native", "Asian", "Black or African American ", "White",
                            "Native Hawaiian or Other Pacific Islander", "Two or More Races", "Decline to Self Identify"],
                    section="demographic")
    hisp = Question("h", "Voluntary Self-Identification: Are you Hispanic / Latino?", "select", False,
                    ["Yes", "No", "Decline to Self Identify"], section="demographic")
    defn = Question("d", "Are you Hispanic or Latino? (A person of Cuban, Mexican or other Spanish culture or origin "
                    "regardless of race.)", "select", False, ["Yes", "No", "I don't wish to answer"], section="demographic")
    out = deterministic_answers([hisp, race, defn], p, {}, {})
    assert out["r"].value == "Asian"
    assert out["h"].value == "No"
    assert out["d"].value == "No"


def test_how_heard_never_picks_a_military_event():
    """Nordson 696 (Workday) picked "Career Fair – Military"; another form got "Gillett Military Career Fair"."""
    from smartapply.answers import best_how_heard, heard_rank
    for o in ("Career Fair – Military", "Gillett Military Career Fair", "Armed Forces Job Fair", "Hiring Our Heroes",
              "Transitioning Service Member Event", "Veteran Career Fair"):
        assert heard_rank(o) is None, o
    for o in ("Career Fair", "University Career Fair", "Campus Event",
              "Career Fair / Recruiting Event (Non-College / Non-Military)"):
        assert heard_rank(o) == 0, o
    assert best_how_heard(["Career Fair – Military", "Company Website", "LinkedIn"]) == "Company Website"


def test_highest_education_is_high_school_also_when_the_label_says_only_highest():
    """Alex, 2026-12-16: "highest education obtained" is High School (true today); a bare "What is your highest level
    of education?" is the same question. The degree he is pursuing stays Bachelor's."""
    p = _p()
    opts = ["High School or GED", "Associate's Degree", "Bachelor's Degree", "Master's Degree", "Doctorate"]
    qs = [Question("a", "What is your highest level of education?", "select", True, opts),
          Question("b", "What is the highest level of education you have obtained?", "select", True, opts),
          Question("c", "What is the highest degree you are currently pursuing?", "select", True, opts),
          Question("d", "Highest level of education completed or currently pursuing", "select", True, opts)]
    out = deterministic_answers(qs, p, {}, {})
    assert out["a"].value == "High School or GED"
    assert out["b"].value == "High School or GED"
    assert out["c"].value == "Bachelor's Degree"
    assert out["d"].value == "Bachelor's Degree"
