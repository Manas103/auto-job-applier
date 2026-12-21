"""Shared fixtures: temp project root, config, DB, deterministic today, no-network guard."""

from __future__ import annotations

import json
import os
import shutil
import sys
import urllib.request
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import db as dbmod  # noqa: E402
from pipeline import util  # noqa: E402
from pipeline.config import load_config  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
FAKE_CLAUDE = Path(__file__).parent / "fake_claude" / "claude.py"
TODAY = date(2026, 8, 22)


@pytest.fixture(autouse=True)
def _fixed_today(monkeypatch):
    monkeypatch.setattr(util, "today", lambda: TODAY)
    yield


@pytest.fixture(autouse=True)
def _no_network(request, monkeypatch):
    if request.node.get_closest_marker("network"):
        if not os.environ.get("PIPELINE_NET_TESTS"):
            pytest.skip("set PIPELINE_NET_TESTS=1 to run network tests")
        yield
        return

    def _blocked(*a, **k):
        raise AssertionError("network access attempted in an offline test")

    monkeypatch.setattr(urllib.request, "urlopen", _blocked)
    yield


@pytest.fixture
def tmp_project(tmp_path):
    """A temp project root with config.json, playbooks copied, empty data/roles/projects dirs."""
    root = tmp_path / "proj with space"
    root.mkdir()
    shutil.copytree(ROOT / "playbooks", root / "playbooks")
    (root / "roles").mkdir()
    (root / "projects").mkdir()
    (root / "data").mkdir()
    index = ROOT / "roles" / "INDEX.md"
    shutil.copy(index if index.exists() else FIXTURES / "roles_INDEX.md", root / "roles" / "INDEX.md")
    cfg_data = {
        "collector": {"sources": [
            {"name": "simplify", "type": "simplify_json", "url": "https://example.invalid/simplify.json", "enabled": True},
            {"name": "vanshb03", "type": "simplify_json", "url": "https://example.invalid/vanshb03.json", "enabled": True},
            {"name": "speedyapply", "type": "speedyapply_md", "url": "https://example.invalid/README.md", "enabled": True},
        ], "seed_quiet": True},
        "claude": {"cmd": [sys.executable, str(FAKE_CLAUDE)], "model": "claude-opus-5"},
        "verify": {"compile": False, "pdflatex": "pdflatex", "pdfinfo": "pdfinfo"},
        "notify": {"enabled": False},
        "jd": {"browser_enabled": False},
        "worker": {"threads": 2, "governor_enabled": False},
        "rank": {"enabled": False},
        "tiers": {"enabled": False},
        "research": {"enabled": False},
    }
    (root / "config.json").write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")
    return root


@pytest.fixture
def cfg(tmp_project):
    return load_config(tmp_project / "config.json", project_root=tmp_project)


@pytest.fixture
def conn(cfg):
    c = dbmod.connect(cfg.db_path)
    dbmod.init_schema(c)
    yield c
    c.close()


@pytest.fixture
def fixtures_dir():
    return FIXTURES


@pytest.fixture(autouse=True)
def _no_real_pause(monkeypatch, tmp_path_factory):
    """The real Auto Job Applier/PAUSE file (applying paused) must not decide test outcomes (2026-12-15)."""
    from pipeline import fresh
    monkeypatch.setattr(fresh, "PAUSE_FILE", tmp_path_factory.mktemp("pause") / "PAUSE")


# ---- public copy: some tests need things only a running install has (your config.json, role folders, archetype
# resumes, the cloned project repos, your own ASSETS.md). Without them they skip instead of failing.
def _local_missing(item):
    name, mod = item.name, item.fspath.basename
    if mod == "test_library_build.py" and not (ROOT / "archetypes").exists():
        return "needs archetypes/ (built by the pipeline from your ASSETS.md)"
    if mod == "test_library.py" and name == "test_real_registry_validates" and not (ROOT / "projects").exists():
        return "needs the project repos cloned into projects/"
    if mod == "test_playbooks.py" and name == "test_rubric_and_assets_content" and "EXAMPLE FILE" in (ROOT / "playbooks" / "ASSETS.md").read_text(encoding="utf-8"):
        return "checks your own ASSETS.md (this one is the example)"
    if mod == "test_playbooks.py" and name == "test_index_parses_ten_rows" and not (ROOT / "roles" / "INDEX.md").exists():
        return "no roles/INDEX.md yet (it is built from your own role folders)"
    lib_example = 'version: "example"' in (ROOT / "playbooks" / "library" / "projects.yaml").read_text(encoding="utf-8")
    if mod == "test_library_lane.py" and lib_example and name in ("test_shortlist_only_active_and_area_bonus", "test_deterministic_pick_leads_with_the_overview_bullet", "test_truth_check_rejects_new_numbers_terms_dashes_and_length", "test_truth_check_rejects_projects_outside_the_shortlist_and_wrong_count"):
        return "needs a real project library (playbooks/library/projects.yaml is the example)"
    if mod == "test_playbooks.py" and name == "test_playbooks_exist_and_clean[LIBRARY.md]" and lib_example:
        return "LIBRARY.md is generated from your own PORTFOLIO.md (this one is the example)"
    if not (ROOT / "config.json").exists() and (mod in ("test_network.py", "test_verify.py") or
            name in ("test_templates_compile", "test_repo_config_builder_uses_sonnet")):
        return "needs your config.json (copy config.example.json)"
    return None


def pytest_collection_modifyitems(config, items):
    for item in items:
        why = _local_missing(item)
        if why:
            item.add_marker(pytest.mark.skip(reason=why))
