"""Windows toasts with protocol-activation buttons (the pipeline's mechanism). Toasts are the only way Smart Apply
ever gets Alex's attention; it never raises a window on its own."""

from __future__ import annotations

import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

from .config import Config
from .log import get_logger
from .paths import SCRIPTS_DIR
from .util import no_window_flags

log = get_logger("notify")
TOAST_SCRIPT = SCRIPTS_DIR / "toast.ps1"


def dashboard_url(cfg: Config, path: str = "/") -> str:
    return f"http://{cfg.dashboard.host}:{cfg.dashboard.port}{path}"


def build_toast_xml(title: str, body: str, *, launch: str, actions: list[tuple[str, str]] = (),
                    attribution: str = "Smart Apply", sound: str = "ms-winsoundevent:Notification.Default") -> str:
    # short and self-dismissing (Alex, 2026-12-02: "I only want them to last for a little bit"); "reminder" kept
    # them on screen until clicked. Missed ones stay in the Action Center.
    toast = ET.Element("toast", {"duration": "short", "activationType": "protocol", "launch": launch})
    visual = ET.SubElement(toast, "visual")
    binding = ET.SubElement(visual, "binding", {"template": "ToastGeneric"})
    t1 = ET.SubElement(binding, "text", {"hint-maxLines": "2"})
    t1.text = title
    t2 = ET.SubElement(binding, "text")
    t2.text = body
    t3 = ET.SubElement(binding, "text", {"placement": "attribution"})
    t3.text = attribution
    if actions:
        acts = ET.SubElement(toast, "actions")
        for label, url in actions[:5]:
            ET.SubElement(acts, "action", {"content": label, "activationType": "protocol", "arguments": url})
    ET.SubElement(toast, "audio", {"src": sound})
    return ET.tostring(toast, encoding="unicode")


def in_quiet_hours(cfg: Config, now: datetime | None = None) -> bool:
    qh = cfg.notify.get("quiet_hours")
    if not qh:
        return False
    start, end = str(qh.get("start", "")), str(qh.get("end", ""))
    if not start or not end:
        return False
    hm = (now or datetime.now()).strftime("%H:%M")
    if start <= end:
        return start <= hm < end
    return hm >= start or hm < end


def toast(cfg: Config, title: str, body: str, *, actions: list[tuple[str, str]] = (), tag: str = "smartapply",
          launch: str | None = None, respect_quiet_hours: bool = True) -> bool:
    if not bool(cfg.notify.get("enabled", True)):
        return False
    if respect_quiet_hours and in_quiet_hours(cfg):
        log.info("quiet hours: toast suppressed (%s)", title)
        return False
    cfg.toasts_dir.mkdir(parents=True, exist_ok=True)
    xml_path = cfg.toasts_dir / f"{tag}.xml"
    xml_path.write_text(build_toast_xml(title, body, launch=launch or dashboard_url(cfg), actions=actions), encoding="utf-8")
    argv = [str(cfg.notify.powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", str(TOAST_SCRIPT), "-XmlPath", str(xml_path), "-AppId", str(cfg.notify.app_id),
            "-Tag", tag, "-Group", "smartapply"]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30, creationflags=no_window_flags())
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("toast error: %s", e)
        return False
    if proc.returncode != 0:
        log.warning("toast failed rc=%s: %s", proc.returncode, (proc.stderr or "")[:400])
        return False
    return True


def batch_ready_toast(cfg: Config, ready: int, needs_human: int) -> bool:
    body = f"{ready} application(s) filled and waiting for review"
    if needs_human:
        body += f"; {needs_human} need your input"
    return toast(cfg, "Smart Apply: batch ready", body, tag="batch",
                 actions=[("Open review window", dashboard_url(cfg, "/open-review")),
                          ("Show list", dashboard_url(cfg, "/review"))])


# ---------------------------------------------------------------- apply-on-release (2026-12-02)

def _job(app) -> str:
    return f"{app.company}: {(app.title or '')[:60]}"


def submitted_toast(cfg: Config, app) -> bool:
    """One per automatic submit (Alex, 2026-12-02), so a mistake would be seen the same day."""
    return toast(cfg, "Submitted", _job(app), tag=f"sub{app.id}", respect_quiet_hours=True,
                 actions=[("Show", dashboard_url(cfg, f"/app/{app.id}"))])


def held_toast(cfg: Config, app, reason: str) -> bool:
    return toast(cfg, "Held for you", f"{_job(app)}\n{reason[:120]}", tag=f"held{app.id}",
                 actions=[("Show", dashboard_url(cfg, f"/app/{app.id}"))])


def need_you_toast(cfg: Config, app, kind: str) -> bool:
    """A window just came up on the side monitor for a step only Alex can do. Always shown (he is at the computer:
    presence decided that), quiet hours or not."""
    body = {"captcha": "Solve the CAPTCHA, then click Submit.",
            "code": "The code is on your clipboard: Ctrl+V, then Enter."}.get(kind, "Needs you.")
    return toast(cfg, f"{'CAPTCHA' if kind == 'captcha' else 'Email code'}: {app.company}", body,
                 tag=f"need{app.id}", respect_quiet_hours=False)


def unconfirmed_toast(cfg: Config, app) -> bool:
    return toast(cfg, "No confirmation mail", f"{_job(app)}\nSubmitted 24 h ago, no confirmation yet: check it.",
                 tag=f"unconf{app.id}", actions=[("Show", dashboard_url(cfg, f"/app/{app.id}"))])


def questions_toast(cfg: Config, n: int, minutes: int | None = None) -> bool:
    """The one daily toast for questions only Alex can answer (questions_inbox.daily_toast); opens the home page."""
    about = f", about {minutes} min" if minutes else ""
    return toast(cfg, f"{n} question{'s' if n != 1 else ''} waiting{about}",
                 "Answer once on the home page; the waiting jobs refill on their own.", tag="questions",
                 launch=dashboard_url(cfg, "/#questions"), actions=[("Answer", dashboard_url(cfg, "/#questions"))])


def blocked_question_toast(cfg: Config, company: str, title: str, tier: str, label: str) -> bool:
    """An S/A application stopped on one of his questions (questions_inbox.maybe_toast_blocked): shown at once."""
    body = f"{company}: {(title or '')[:50]}\n{label[:110]}" if label else f"{company}: {(title or '')[:60]}"
    return toast(cfg, f"{tier}-tier job waiting on your answer", body, tag="qblocked",
                 launch=dashboard_url(cfg, "/#questions"), actions=[("Answer", dashboard_url(cfg, "/#questions"))])


def summary_toast(cfg: Config, lines: list[str]) -> bool:
    return toast(cfg, "Smart Apply today", "\n".join(lines)[:240], tag="summary",
                 actions=[("Open", dashboard_url(cfg, "/"))])
