"""One source for Alex's standing rules (2026-12-16): AUDIT.md's "Rules Alex set" section is read by the answer
check, the final check, the browser agent and Claude in Chrome. A rule added there reaches all four; a fact must not
be copied into another playbook, where it drifts."""

from __future__ import annotations

import re

from smartapply import final_check
from smartapply.adapters import agent
from smartapply.paths import PLAYBOOKS_DIR


def _section() -> str:
    text = (PLAYBOOKS_DIR / "AUDIT.md").read_text(encoding="utf-8")
    return re.search(r"## Rules Alex set[^\n]*\n(.*?)\n## ", text, re.S).group(1).strip()


def test_every_reader_gets_the_same_section():
    sec = _section()
    assert len(sec) > 2000
    assert sec in final_check.audit_rules()
    assert sec in agent._standing_rules()
    assert "{AUDIT_RULES}" in (PLAYBOOKS_DIR / "FINAL_CHECK.md").read_text(encoding="utf-8")
    src = (PLAYBOOKS_DIR.parent / "smartapply" / "adapters" / "agent.py").read_text(encoding="utf-8")
    # the browser agent and Claude in Chrome (whose context is the agent prompt) get it on every fill, not only fixes
    assert re.search(r'"# STANDING_RULES\\n[^"]*"\s*\n\s*\+ _standing_rules\(\)', src)


def test_the_rules_fixed_from_repeat_mistakes_are_in_it():
    sec = _section().lower()
    for words in ("highest education", "race", "pay in the posting text", "military", "how did you hear",
                  "not currently employed"):
        assert words in sec, words


def test_stated_facts_are_not_copied_into_other_playbooks():
    for name in ("FINAL_CHECK.md", "CHROME_LANE.md"):
        text = (PLAYBOOKS_DIR / name).read_text(encoding="utf-8").lower()
        assert "no spouse or domestic partner" not in text, name
        assert "senior-level" not in text, name
