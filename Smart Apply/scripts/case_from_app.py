"""Save one real question as a permanent answer-rule test case (repeat-mistake fixes, 2026-12-16).

    python scripts/case_from_app.py APP_ID "label words" --expect "Asian" --why "iCapital 714: race if not Hispanic"
    python scripts/case_from_app.py APP_ID "label words" --keep --why "must not break: plain Hispanic question"

Writes tests/fixtures/cases/<app>_<topic>_<n>.json with the question as the form gave it (label, type, options,
section), the posting facts the rules read (pay, locations, title, the posting text) and the expected value.
`--keep` records today's answer as the expected one (a must-not-break case from a form that passed the checks).
tests/test_real_cases.py runs every case against profile.yaml; the set only grows.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from smartapply import answers, findings  # noqa: E402
from smartapply.models import Question  # noqa: E402
from smartapply.profile import load_profile  # noqa: E402

CASES = ROOT / "tests" / "fixtures" / "cases"
JOB_KEYS = ("title", "company", "pay", "locations", "location", "jd_text", "date_posted")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("app_id", type=int)
    ap.add_argument("label", help="words from the question's label (case-insensitive)")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--expect", help="the right answer (an option's exact text, or the text box value); <blank> = no answer (his, or skipped)")
    g.add_argument("--keep", action="store_true", help="today's rule answer is right: keep it as a must-not-break case")
    ap.add_argument("--why", required=True)
    a = ap.parse_args()
    conn = sqlite3.connect(ROOT / "data" / "smartapply.sqlite3")
    row = conn.execute("SELECT workdir, company FROM applications WHERE id=?", (a.app_id,)).fetchone()
    if not row:
        sys.exit(f"no application {a.app_id}")
    wd = Path(row[0])
    qs = json.loads((wd / "questions.json").read_text(encoding="utf-8"))
    qs = qs if isinstance(qs, list) else qs.get("questions") or []
    hits = [q for q in qs if a.label.lower() in str(q.get("label", "")).lower()]
    if len(hits) != 1:
        sys.exit(f"{len(hits)} questions match {a.label!r}: " + "; ".join(q["label"][:60] for q in hits[:5]))
    q = {k: hits[0].get(k) for k in ("id", "label", "type", "required", "options", "section")}
    job_all = json.loads((wd / "job.json").read_text(encoding="utf-8")) if (wd / "job.json").exists() else {}
    job = {k: job_all.get(k) for k in JOB_KEYS if job_all.get(k) not in (None, "")}
    if isinstance(job.get("jd_text"), str) and len(job["jd_text"]) > 12000:
        job["jd_text"] = job["jd_text"][:12000]
    got = answers.deterministic_answers([Question.from_dict(q)], load_profile(ROOT / "profile.yaml"), {}, job).get(q["id"])
    now = got.value if got else None
    expect = now if a.keep else (None if a.expect == "<blank>" else a.expect)
    if a.keep and now in (None, "", []):
        sys.exit("the rules give no answer today: use --expect")
    CASES.mkdir(parents=True, exist_ok=True)
    stem = f"{a.app_id}_{findings.topic_of(q['label'])}"
    n = 1 + sum(1 for _ in CASES.glob(f"{stem}_*.json"))
    out = CASES / f"{stem}_{n}.json"
    out.write_text(json.dumps({"app_id": a.app_id, "company": row[1], "why": a.why, "question": q, "job": job,
                               "expect": expect}, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{out.relative_to(ROOT)}: expect {expect!r}; today {now!r}" + ("" if now == expect else "  <- FAILS now"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
