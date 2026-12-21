"""CLI: python -m pipeline <command>."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from pathlib import Path

from . import db
from .config import Config, load_config
from .log import get_logger, setup_logging
from .models import JobState, Listing, Stage


def _cfg(args) -> Config:
    path = args.config or os.environ.get("PIPELINE_CONFIG")
    if path:
        p = Path(path)
        return load_config(p, project_root=p.parent)
    return load_config()


def cmd_serve(args) -> int:
    cfg = _cfg(args)
    setup_logging(cfg, console=not args.quiet)
    log = get_logger("serve")
    from .collector import CollectorThread
    from .web.server import AppState, serve_in_thread
    from .worker import WorkerPool

    lock_path = cfg.data_dir / "serve.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = open(lock_path, "a+")  # noqa: SIM115
    try:
        if sys.platform == "win32":
            import msvcrt
            lock_fh.seek(0)
            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another serve instance holds data/serve.lock; exiting", file=sys.stderr)
        return 3
    lock_fh.seek(0)
    lock_fh.truncate()
    lock_fh.write(str(os.getpid()))
    lock_fh.flush()

    conn = db.thread_conn(cfg.db_path)
    worker = None
    if not args.no_worker:
        worker = WorkerPool(cfg, cfg.db_path, n_threads=args.workers or None)
        recovered = worker.recover(conn)
        if recovered:
            log.info("recovered %d interrupted job(s): %s", len(recovered), recovered)
        worker.start()
    collector = None
    if not args.no_collector:
        collector = CollectorThread(cfg, cfg.db_path, enqueue=(worker.enqueue if worker else None))
        collector.start()
    watchers = []
    from .collector import WatchThread, watch_threads_on
    if collector is not None and worker is not None and watch_threads_on(cfg):
        # the watchlist boards are polled on their own threads (API boards every few minutes, Workday paced)
        for kind in ("api", "workday"):
            w = WatchThread(cfg, cfg.db_path, kind, enqueue=worker.enqueue)
            w.start()
            watchers.append(w)
    upkeep = None
    if collector is not None:
        # needs_jd retries (hourly with backoff) and health toasts (pipeline/upkeep.py)
        from .upkeep import UpkeepThread
        upkeep = UpkeepThread(cfg, cfg.db_path, enqueue=(worker.enqueue if worker else None))
        upkeep.start()
    state = AppState(cfg, collector=collector, worker=worker)
    host = str(cfg.dashboard.host)
    port = int(args.port if args.port is not None else cfg.dashboard.port)
    srv, thread = serve_in_thread(state, host, port)
    actual = srv.server_address[1]
    msg = f"LISTENING http://{host}:{actual}"
    print(msg, flush=True)
    log.info(msg)
    stop = {"flag": False}

    def _stop(*_):
        stop["flag"] = True

    signal.signal(signal.SIGINT, _stop)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _stop)  # type: ignore[attr-defined]
    signal.signal(signal.SIGTERM, _stop)
    from . import fresh
    fresh_every = max(60.0, float(fresh.settings(cfg)["interval_min"]) * 60)
    next_fresh = time.time() + 30  # let the collector's first pass land first
    try:
        while not stop["flag"]:
            time.sleep(0.5)
            if time.time() >= next_fresh:
                next_fresh = time.time() + fresh_every
                try:
                    fresh.run_cycle(conn, cfg, enqueue=(worker.enqueue if worker else None))
                except Exception:  # noqa: BLE001
                    log.exception("fresh cycle failed")
    finally:
        log.info("shutting down")
        if collector:
            collector.stop()
        for w in watchers:
            w.stop()
        if upkeep:
            upkeep.stop()
        if worker:
            worker.stop()
        srv.shutdown()
        try:
            lock_fh.close()
        except OSError:
            pass
    return 0


def cmd_collect(args) -> int:
    cfg = _cfg(args)
    setup_logging(cfg, console=True)
    from .collector import run_collect
    conn = db.thread_conn(cfg.db_path)
    rep = run_collect(conn, cfg, notify=not args.no_notify, only_sources=args.source or None, tier2=not args.no_tier2)
    print(rep.summary())
    if rep.seed:
        print(f"First run: seeded {rep.new} listings quietly. Future runs ping only what is new.")
    return 0 if not (rep.errors and not rep.fetched_per_source) else 1


def cmd_run(args) -> int:
    cfg = _cfg(args)
    setup_logging(cfg, console=True)
    from .worker import run_one
    conn = db.thread_conn(cfg.db_path)
    job = None
    if args.job.isdigit():
        job = db.job_by_id(conn, int(args.job))
    if job is None:
        job = db.job_by_key(conn, args.job)
    if job is None:
        print(f"no job {args.job!r}", file=sys.stderr)
        return 2
    if job.state in (JobState.NEW, JobState.PINGED, JobState.IGNORED, JobState.SCREENED_OUT):
        from .statemachine import transition
        if job.state == JobState.NEW:
            transition(conn, job.id, JobState.PINGED, "pinged_state")
        transition(conn, job.id, JobState.APPROVED, "approved_cli")
    stop_after = Stage(args.stop_after) if args.stop_after else None
    state = run_one(cfg, job.id, stop_after=stop_after)
    j = db.job_by_id(conn, job.id)
    print(f"job {job.id} ({job.company}: {job.title}) -> {state.value}; cost ${db.job_cost(conn, job.id):.2f}; folder {j.role_folder}")
    return 0 if state != JobState.FAILED else 1


def cmd_verify(args) -> int:
    cfg = _cfg(args)
    from .verify import format_failures, verify_role_folder
    res = verify_role_folder(Path(args.folder), cfg, compile=None if not args.no_compile else False,
                             check_meta_json=not args.no_meta)
    if res.ok:
        print(f"OK {args.folder} pages={res.pages}")
        return 0
    print(format_failures(res.failures))
    return 1


def cmd_check(args) -> int:
    """The stage self-check: the same deterministic checks the worker runs after the stage, in one compact report.
    Stages run this instead of compiling, counting pages and grepping by hand, and finish only on PASS."""
    cfg = _cfg(args)
    from .roles import role_slug
    from .stages import get_specs
    from .verify import verify_role_folder
    folder = Path(args.folder).resolve()
    conn = db.thread_conn(cfg.db_path)
    row = conn.execute("SELECT id FROM jobs WHERE role_folder=? ORDER BY id DESC LIMIT 1", (str(folder),)).fetchone()
    job = db.job_by_id(conn, int(row[0])) if row else None
    if args.stage == "lite":
        from .verify import infer_slug, verify_lite
        slug = role_slug(job) if job else None
        if slug is None:
            try:
                slug = json.loads((folder / "meta.json").read_text(encoding="utf-8")).get("slug")
            except (OSError, ValueError):
                slug = None
        failures = verify_lite(folder, cfg, slug if slug is not None else (infer_slug(folder) or "")).failures
    elif args.stage == "resume" or job is None:
        failures = verify_role_folder(folder, cfg, slug=role_slug(job) if job else None).failures
    else:
        failures = get_specs()[Stage(args.stage)].check(folder, job, cfg)
    if not failures:
        print("PASS")
        return 0
    print(f"FAIL ({len(failures)})")
    for f in failures:
        print("- " + f.format())
    return 1


def cmd_jd(args) -> int:
    cfg = _cfg(args)
    from .jd import fetch_jd, store_jd
    conn = db.thread_conn(cfg.db_path)
    job = db.job_by_id(conn, int(args.job_id))
    if job is None:
        print("no such job", file=sys.stderr)
        return 2
    res = fetch_jd(job, cfg, allow_browser=not args.no_browser)
    store_jd(conn, cfg, job.id, res)
    print(f"source={res.source} ok={res.ok} chars={len(res.text or '')} attempts={res.attempts}")
    if res.ok and args.print:
        print(res.text)
    return 0 if res.ok else 1


def cmd_notify_test(args) -> int:
    cfg = _cfg(args)
    from .notify import notify_job
    conn = db.thread_conn(cfg.db_path)
    url = "https://example.com/jobs/test-toast"
    job = db.job_by_key(conn, "example.com/jobs/test-toast")
    if job is None:
        jid = db.insert_job(conn, Listing(source="manual", company="Example Co", title="Software Engineer Intern (toast test)", url=url,
                                          locations=["Chicago, IL"], category="Software", pay="$50/hr", terms=["Summer 2027"]),
                            "example.com/jobs/test-toast", "example|software engineer intern toast test|chicago il")
        job = db.job_by_id(conn, jid)
    from .statemachine import transition
    if job.state == JobState.NEW:
        transition(conn, job.id, JobState.PINGED, "pinged_state")
    ok = notify_job(conn, cfg, job)
    print(f"toast shown: {ok}; job id {job.id}; decide with the buttons or at {cfg.dashboard.public_base_url}/job/{job.id}")
    return 0 if ok else 1


def cmd_seed(args) -> int:
    """Copy the original role folders and project repos into this workspace (idempotent; originals untouched)."""
    cfg = _cfg(args)
    import shutil
    src_roles = Path(args.roles_src)
    src_projects = Path(args.projects_src)
    copied = 0
    if src_roles.exists():
        for d in sorted(src_roles.iterdir()):
            if not d.is_dir() or d.name.startswith("."):
                continue
            dst = cfg.roles_dir / d.name
            if dst.exists():
                continue
            shutil.copytree(d, dst, ignore=shutil.ignore_patterns("*.aux", "*.log", "*.out", "*.synctex.gz", "*.fls", "*.fdb_latexmk"))
            copied += 1
    if src_projects.exists():
        for d in sorted(src_projects.iterdir()):
            if not d.is_dir() or d.name.startswith("."):
                continue
            dst = cfg.projects_dir / d.name
            if dst.exists():
                continue
            shutil.copytree(d, dst, ignore=shutil.ignore_patterns("build", "out", "venv", ".venv", "__pycache__", ".pytest_cache", ".ipynb_checkpoints"))
            copied += 1
    print(f"seeded {copied} folder(s); roles={sum(1 for p in cfg.roles_dir.iterdir() if p.is_dir())} projects={sum(1 for p in cfg.projects_dir.iterdir() if p.is_dir())}")
    return 0


def cmd_screen_all(args) -> int:
    cfg = _cfg(args)
    from .screen import screen_metadata
    from .statemachine import transition
    from .util import today
    conn = db.thread_conn(cfg.db_path)
    n_out = 0
    for job in db.jobs_in_states(conn, [JobState.NEW]):
        res = screen_metadata(job, cfg, today())
        if res.verdict == "screen_out":
            transition(conn, job.id, JobState.SCREENED_OUT, "screened", res.to_dict(), extra_fields={"screen_reason": res.reason})
            n_out += 1
    print(f"screened out {n_out} job(s)")
    return 0


def cmd_backfill_experience(args) -> int:
    """Write experience_descriptions_<slug>.md for finished role folders that predate the deliverable."""
    cfg = _cfg(args)
    from .stages.experience import backfill, check, experience_file
    from .roles import role_slug
    from .worker import stage_log_path
    conn = db.connect(cfg.db_path)
    db.init_schema(conn)
    if args.all_done:
        rows = conn.execute("SELECT id FROM jobs WHERE state='done' AND role_folder IS NOT NULL ORDER BY id").fetchall()
        ids = [int(r["id"]) for r in rows]
    else:
        ids = [int(x) for x in args.job_ids]
    rc = 0
    for jid in ids:
        job = db.job_by_id(conn, jid)
        if job is None or not job.role_folder:
            print(f"{jid}: no such job or no role folder")
            rc = 1
            continue
        folder = Path(job.role_folder)
        slug = role_slug(job)
        if (folder / experience_file(slug)).exists() and not args.force:
            print(f"{jid} {job.company}: already has {experience_file(slug)} (use --force to rewrite)")
            continue
        attempt = db.last_attempt(conn, jid, "experience") + 1
        log_path = stage_log_path(cfg, jid, "experience", attempt)
        run_id = db.start_stage_run(conn, jid, "experience", attempt, str(log_path), worker_pid=os.getpid())
        res, failures = backfill(cfg, job, folder, log_path, budget_usd=float(args.budget), timeout_s=int(args.timeout_min * 60))
        ok = res.ok and not failures
        db.finish_stage_run(conn, run_id, "succeeded" if ok else "failed", session_id=res.session_id, cost_usd=res.cost_usd,
                            num_turns=res.num_turns, error=None if ok else (res.subtype if not res.ok else "; ".join(f.format() for f in failures[:6])))
        print(f"{jid} {job.company}: {'OK' if ok else 'FAILED'} ${res.cost_usd:.2f} {res.num_turns} turns"
              + ("" if ok else "\n  " + "\n  ".join(f.format() for f in failures[:6])))
        rc = rc or (0 if ok else 1)
    return rc


def cmd_tiers(args) -> int:
    """One-time backfill for company tiers: write jobs.priority, auto-ignore pinged jobs in tiers that no longer ping,
    and flag approved light/archetype jobs `awaiting_lane` while no archetype is approved. --dry-run writes nothing."""
    cfg = _cfg(args)
    from collections import Counter
    from .lite import library_ready
    from .rank import company_tier, ensure_scores, get_score, tier_pings, unscored
    from .statemachine import transition
    from .worker import effective_lane
    conn = db.connect(cfg.db_path)
    db.init_schema(conn)
    dry = bool(args.dry_run)
    live_states = [JobState.PINGED, JobState.APPROVED, JobState.NEEDS_JD, JobState.JD_READY, JobState.IDEAMAKER_DONE,
                   JobState.BUILT, JobState.RECONCILED, JobState.FAILED, JobState.DONE]
    jobs = [j for j in db.jobs_in_states(conn, live_states, order="id") if j.active or j.state == JobState.DONE]
    todo = unscored(conn, {j.company for j in jobs})
    if todo:
        print(f"{len(todo)} unscored companies" + (" (would score them, a few cents)" if dry else ", scoring now"))
        if not dry:
            ensure_scores(conn, cfg, todo)
    by_tier: Counter = Counter()
    n_prio = n_ignored = n_hold = 0
    ignored_tiers: Counter = Counter()
    held_lanes: Counter = Counter()
    ready = library_ready(cfg)
    for j in jobs:
        tier = company_tier(conn, cfg, j.company)
        by_tier[(j.state.value, tier)] += 1
        score = get_score(conn, j.company)
        if j.priority != score:
            n_prio += 1
            if not dry:
                db.update_job(conn, j.id, priority=score)
        if j.state == JobState.PINGED and not tier_pings(cfg, tier):
            n_ignored += 1
            ignored_tiers[tier] += 1
            if not dry:
                transition(conn, j.id, JobState.IGNORED, "ignored_tier", {"tier": tier, "score": score, "backfill": True},
                           extra_fields={"decided_at": None})
            continue
        if j.state in (JobState.APPROVED, JobState.JD_READY) and not ready:
            lane = effective_lane(conn, cfg, j)
            if lane != "full" and "awaiting_lane" not in j.flags:
                n_hold += 1
                held_lanes[lane] += 1
                if not dry:
                    db.add_flag(conn, j.id, "awaiting_lane")
                    db.add_event(conn, j.id, "awaiting_lane", detail={"lane": lane, "reason": "tiers backfill"})
    print("jobs by state and tier (active only; done includes inactive):")
    for st in sorted({s for s, _ in by_tier}):
        row = "  ".join(f"{t}={by_tier[(st, t)]}" for t in "SABCD" if by_tier[(st, t)])
        print(f"  {st:16} {row}")
    verb = "would" if dry else "did"
    print(f"priority: {verb} write {n_prio} job(s)")
    print(f"pinged -> ignored (ignored_tier): {verb} move {n_ignored} {dict(ignored_tiers)}")
    print(f"awaiting_lane hold: {verb} flag {n_hold} {dict(held_lanes)}" + (" (archetypes approved: no hold)" if ready else ""))
    return 0


def cmd_archetypes(args) -> int:
    cfg = _cfg(args)
    from . import lite
    from .index import ARCHETYPES
    names = [args.name] if args.name else list(ARCHETYPES)
    if args.action == "list":
        for name in ARCHETYPES:
            meta = lite.archetype_meta(cfg, name)
            if meta is None:
                print(f"{name:8} (missing)")
                continue
            print(f"{name:8} approved={bool(meta.get('approved'))} version={meta.get('version')} source={meta.get('source_folder')}")
        return 0
    if args.action == "candidates":
        conn = db.connect(cfg.db_path)
        db.init_schema(conn)
        for name in names:
            print(f"== {name}")
            for c in lite.seed_candidates(cfg, conn, name, k=args.k):
                print(f"  {c['score']:5.1f}  job {c['job_id']}  {c['folder']}  ({c['company']}: {c['title']}; review {c['review']})")
        return 0
    if args.action == "seed":
        if not (args.name and args.source):
            print("seed needs NAME and --from FOLDER", file=sys.stderr)
            return 2
        msg = lite.seed_archetype(cfg, args.name, Path(args.source), clean=not args.no_clean)
        print(msg)
        return 0 if msg.startswith("OK") else 1
    if args.action == "check":
        rc = 0
        for name in names:
            failures = lite.check_archetype(cfg, name)
            print(f"{name}: " + ("PASS" if not failures else "FAIL\n  " + "\n  ".join(f.format() for f in failures)))
            rc = rc or (1 if failures else 0)
        return rc
    if args.action in ("approve", "unapprove"):
        if not args.name:
            print(f"{args.action} needs NAME", file=sys.stderr)
            return 2
        if args.action == "approve":
            failures = lite.check_archetype(cfg, args.name)
            if failures:
                print("not approved, checks fail:\n  " + "\n  ".join(f.format() for f in failures))
                return 1
        lite.set_approved(cfg, args.name, args.action == "approve")
        print(f"{args.name}: {args.action}d")
        return 0
    return 2


def cmd_keywords(args) -> int:
    """Library registry and keyword coverage tools (playbooks/library/)."""
    cfg = _cfg(args)
    from . import keywords as K
    root = cfg.project_root
    reg = K.load_registry(root)
    if args.action == "validate":
        errs = K.validate(reg)
        warns = K.evidence_warnings(reg)
        for e in errs:
            print("ERROR", e)
        for w in warns:
            print("warn ", w)
        n_act = len(reg.active())
        print(f"{len(reg.projects)} projects ({n_act} active), {len(reg.skills)} skills, {len(reg.vocab)} terms: "
              f"{len(errs)} errors, {len(warns)} draft evidence warnings")
        return 1 if errs else 0
    if args.action == "check":
        if not args.target:
            print("check needs a role folder", file=sys.stderr)
            return 2
        folder = Path(args.target)
        texs = sorted(folder.glob("ideal_candidate_realistic_*.tex"))
        jd = folder / "jd.txt"
        if not texs or not jd.exists():
            print("folder needs ideal_candidate_realistic_*.tex and jd.txt", file=sys.stderr)
            return 2
        text = K.resume_body(texs[0].read_text(encoding="utf-8"))
        cov = K.coverage(text, jd.read_text(encoding="utf-8", errors="ignore"), reg.vocab, reg.claimable(include_draft=True))
        print(f"{texs[0].name}: {len(cov.covered)}/{len(cov.jd)} posting terms ({cov.ratio:.0%})")
        print("  covered:          " + ", ".join(sorted(cov.covered)))
        print("  missing:          " + ", ".join(sorted(cov.missing)))
        print("  claimable missing: " + (", ".join(sorted(cov.claimable_missing)) or "none"))
        return 0
    if args.action == "select":
        if not args.target:
            print("select needs a role folder or a jd text file", file=sys.stderr)
            return 2
        t = Path(args.target)
        jd_path = t / "jd.txt" if t.is_dir() else t
        jd = jd_path.read_text(encoding="utf-8", errors="ignore")
        picks = K.select_projects(reg, jd, title=args.title or "", k=args.k, include_draft=True)
        J = K.find_terms(jd, reg.vocab)
        for p, gain in picks:
            print(f"{p.id} [{p.status}] adds {len(gain)}: {', '.join(sorted(gain))}")
        print(f"posting terms: {len(J)}; claimable by library+skills: {len(J & reg.claimable(include_draft=True))}")
        return 0
    if args.action == "gaps":
        conn = db.connect(cfg.db_path)
        jds = K.recent_jds(conn, args.days)
        res = K.gaps(reg, jds, min_share=args.min_share)
        md = K.gaps_markdown(res, jds, args.days)
        out = K.library_dir(root) / "GAPS.md"
        out.write_text(md, encoding="utf-8")
        print(md)
        print(f"wrote {out}")
        return 0
    if args.action == "evidence":
        if not args.target:
            print("evidence needs a repo folder", file=sys.stderr)
            return 2
        for term, files in sorted(K.find_evidence(Path(args.target), reg.vocab).items()):
            print(f"{term:28} {'; '.join(files)}")
        return 0
    return 2


def cmd_library(args) -> int:
    """Library Apply. `describe [id ...]` writes the form write-ups for library projects (all active ones missing
    one when no id is given). `build <role folder> [--out DIR]` builds a Library Apply resume from that folder's
    jd.txt and meta.json into DIR (default: experiments/library_lane_dry_run/<folder>), never into the role folder."""
    import json as _json
    from . import keywords as K
    from . import library_build as B
    from .index import classify_archetype
    cfg = _cfg(args)
    reg = K.load_registry(cfg.project_root)
    if args.action == "describe":
        ids = args.targets or [p.id for p in reg.active() if not (B.descriptions_dir(cfg.project_root) / f"{p.id}.md").exists()]
        bad = 0
        for pid in ids:
            if pid not in reg.projects:
                print(f"FAIL {pid}: not in projects.yaml")
                bad += 1
                continue
            ok, msg = B.describe_project(cfg, reg, pid, log_dir=cfg.logs_dir / "library")
            print(("OK   " if ok else "FAIL ") + pid + ("" if ok else f": {msg}"))
            bad += not ok
        if not ids:
            print("every active project has a write-up")
        return 1 if bad else 0
    if args.action == "build":
        if not args.targets:
            print("build needs a role folder", file=sys.stderr)
            return 2
        bad = 0
        for t in args.targets:
            src = Path(t) if Path(t).is_dir() else cfg.roles_dir / t
            meta = _json.loads((src / "meta.json").read_text(encoding="utf-8"))
            jd = (src / "jd.txt").read_text(encoding="utf-8", errors="replace")
            title = meta.get("title") or ""
            out = Path(args.out) / src.name if args.out else cfg.project_root / "experiments" / "library_lane_dry_run" / src.name
            arch = args.archetype or classify_archetype(title, jd)
            r = B.build_folder(cfg, folder=out, slug=meta.get("slug") or "", jd_text=jd, title=title,
                               company=meta.get("company") or "", archetype=arch)
            ids = ", ".join(r.selection.ids()) if r.selection else ""
            print(f"{'PASS' if r.ok else 'FAIL'} {src.name}: {r.pages} page, archetype {arch}, picked {ids}, "
                  f"source {r.selection.source if r.selection else '?'}{', trims: ' + '; '.join(r.trims) if r.trims else ''}")
            for f in r.failures:
                print("  - " + f)
            print(f"  -> {out}")
            bad += not r.ok
        return 1 if bad else 0
    return 2


def cmd_db_path(args) -> int:
    print(_cfg(args).db_path)
    return 0


def cmd_install_task(args) -> int:
    import subprocess
    script = Path(__file__).resolve().parents[1] / "scripts" / ("uninstall_service.ps1" if args.uninstall else "install_service.ps1")
    return subprocess.call(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)])


def cmd_watch_backfill(args) -> int:
    """Watch the board of every job ever stored and of every scored company with a findable board (2026-12-15).
    Dry run by default (no network, counts only); --apply checks each new board answers and lists jobs before
    enabling it (a failing board is stored disabled with the reason)."""
    cfg = _cfg(args)
    setup_logging(cfg, console=True)
    from collections import Counter
    from . import watchlist
    conn = db.thread_conn(cfg.db_path)
    tiers = None if args.guess_tiers in (None, "", "all") else [t.strip().upper() for t in args.guess_tiers.split(",")]
    out = watchlist.backfill(conn, cfg, days=int(args.days) if args.days else None, apply=bool(args.apply),
                             guess=not args.no_guess, guess_tiers=tiers, workers=int(args.workers),
                             progress=lambda m: print(m, flush=True))
    print(f"jobs scanned {out['jobs']} (no ATS identity {out['no_ats']}); distinct boards {out['boards_seen']}, "
          f"already watched {out['already']}")
    print(f"new boards from jobs by ATS: {out['new_by_ats']}")
    print(f"Greenhouse jobs on company domains with no board token yet: {out['gh_unknown']} compan(ies)")
    print(f"scored companies with no board to guess: {out['guess_candidates']} {out['guess_by_tier']}")
    if not args.apply:
        print(f"would check and add {len(out['added'])} board(s) from jobs, plus whatever the Greenhouse lookups "
              f"and guesses find; run with --apply")
        return 0
    by = Counter(k for _, k in out["added"])
    print(f"enabled {len(out['added'])} board(s) {dict(by)}; guessed {len(out['guessed'])}; "
          f"stored disabled {len(out['disabled'])}")
    reasons = Counter((r or "")[:60] for _, _, r in out["disabled"])
    for r, n in reasons.most_common(8):
        print(f"  disabled {n:4} {r}")
    return 0


def cmd_watch_survey(args) -> int:
    """S/A companies with no watched board: find each one's careers platform and probe it (read-only unless --apply)."""
    import sqlite3
    cfg = _cfg(args)
    setup_logging(cfg, console=True)
    from . import watch_survey
    if args.apply:
        conn = db.thread_conn(cfg.db_path)
    else:
        conn = sqlite3.connect(f"file:{Path(cfg.db_path).as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    tiers = tuple(t.strip().upper() for t in args.tiers.split(",") if t.strip())
    rows = watch_survey.run(conn, cfg, tiers=tiers, network=not args.offline, only=args.company or None)
    text = watch_survey.report(rows, title=f"Watch survey ({'/'.join(tiers)})")
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        print(text)
    if args.apply:
        added = watch_survey.apply(conn, rows)
        print(f"added {len(added)} board(s): {added}")
    return 0


def cmd_fresh(args) -> int:
    """Fresh-first pass (pipeline/fresh.py): auto-approve fresh S/A (+B under the cap), archive stale B/C pings.
    The serve loop runs this every fresh.interval_min; approved jobs are queued by serve on its next start or cycle."""
    cfg = _cfg(args)
    setup_logging(cfg, console=True)
    from . import fresh
    conn = db.thread_conn(cfg.db_path)
    if args.report:
        for tier, counts in sorted(fresh.report(conn, cfg).items()):
            print(f"{tier}: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
        return 0
    rep = fresh.run_cycle(conn, cfg, enqueue=None, dry_run=not args.apply)
    verb = "approved" if args.apply else "would approve"
    print(f"{verb} {len(rep['approved'])}: {rep['approved'][:40]}")
    print(f"B held by the cap {len(rep['held_by_cap'])}" + (f" ({rep['cap_reason']})" if rep["cap_reason"] else ""))
    print(f"{'archived' if args.apply else 'would archive'} {len(rep['archived'])} stale B/C pings")
    s = fresh.settings(cfg)
    if args.apply:
        print(f"low priority: released {len(rep.get('older', []))} older, {len(rep.get('d', []))} D"
              + (f" ({rep['low_reason']})" if rep.get("low_reason") else ""))
    else:
        older = fresh.older_candidates(conn, cfg) if s["older_enabled"] else []
        d = fresh.d_candidates(conn, cfg) if "D" in s["auto_tiers"] else []
        print(f"low priority: {len(older)} older candidate(s) {[j for _, _, j in older[:20]]}, {len(d)} fresh D; "
              f"open now: {fresh.low_priority_open(conn, cfg)}")
    return 0


def cmd_rescore(args) -> int:
    """Score companies again through the normal scoring call (every stored spelling of each name). Dry run unless
    --apply. --big takes the big employers the first scoring filed as D (rank.RESCORE_BIG_NAMES)."""
    cfg = _cfg(args)
    setup_logging(cfg, console=True)
    from . import rank
    names = list(args.names or []) + (list(rank.RESCORE_BIG_NAMES) if args.big else [])
    if not names:
        print("name at least one company, or --big", file=sys.stderr)
        return 2
    conn = db.thread_conn(cfg.db_path)
    rows = rank.rescore(conn, cfg, names, floor=args.floor, apply=bool(args.apply))
    for r in rows:
        print(f"  {r['company'][:40]:40} {str(r['old']):14} -> {str(r['new']):12} {r['reason']}")
    print(("wrote" if args.apply else "would write (dry run, --apply to save)") + f" {sum(1 for r in rows if r['new'])} row(s)")
    return 0


_RESCREEN_REASONS = ("category:", "title_excluded", "degree_mismatch")


def cmd_recategorize(args) -> int:
    """Company-board jobs (no list category) the old loose title rule filed as Software/AI/Quant that the current rule
    does not (2026-12-15: "Compressor Design Engineer", "Creative Assistant ... Studios", "AI Ecosystem Sales" were
    auto-approved). --apply: not yet approved -> screened_out; approved and later, never applied -> flag do_not_apply
    (Smart Apply never takes it). Applied jobs are left alone. Dry run by default."""
    cfg = _cfg(args)
    setup_logging(cfg, console=True)
    from datetime import datetime, timezone
    from . import fresh
    from .sources.base import normalize_category
    from .statemachine import transition
    conn = db.thread_conn(cfg.db_path)
    cats = set(cfg.screen.categories)
    now = datetime.now(timezone.utc)
    out_states = {JobState.NEW, JobState.PINGED, JobState.APPROVED, JobState.NEEDS_JD}
    n_out = n_flag = 0
    for r in conn.execute("SELECT j.id, (SELECT json_extract(detail, '$.source') FROM job_events e WHERE e.job_id=j.id "
                          "AND e.event='discovered' ORDER BY e.id LIMIT 1) AS src FROM jobs j").fetchall():
        if not str(r["src"] or "").startswith("watch:"):
            continue                    # list sources carry their own curated category
        job = db.job_by_id(conn, int(r["id"]))
        if job is None or not job.active or job.category not in cats or "applied" in job.flags \
                or "do_not_apply" in job.flags or job.state in (JobState.SCREENED_OUT, JobState.IGNORED):
            continue
        age = fresh.age_days(job.date_posted, job.first_seen, now)
        if age is None or age > float(args.days):
            continue
        new = normalize_category("", job.title)
        if new in cats:
            continue
        what = "screen out" if job.state in out_states else "do_not_apply"
        print(f"  {job.id:6} {str(job.state):12} {what:12} {new[:20]:20} {job.company[:22]:22} {job.title[:60]}")
        if not args.apply:
            n_out += what == "screen out"
            n_flag += what != "screen out"
            continue
        if what == "screen out":
            transition(conn, job.id, JobState.SCREENED_OUT, "recategorized", {"old": job.category, "new": new},
                       extra_fields={"category": new, "screen_reason": f"category:{new}"})
            n_out += 1
        else:
            db.update_job(conn, job.id, category=new)
            db.add_flag(conn, job.id, "do_not_apply")
            db.add_event(conn, job.id, "recategorized", detail={"old": job.category, "new": new, "do_not_apply": True})
            n_flag += 1
    print(f"{n_out} screened out, {n_flag} marked do_not_apply" + ("" if args.apply else " (dry run, --apply to save)"))
    return 0


def cmd_rescreen(args) -> int:
    """Jobs the old category, full-time and degree rules screened out (Alex 2026-12-15) that pass now and are still
    recent and active. --apply moves them back to new: a fresh one as a deferred ping (the fresh pass approves it),
    an older one flagged `rescreened` (released as an older still-open posting). Dry run by default."""
    cfg = _cfg(args)
    setup_logging(cfg, console=True)
    from datetime import datetime, timezone
    from . import fresh
    from .screen import screen_jd, screen_metadata
    from .sources.base import normalize_category, title_category
    from .statemachine import transition
    from .util import today
    conn = db.thread_conn(cfg.db_path)
    now = datetime.now(timezone.utc)
    back = []
    for job in db.jobs_in_states(conn, [JobState.SCREENED_OUT], order="id"):
        if not job.active or not str(job.screen_reason or "").startswith(_RESCREEN_REASONS):
            continue
        age = fresh.age_days(job.date_posted, job.first_seen, now)
        if age is None or age > float(args.days):
            continue
        if str(job.screen_reason).startswith("category:") and title_category(job.title) not in set(cfg.screen.categories):
            continue        # only titles that name software or AI work come back on the category rule
        cat = normalize_category(job.category, job.title)
        job.category = cat
        res = screen_metadata(job, cfg, today())
        if res.verdict != "pass":
            continue
        flags = list(res.flags)
        if job.jd_text:
            jres = screen_jd(job, job.jd_text, cfg, today())
            if jres.verdict != "pass":
                continue
            flags += [f for f in jres.flags if f not in flags]
        is_fresh = age <= float(fresh.settings(cfg)["max_age_days"])
        flags.append("ping_deferred" if is_fresh else "rescreened")
        back.append(job.id)
        tier = fresh.tier_of(conn, cfg, job.company)
        print(f"  {job.id:6} {tier} {age:5.1f}d  {job.screen_reason[:28]:28} {job.company[:24]:24} {job.title[:60]}")
        if args.apply:
            transition(conn, job.id, JobState.NEW, "rescreened", {"old_reason": job.screen_reason, "flags": flags},
                       extra_fields={"screen_reason": None, "flags": flags, "category": cat})
    print(f"{'moved back' if args.apply else 'would move back'} {len(back)} job(s) (posted within {args.days} days)")
    return 0


def cmd_degree_recheck(args) -> int:
    """Jobs the current PhD / graduate-only rules screen out that an older screen let through (Alex 2026-12-16: "I
    don't have a PhD so don't apply to any jobs like the meta PhD one"). --apply: not yet approved -> screened_out;
    approved and later, never applied -> flag do_not_apply (Smart Apply never takes it). Applied jobs are left alone."""
    cfg = _cfg(args)
    setup_logging(cfg, console=True)
    from datetime import datetime, timezone
    from . import fresh
    from .screen import screen_jd
    from .statemachine import transition
    from .util import today
    conn = db.thread_conn(cfg.db_path)
    now = datetime.now(timezone.utc)
    out_states = {JobState.NEW, JobState.PINGED, JobState.APPROVED, JobState.NEEDS_JD}
    n_out = n_flag = 0
    for job in db.jobs_in_states(conn, [s for s in JobState if s not in (JobState.SCREENED_OUT,)], order="id"):
        if not job.jd_text or "applied" in job.flags or "do_not_apply" in job.flags:
            continue
        age = fresh.age_days(job.date_posted, job.first_seen, now)
        if age is None or age > float(args.days):
            continue
        res = screen_jd(job, job.jd_text, cfg, today())
        if res.verdict == "pass" or res.reason not in ("phd_only_title", "jd_phd_only"):
            continue
        what = "screen out" if job.state in out_states else "do_not_apply"
        print(f"  {job.id:6} {job.state.value:12} {what:12} {res.reason:15} {job.company[:22]:22} {job.title[:55]}")
        if not args.apply:
            n_out += what == "screen out"
            n_flag += what != "screen out"
            continue
        if what == "screen out":
            transition(conn, job.id, JobState.SCREENED_OUT, "degree_recheck", {"reason": res.reason, **res.evidence},
                       extra_fields={"screen_reason": res.reason})
            n_out += 1
        else:
            db.add_flag(conn, job.id, "do_not_apply")
            db.add_event(conn, job.id, "degree_recheck", detail={"reason": res.reason, "do_not_apply": True})
            n_flag += 1
    print(f"{n_out} screened out, {n_flag} marked do_not_apply" + ("" if args.apply else " (dry run, --apply to save)"))
    return 0


def cmd_resolve_locations(args) -> int:
    """Jobs listed as "N Locations": read the posting's own list (Workday job API, else the JD) and redo the location
    flags; any U.S. location clears `location_unknown`. Dry run unless --apply."""
    cfg = _cfg(args)
    setup_logging(cfg, console=True)
    from . import locations
    from .statemachine import transition
    conn = db.thread_conn(cfg.db_path)
    states = [JobState.NEW, JobState.PINGED, JobState.IGNORED, JobState.APPROVED, JobState.DONE]
    jobs = [j for j in db.jobs_in_states(conn, states, order="id") if j.active and locations.needs_resolution(j.locations)
            and "applied" not in j.flags]
    n_us = n_out = n_none = 0
    for j in jobs[: int(args.limit)]:
        locs = locations.resolve(j, workday_busy=locations._workday_busy)
        if not locs:
            n_none += 1
            print(f"  {j.id:6} {j.state.value:8} {j.company[:24]:24} not resolved")
            continue
        new_flags = locations.location_flags(locs)
        flags = [f for f in j.flags if f not in locations.LOCATION_FLAGS] + new_flags
        verdict = "U.S." if not new_flags else new_flags[0]
        n_us += not new_flags
        print(f"  {j.id:6} {j.state.value:8} {j.company[:24]:24} {verdict:16} {'; '.join(locs)[:90]}")
        if not args.apply:
            continue
        certain_out = new_flags == ["non_us_location"] and all(
            locations.location_flags([l]) == ["non_us_location"] for l in locs)
        db.add_event(conn, j.id, "locations_resolved", detail={"from": list(j.locations), "to": locs})
        if certain_out and j.state in (JobState.NEW, JobState.PINGED):
            n_out += 1
            transition(conn, j.id, JobState.SCREENED_OUT, "screened", {"verdict": "screen_out", "reason": "non_us_location",
                       "locations": locs}, extra_fields={"screen_reason": "non_us_location", "flags": flags, "locations": locs})
        else:
            db.update_job(conn, j.id, locations=locs, flags=flags)
    print(f"{len(jobs)} job(s) with 'N Locations'; U.S. {n_us}, screened out {n_out}, unresolved {n_none}"
          + ("" if args.apply else " (dry run, --apply to save)"))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pipeline", description="Total Job Application Process Flow")
    ap.add_argument("--config", help="path to config.json (default: project root; env PIPELINE_CONFIG)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run dashboard + collector + worker")
    s.add_argument("--port", type=int, default=None)
    s.add_argument("--no-collector", action="store_true")
    s.add_argument("--no-worker", action="store_true")
    s.add_argument("--workers", type=int, default=None)
    s.add_argument("--quiet", action="store_true")
    s.set_defaults(fn=cmd_serve)

    c = sub.add_parser("collect", help="one collection pass")
    c.add_argument("--source", action="append")
    c.add_argument("--no-notify", action="store_true")
    c.add_argument("--no-tier2", action="store_true")
    c.set_defaults(fn=cmd_collect)

    r = sub.add_parser("run", help="run one job through the pipeline (approves it if needed)")
    r.add_argument("job", help="job id or key")
    r.add_argument("--stop-after", choices=[st.value for st in Stage])
    r.set_defaults(fn=cmd_run)

    v = sub.add_parser("verify", help="verify a role folder")
    v.add_argument("folder")
    v.add_argument("--no-compile", action="store_true")
    v.add_argument("--no-meta", action="store_true")
    v.set_defaults(fn=cmd_verify)

    ck = sub.add_parser("check", help="stage self-check: run the deterministic checks for a stage on a role folder")
    ck.add_argument("stage", choices=["resume", "ideamaker", "builder", "reconcile", "lite"])
    ck.add_argument("folder")
    ck.set_defaults(fn=cmd_check)

    j = sub.add_parser("jd", help="fetch the job description for a job")
    j.add_argument("job_id")
    j.add_argument("--no-browser", action="store_true")
    j.add_argument("--print", action="store_true")
    j.set_defaults(fn=cmd_jd)

    n = sub.add_parser("notify-test", help="show a real toast for a test job")
    n.set_defaults(fn=cmd_notify_test)

    sd = sub.add_parser("seed", help="copy the original role folders and repos into this workspace")
    sd.add_argument("--roles-src", default=r"C:\Users\Alex\Downloads\Resume Tailor Ideamaker")
    sd.add_argument("--projects-src", default=r"C:\Users\Alex\Downloads\3 Projects")
    sd.set_defaults(fn=cmd_seed)

    sa = sub.add_parser("screen-all", help="re-screen every job in state new")
    sa.set_defaults(fn=cmd_screen_all)

    be = sub.add_parser("backfill-experience", help="write experience_descriptions_<slug>.md for finished role folders")
    be.add_argument("job_ids", nargs="*")
    be.add_argument("--all-done", action="store_true", help="every job in state done without the file")
    be.add_argument("--force", action="store_true", help="rewrite even if the file exists")
    be.add_argument("--budget", type=float, default=3.0)
    be.add_argument("--timeout-min", type=float, default=15)
    be.set_defaults(fn=cmd_backfill_experience)

    ti = sub.add_parser("tiers", help="company-tier maintenance")
    ti.add_argument("action", choices=["backfill"])
    ti.add_argument("--dry-run", action="store_true")
    ti.set_defaults(fn=cmd_tiers)

    ar = sub.add_parser("archetypes", help="archetype resumes for the light/archetype lanes")
    ar.add_argument("action", choices=["list", "candidates", "seed", "check", "approve", "unapprove"])
    ar.add_argument("name", nargs="?")
    ar.add_argument("--from", dest="source", help="seed: the finished role folder to start from")
    ar.add_argument("--no-clean", action="store_true", help="seed: copy only, skip the cleanup session")
    ar.add_argument("-k", type=int, default=5, help="candidates: how many to list")
    ar.set_defaults(fn=cmd_archetypes)

    wb = sub.add_parser("watch-backfill", help="watch the board of every stored job and scored company "
                                               "(dry run; --apply checks and adds)")
    wb.add_argument("--days", type=int, default=None, help="only jobs first seen in the last N days (default: all)")
    wb.add_argument("--apply", action="store_true")
    wb.add_argument("--no-guess", action="store_true", help="skip guessing boards for scored companies")
    wb.add_argument("--guess-tiers", default="all", help="tiers to guess boards for, e.g. S,A,B (default all)")
    wb.add_argument("--workers", type=int, default=8, help="parallel board checks")
    wb.set_defaults(fn=cmd_watch_backfill)

    ws = sub.add_parser("watch-survey", help="find the careers platform of S/A companies with no watched board")
    ws.add_argument("--tiers", default="S,A")
    ws.add_argument("--company", action="append", help="only this company (repeatable)")
    ws.add_argument("--offline", action="store_true", help="DB URLs only: no short links, pages or probes")
    ws.add_argument("--out", help="write the Markdown report here")
    ws.add_argument("--apply", action="store_true", help="add the watchable boards to the watchlist")
    ws.set_defaults(fn=cmd_watch_survey)

    fr = sub.add_parser("fresh", help="fresh-first pass: dry run by default; --apply to approve/archive")
    fr.add_argument("--apply", action="store_true")
    fr.add_argument("--report", action="store_true", help="per tier: fresh jobs by state")
    fr.set_defaults(fn=cmd_fresh)

    rs = sub.add_parser("rescore", help="score companies again (dry run; --apply to save)")
    rs.add_argument("names", nargs="*")
    rs.add_argument("--big", action="store_true", help="the big employers first scored as D (rank.RESCORE_BIG_NAMES)")
    rs.add_argument("--floor", help="lift a result below this tier letter to it (e.g. C)")
    rs.add_argument("--apply", action="store_true")
    rs.set_defaults(fn=cmd_rescore)

    rcat = sub.add_parser("recategorize", help="company-board jobs the old loose title rule filed as software (dry run)")
    rcat.add_argument("--days", type=float, default=45, help="only postings this recent")
    rcat.add_argument("--apply", action="store_true")
    rcat.set_defaults(fn=cmd_recategorize)
    rsc = sub.add_parser("rescreen", help="move jobs the old category/full-time/degree rules screened out back (dry run)")
    rsc.add_argument("--days", type=float, default=30, help="only postings this recent")
    rsc.add_argument("--apply", action="store_true")
    rsc.set_defaults(fn=cmd_rescreen)
    drc = sub.add_parser("degree-recheck", help="PhD / graduate-only postings an older screen let through (dry run)")
    drc.add_argument("--days", type=float, default=60, help="only postings this recent")
    drc.add_argument("--apply", action="store_true")
    drc.set_defaults(fn=cmd_degree_recheck)

    rl = sub.add_parser("resolve-locations", help="read the real list behind 'N Locations' (dry run; --apply)")
    rl.add_argument("--limit", type=int, default=500)
    rl.add_argument("--apply", action="store_true")
    rl.set_defaults(fn=cmd_resolve_locations)

    kw = sub.add_parser("keywords", help="project library registry and keyword coverage")
    kw.add_argument("action", choices=["validate", "check", "select", "gaps", "evidence"])
    kw.add_argument("target", nargs="?", help="check/select: role folder (or jd file); evidence: repo folder")
    kw.add_argument("--title", help="select: job title (sharpens the area prior)")
    kw.add_argument("-k", type=int, default=3, help="select: how many projects")
    kw.add_argument("--days", type=int, default=30, help="gaps: postings first seen in the last N days")
    kw.add_argument("--min-share", type=float, default=0.03, help="gaps: minimum share of an area's postings")
    kw.set_defaults(fn=cmd_keywords)

    lb = sub.add_parser("library", help="Library Apply: project write-ups and dry-run resume builds")
    lb.add_argument("action", choices=["describe", "build"])
    lb.add_argument("targets", nargs="*", help="describe: project ids; build: role folders or folder names")
    lb.add_argument("--out", help="build: output directory (default experiments/library_lane_dry_run)")
    lb.add_argument("--archetype", help="build: force the archetype base instead of classifying the role")
    lb.set_defaults(fn=cmd_library)

    dp = sub.add_parser("db-path")
    dp.set_defaults(fn=cmd_db_path)

    it = sub.add_parser("install-task", help="register the at-logon scheduled task")
    it.add_argument("--uninstall", action="store_true")
    it.set_defaults(fn=cmd_install_task)

    args = ap.parse_args(argv)
    return int(args.fn(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
