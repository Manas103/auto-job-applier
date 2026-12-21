"""CLI: python -m smartapply <command>.

Under pythonw (the scheduled task) there is no stdout, so both streams are pointed at a log first, exactly as
Archon does; otherwise a bare print would kill the daemon silently.
"""

from __future__ import annotations

import sys
from pathlib import Path

_LOG_DIR = Path(__file__).resolve().parents[1] / "data" / "logs"


def _redirect_to_log() -> None:
    try:
        _LOG_DIR.mkdir(parents=True, exist_ok=True)
        f = _LOG_DIR / "pythonw.log"
        if f.exists() and f.stat().st_size > 2_000_000:
            f.replace(f.with_suffix(".log.1"))
        stream = f.open("a", encoding="utf-8", errors="replace", buffering=1)
        sys.stdout = stream
        sys.stderr = stream
    except OSError:
        import io
        sys.stdout = sys.stderr = io.StringIO()


if sys.stdout is None or sys.stderr is None:
    _redirect_to_log()

import argparse  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import signal  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402

from . import db, intake, tracker  # noqa: E402
from .config import Config, load_config  # noqa: E402
from .log import get_logger, setup_logging  # noqa: E402
from .models import Application, AppState  # noqa: E402
from .paths import PROJECT_ROOT  # noqa: E402
from .profile import Profile, load_profile, save_profile, seed_from_assets  # noqa: E402
from .util import no_window_flags  # noqa: E402

log = get_logger("cli")


def _cfg(args) -> Config:
    path = Path(args.config) if getattr(args, "config", None) else None
    cfg = load_config(path)
    setup_logging(cfg.logs_dir, str(cfg.log_level), quiet=bool(getattr(args, "quiet", False)))
    return cfg


def _profile(cfg: Config, *, required: bool = True) -> Profile | None:
    if cfg.profile_path.exists():
        return load_profile(cfg.profile_path)
    if required:
        print(f"profile not found at {cfg.profile_path}; run `python -m smartapply setup` first")
        sys.exit(2)
    return None


# ---------------------------------------------------------------- commands

def cmd_setup(args) -> int:
    cfg = _cfg(args)
    assets = cfg.pipeline_root_path / "playbooks" / "ASSETS.md"
    if cfg.profile_path.exists() and not args.reset:
        profile = load_profile(cfg.profile_path)
        print(f"loaded existing profile {cfg.profile_path}")
    else:
        profile = seed_from_assets(assets if assets.exists() else None)
        print(f"seeded profile from {assets if assets.exists() else 'built-in defaults'}")
    missing = profile.missing()
    if args.non_interactive or not missing:
        save_profile(profile, cfg.profile_path)
        print(f"saved {cfg.profile_path}; missing: {missing or 'nothing'}")
        return 0
    print("A few facts ASSETS.md does not carry. Press Enter to keep the current value.")

    def ask(label: str, cur: str) -> str:
        v = input(f"  {label} [{cur}]: ").strip()
        return v or cur

    a = profile.address
    if "address" in missing:
        a.street = ask("Street address", a.street)
        a.street2 = ask("Apt / line 2", a.street2)
        a.city = ask("City", a.city)
        a.state = ask("State (2 letters)", a.state).upper()
        a.state_name = ask("State (full name)", a.state_name)
        a.zip = ask("ZIP", a.zip)
    profile.preferred_name = ask("Preferred first name (blank = same)", profile.preferred_name)
    profile.portfolio = ask("Portfolio / website URL (blank = none)", profile.portfolio)
    if any(m.startswith("eeo") for m in missing):
        print("Voluntary self-identification. Any answer including 'Decline to self-identify' is fine; the filler never guesses these.")
        e = profile.eeo
        e.gender = ask("Gender (Male / Female / Non-binary / Decline to self-identify)", e.gender)
        e.hispanic_latino = ask("Hispanic or Latino? (Yes / No / Decline to self-identify)", e.hispanic_latino)
        e.ethnicity = ask("Race/ethnicity (e.g. Asian / Decline to self-identify)", e.ethnicity)
        e.veteran = ask("Veteran status (I am not a protected veteran / Decline to self-identify)", e.veteran)
        e.disability = ask("Disability (No, I do not have a disability / Yes / I do not want to answer)", e.disability)
        e.signature_name = ask("Typed name for the CC-305 disability form signature", e.signature_name or profile.full_name)
    d = profile.defaults
    d.availability = ask("Availability sentence", d.availability)
    d.how_heard = ask("'How did you hear about us' default category", d.how_heard)
    d.how_heard_detail = ask("'How did you hear' detail", d.how_heard_detail)
    save_profile(profile, cfg.profile_path)
    print(f"saved {cfg.profile_path}")
    return 0


def doctor_checks(cfg: Config) -> list[tuple[str, bool, str]]:
    from .browser.chrome import Chrome
    from .claude_runner import claude_available, claude_version
    checks: list[tuple[str, bool, str]] = []
    checks.append(("pipeline DB", cfg.pipeline_db_path.exists(), str(cfg.pipeline_db_path)))
    try:
        with intake.open_pipeline_db(cfg) as p:
            n = len(intake.candidate_jobs(p))
            tok = intake.pipeline_csrf_token(p)
        checks.append(("pipeline candidates", True, f"{n} done jobs not yet applied; csrf {'ok' if tok else 'MISSING'}"))
    except Exception as e:  # noqa: BLE001
        checks.append(("pipeline candidates", False, str(e)))
    env = cfg.archon_env_path
    ok_env = env.exists()
    gmail = False
    if ok_env:
        txt = env.read_text(encoding="utf-8", errors="replace")
        gmail = "GMAIL_ADDRESS=" in txt and "GMAIL_APP_PASSWORD=" in txt
    checks.append(("Archon .env (Gmail IMAP)", ok_env and gmail, str(env)))
    if ok_env and gmail and getattr(cfg, "doctor_mail_login", True):
        try:
            from . import mail as _mail
            n = len(_mail.fetch_recent(cfg, days=1, limit=1, want=lambda f, s_: False))
            checks.append(("Gmail IMAP login (read-only)", True, f"ok, {n} recent message(s) listed"))
        except Exception as e:  # noqa: BLE001
            checks.append(("Gmail IMAP login (read-only)", False, str(e)[:120]))
    checks.append(("profile.yaml", cfg.profile_path.exists(), str(cfg.profile_path)))
    if cfg.profile_path.exists():
        try:
            miss = load_profile(cfg.profile_path).missing()
            checks.append(("profile complete", not miss, ", ".join(miss) or "all fields present"))
        except Exception as e:  # noqa: BLE001
            checks.append(("profile complete", False, str(e)))
    chrome = Chrome(cfg)
    checks.append(("chrome.exe", chrome.exe.exists(), str(chrome.exe)))
    port = chrome.devtools_port()
    checks.append(("SmartApply Chrome running", port is not None, f"port {port}" if port else f"profile {chrome.profile_dir}"))
    checks.append(("claude CLI", claude_available(cfg), claude_version(cfg) if claude_available(cfg) else str(cfg.claude.cmd)))
    try:
        import playwright  # noqa: F401
        checks.append(("playwright", True, "importable"))
    except Exception as e:  # noqa: BLE001
        checks.append(("playwright", False, str(e)))
    try:
        import keyring
        checks.append(("keyring backend", True, str(keyring.get_keyring())))
    except Exception as e:  # noqa: BLE001
        checks.append(("keyring backend", False, str(e)))
    checks.append(("data dir", True, str(cfg.data_dir)))
    return checks


def cmd_doctor(args) -> int:
    cfg = _cfg(args)
    bad = 0
    for name, ok, detail in doctor_checks(cfg):
        print(f"[{'ok ' if ok else 'BAD'}] {name}: {detail}")
        bad += 0 if ok else 1
    if getattr(args, "agent", False):
        from .adapters.agent import self_test
        print("running the browser agent self-test (one real claude -p run, a few cents)...")
        out = self_test(cfg, keep_tab=bool(getattr(args, "keep_tab", False)))
        print(json.dumps(out, indent=2, default=str))
        print(f"[{'ok ' if out['ok'] else 'BAD'}] browser agent self-test: tools={out.get('tools')} "
              f"submit_refused={out.get('submit_refused')} filled={out.get('filled_ok')} cost=${out.get('cost_usd', 0):.2f}")
        bad += 0 if out["ok"] else 1
    return 1 if bad else 0


def cmd_queue(args) -> int:
    cfg = _cfg(args)
    profile = _profile(cfg)
    conn = db.connect(cfg.db_path)
    if args.add:
        with intake.open_pipeline_db(cfg) as pconn:
            for jid in args.add:
                job = intake.pipeline_job(pconn, int(jid))
                if job is None:
                    print(f"pipeline job {jid} not found")
                    continue
                try:
                    app = intake.enqueue_job(conn, cfg, job, profile_resume_name=profile.resume_filename)
                    print(f"queued app {app.id}: {app.company} ({app.ats}) -> {app.workdir}")
                except ValueError as e:
                    print(f"skip: {e}")
        return 0
    if args.candidates:
        queued = {r["job_id"] for r in db.all_applications(conn)}
        with intake.open_pipeline_db(cfg) as pconn:
            rows = [r for r in intake.candidate_jobs(pconn) if int(r["id"]) not in queued]
        for r in rows[: args.limit]:
            print(f"{r['id']:>6}  {r['ats'] or '?':<12} {r['company'][:28]:<28} {r['title'][:60]}")
        print(f"{len(rows)} candidates")
        return 0
    for r in db.all_applications(conn):
        a = Application.from_row(r)
        print(f"{a.id:>4} job {a.job_id:>6} {a.state.value:<17} {a.ats or '?':<12} {a.company[:28]:<28} {a.title[:50]} {a.reason or ''}")
    return 0


def cmd_fill(args) -> int:
    cfg = _cfg(args)
    profile = _profile(cfg)
    conn = db.connect(cfg.db_path)
    row = db.application_by_job(conn, int(args.job_id))
    if row is None:
        with intake.open_pipeline_db(cfg) as pconn:
            job = intake.pipeline_job(pconn, int(args.job_id))
        if job is None:
            print(f"pipeline job {args.job_id} not found")
            return 2
        app = intake.enqueue_job(conn, cfg, job, profile_resume_name=profile.resume_filename)
    else:
        app = Application.from_row(row)
    if app.state == AppState.SELF_APPLY:
        print(f"job {app.job_id} ({app.company}) is marked do-it-yourself; `smartapply self --undo {app.job_id}` to fill it again")
        return 2
    if args.dry_run:
        from .filler import dry_run
        rep = dry_run(cfg, conn, app, profile, keep_tab=not args.close_tab)
        print(json.dumps(rep.to_dict(), indent=2))
        print("DRY RUN " + ("PASSED" if rep.ok else "FAILED"))
        return 0 if rep.ok else 1
    from .browser.chrome import Chrome
    from .filler import fill_application
    report = fill_application(cfg, conn, app, profile, Chrome(cfg), use_claude=not args.no_claude,
                              redo_answers=args.redo_answers)
    print(json.dumps(report.to_dict(), indent=2))
    print(f"RESULT: {report.status}" + (f" ({report.reason})" if report.reason else ""))
    return 0 if report.status == "ready_for_review" else 1


def _other_fill_running() -> int | None:
    """pid of another `smartapply fill` / `batch` process, else None (two fill streams fight over Chrome's
    DevToolsActivePort and close each other's tabs)."""
    import re
    try:
        import psutil
    except ImportError:
        return None
    me = os.getpid()
    pat = re.compile(r"smartapply\s.*\b(batch|fill)(\s|$)")
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            if p.info["pid"] == me or not (p.info["name"] or "").lower().startswith("python"):
                continue
            if pat.search(" ".join(p.info["cmdline"] or [])):
                return int(p.info["pid"])
        except (psutil.Error, TypeError):
            continue
    return None


def cmd_batch(args) -> int:
    """Fill the next N pipeline jobs that have an adapter, one after another, then toast once."""
    cfg = _cfg(args)
    profile = _profile(cfg)
    conn = db.connect(cfg.db_path)
    from .batch import pick_candidates, run_batch, summary_lines, to_dicts
    n = int(args.n or cfg.batch.size)
    ids = [int(x) for x in (args.ids or [])]
    if args.skip_if_busy and not args.list:
        other = _other_fill_running()
        if other:
            log.info("batch skipped: another fill is running (pid %s)", other)
            print(f"skipped: another fill is running (pid {other})")
            return 0
    if args.list:
        rows = pick_candidates(cfg, conn, n=n, ats_filter=args.ats or None, job_ids=ids or None,
                               include_agent=False if args.no_agent else None, fresh_only=args.fresh)
        for r in rows:
            print(f"{r['id']:>6}  {(r['ats'] or intake.detect_ats(r['url'])[0] or '?'):<11} {r['company'][:28]:<28} {r['title'][:60]}")
        print(f"{len(rows)} job(s) would be filled")
        return 0
    from .browser.chrome import Chrome
    items = run_batch(cfg, conn, profile, Chrome(cfg), n=n, ats_filter=args.ats or None, job_ids=ids or None,
                      use_claude=not args.no_claude, notify=not args.no_toast,
                      include_agent=False if args.no_agent else None, fresh_only=args.fresh)
    for line in summary_lines(items):
        print(line)
    if args.json:
        print(json.dumps(to_dicts(items), indent=2))
    ready = sum(1 for i in items if i.status == "ready_for_review")
    nh = sum(1 for i in items if i.status == "needs_human")
    print(f"BATCH: {len(items)} filled, {ready} ready for review, {nh} need your input; run `python -m smartapply review`")
    return 0 if items else 1


def cmd_prefetch(args) -> int:
    cfg = _cfg(args)
    profile = _profile(cfg)
    conn = db.connect(cfg.db_path)
    from .filler import stage_prefetch
    row = db.application_by_job(conn, int(args.job_id))
    if row is None:
        with intake.open_pipeline_db(cfg) as pconn:
            job = intake.pipeline_job(pconn, int(args.job_id))
        if job is None:
            print("pipeline job not found")
            return 2
        app = intake.enqueue_job(conn, cfg, job, profile_resume_name=profile.resume_filename)
    else:
        app = Application.from_row(row)
    qs = stage_prefetch(cfg, conn, app)
    if qs is None:
        print("no prefetcher for", app.ats)
        return 1
    for q in qs:
        opts = f" options={q.options[:6]}" if q.options else ""
        print(f"[{'req' if q.required else 'opt'}] {q.type:<11} {q.id:<24} {q.label[:70]!r}{opts}")
    print(f"{len(qs)} questions -> {app.questions_path}")
    return 0


def cmd_draft(args) -> int:
    cfg = _cfg(args)
    profile = _profile(cfg)
    conn = db.connect(cfg.db_path)
    from .filler import load_questions, stage_draft
    row = db.application_by_job(conn, int(args.job_id))
    if row is None:
        print("queue and prefetch the job first")
        return 2
    app = Application.from_row(row)
    qs = load_questions(app)
    if not qs:
        print("no questions.json; run prefetch first")
        return 2
    if app.state not in (AppState.PREFETCHED,):
        tracker.transition(conn, app.id, AppState.PREFETCHED, "redraft")
    packet = stage_draft(cfg, conn, app, profile, qs, use_claude=not args.no_claude)
    for qid, a in packet.answers.items():
        v = a.value if a.value is None or len(str(a.value)) < 90 else str(a.value)[:87] + "..."
        print(f"{a.source:<11} {qid:<24} {v!r}" + (f"  NEEDS HUMAN: {a.needs_human}" if a.needs_human else ""))
    print(f"unanswered required: {packet.unanswered_required}; claude cost ${packet.claude_cost_usd:.3f}")
    return 0


def cmd_review(args) -> int:
    """Bring the SmartApply window on-screen and list what is waiting. Alex asked, so focus is allowed here."""
    cfg = _cfg(args)
    from playwright.sync_api import sync_playwright

    from .browser.chrome import Chrome
    conn = db.connect(cfg.db_path)
    chrome = Chrome(cfg)
    if not chrome.is_running():
        print("SmartApply Chrome is not running; nothing to review")
        return 1
    with sync_playwright() as pw:
        b = chrome.attach(pw)
        tids = chrome.unpark_all(b)
        if tids:
            page = chrome.page_for_target(b, tids[0])
            if page is not None:
                page.bring_to_front()
        b.close()
    for r in db.applications_in_states(conn, ("ready_for_review", "needs_human")):
        a = Application.from_row(r)
        print(f"{a.state.value:<17} {a.company[:28]:<28} {a.title[:45]:<45} {a.reason or ''}")
    if args.park:
        with sync_playwright() as pw:
            b = chrome.attach(pw)
            chrome.park_all(b)
            b.close()
    return 0


def cmd_applied(args) -> int:
    """Mark an application applied: in the pipeline (its dashboard route) and here."""
    cfg = _cfg(args)
    conn = db.connect(cfg.db_path)
    from .applied import mark_applied
    row = db.application_by_job(conn, int(args.job_id))
    if row is None:
        print("no application for that pipeline job here")
        return 2
    ok = mark_applied(conn, cfg, int(row["id"]), source="cli")
    print("applied recorded; pipeline dashboard " + ("updated" if ok else "NOT reachable (will retry when serve runs)"))
    return 0


def cmd_self(args) -> int:
    """Jobs Alex applies to by hand: mark them (a packet folder is written for each), list them, or undo."""
    cfg = _cfg(args)
    conn = db.connect(cfg.db_path)
    from . import selfapply
    if args.undo:
        for jid in args.job_ids:
            row = db.application_by_job(conn, int(jid))
            if row is None or row["state"] != AppState.SELF_APPLY.value:
                print(f"job {jid}: not marked do-it-yourself")
                continue
            tracker.transition(conn, int(row["id"]), AppState.QUEUED, "self_apply_undone")
            print(f"job {jid}: back in the fill queue")
        return 0
    if not args.job_ids:
        apps = selfapply.self_apply_list(conn)
        for a in apps:
            print(f"{a.job_id:>6}  {a.company[:28]:<28} {a.title[:50]:<50} {a.reason or ''}")
            print(f"        {selfapply.packet_dir(cfg, a)}")
        print(f"{len(apps)} job(s) for you to apply to yourself; packets in {selfapply.packets_dir(cfg)}")
        return 0
    profile = _profile(cfg)
    for jid in args.job_ids:
        try:
            app, folder = selfapply.mark_self_apply(cfg, conn, profile, int(jid), args.reason)
        except (ValueError, FileNotFoundError) as e:
            print(f"job {jid}: {e}")
            continue
        print(f"job {jid} ({app.company}): marked do-it-yourself -> {folder}")
    return 0


def cmd_memory(args) -> int:
    """List the confirmed answers reused across applications, or forget one."""
    cfg = _cfg(args)
    conn = db.connect(cfg.db_path)
    if args.forget:
        ok = db.forget_answer(conn, int(args.forget))
        print("forgotten" if ok else "no such memory id")
        return 0 if ok else 2
    rows = db.recall_answers(conn)
    if not rows:
        print("no remembered answers yet (they are stored when you mark an application applied)")
        return 0
    for r in rows:
        ans = str(r["answer"]).replace("\n", " ")
        print(f"{r['id']:>4}  {r['created_at'][:10]}  {r['question'][:70]}")
        print(f"      -> {ans[:160]}")
    return 0


def cmd_trust(args) -> int:
    """Measured accuracy per ATS: reviews compared, clean streak, what Alex changed (review_watch)."""
    cfg = _cfg(args)
    conn = db.connect(cfg.db_path)
    from .review_watch import trust_stats
    from .submit import settings
    s = settings(cfg)
    stats = trust_stats(conn)
    print(f"automatic submit: enabled for {s['enabled_ats'] or 'nothing'} (mode {s.get('mode')}); the clean streak is "
          f"measured, not required (Alex 2026-12-02)")
    if not stats:
        print("no measured reviews yet: they are recorded when a [SUBMIT] tab you submitted is marked applied")
    for ats, st in sorted(stats.items()):
        print(f"  {ats:<16} measured {st['measured']:>3}  clean streak {st['clean_streak']:>3}  "
              f"reviews with changes {st['reviews_with_changes']:>3}  fields changed {st['changed']:>3}  "
              f"auto-submitted {st['auto_submitted']:>3}")
    if args.changes:
        for r in conn.execute("SELECT c.*, a.company FROM corrections c JOIN applications a ON a.id=c.app_id "
                              "WHERE c.kind != 'added' ORDER BY c.id DESC LIMIT ?", (int(args.changes),)):
            print(f"  {r['ts'][:10]} {r['company'][:20]:<20} {r['label'][:50]!r}: {r['before'][:40]!r} -> {r['after'][:40]!r}")
    return 0


def cmd_rescue_ab(args) -> int:
    """The cleanup A/B test (Alex 2026-12-03): arm A = current gate, arm B = wide cleanup."""
    cfg = _cfg(args)
    conn = db.connect(cfg.db_path)
    from . import rescue_ab
    s = rescue_ab.settings(cfg)
    r = rescue_ab.report(conn)
    print(f"cleanup A/B test: {'on' if s['enabled'] else 'off'}, {s['per_arm']} stuck applications per arm")
    print(f"{'':<29}{'A (current)':>14}{'B (wide)':>14}")
    labels = [("stuck applications", "stuck"), ("cleanup runs", "rescue_runs"),
              ("freed (Review or sent)", "freed_without_him"), ("freed %", "freed_pct"),
              ("submitted automatically", "submitted_automatically"), ("answer-check flags", "answer_check_flags"),
              ("  freed only by check fix", "freed_after_check_fix"),
              ("held by pre-submit checks", "held_by_checks"), ("his corrections", "his_corrections"),
              ("usage, % of week", "usage_pct"), ("agent minutes", "minutes")]
    for label, k in labels:
        print(f"  {label:<27}{r['summary']['A'][k]!s:>14}{r['summary']['B'][k]!s:>14}")
    if args.rows:
        for row in r["rows"]:
            print(f"  {row['arm']} {row['app']:>4} {str(row['company'])[:18]:<18} {str(row['ats'] or '-'):<10} "
                  f"runs {row['rescue_runs']}  {row['usage_pct']:.3f}%  {row['result']}"
                  + ("  (after a check fix)" if row.get("check_fix") else ""))
    return 0


def cmd_wake(args) -> int:
    """Night wake (scheduled task AutoJobApplierWake): keep the PC awake while the serve processes catch up."""
    cfg = _cfg(args)
    from . import power

    def busy() -> bool:
        try:
            conn = db.connect(cfg.db_path)
            return conn.execute("SELECT 1 FROM applications WHERE state IN ('filling','prefetched','drafted') OR "
                                "(state='queued' AND updated_at > datetime('now','-2 hours')) LIMIT 1").fetchone() is not None
        except Exception:  # noqa: BLE001
            return False
    held = power.stay_awake(float(args.minutes), busy=busy)
    log.info("night wake: held the system awake %.1f min", held)
    return 0


def cmd_repeats(args) -> int:
    """Repeat mistakes (Alex, 2026-12-16): check findings that share a topic and the part that wrote them, on two or
    more applications. Each is fixed in its rule with tests from the real cases; read this at the start of a session."""
    cfg = _cfg(args)
    conn = db.connect(cfg.db_path)
    from . import findings
    if args.set:
        key, status = args.set
        findings.set_status(conn, key, status, commit=args.commit or "", note=args.note or "")
        print(f"{key}: {status}")
        return 0
    if args.weekly:
        print(f"{'week of':<11} {'forms':>5} {'held':>5} {'held/100':>9} {'finds/100':>10} {'check %':>8} {'fix %':>6}")
        for w in findings.weekly(conn, weeks=args.weeks):
            hp = "-" if w["held_per_100"] is None else f"{w['held_per_100']:.1f}"
            fp = "-" if w["findings_per_100"] is None else f"{w['findings_per_100']:.1f}"
            print(f"{w['week']:<11} {w['forms_checked']:>5} {w['held']:>5} {hp:>9} {fp:>10} "
                  f"{w['check_usage_pct']:>7.2f}% {w['fix_usage_pct']:>5.2f}%")
        return 0
    groups = findings.repeats(conn, days=args.days, include_closed=args.all)
    print(f"{len(groups)} repeat mistake(s) in the last {args.days} days (2+ applications each)")
    for g in groups:
        print(f"\n[{g['status']}] {g['key']}  ({g['producer_label']})")
        print(f"  {g['apps']} apps, {g['findings']} findings; fix pass cleared {g['fixed_by_fix_pass']}, held again "
              f"{g['held_again']}; fix passes {g['fix_usage_pct']:.2f}% of week; last {g['last'][:16]}")
        print(f"  apps {', '.join(str(a) for a in g['app_ids'][:12])}: {', '.join(g['companies'][:6])}")
        for e in g["examples"][: args.examples]:
            print(f"   - {e['company'][:18]} ({e['app_id']}) {e['field'][:60]!r} = {e['value'][:50]!r}")
            print(f"       {e['problem'][:150]}")
        if g["commit"] or g["note"]:
            print(f"  {g['commit']} {g['note']}")
    return 0


def cmd_sa_fallback(args) -> int:
    """The Claude in Chrome routes (Alex 2026-12-15, every tier after the 8-stop test): Smart Apply stops redone by
    Claude in Chrome from the start, and other sites sent straight to it."""
    cfg = _cfg(args)
    conn = db.connect(cfg.db_path)
    from . import sa_fallback
    s = sa_fallback.settings(cfg)
    limit = s["max_jobs"] or "no limit"
    for title, rows, with_why in (("Smart Apply first, then Claude in Chrome", sa_fallback.rows(conn), True),
                                  ("Straight to Claude in Chrome (other sites)", sa_fallback.direct_rows(conn), False)):
        sent = sum(1 for r in rows if r["sent"])
        print(f"{title}: {'on' if s['enabled'] and (with_why or s.get('direct')) else 'off'}, {len(rows)} jobs "
              f"({limit if with_why else 'newest 40'}), {sent} sent, {sum(r['usage_pct'] for r in rows):.2f}% of week")
        for r in rows:
            why = f"SA: {str(r['sa_reason'])[:40]:<40} " if with_why else ""
            print(f"  {r['app']:>5} {str(r['company'])[:20]:<20} {str(r['ats'] or '-'):<11} {why}"
                  f"-> {'SENT' if r['sent'] else r['state']} {str(r['reason'] or '')[:30]} {r['usage_pct']:.2f}%")
    return 0


def cmd_cic_test(args) -> int:
    """The Claude in Chrome speed test (Alex 2026-12-15): A improved CiC / B split / C Smart Apply, per site group."""
    cfg = _cfg(args)
    conn = db.connect(cfg.db_path)
    from . import cic_test, trial_review
    s = cic_test.settings(cfg)
    if args.go:
        from .chrome_lane import _gate_and_submit
        from .util import read_json
        app = tracker.load(conn, int(args.go))
        snap = read_json(Path(app.workdir) / "chrome_snapshot.json", None) or {}
        tracker.note(conn, app.id, cic_test.MEASURED_EVENT, {"by": "claude after reading every answer", "go": True})
        print(app.id, app.company, "->", _gate_and_submit(cfg, conn, app, load_profile(cfg.profile_path), snap))
        return 0
    if args.measured:
        tracker.note(conn, int(args.measured), cic_test.MEASURED_EVENT, {"by": "claude", "go": False})
        print("measure run", args.measured, "marked read; its cell takes jobs again")
        return 0
    if args.reads:
        rows = cic_test.compare_reads(Path(tracker.load(conn, int(args.reads)).workdir))
        stale = [r for r in rows if r.get("stale")]
        if stale:
            print(f"{len(stale)} fields not scored: the page read was taken before the page was filled "
                  f"({', '.join(sorted({str(r['page']) for r in stale}))})")
        rows = [r for r in rows if not r.get("stale")]
        bad_t = [r for r in rows if not r["text_ok"]]
        bad_s = [r for r in rows if not r["screenshot_ok"]]
        print(f"{len(rows)} fields compared: text wrong {len(bad_t)}, screenshot wrong {len(bad_s)}")
        for r in rows:
            if not (r["text_ok"] and r["screenshot_ok"]):
                print(f"  {str(r['page'])[:18]:<18} {str(r['kind'])[:9]:<9} {str(r['label'])[:40]:<40} truth={str(r['truth'])[:28]!r} "
                      f"text={str(r['text'])[:24]!r} shot={str(r['screenshot'])[:24]!r}")
        return 0
    r = cic_test.report(conn)
    print(f"Speed test: {'on' if cic_test.active(cfg, conn) else 'off'} (config {'enabled' if s['enabled'] else 'disabled'}), "
          f"{r['n']} jobs, {s['per_cell']} per cell, playbook {cic_test.PLAYBOOK_VERSION}")
    for cell, c in r["cells"].items():
        print(f"  {cell:<18} n {c['n']}  review {c['reached_review']}  sent {c['submitted']}  mail {c['confirmed_by_mail']}  "
              f"held {c['held_by_checks']}  median {c['median_minutes_to_review']} min / {c['median_turns']} turns / "
              f"{c['median_screenshots']} shots  {c['usage_pct']:.2f}% of week")
    if args.rows:
        for x in r["rows"]:
            print(f"  {x['app']:>5} {x['group']}/{x['setup']}{'*' if x['measure'] else ' '} {str(x['company'])[:18]:<18} "
                  f"{x['state']:<16} {'SENT' if x['submitted'] else '':<4} {x['minutes_to_review'] or '':>5} min  "
                  f"{x['turns']:>3} turns  {x['usage_pct']:.3f}%  shots {x.get('n_screenshots', '-')}  "
                  f"batches {x.get('n_batches', '-')}  ref {x.get('n_by_ref', '-')}/xy {x.get('n_by_coordinates', '-')}  "
                  f"misreads {x['read_mismatches']}  {(x['reason'] or '')[:30]}")
    if args.pdf:
        for c in trial_review.test_cells(conn):
            print("wrote", trial_review.cell_pdf(conn, c["group"], c["letter"]))
    return 0


def cmd_chrome_trial(args) -> int:
    """The Claude in Chrome trial (Alex 2026-12-15): every released job through the Chrome lane, per site type."""
    cfg = _cfg(args)
    conn = db.connect(cfg.db_path)
    from . import chrome_trial
    s = chrome_trial.settings(cfg)
    r = chrome_trial.report(conn)
    print(f"Claude in Chrome trial: {'on' if s['enabled'] else 'off'}, {r['n']}/{s['size']} applications, "
          f"SmartApply Chrome device {'set' if s['device_id'] else 'NOT set (all in his Chrome)'}")
    for ats, g in r["per_ats"].items():
        print(f"  {ats:<16} n {g['n']:>2}  submitted {g['submitted']:>2}  held by checks {g['held_by_checks']:>2}  "
              f"mail-confirmed {g['confirmed_by_mail']:>2}  helpers {g['helpers'] or '-'}  {g['usage_pct']:.2f}% of week  "
              f"{g['states']}")
    if args.rows:
        for x in r["rows"]:
            print(f"  {x['app']:>4} {str(x['company'])[:18]:<18} {str(x['ats']):<14} {x['where']:<4} {x['state']:<17} "
                  f"{'SENT' if x['submitted'] else '':<4} {x['minutes_to_submit'] or '':>6} min  {x['usage_pct']:.3f}%  "
                  f"helpers {x['helpers'] or '-'}  {(x['reason'] or '')[:40]}")
            for p in x["check_problems"][:3]:
                print(f"         check: {str(p.get('field'))[:40]} = {str(p.get('value'))[:30]}: {str(p.get('problem'))[:80]}")
    if args.pdf:
        from . import trial_review
        print("wrote", trial_review.write_pdf(conn, [x["app"] for x in r["rows"]], trial_review.DEFAULT_PDF))
    return 0


def cmd_pause(args) -> int:
    """Kill switch for apply-on-release: nothing is approved, filled from a release or submitted while it is on."""
    from .submit import PAUSE_FILE
    if args.cmd == "pause":
        PAUSE_FILE.write_text(f"paused {time.strftime('%Y-%m-%d %H:%M')} by smartapply pause\n", encoding="utf-8")
        print(f"PAUSED ({PAUSE_FILE}): no auto-approval, no release fills, no submits. `smartapply resume` to undo.")
    else:
        PAUSE_FILE.unlink(missing_ok=True)
        print("resumed")
    return 0


def cmd_presence(args) -> int:
    """`here` / `away`: whether CAPTCHA and email-code windows may pop up now (presence.py)."""
    cfg = _cfg(args)
    conn = db.connect(cfg.db_path)
    from . import presence
    presence.set_mode(conn, args.cmd)
    conn.commit()
    w = presence.waiting(conn)
    print(f"{args.cmd}. {len(w)} application(s) waiting for you" + (": they come up one at a time now" if args.cmd == "here" and w else ""))
    return 0


def cmd_release_status(args) -> int:
    """What apply-on-release is doing: switches, today's submits, what waits for Alex."""
    cfg = _cfg(args)
    conn = db.connect(cfg.db_path)
    from . import presence, release, submit
    s, r = submit.settings(cfg), release.settings(cfg)
    day = time.strftime("%Y-%m-%d")
    n = lambda ev: conn.execute("SELECT COUNT(*) FROM app_events WHERE event=? AND substr(ts_local,1,10)=?", (ev, day)).fetchone()[0]
    print(f"paused: {submit.paused()}   release: {'on' if r['enabled'] else 'off'}   chrome lane: {'on' if r['chrome_lane'] else 'off'}")
    print(f"auto submit: {s['enabled_ats'] or 'off'}  mode {s['mode']}  cap {s["max_per_day"] or "none"}/day")
    print(f"today: submitted {n('auto_submitted')}, would submit (dry) {n('auto_submit_dry')}, held {n('auto_submit_held')}, "
          f"held by a precheck {n('precheck_form') + n('precheck_model')}")
    print(f"presence: {presence.mode(conn)} (idle {presence.idle_seconds():.0f}s); waiting: "
          + (", ".join(f"{w.app_id}:{w.kind}" for w in presence.waiting(conn)) or "none"))
    return 0


def cmd_chrome_lane(args) -> int:
    """Run the Claude in Chrome lane on one pipeline job now (queues it first). Obeys auto_submit.mode."""
    cfg = _cfg(args)
    profile = _profile(cfg)
    conn = db.connect(cfg.db_path)
    from . import chrome_lane
    row = db.application_by_job(conn, int(args.job_id))
    if row is None:
        with intake.open_pipeline_db(cfg) as pconn:
            job = intake.pipeline_job(pconn, int(args.job_id))
        if job is None:
            print("no such pipeline job")
            return 2
        app = intake.enqueue_job(conn, cfg, job, profile_resume_name=profile.resume_filename)
    else:
        from .models import Application
        app = Application.from_row(row)
    out = chrome_lane.run_one(cfg, conn, profile, app.id)
    print(f"RESULT: {out}")
    return 0


def cmd_outcomes(args) -> int:
    """Response rates per resume cohort from employer mail (Gmail, read-only); --scan reads new mail first."""
    cfg = _cfg(args)
    conn = db.connect(cfg.db_path)
    from . import outcomes
    sys.stdout.reconfigure(errors="replace")
    if args.scan:
        new = outcomes.scan(cfg, conn, days=int(args.days), use_model=not args.no_model)
        print(f"{len(new)} new outcome mail(s)")
        for r in new:
            print(f"  {r['kind']:<12} {r['company'][:28]:<28} {r['subject'][:70]}")
    rep = outcomes.report(cfg, conn)
    print(f"{'cohort':<15}{'applied':>8}{'confirm':>8}{'reject':>8}{'assess':>8}{'interv':>8}{'offer':>7}  interview%  days to apply")
    for k, c in sorted(rep.items()):
        print(f"{k:<15}{c['applied']:>8}{c['confirmation']:>8}{c['rejection']:>8}{c['assessment']:>8}{c['interview']:>8}"
              f"{c['offer']:>7}  {c['interview_rate']:>9}%  {c['median_days_to_apply']}")
    print("baseline: 0 interviews from 226 cold applications (2026-11-17)")
    return 0


def cmd_submit(args) -> int:
    """Show why an application may or may not be submitted automatically; --now submits when the gate passes."""
    cfg = _cfg(args)
    conn = db.connect(cfg.db_path)
    from . import submit
    row = db.application_by_job(conn, int(args.job_id))
    if row is None:
        print("no application for that pipeline job here")
        return 2
    app = Application.from_row(row)
    why = submit.gate(cfg, conn, app)
    if why:
        print("held for review:")
        for w in why:
            print("  - " + w)
        return 1
    if not args.now:
        print("the gate passes; run with --now to submit")
        return 0
    from .browser.chrome import Chrome
    out = submit.submit_now(cfg, conn, app, Chrome(cfg))
    print(f"outcome: {out}")
    return 0 if out == "confirmed" else 1


POLICY_HELP = {
    "consent_data_processing": "tick 'I consent to <company> storing/processing my data for recruiting' boxes (never marketing)",
    "certify_true": "tick 'I certify the information I provided is true and complete'",
    "knockouts_from_profile": "let the answer writer answer knock-outs (sponsorship, start date, on-site...) when a stated profile fact settles them",
    "previously_applied_from_records": "'have you applied here before?' = No unless Smart Apply or the pipeline has an applied record",
    "e_signature": "type your legal name into e-signature boxes (and today's date beside them)",
}


def cmd_policy(args) -> int:
    """Show or set the standing decisions in profile.yaml (profile.policy)."""
    cfg = _cfg(args)
    prof = _profile(cfg)
    if args.set:
        for item in args.set:
            k, _, v = item.partition("=")
            if k not in POLICY_HELP:
                print(f"unknown policy {k!r}; one of: {', '.join(POLICY_HELP)}")
                return 2
            setattr(prof.policy, k, {"yes": True, "true": True, "no": False, "false": False}.get(v.strip().lower()))
        save_profile(prof, cfg.profile_path)
    for k, h in POLICY_HELP.items():
        v = getattr(prof.policy, k)
        print(f"  {k:<32} {('yes' if v else 'no') if v is not None else 'not decided (left for you)':<28} {h}")
    return 0


def cmd_account(args) -> int:
    """Tenant account passwords (Windows Credential Manager). `set` stores one you already use, e.g. an account
    you created yourself before Smart Apply existed; `list` shows tenants; `delete` forgets one."""
    import getpass
    from . import vault
    cfg = _cfg(args)
    conn = db.connect(cfg.db_path)
    ats = args.ats
    if args.action == "list":
        for r in conn.execute("SELECT ats, tenant, email, created_at, verified_at, last_login_at, note FROM accounts ORDER BY ats, tenant"):
            has = "vault" if vault.get_password(r["ats"], r["tenant"]) else "NO PASSWORD"
            print(f"{r['ats']:<10} {r['tenant']:<20} {r['email']:<32} {has:<12} login {r['last_login_at'] or '-'}")
        return 0
    if args.action == "default":
        pw = args.password or getpass.getpass("password for every new account Smart Apply creates: ")
        if not pw:
            print("nothing stored")
            return 2
        vault.set_default_password(pw)
        print(f"default new-account password stored in {vault.backend_name()}")
        return 0
    if not args.tenant:
        print("tenant required (e.g. stryker for stryker.wd1.myworkdayjobs.com)")
        return 2
    if args.action == "set":
        pw = args.password or getpass.getpass(f"password for {ats}:{args.tenant} ({_profile(cfg).email}): ")
        if not pw:
            print("nothing stored")
            return 2
        vault.set_password(ats, args.tenant, pw)
        db.upsert_account(conn, ats, args.tenant, _profile(cfg).email, note="password set by hand")
        conn.commit()
        print(f"stored in {vault.backend_name()}")
        return 0
    if args.action == "delete":
        vault.delete_password(ats, args.tenant)
        conn.execute("DELETE FROM accounts WHERE ats=? AND tenant=?", (ats, args.tenant))
        conn.commit()
        print("forgotten")
        return 0
    return 2


def cmd_chrome(args) -> int:
    cfg = _cfg(args)
    from .browser.chrome import Chrome
    chrome = Chrome(cfg)
    if args.action == "start":
        port = chrome.launch()
        print(f"chrome up on port {port}; profile {chrome.profile_dir}")
    elif args.action == "status":
        port = chrome.devtools_port()
        print(f"running on port {port}" if port else "not running")
        for t in chrome.list_tabs():
            print(f"  {t['id']}  {t.get('url', '')[:100]}")
    elif args.action == "tabs":
        for t in chrome.list_tabs():
            print(f"{t['id']}  {t.get('title', '')[:40]!r}  {t.get('url', '')[:100]}")
    return 0


def cmd_serve(args) -> int:
    cfg = _cfg(args)
    profile = _profile(cfg)
    from .daemon import Runner
    from .web.server import AppState_, serve_in_thread
    lock_path = cfg.data_dir / "serve.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock = lock_path.open("a+")
    try:
        import msvcrt
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        log.info("another smartapply serve holds the lock; exiting")
        return 3
    lock.seek(0)
    lock.truncate()
    lock.write(str(os.getpid()))
    lock.flush()
    db.connect(cfg.db_path)
    runner = Runner(cfg, profile)
    try:
        from . import filler
        runner.fill_fn = getattr(filler, "fill_application", None)
    except Exception:  # noqa: BLE001
        runner.fill_fn = None
    runner.start()
    state = AppState_(cfg, profile=profile, runner=runner)
    state.doctor = lambda: doctor_checks(cfg)
    srv = serve_in_thread(state, str(cfg.dashboard.host), int(cfg.dashboard.port))
    stop = False

    def _sig(*_a):
        nonlocal stop
        stop = True
    for s in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGBREAK", signal.SIGINT)):
        try:
            signal.signal(s, _sig)
        except (ValueError, OSError):
            pass
    log.info("smartapply serve pid %s", os.getpid())
    while not stop:
        time.sleep(0.5)
    runner.stop.set()
    srv.shutdown()
    return 0


def cmd_install_task(args) -> int:
    script = PROJECT_ROOT / "scripts" / ("uninstall_task.ps1" if args.uninstall else "install_task.ps1")
    ps = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    p = subprocess.run([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)], text=True,
                       creationflags=no_window_flags() if args.quiet else 0)
    return p.returncode


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="smartapply")
    ap.add_argument("--config", help="path to config.json")
    ap.add_argument("--quiet", action="store_true", help="no stderr logging (scheduled task)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("setup", help="seed profile.yaml from ASSETS.md and ask for the missing facts")
    s.add_argument("--reset", action="store_true")
    s.add_argument("--non-interactive", action="store_true")
    s.set_defaults(fn=cmd_setup)

    s = sub.add_parser("doctor", help="check the pipeline DB, Archon env, Chrome, claude, profile")
    s.add_argument("--agent", action="store_true", help="also run the browser agent self-test (a real claude -p run)")
    s.add_argument("--keep-tab", action="store_true", help="with --agent: leave the self-test tab open")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("queue", help="list applications, or --candidates, or --add <job ids>")
    s.add_argument("--candidates", action="store_true")
    s.add_argument("--add", nargs="*", help="pipeline job ids to queue")
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(fn=cmd_queue)

    s = sub.add_parser("fill", help="fill one pipeline job (queues it first if needed)")
    s.add_argument("job_id")
    s.add_argument("--dry-run", action="store_true", help="prove tab creation, upload, and all three guard layers")
    s.add_argument("--close-tab", action="store_true")
    s.add_argument("--no-claude", action="store_true", help="profile answers only; open-ended questions left to you")
    s.add_argument("--redo-answers", action="store_true")
    s.set_defaults(fn=cmd_fill)

    s = sub.add_parser("batch", help="fill the next N pipeline jobs that have an adapter, then toast once")
    s.add_argument("--n", type=int, help="how many (default: config batch.size)")
    s.add_argument("--ats", nargs="*", help="only these ATSs (workday greenhouse lever ashby, or agent for sites without an adapter)")
    s.add_argument("--ids", nargs="*", help="specific pipeline job ids instead of the next candidates")
    s.add_argument("--no-agent", action="store_true", help="skip sites that only the Claude browser agent can fill")
    s.add_argument("--list", action="store_true", help="show what would be filled and exit")
    s.add_argument("--fresh", action="store_true", help="only jobs posted within batch.fresh_days (4) days")
    s.add_argument("--skip-if-busy", action="store_true", help="do nothing when another fill or batch is running")
    s.add_argument("--no-claude", action="store_true")
    s.add_argument("--no-toast", action="store_true")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_batch)

    s = sub.add_parser("prefetch", help="read a job's questions over HTTP and print them")
    s.add_argument("job_id")
    s.set_defaults(fn=cmd_prefetch)

    s = sub.add_parser("draft", help="build answers.json for a prefetched job")
    s.add_argument("job_id")
    s.add_argument("--no-claude", action="store_true")
    s.set_defaults(fn=cmd_draft)

    s = sub.add_parser("applied", help="mark a job applied after you submitted it")
    s.add_argument("job_id")
    s.set_defaults(fn=cmd_applied)

    s = sub.add_parser("self", help="jobs you apply to by hand: mark them (writes a packet folder), list them, or --undo")
    s.add_argument("job_ids", nargs="*")
    s.add_argument("--reason", default="too hard to automate", help="why (shown in the packet and the list)")
    s.add_argument("--undo", action="store_true", help="put the jobs back in the fill queue")
    s.set_defaults(fn=cmd_self)

    s = sub.add_parser("review", help="bring the SmartApply window on-screen and list what is waiting")
    s.add_argument("--park", action="store_true", help="park the window off-screen again instead")
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("memory", help="list the confirmed answers reused across applications, or --forget ID")
    s.add_argument("--forget", metavar="ID")
    s.set_defaults(fn=cmd_memory)

    s = sub.add_parser("account", help="tenant account passwords in the Windows vault: list | set TENANT | delete TENANT | "
                                       "default (the password every new account gets)")
    s.add_argument("action", choices=["list", "set", "delete", "default"])
    s.add_argument("tenant", nargs="?")
    s.add_argument("--ats", default="workday")
    s.add_argument("--password", help="(prompted when omitted)")
    s.set_defaults(fn=cmd_account)

    s = sub.add_parser("trust", help="measured accuracy per ATS: what you changed before submitting, clean streaks")
    s.add_argument("--changes", type=int, default=0, help="also list the last N fields you changed")
    s.set_defaults(fn=cmd_trust)

    s = sub.add_parser("submit", help="why a job may or may not be submitted automatically; --now submits if allowed")
    s.add_argument("job_id")
    s.add_argument("--now", action="store_true")
    s.set_defaults(fn=cmd_submit)

    s = sub.add_parser("policy", help="standing decisions (consent boxes, certification, knock-outs, ...): show or --set k=yes")
    s.add_argument("--set", nargs="*", help="e.g. certify_true=yes e_signature=no (unset = left for you)")
    s.set_defaults(fn=cmd_policy)

    for name, hlp in (("pause", "kill switch: stop auto-approval, release fills and submits"), ("resume", "undo pause")):
        s = sub.add_parser(name, help=hlp)
        s.set_defaults(fn=cmd_pause)
    for name, hlp in (("here", "you are at the computer: CAPTCHA / email-code windows pop up now"),
                      ("away", "you are away: those applications wait for you")):
        s = sub.add_parser(name, help=hlp)
        s.set_defaults(fn=cmd_presence)
    s = sub.add_parser("outcomes", help="response rates per resume cohort from employer mail; --scan reads new mail")
    s.add_argument("--scan", action="store_true")
    s.add_argument("--days", default="45")
    s.add_argument("--no-model", action="store_true", help="rules only, no Sonnet call for unclear mails")
    s.set_defaults(fn=cmd_outcomes)
    s = sub.add_parser("rescue-ab", help="the cleanup A/B test: current gate vs wide cleanup, per arm")
    s.add_argument("--rows", action="store_true", help="one line per stuck application")
    s.set_defaults(fn=cmd_rescue_ab)
    s = sub.add_parser("wake", help="night wake: keep the PC awake N minutes (longer while fills run)")
    s.add_argument("--minutes", default="20")
    s.set_defaults(fn=cmd_wake)
    s = sub.add_parser("chrome-trial", help="the Claude in Chrome trial: every released job via Claude in Chrome")
    s.add_argument("--rows", action="store_true", help="one line per trial application")
    s.add_argument("--pdf", action="store_true", help="write every question and answer to data/reports/ as a PDF")
    s.set_defaults(fn=cmd_chrome_trial)
    s = sub.add_parser("cic-test", help="the Claude in Chrome speed test: improved CiC vs split vs Smart Apply")
    s.add_argument("--rows", action="store_true", help="one line per test application")
    s.add_argument("--pdf", action="store_true", help="write the blind review PDFs (one per setup per site group)")
    s.add_argument("--go", metavar="APP", help="a measure run I have read: on to the gate and checks")
    s.add_argument("--reads", metavar="APP", help="a measure run's text vs screenshot readings against the page")
    s.add_argument("--measured", metavar="APP", help="a measure run read that did not reach the gate (cell reopens)")
    s.set_defaults(fn=cmd_cic_test)
    s = sub.add_parser("repeats", help="repeat mistakes: check findings grouped by topic and the part that wrote them")
    s.add_argument("--days", type=int, default=14)
    s.add_argument("--all", action="store_true", help="include groups marked fixed / checker wrong / ignore")
    s.add_argument("--examples", type=int, default=3)
    s.add_argument("--weekly", action="store_true", help="forms checked, held and findings per 100, usage per week")
    s.add_argument("--weeks", type=int, default=4)
    s.add_argument("--set", nargs=2, metavar=("KEY", "STATUS"),
                   help="open | fixed | needs_you | checker_wrong | ignore")
    s.add_argument("--commit", help="with --set fixed: the commit that fixed it")
    s.add_argument("--note")
    s.set_defaults(fn=cmd_repeats)
    s = sub.add_parser("sa-fallback", help="Smart Apply stops redone by Claude in Chrome (the next 8)")
    s.set_defaults(fn=cmd_sa_fallback)
    s = sub.add_parser("release-status", help="apply-on-release switches, today's submits, what waits for you")
    s.set_defaults(fn=cmd_release_status)
    s = sub.add_parser("chrome-lane", help="run the Claude in Chrome lane (Lever, Workable, ...) on one job now")
    s.add_argument("job_id")
    s.set_defaults(fn=cmd_chrome_lane)

    s = sub.add_parser("chrome", help="start | status | tabs")
    s.add_argument("action", choices=["start", "status", "tabs"])
    s.set_defaults(fn=cmd_chrome)

    s = sub.add_parser("serve", help="daemon: dashboard + fill worker")
    s.add_argument("--quiet", action="store_true", help="no stderr logging (the scheduled task passes this)")
    s.set_defaults(fn=cmd_serve)

    s = sub.add_parser("install-task", help="register (or --uninstall) the at-logon scheduled task")
    s.add_argument("--uninstall", action="store_true")
    s.set_defaults(fn=cmd_install_task)

    args = ap.parse_args(argv)
    return int(args.fn(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
