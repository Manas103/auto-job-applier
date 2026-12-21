"""Applied detection from confirmation mails (cases from the 2026-11-11 round, where the tab URL caught 4 of 21)."""

from datetime import datetime, timedelta, timezone

from smartapply.confirm_mail import Confirmation, company_matches, is_confirmation, match

T0 = datetime(2026, 11, 12, 3, 30, tzinfo=timezone.utc)


def mail(subject, frm="no-reply@example.com", body="", minutes=10):
    return Confirmation(key=subject + frm, received_at=T0 + timedelta(minutes=minutes), from_addr=frm,
                        subject=subject, body=body)


def app(i, company, title, tenant=None, started=T0):
    return {"id": i, "company": company, "title": title, "tenant": tenant, "started": started}


def test_ashby_and_greenhouse_subjects_match_their_company():
    apps = [app(1, "Valon", "Software Engineer Intern"), app(2, "Allen Control Systems", "Computer Vision Intern"),
            app(3, "The New York Times", "Backend Engineering Intern"), app(4, "Shield AI", "Software Engineer Intern Co-op")]
    mails = [mail("Thank you for applying to Valon", "Valon Tech Hiring Team <no-reply@ashbyhq.com>"),
             mail("Thank you for applying to Allen Control Systems"),
             mail("Thank you for applying to The New York Times - Backend Engineering Intern", "no-reply@nytimes.com"),
             mail("Thank You for Applying to Shield AI", "Recruiting <recruiting@shield.ai>")]
    got = {a["id"] for a, _ in match(apps, mails)}
    assert got == {1, 2, 3, 4}


def test_workday_mail_matches_by_tenant_only():
    q2 = mail("Thank You for Applying!", "Workday Notification - Action May Be Required <q2ebanking@myworkday.com>",
              body="Thank you so much for applying! Q2 Talent Acquisition")
    assert company_matches("Q2", "q2ebanking", q2)
    hp = mail("Thank you for your application", "Hewlett Packard <hp@myworkday.com>", body="Hewlett Packard careers")
    assert not company_matches("Hewlett Packard Enterprise", "hpe", hp)
    assert company_matches("Hewlett Packard (HP)", "hp", hp)


def test_continue_to_apply_is_not_a_submit():
    assert not is_confirmation(mail("Continue to apply for the job Software Engineer Intern"))
    assert not is_confirmation(mail("Action Required: Continue to apply for the Mayo Clinic job AI/ML Intern",
                                    body="Thank you for your interest"))
    assert not is_confirmation(mail("Complete Your Job Application - 2027 BNY Summer Internship"))
    assert is_confirmation(mail("Application Received"))


def test_talent_community_welcome_is_not_a_submit():
    assert not is_confirmation(mail("Welcome to the ​​Hyundai Motor Company​ Talent Community!",
                                    body="Thank you for your interest in Hyundai Motor Company."))
    assert not is_confirmation(mail("Pending Completion of Job Application",
                                    body="Thank you for starting your application"))


def test_mail_before_the_fill_does_not_count():
    apps = [app(1, "Akuna Capital", "Quantitative Research Intern")]
    assert match(apps, [mail("Thank you for applying to Akuna Capital!", minutes=-60)]) == []


def test_two_open_roles_at_one_company_need_the_title():
    apps = [app(1, "The New York Times", "Backend Engineering Intern"),
            app(2, "The New York Times", "Data Science Intern")]
    pairs = match(apps, [mail("Thank you for applying to The New York Times - Backend Engineering Intern")])
    assert [a["id"] for a, _ in pairs] == [1]
    assert match(apps, [mail("Thank you for applying to The New York Times")]) == []


def test_one_mail_confirms_one_application():
    apps = [app(1, "The New York Times", "Backend Engineering Intern")]
    m1 = mail("Thank you for applying to The New York Times - Backend Engineering Intern", minutes=5)
    m2 = mail("Thank you for applying to The New York Times - Backend Engineering Intern", minutes=66)
    assert len(match(apps, [m1, m2])) == 1


def test_common_word_in_a_body_is_not_a_company():
    geneva = mail("Important information about your application to Geneva Trading", "careers@genevatrading.com",
                  body="If your background is a match for the role, we will reach out.")
    assert not company_matches("Match Group", None, geneva)


def test_mail_for_an_applied_role_is_not_given_to_another_open_role():
    # GM 2026-11-12: the confirmation for the applied "AI & Hardware Analytics" role marked the open "Mapping" one
    gm_mail = mail("Your application to 2027 Summer Intern - AI & Hardware Analytics, ADPT is in!",
                   "generalmotors@myworkday.com")
    open_only = [app(1, "General Motors", "AI/ML Engineer Intern - Mapping", tenant="generalmotors")]
    assert match(open_only, [gm_mail]) == []
    both = open_only + [dict(app(2, "General Motors", "Summer Intern - AI & Hardware Analytics - Adpt",
                                 tenant="generalmotors"), applied=True)]
    assert [a["id"] for a, _ in match(both, [gm_mail])] == [2]   # the applied role takes it (recorded, not re-marked)


def test_other_employer_mail_with_the_name_only_in_the_body():
    """Waymo's F-1 visa mail (no-reply@waymo.com) marked the open Visa application applied (2026-12-09)."""
    from smartapply.confirm_mail import company_matches
    waymo = mail("Essential Information for F-1 Student Applicants", "no-reply@waymo.com",
                 body="Thank you for applying. If you hold an F-1 student visa, ...")
    assert not company_matches("Visa", None, waymo)
    assert company_matches("Visa", None, mail("Thank you for applying to Visa", "Visa <no-reply@us.greenhouse-mail.io>"))


def test_candidate_profile_mail_is_not_a_confirmation():
    """AMETEK 2026-12-15: the SuccessFactors account mail marked an unsubmitted form applied."""
    from smartapply.confirm_mail import NOT_CONFIRM_RX
    assert NOT_CONFIRM_RX.search("Your Ametek Candidate Profile")
    assert not NOT_CONFIRM_RX.search("Thank you for applying to Skydio!")
