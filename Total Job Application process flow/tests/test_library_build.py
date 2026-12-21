"""Library Apply builder: section surgery, trimmed stack lines, experience file, checks, and a real compile."""

import json
import shutil
from pathlib import Path

import pytest

from pipeline import keywords as K
from pipeline import library_build as B
from pipeline import library_lane as L
from pipeline.config import load_config

ROOT = Path(__file__).resolve().parents[1]
JD = "Backend software engineer intern: Go, Kafka, distributed systems, PostgreSQL, Java, Spring Boot, REST APIs."


@pytest.fixture(scope="module")
def reg():
    return K.load_registry(ROOT)


@pytest.fixture(scope="module")
def sel(reg):
    return L.deterministic_pick(reg, JD, title="Software Engineer Intern")


def _archetype_tex(name="backend"):
    return (ROOT / "archetypes" / name / "resume.tex").read_text(encoding="utf-8")


def test_stack_line_keeps_only_tools_the_bullets_show(reg):
    p = reg.projects["event-ingestion-platform"]
    line = B.stack_line(reg, p, ["Built a Go service writing to Kafka."])
    assert line[:2] == ["Go", "Kafka"] and "Terraform" not in line and len(line) <= B.MAX_STACK
    assert len(B.stack_line(reg, p, ["Nothing technical here."])) == 2  # falls back to the first two stack entries


def test_tex_escape():
    assert B.tex_escape("99.98% & $5 #1 a_b") == "99.98\\% \\& \\$5 \\#1 a\\_b"


def test_build_tex_replaces_only_projects_and_skills(reg, sel):
    base = _archetype_tex()
    tex = B.build_tex(base, reg, sel)
    assert B.GITHUB_TEXT in tex
    assert tex.count("\\section{Projects}") == 1 and tex.count("\\section{Skills}") == 1
    for pr in sel.projects:
        assert B.tex_escape(reg.projects[pr["id"]].title) in tex
    assert "Connected Device Platform" not in tex            # the archetype's own project is gone
    assert "\\section{Experience}" in tex and "Acme Labs" in tex  # the rest is untouched
    assert tex.index("\\section{Projects}") < tex.index("\\section{Open Source") < tex.index("\\section{Skills}")
    assert B.tex_checks(tex) == []


def test_fit_trim_drops_third_bullets(reg, sel):
    per = {pr["id"]: 2 for pr in sel.projects}
    tex = B.build_tex(_archetype_tex(), reg, sel, bullets_per=per)
    assert B.projects_section_text(tex).count("\\resumeItem{") == 2 * len(sel.projects)


def test_skill_lines_are_evidenced_and_bounded(reg, sel):
    for label, items in B.skill_lines(reg, sel):
        assert items and all(reg.skills[s].get("evidence") for s in items)
        assert len(label) + sum(len(s) + 2 for s in items) <= B.SKILL_LINE_CHARS


def test_tex_checks_flag_long_bullets_arxiv_and_missing_github():
    tex = "\\section{Projects}\n        \\resumeItem{" + " ".join(["word"] * 31) + "}\n\\section{Skills} arXiv"
    fails = "\n".join(B.tex_checks(tex))
    assert "31 words" in fails and "arXiv" in fails and "GitHub" in fails


def test_experience_md_swaps_projects(reg, sel, tmp_path):
    md = (ROOT / "archetypes" / "backend" / "experience_descriptions.md").read_text(encoding="utf-8")
    missing = [pr["id"] for pr in sel.projects if not (B.descriptions_dir(ROOT) / f"{pr['id']}.md").exists()]
    if missing:
        pytest.skip(f"no write-ups yet for {missing}")
    out = B.experience_md(md, ROOT, reg, sel, "Acme")
    heads = [line for line in out.splitlines() if line.startswith("## ")]
    assert heads[0].startswith("## Acme Labs") and heads[-1] == "## Notes"
    assert not any("Connected Device Platform" in h for h in heads)
    for pr in sel.projects:
        assert any(reg.projects[pr["id"]].title in h for h in heads)
    from pipeline.verify import scan_experience_blocks
    assert scan_experience_blocks(out, "x.md") == []


def test_describe_check_catches_invented_numbers_and_length(reg):
    p = reg.projects["event-ingestion-platform"]
    fails = B.describe_check(p, "I built it and handled 123,457 events \u2014 fast.", "x" * 1600)
    text = "\n".join(fails)
    assert "123457" in text and "dash" in text and "1600 characters" in text


def test_every_active_project_has_a_valid_write_up(reg):
    for p in reg.active():
        f = B.descriptions_dir(ROOT) / f"{p.id}.md"
        if not f.exists():
            continue  # a project still being built; `library describe` adds it
        from pipeline.verify import scan_experience_blocks
        assert scan_experience_blocks(f.read_text(encoding="utf-8"), f.name) == []


@pytest.mark.skipif(shutil.which("pdflatex") is None or shutil.which("pdffonts") is None, reason="needs MiKTeX and Poppler")
def test_build_folder_compiles_to_one_clean_page(reg, sel, tmp_path):
    if any(not (B.descriptions_dir(ROOT) / f"{pr['id']}.md").exists() for pr in sel.projects):
        pytest.skip("write-ups missing")
    cfg = load_config(project_root=ROOT)
    r = B.build_folder(cfg, folder=tmp_path, slug="acme", jd_text=JD, title="Software Engineer Intern",
                       company="Acme", archetype="backend", selection=sel)
    assert r.ok, r.failures
    assert r.pages == 1
    meta = json.loads((tmp_path / "meta.json").read_text(encoding="utf-8"))
    assert meta["lane"] == "library" and len(meta["projects"]) == 3
    assert all(pr["relationship"] == "reuse" and pr["existing_repo"].startswith("https://github.com/") for pr in meta["projects"])
    assert (tmp_path / "ideal_candidate_realistic_acme.pdf").exists()
    from pipeline.verify import check_meta
    assert check_meta(tmp_path) == []


# ----------------------------------------------------------------------------- the worker, end to end

@pytest.mark.skipif(shutil.which("pdflatex") is None or shutil.which("pdffonts") is None, reason="needs MiKTeX and Poppler")
def test_library_lane_runs_through_the_worker(cfg, conn, monkeypatch, reg, sel):
    """A job forced onto the library lane: one claude call (scripted answer), a compiled 1-page PDF, DONE."""
    from pipeline import db as dbmod, worker as wk
    from pipeline.models import JobState, Listing
    if any(not (B.descriptions_dir(ROOT) / f"{pr['id']}.md").exists() for pr in sel.projects):
        pytest.skip("write-ups missing")
    shutil.copytree(ROOT / "playbooks" / "library", cfg.project_root / "playbooks" / "library", dirs_exist_ok=True)
    shutil.copytree(ROOT / "archetypes" / "backend", cfg.project_root / "archetypes" / "backend", dirs_exist_ok=True)
    cfg.tiers.enabled = True
    answer = {"projects": [{"id": pr["id"], "why": "fits", "bullets": pr["bullets"][:2]} for pr in sel.projects], "skills": {}}
    script = cfg.data_dir / "fake_script.json"
    script.write_text(json.dumps({"calls": [{"result": {"subtype": "success", "cost": 0.2, "turns": 1,
                                                         "text": json.dumps(answer)}}]}), encoding="utf-8")
    monkeypatch.setenv("FAKE_CLAUDE_SCRIPT", str(script))
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(cfg.data_dir / "calls.jsonl"))
    # the scripted answer must come from the shortlist the real code computes for this posting
    monkeypatch.setattr(L, "shortlist", lambda reg_, jd, title="", k=L.SHORTLIST_K: (
        [L.Candidate(reg_.projects[i], 1.0, set()) for i in sel.shortlist], "backend"))
    jid = dbmod.insert_job(conn, Listing(source="s", company="Acme", title="Software Engineer Intern",
                                         url="https://example.com/j/lib-1", locations=["Remote"], category="Software",
                                         terms=["Summer 2027"]), "https://example.com/j/lib-1", "f")
    dbmod.update_job(conn, jid, jd_text=JD * 5, flags=["lane:library"])
    conn.execute("UPDATE jobs SET state=? WHERE id=?", (JobState.APPROVED.value, jid))
    conn.commit()
    assert wk.run_one(cfg, jid) == JobState.DONE
    job = dbmod.job_by_id(conn, jid)
    folder = Path(job.role_folder)
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    assert meta["lane"] == "library" and meta["selection"]["source"] == "claude"
    assert [p["library_id"] for p in meta["projects"]] == sel.ids()
    assert list(folder.glob("ideal_candidate_realistic_*.pdf"))
    assert dbmod.job_cost(conn, jid) == pytest.approx(0.2)


def test_trimmed_bullets_are_dropped_from_every_record(reg, tmp_path, monkeypatch):
    """When the page only fits after dropping bullets, meta.json lists exactly what the PDF shows."""
    import copy
    from pipeline import latex
    sel3 = copy.deepcopy(L.deterministic_pick(reg, JD, title="Software Engineer Intern"))
    for pr in sel3.projects:
        pr["bullets"] = [L.plain(b.text) for b in reg.projects[pr["id"]].bullets[:3]]
    calls = []

    class CR:  # pretend the first compile overflows to 2 pages, the second fits
        def __init__(self, pages):
            self.ok, self.pages, self.warnings, self.pdf, self.log_tail, self.stderr = True, pages, [], "x.pdf", "", ""

    def fake_compile(tex, cfg, **kw):
        calls.append(tex)
        return CR(2 if len(calls) == 1 else 1)
    monkeypatch.setattr(latex, "compile_tex", fake_compile)
    monkeypatch.setattr(B, "pdf_checks", lambda pdf: [])
    if any(not (B.descriptions_dir(ROOT) / f"{pr['id']}.md").exists() for pr in sel3.projects):
        pytest.skip("write-ups missing")
    r = B.build_folder(load_config(project_root=ROOT), folder=tmp_path, slug="acme", jd_text=JD, title="SWE Intern",
                       company="Acme", archetype="backend", selection=sel3)
    meta = json.loads((tmp_path / "meta.json").read_text(encoding="utf-8"))
    last = sel3.projects[-1]["id"]
    assert r.trims == [f"dropped the third bullet of {last}"]
    claims = {p["library_id"]: p["claims"] for p in meta["projects"]}
    assert len(claims[last]) == 2 and all(len(v) == 3 for k, v in claims.items() if k != last)
    assert B.projects_section_text((tmp_path / "ideal_candidate_realistic_acme.tex").read_text(encoding="utf-8")).count("\\resumeItem{") == 8
