"""Pre-submit final check (2026-12-01, toward automatic submit).

The answer check in `audit.py` judges answers as they are chosen. This check judges the finished form as it stands
on the page right before Submit: every field read back from the live tab (`review_watch.SNAPSHOT_JS`), the page's
visible text (a Workday Review page lists every step's answers) and a screenshot, in one cheap model call. It is
one arm of the reviewer comparison Alex asked for (cheap review vs a Claude in Chrome pass on the live form).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .claude_runner import run_claude
from .config import Config
from .log import get_logger
from .paths import PLAYBOOKS_DIR

log = get_logger("final_check")

SCHEMA = {
    "type": "object", "required": ["problems"],
    "properties": {"problems": {"type": "array", "items": {
        "type": "object", "required": ["field", "value", "severity", "problem", "better_value"],
        "properties": {"field": {"type": "string"}, "value": {"type": "string"},
                       "severity": {"type": "string", "enum": ["wrong", "doubtful"]},
                       "problem": {"type": "string"},
                       "better_value": {"type": ["string", "null"]}}}}},
}


def audit_rules() -> str:
    """The standing-rules section of AUDIT.md, so both checks share one source of Alex's decisions."""
    text = (PLAYBOOKS_DIR / "AUDIT.md").read_text(encoding="utf-8")
    m = re.search(r"## Rules Alex set[^\n]*\n(.*?)\n## ", text, re.S)
    return m.group(1).strip() if m else ""


def build_prompt(*, company: str, title: str, job_context: str, requirements: str, profile_json: str,
                 truth: str, snapshot: dict, screenshots: list[Path] | None,
                 offered: dict[str, list[str]] | None = None) -> str:
    playbook = (PLAYBOOKS_DIR / "FINAL_CHECK.md").read_text(encoding="utf-8").replace("{AUDIT_RULES}", audit_rules())
    raw = snapshot.get("fields") or {}
    if isinstance(raw, dict):  # review_watch._parse shape: {key: {label, type, value}}
        fields = [{"key": k, **v} for k, v in raw.items()]
    else:  # SNAPSHOT_JS rows: [key, label, type, value]
        fields = [{"key": r[0], "label": r[1], "type": r[2], "value": r[3]} for r in raw]
    fields = [f for f in fields if f.get("type") != "submit" or f.get("value") not in ("English", "")]
    parts = [playbook, "\n---\n", f"# JOB\n{company}: {title}\n{job_context}\n"]
    if requirements:
        parts.append("# POSTING REQUIREMENTS (excerpt)\n" + requirements + "\n")
    parts += ["# PROFILE\n```json\n" + profile_json + "\n```\n", truth,
              f"# PAGE\n{snapshot.get('url', '')}\n",
              "# FIELDS\n```json\n" + json.dumps(fields, indent=1, ensure_ascii=False) + "\n```\n",
              "# PAGE TEXT\n```\n" + "\n".join(snapshot.get("lines") or [])[:20000] + "\n```\n"]
    if offered:
        # Anduril, 2026-12-02: "Boston, MA" was flagged because the posting says Waltham, MA, which the list did not
        # offer. A choice is judged against the options the form offered, never against a value it could not take.
        parts.append("# OPTIONS THE FORM OFFERED (choice questions)\nA dropdown or radio answer is wrong only when a "
                     "better option is in its list. When the ideal value is not offered, the closest offered option "
                     "(Boston for Waltham, a metro's city for its suburb) is right; never suggest a value outside the "
                     "list.\n```json\n" + json.dumps(offered, indent=1, ensure_ascii=False)[:12000] + "\n```\n")
    if screenshots:
        parts.append("# SCREENSHOTS\nThe whole page, top to bottom, in order. Read every image before answering:\n"
                     + "\n".join(f"- {p}" for p in screenshots) + "\n")
    parts.append("Return only the JSON object described under Output.")
    return "\n".join(parts)


def tile(png: Path, height: int = 1800) -> list[Path]:
    """Cut a full-page screenshot into readable tiles (a 10,000 px page shrunk to one image is unreadable)."""
    from PIL import Image
    img = Image.open(png)
    w, h = img.size
    out = []
    for i, top in enumerate(range(0, h, height)):
        p = png.with_name(f"{png.stem}_{i + 1}.png")
        img.crop((0, top, w, min(h, top + height))).save(p)
        out.append(p)
    return out


def run(cfg: Config, *, prompt: str, workdir: Path, log_path: Path, screenshots: list[Path] | None,
        model: str | None = None) -> dict[str, Any]:
    """One model call. Returns {status: clean|problems|not_run, problems, cost_usd, duration_s}."""
    model = model or str(cfg.claude.get("audit_model") or "claude-sonnet-5")
    tools = ["Read"] if screenshots else []
    try:
        res = run_claude(cfg, prompt=prompt, cwd=workdir, log_path=log_path, model=model, timeout_s=600,
                         max_turns=4 + len(screenshots or []), json_schema=SCHEMA, tools=tools, allowed_tools=tools or None,
                         permission_mode="dontAsk", setting_sources="",
                         add_dirs=[screenshots[0].parent] if screenshots else ())
    except Exception as e:  # noqa: BLE001
        log.warning("final check crashed: %s", e)
        return {"status": "not_run", "problems": [], "cost_usd": 0.0, "duration_s": 0.0, "error": str(e)}
    if not res.ok or not isinstance(res.structured_output, dict):
        return {"status": "not_run", "problems": [], "cost_usd": res.cost_usd, "duration_s": res.duration_s,
                "error": res.subtype}
    problems = [p for p in res.structured_output.get("problems") or [] if isinstance(p, dict)]
    return {"status": "problems" if problems else "clean", "problems": problems, "cost_usd": res.cost_usd,
            "duration_s": res.duration_s}
