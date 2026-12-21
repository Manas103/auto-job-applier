"""Apply-on-release, Smart Apply side (Alex, 2026-12-02).

The pipeline approves a fresh posting the moment it is screened and builds its Library Apply resume in a few
minutes. Every `release.interval_s` the daemon looks for those finished jobs (the same choice as `batch --fresh`:
fresh first, adapters only, referrals to his own pile, do_not_apply never) and queues their fills on its own
worker, a couple at a time so the queue never runs ahead of Chrome. Jobs on sites the SmartApply browser cannot
submit (Lever, Workable, SmartRecruiters, iCIMS) go to the Claude in Chrome lane instead (chrome_lane.py).

This replaces the `SmartApplyFreshFill` batches (3 a day): a batch process and the daemon would both drive the
SmartApply Chrome. Off until config `release.enabled` is true; the PAUSE file stops it too.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import batch, db, intake, usage
from .config import Config
from .log import get_logger
from .models import AppState
from .profile import Profile
from .submit import CHROME_LANE_ATS, paused

log = get_logger("release")

SELF_APPLY_ATS = {"smartrecruiters": "SmartRecruiters: the resume upload cannot be automated (closed shadow DOM); "
                                     "everything else is in the packet"}
DEFAULTS = {"enabled": False, "interval_s": 60, "max_queued": 2, "chrome_lane": True}


def settings(cfg: Config) -> dict[str, Any]:
    d = dict(DEFAULTS)
    sec = cfg.get("release")
    if sec is not None:
        d.update(sec.to_dict() if hasattr(sec, "to_dict") else dict(sec))
    return d


def tick(cfg: Config, conn: sqlite3.Connection, profile: Profile, *, busy: int,
         enqueue_fill, enqueue_chrome=None, chrome_busy: int = 0, chrome_slots: int | None = None) -> list[int]:
    """Queue the next finished jobs in release order (fresh S > A > B > C, older still-open, then D only when nothing
    better is left waiting). `busy` = fills already queued or running on the SmartApply worker.
    Returns the pipeline job ids queued."""
    s = settings(cfg)
    if not bool(s["enabled"]) or paused():
        return []
    from . import health
    if health.auth_down(cfg):
        return []           # nothing new starts while the Claude login is down (health.py)
    from . import chrome_trial, cic_test
    trial = enqueue_chrome is not None and chrome_trial.active(cfg, conn)
    # the speed test (cic_test.py): each released job gets a setup by rotation (A/B Chrome lane, C SmartApply worker)
    test = enqueue_chrome is not None and cic_test.active(cfg, conn)
    # the trial (chrome_trial.py): every released job goes to the Chrome lane, which runs one at a time
    # trial jobs take the Chrome lane's room; a site past its trial cap (chrome_trial.takes) the SmartApply worker's
    split = trial or test
    room = (int(chrome_slots or s["max_queued"]) - chrome_busy) if split else (int(s["max_queued"]) - busy)
    sa_room = int(s["max_queued"]) - busy
    # other sites straight to Claude in Chrome (sa_fallback.direct, Alex 2026-12-15): they take the Chrome lane's room
    from . import sa_fallback
    direct = enqueue_chrome is not None and sa_fallback.direct_on(cfg)
    # in a trial or test the Chrome lane's room is `room`; otherwise its own
    chrome_room = (int(chrome_slots or s["max_queued"]) - chrome_busy) if direct and not split else 0
    if room <= 0 and (not split or sa_room <= 0) and chrome_room <= 0:
        return []
    batch.route_referrals(cfg, conn, profile)
    rows = batch.pick_candidates(cfg, conn, n=room + 5, release=True,
                                 include_chrome_lane=bool(s["chrome_lane"]) and enqueue_chrome is not None)
    with intake.open_pipeline_db(cfg) as pconn:
        classes = {int(r["id"]): intake.release_class(pconn, r, batch.fresh_days(cfg)) for r in rows}
        # S/A skip the project and daily caps only while fresh; older postings and D use leftover capacity
        exempt = {int(r["id"]) for r in rows if classes[int(r["id"])] == intake.FRESH
                  and intake.job_tier(pconn, r["company"], r["priority"]) in batch.cap_exempt_tiers(cfg)}
    queued: list[int] = []
    better_waiting = False      # D goes only when no fresh or older job is left waiting (Alex 2026-12-14)
    held_companies = {str(x).strip().lower() for x in (s.get("paused_companies") or [])}
    for r in rows:
        jid = int(r["id"])
        if str(r["company"] or "").strip().lower() in held_companies:
            continue        # Alex pauses a company for now (CoBot 2026-12-15: 8 roles in 35 minutes)
        is_d = classes.get(jid) == intake.LOW_D
        if is_d and better_waiting:
            continue
        with usage.caps_exempt(jid in exempt):
            blocked = usage.brake_reason(cfg)
        if blocked:
            if usage.hard_cap_reached(cfg):
                log.info("release: stopped by the usage brake: %s", blocked)
                break
            better_waiting = better_waiting or not is_d
            continue
        ats = r["ats"] or intake.detect_ats_resolved(r["url"])[0]
        if ats in SELF_APPLY_ATS:
            # Alex 2026-12-02: SmartRecruiters' resume dropzone sits in a closed shadow DOM no browser tool reaches
            # (Solidigm, ServiceNow dry runs), so these go to his do-it-yourself pile with a packet
            try:
                from .selfapply import mark_self_apply
                mark_self_apply(cfg, conn, profile, jid, SELF_APPLY_ATS[ats])
                queued.append(jid)
                log.info("release: job %s (%s) to the do-it-yourself pile: %s", jid, r["company"], ats)
            except (ValueError, OSError) as e:
                log.warning("release: job %s not moved to self_apply: %s", jid, e)
            continue
        cell = cic_test.assign(cfg, conn, ats) if test else None
        in_trial = cell is None and trial and chrome_trial.takes(cfg, conn, ats)
        go_direct = (direct and cell is None and not in_trial and ats not in CHROME_LANE_ATS
                     and sa_fallback.goes_direct(ats))
        to_chrome = (ats in CHROME_LANE_ATS or in_trial or go_direct
                     or (cell is not None and cic_test.is_chrome(cell[1])))
        if go_direct:
            if (room if split else chrome_room) <= 0:
                better_waiting = better_waiting or not is_d
                continue
        elif split and not to_chrome:
            if sa_room <= 0:
                better_waiting = better_waiting or not is_d
                continue
        elif (split or not to_chrome) and room <= 0:
            better_waiting = better_waiting or not is_d
            continue
        try:
            app = intake.enqueue_job(conn, cfg, r, profile_resume_name=profile.resume_filename)
        except (ValueError, FileNotFoundError) as e:
            log.warning("release: job %s not queued: %s", jid, e)
            continue
        if app.state in (AppState.APPLIED, AppState.SKIPPED, AppState.SELF_APPLY):
            continue
        detail = {"lane": "chrome" if to_chrome else "smartapply",
                  "class": {intake.FRESH: "fresh", intake.OLDER: "older", intake.LOW_D: "d"}.get(classes.get(jid), ""),
                  # fresh S/A skip the project's daily and weekly caps for their whole fill, not only for queuing
                  "caps_exempt": jid in exempt}
        if in_trial:
            detail.update(trial=chrome_trial.enroll(cfg, conn, app.id, ats))
        if cell is not None and not cic_test.member(conn, app.id):
            detail.update(test=cic_test.enroll(cfg, conn, app.id, ats, *cell))
        if go_direct:
            detail.update(direct=sa_fallback.enroll_direct(cfg, conn, app.id, ats))
        db.add_event(conn, app.id, "release_queued", detail=detail)
        if to_chrome:
            enqueue_chrome(app.id)
            if split:
                room -= 1
            elif go_direct:
                chrome_room -= 1
        else:
            enqueue_fill(app.id)
            if split:
                sa_room -= 1
            else:
                room -= 1
        queued.append(jid)
        log.info("release: queued job %s (%s, %s)", jid, r["company"], ats)
    return queued


RESTART_PICKUP_HOURS = 3
# a health retry (release_queued after infra_retry) is a decision already made, not an old re-release: 2026-12-16, 21
# retries queued at 11:53 were cut by the 23:58 restart and sat in drafted for a day
RETRY_PICKUP_HOURS = 72


def requeue_after_restart(conn: sqlite3.Connection, enqueue_fill, enqueue_chrome) -> list[int]:
    """Queues live in memory: after a daemon restart, put release-queued applications that never started back.
    A job a worker had taken as far as prefetched or drafted (never filling) was cut off too (Workday 1030,
    2026-12-15: prefetched, then a restart, then 80 minutes untouched): it comes back when it was released in the
    last RESTART_PICKUP_HOURS, so an old re-release a restart dropped long ago does not wake without Alex."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    since = (now - timedelta(hours=RESTART_PICKUP_HOURS)).isoformat(timespec="seconds")
    since_retry = (now - timedelta(hours=RETRY_PICKUP_HOURS)).isoformat(timespec="seconds")
    out = []
    for r in conn.execute("SELECT a.id, a.ats, a.state, (SELECT detail FROM app_events e WHERE e.app_id=a.id AND "
                          "e.event='release_queued' ORDER BY e.id DESC LIMIT 1) AS d, (SELECT e.ts FROM app_events e "
                          "WHERE e.app_id=a.id AND e.event='release_queued' ORDER BY e.id DESC LIMIT 1) AS rts, "
                          "(SELECT MAX(e.id) FROM app_events e WHERE e.app_id=a.id AND e.event='release_queued') AS rid, "
                          "(SELECT MAX(e.id) FROM app_events e WHERE e.app_id=a.id AND e.to_state='filling') AS fid "
                          "FROM applications a WHERE a.state IN ('queued','prefetched','drafted')").fetchall():
        if r["d"] is None:
            continue
        try:
            d = json.loads(r["d"]) or {}
        except (ValueError, TypeError):
            d = {}
        window = since_retry if d.get("after") == "infra_retry" else since
        if r["state"] != "queued" and (str(r["rts"] or "") < window or (r["fid"] or 0) > (r["rid"] or 0)):
            continue
        lane = d.get("lane")
        if lane is None:
            lane = "chrome" if r["ats"] in CHROME_LANE_ATS else "smartapply"
        (enqueue_chrome if lane == "chrome" else enqueue_fill)(int(r["id"]))
        out.append(int(r["id"]))
    # a Chrome-lane fill that reached Review but whose checks a restart cut off goes on from the gate
    from .chrome_lane import undecided
    for r in conn.execute("SELECT a.id FROM applications a WHERE a.state='ready_for_review' AND EXISTS (SELECT 1 FROM "
                          "app_events e WHERE e.app_id=a.id AND e.event='ready_for_review' AND e.detail LIKE "
                          "'%\"lane\": \"chrome\"%')").fetchall():
        if undecided(conn, int(r["id"])):
            enqueue_chrome(int(r["id"]))
            out.append(int(r["id"]))
    return out


def caps_exempt_for(conn: sqlite3.Connection, app_id: int) -> bool:
    """Was this application released as a fresh S/A job (cap-exempt)? Read from its latest release_queued event, so
    the fill and the Chrome-lane session run under the same exemption the release used (2026-12-15: the release let
    fresh S/A through the daily cap, then the fill's answer checks and sessions were stopped by it)."""
    # any of its release events: a retry's own release_queued (health.py) does not carry the flag
    for (d,) in conn.execute("SELECT detail FROM app_events WHERE app_id=? AND event='release_queued'", (app_id,)):
        try:
            if (json.loads(d) if d else {}).get("caps_exempt"):
                return True
        except (ValueError, TypeError):
            continue
    return False
