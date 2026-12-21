"""Project library registry and keyword vocabulary (playbooks/library/, pipeline/keywords.py)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from pipeline import keywords as K

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def vocab():
    return K.load_vocab(ROOT)


# ---------------------------------------------------------------- the real registry

def test_real_registry_validates():
    reg = K.load_registry(ROOT)
    errs = K.validate(reg)
    assert errs == [], "\n".join(errs)
    assert len(reg.projects) >= 9 and len(reg.skills) >= 40


def test_library_files_have_no_em_dashes():
    for name in ("projects.yaml", "skills.yaml", "keywords.yaml"):
        text = (K.library_dir(ROOT) / name).read_text(encoding="utf-8")
        assert "—" not in text, name


def test_every_skill_and_project_term_is_in_the_vocabulary(vocab):
    reg = K.load_registry(ROOT)
    for s in reg.skills:
        assert s in vocab, s
    for p in reg.projects.values():
        for t in p.keywords:
            assert t in vocab, (p.id, t)


# ---------------------------------------------------------------- vocabulary matching

@pytest.mark.parametrize("text,term,hit", [
    ("Proficiency in C/C++ and Python", "C", True),
    ("Proficiency in C/C++ and Python", "C++", True),
    ("we raised a $600M Series C round", "C", False),
    ("experience with C# and .NET", "C#", True),
    ("experience with C# and .NET", "C", False),
    ("Java, Python, or Go", "Go", True),
    ("Golang services", "Go", True),
    ("Go to market with the team", "Go", False),
    ("Python or R for statistics", "R", True),
    ("our R&D group", "R", False),
    ("work with the rest of the team", "REST APIs", False),
    ("design RESTful services", "REST APIs", True),
    ("deploy on k8s", "Kubernetes", True),
    ("Graduating Spring/Summer 2028", "Spring Boot", False),
    ("Java with Spring Boot", "Spring Boot", True),
    ("attach your CV", "Computer Vision", False),
    ("object detection models", "Computer Vision", True),
    ("Java and JavaScript", "Java", True),
    ("JavaScript only", "Java", False),
    ("large language models", "LLMs", True),
    ("social security number", "Security", False),
    ("networking events with leaders", "Networking", False),
    ("computer networking fundamentals", "Networking", True),
    ("an embedded team member", "Embedded Systems", False),
    ("embedded software in C", "Embedded Systems", True),
])
def test_vocab_matching(vocab, text, term, hit):
    assert vocab[term].found_in(text) is hit


def test_parse_vocab_rejects_duplicates():
    with pytest.raises(ValueError):
        K.parse_vocab({"a": {"Python": []}, "b": {"Python": []}})


def test_tex_to_text_and_word_count():
    tex = r"\resumeItem{Cut \textbf{p99} latency 40\% with a \href{https://x.y}{lock-free} ring -- see \texttt{docs}}"
    plain = K.tex_to_text(tex)
    assert "40%" in plain and "lock-free" in plain and "\\" not in plain and "https" not in plain
    assert K.word_count(tex) == len(plain.split())


# ---------------------------------------------------------------- validation on a synthetic registry

def _registry(tmp_path: Path, project: dict, skills: dict | None = None) -> K.Registry:
    lib = tmp_path / "playbooks" / "library"
    lib.mkdir(parents=True)
    (lib / "keywords.yaml").write_text((K.library_dir(ROOT) / "keywords.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    repo = tmp_path / "projects" / project.get("repo", project["id"])
    (repo / "src").mkdir(parents=True)
    (repo / "docs").mkdir()
    (repo / "src" / "ring.cpp").write_text("// lock-free SPSC ring buffer\n", encoding="utf-8")
    (repo / "src" / "ingest.py").write_text("import kafka\n", encoding="utf-8")
    (repo / "docs" / "bench.txt").write_text("p99 508ns\n", encoding="utf-8")
    (lib / "projects.yaml").write_text(yaml.safe_dump({"version": "t", "projects": [project]}), encoding="utf-8")
    (lib / "skills.yaml").write_text(yaml.safe_dump({"skills": skills or {}}), encoding="utf-8")
    return K.load_registry(tmp_path)


def _project(**over) -> dict:
    p = {
        "id": "ring", "repo": "ring", "kind": "project", "title": "Lock-Free Ring", "areas": ["systems"],
        "month": "Sep. 2026", "stack": ["C++20"], "status": "active",
        "keywords": {"C++": "src/ring.cpp", "Lock-Free": "src/ring.cpp", "Python": "src/ingest.py"},
        "numbers": [{"value": "508ns p99", "source": "docs/bench.txt", "raw": "p99  508ns"}],
        "bullets": [
            {"text": "Built a lock-free SPSC ring in C++ with 508ns p99 handoff latency.", "keywords": ["C++", "Lock-Free"]},
            {"text": "Wrote the ingest side in Python.", "keywords": ["Python"]},
            {"text": "Tested the C++ ring under 4 threads.", "keywords": ["C++"]},
        ],
    }
    p.update(over)
    return p


def test_valid_synthetic_registry(tmp_path):
    assert K.validate(_registry(tmp_path, _project())) == []


def test_validate_catches_long_bullets_and_unsourced_numbers(tmp_path):
    long = " ".join(["word"] * 31) + " C++"
    p = _project(bullets=[
        {"text": long, "keywords": ["C++"]},
        {"text": "Cut C++ latency to 190ns per order.", "keywords": ["C++"]},
        {"text": "Built it in C++.", "keywords": ["C++", "Lock-Free"]},
    ])
    errs = "\n".join(K.validate(_registry(tmp_path, p)))
    assert "32 words" in errs
    assert "number 190" in errs
    assert "tagged 'Lock-Free' but the text does not say it" in errs


def test_validate_catches_missing_evidence_and_unknown_terms(tmp_path):
    p = _project(keywords={"C++": "src/ring.cpp", "Kafka": "src/missing.py", "Frobnicate": "src/ring.cpp",
                           "Docker": "src/ring.cpp"})
    errs = "\n".join(K.validate(_registry(tmp_path, p)))
    assert "evidence 'src/missing.py' not found" in errs
    assert "'Frobnicate' is not in keywords.yaml" in errs
    assert "never mentions 'Docker'" in errs           # active entries need a file that shows the term
    assert "has no evidence in this project's keywords" in errs


def test_note_excuses_a_file_that_does_not_say_the_word(tmp_path):
    p = _project(keywords={"C++": "src/ring.cpp", "Lock-Free": "src/ring.cpp", "Python": "src/ingest.py",
                           "Kafka": "src/ingest.py", "Concurrency": "src/ring.cpp :: SPSC handoff between two threads"})
    assert K.validate(_registry(tmp_path, p)) == []


def test_skill_evidence_must_point_at_a_project_that_evidences_it(tmp_path):
    skills = {
        "C++": {"group": "Languages", "evidence": ["project:ring"]},
        "Go": {"group": "Languages", "evidence": ["project:ring"]},
        "Rust": {"group": "Languages", "evidence": []},
        "Java": {"group": "Languages", "evidence": ["experience:google"]},
        "Kafka": {"group": "Messaging", "evidence": ["experience:acme_labs"]},
    }
    errs = "\n".join(K.validate(_registry(tmp_path, _project(), skills)))
    assert "skills.yaml[C++]" not in errs
    assert "skills.yaml[Go]: project ring does not list 'Go'" in errs
    assert "skills.yaml[Rust]: no evidence" in errs
    assert "skills.yaml[Java]: evidence 'experience:google'" in errs
    assert "skills.yaml[Kafka]: group 'Messaging'" in errs


# ---------------------------------------------------------------- coverage and selection

def test_coverage_splits_missing_into_claimable(vocab):
    cov = K.coverage("Built it in Python and C++.", "We want Python, C++, Kafka and Rust.", vocab, claimable={"Kafka"})
    assert cov.covered == {"Python", "C++"}
    assert cov.missing == {"Kafka", "Rust"}
    assert cov.claimable_missing == {"Kafka"}
    assert cov.ratio == pytest.approx(0.5)


def test_select_projects_is_greedy_on_new_terms(tmp_path):
    reg = _registry(tmp_path, _project())
    reg.projects["kafka-thing"] = K.Project(
        id="kafka-thing", repo="x", title="X", kind="project", areas=["backend"], month="Sep. 2026", stack=[],
        status="active", path=tmp_path, keywords={"Kafka": "a", "Python": "b", "Go": "c"}, numbers=[], bullets=[])
    jd = "Backend role: Python, Go, Kafka, and some C++."
    picks = K.select_projects(reg, jd, title="Backend Engineer Intern", k=2)
    assert [p.id for p, _ in picks] == ["kafka-thing", "ring"]
    assert picks[0][1] == {"Kafka", "Python", "Go"}
    assert picks[1][1] == {"C++"}            # Python already covered by the first pick


def test_select_bullets_prefers_new_terms(tmp_path):
    reg = _registry(tmp_path, _project())
    p = reg.projects["ring"]
    got = K.select_bullets(p, {"Python", "Lock-Free"}, n=2)
    assert {tuple(b.keywords) for b in got} == {("C++", "Lock-Free"), ("Python",)}


def test_gaps_reports_unclaimable_terms_by_area(tmp_path):
    reg = _registry(tmp_path, _project(), {"C++": {"group": "Languages", "evidence": ["project:ring"]}})
    jds = [{"title": "Backend Software Engineer Intern", "jd": "Backend services in Rust and C++ on Kubernetes."}] * 10
    res = K.gaps(reg, jds, min_share=0.5)
    terms = {t for t, _, _ in res["backend"]}
    assert {"Rust", "Kubernetes"} <= terms and "C++" not in terms
    md = K.gaps_markdown(res, jds, 30)
    assert "| Rust | 100% | 10 |" in md and "—" not in md


def test_numbers_must_quote_their_source(tmp_path):
    bad = _project(numbers=[{"value": "508ns p99", "source": "docs/bench.txt", "raw": "p99 400ns"}])
    assert "raw 'p99 400ns' does not appear in docs/bench.txt" in "\n".join(K.validate(_registry(tmp_path, bad)))
    (tmp_path / "x").mkdir()
    missing = _project(numbers=[{"value": "508ns p99", "source": "docs/bench.txt"}])
    assert "needs raw" in "\n".join(K.validate(_registry(tmp_path / "x", missing)))
