"""form_check: the free exact-fact check right before Submit (2026-12-02)."""

from __future__ import annotations

from smartapply import form_check
from smartapply.profile import Address, Profile


def _p() -> Profile:
    p = Profile(first_name="Alex", last_name="Doe", email="alex@example.com", phone_digits="4075550142",
                linkedin="https://www.linkedin.com/in/alex-doe/")
    p.address = Address(street="123 Main Street", street2="Apt 1", city="Springfield", state="IL", zip="12345")
    return p


def _snap(*fields, lines=()):
    return {"fields": [list(f) for f in fields], "lines": list(lines)}


def test_clean_form_has_no_problems():
    s = _snap(("first", "First Name*", "text", "Alex"), ("last", "Legal Last Name*", "text", "Doe"),
              ("email", "Email*", "email", "alex@example.com"), ("phone", "Phone*", "tel", "+1 (407) 555-0142"),
              ("a1", "Address Line 1", "text", "123 Main Street"), ("a2", "Address Line 2", "text", "Apt 1"),
              ("zip", "Zip Code", "text", "12345"), ("city", "City", "text", "Springfield"),
              ("li", "LinkedIn Profile", "text", "https://www.linkedin.com/in/alex-doe/"),
              ("pref", "Preferred First Name", "text", "Manny"), ("ref", "Referrer Last Name", "text", "Smith"))
    assert form_check.problems(_p(), s) == []


def test_full_name_box_is_not_a_wrong_last_name():
    # Starfish 2026-12-04: "Full Name (First Name & Last Name)" = "Alex Doe" was held as a wrong last name
    ok = _snap(("n", "Full Name (First Name & Last Name)", "text", "Alex Doe"))
    assert form_check.problems(_p(), ok) == []
    bad = _snap(("n", "Full Name (First Name & Last Name)", "text", "Alex Vudugulla"))
    assert [p["problem"] for p in form_check.problems(_p(), bad)] == ["name is not Alex Doe"]


def test_relatives_question_asking_for_a_full_name_is_not_his_name():
    # Boston Scientific 2026-12-15: "relatives at the company? If yes, please list their full name" = "N/A"
    s = _snap(("q8", "Do you have any relatives or close personal relationships with a current Boston Scientific "
                     "employee? If yes, please list their full name", "text", "N/A"))
    assert form_check.problems(_p(), s) == []


def test_reviewer_test_mistakes_are_caught():
    s = _snap(("phone", "Phone*", "tel", "(407) 555-0124"), ("last", "Legal Last Name*", "text", "Vudugulla"),
              ("zip", "Zip Code / Postal Code", "text", "32891"),
              ("li", "LinkedIn Profile", "text", "https://www.linkedin.com/in/alex-vudugala/"))
    got = {p["problem"].split(" is ")[0] for p in form_check.problems(_p(), s)}
    assert got == {"phone", "last name", "zip", "LinkedIn"}


def test_missing_apartment_on_a_workday_review_page():
    lines = ["Address", "123 Main Street", "Springfield, IL 12345", "United States of America"]
    assert [p["problem"] for p in form_check.problems(_p(), _snap(lines=lines))] == ["the address has no Apt 1"]
    ok = ["Address", "123 Main Street Apt 1", "Springfield, IL 12345"]
    assert form_check.problems(_p(), _snap(lines=ok)) == []


def test_page_error_banner_and_unreadable_form():
    assert form_check.problems(_p(), _snap(lines=["Errors Found", "Next"]))[0]["problem"] == "the page shows an error"
    assert form_check.problems(_p(), None)[0]["problem"] == "could not read the form"


def test_one_job_in_a_workday_work_history_is_held():
    p = _p()
    one = ["My Experience", "Work or Other Experience", "Work or Other Experience 1", "Company", "Acme Labs"]
    assert [x["field"] for x in form_check.problems(p, _snap(lines=one))] == ["Work Experience"]
    three = one + ["Work or Other Experience 2", "Company", "State University, Generative AI Lab",
                   "Work or Other Experience 3", "Company", "PyTorch (Meta AI) and Triton (OpenAI)"]
    assert form_check.problems(p, _snap(lines=three)) == []
    assert form_check.problems(p, _snap(lines=["Why Acme Labs?"])) == []          # no work section: nothing to count



def test_name_rule_needs_whole_words():
    """'How will you measure first-year success ... last' and 'surgical' were read as name boxes (2026-12-14)."""
    s = _snap(("q1", "How will you measure first-year success, and what did you learn last term?", "textarea",
               "By shipping a tested feature."),
              ("q2", "Interest in surgical robotics", "text", "Yes"))
    assert form_check.problems(_p(), s) == []
    s2 = _snap(("n", "First and Last Name", "text", "Alex Vudugulla"))
    assert [p["problem"] for p in form_check.problems(_p(), s2)] == ["name is not Alex Doe"]


def test_work_rows_follow_the_role():
    s = _snap(lines=["Work Experience 1", "Work Experience 2"])
    assert [p["field"] for p in form_check.problems(_p(), s, work_rows=3)] == ["Work Experience"]
    assert form_check.problems(_p(), s, work_rows=2) == []


def test_workday_split_legal_name_boxes_are_first_and_last():
    # Intel 2026-12-15: "name--legalName--firstName" = "Alex" was held as "name is not Alex Doe"
    ok = _snap(("name--legalName--firstName", "First Name", "text", "Alex"),
               ("name--legalName--lastName", "Last Name", "text", "Doe"),
               ("a1", "Address Line 1", "text", "123 Main Street Apt 1"))
    assert form_check.problems(_p(), ok) == []
    bad = _snap(("name--legalName--lastName", "Last Name", "text", "Vudugulla"))
    assert [p["problem"] for p in form_check.problems(_p(), bad)] == ["last name is not Doe"]
    whole = _snap(("legalName", "Legal Name", "text", "Alex Doe"))
    assert form_check.problems(_p(), whole) == []


def test_yes_no_answer_and_street_box_mentioning_zip_are_not_flagged():
    # Ascend 2026-12-16: "previously worked for Ascend? If Yes ... provide your legal name" = "No"
    # Businessolver 2026-12-16: "STREET ADDRESS ... Not, including City, State & ZIP code." = the street with Apt
    s = _snap(("q1", "* Have you ever previously worked for Ascend Learning, LLC? If Yes, please enter Yes, and provide "
                     "your legal name at the time of employment. If No, enter No.", "text", "No"),
              ("q2", "1.6 Please provide us with your current STREET ADDRESS (location where you permanently reside). "
                     "Not, including City, State & ZIP code.*", "text", "123 Main Street Apt 1"))
    assert form_check.problems(_p(), s) == []
    bad = _snap(("z", "ZIP code", "text", "32818"), ("n", "Legal name", "text", "Alex Vudugulla"))
    assert len(form_check.problems(_p(), bad)) == 2


def test_split_name_box_labelled_legal_name_is_not_a_whole_name_box():
    # Micron 2026-12-16: "First Name (Legal Name)" = "Alex" was held as "name is not Alex Doe"
    s = _snap(("f", "First Name (Legal Name)", "text", "Alex"), ("l", "Last Name (Legal Name)", "text", "Doe"))
    assert form_check.problems(_p(), s) == []
    bad = _snap(("l", "Last Name (Legal Name)", "text", "Vudugulla"))
    assert [p["problem"] for p in form_check.problems(_p(), bad)] == ["last name is not Doe"]
