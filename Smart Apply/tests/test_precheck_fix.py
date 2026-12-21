"""Fix before Submit (Alex, 2026-12-04): check notes about profile jobs the role's resume leaves out are dropped."""

from __future__ import annotations

from types import SimpleNamespace

from smartapply import intake, submit


def test_missing_row_for_a_profile_only_job_is_not_a_problem(tmp_path, monkeypatch):
    md = tmp_path / "experience.md"
    md.write_text("## Acme Labs (Feb. 2026 to Jun. 2026)\n## State University, Generative AI Lab (Jan. 2025)\n",
                  encoding="utf-8")
    monkeypatch.setattr(intake, "resolve_role_folder", lambda rf: SimpleNamespace(experience_md=md))
    profile = SimpleNamespace(experiences=[SimpleNamespace(company="Acme Labs"),
                                           SimpleNamespace(company="State University, Generative AI Lab"),
                                           SimpleNamespace(company="State University, Vision Lab")])
    vision = {"field": "Work Experience", "severity": "wrong",
             "problem": "State University, Vision Lab from EXPERIENCE.work is missing as a fourth row",
             "better_value": "Add Work Experience 4: State University, Vision Lab"}
    acme_labs = {"field": "Work Experience", "severity": "wrong", "problem": "Acme Labs is missing; only 1 row",
                "better_value": None}
    school = {"field": "School", "severity": "wrong", "problem": "not his school", "better_value": "State University"}
    got = submit._drop_profile_only_rows(SimpleNamespace(id=1, role_folder="r"), profile, [vision, acme_labs, school])
    assert got == [acme_labs, school]
    # Intel 2026-12-15: the note names the rows already there too; judged by the row it asks to add
    mixed = {"field": "Work Experience (My Experience section)", "severity": "doubtful",
             "problem": "EXPERIENCE.work lists 3 entries (Acme Labs, Generative AI Lab, Vision Lab) but State "
                        "University, Vision Lab is missing from the form",
             "better_value": "Add a 4th Work Experience row for State University, Vision Lab"}
    assert submit._drop_profile_only_rows(SimpleNamespace(id=1, role_folder="r"), profile, [mixed]) == []
    no_value = {**mixed, "better_value": None}
    assert submit._drop_profile_only_rows(SimpleNamespace(id=1, role_folder="r"), profile, [no_value]) == []
    # a project moved into a work row because of a "three entries" note: never
    md.write_text(md.read_text(encoding="utf-8") + "## Continuous-Batching Transformer Inference Server (Aug. 2026)\n"
                  "Form fields: Personal project | Continuous-Batching Transformer Inference Server | Remote | Aug. 2026\n", encoding="utf-8")
    proj = {"field": "Work Experience 1 (Company / Job Title)", "severity": "doubtful",
            "problem": "This form caps work experience at 3 rows; the Notes say to pick the projects",
            "better_value": "Company: Personal project - Continuous-Batching Transformer Inference Server; From/To: 08/2026"}
    assert submit._drop_profile_only_rows(SimpleNamespace(id=1, role_folder="r"), profile, [proj]) == []
