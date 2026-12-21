# Total Job Application Process Flow

An always-on local pipeline that collects new Summer 2027 internship listings, screens out hard gates, pings Alex with a Yes/No toast, and for every Yes produces a complete role folder (Resume Tailor Ideamaker quality) and then builds every project the realistic resume claims as a real public repo, reconciles the resume to measured truth, and reviews the result against a rubric.

## Four principles (do not violate)

1. Stages are blind downstream. The ideamaker never knows a builder exists; the builder never chooses projects; the reconciler never invents claims.
2. Never lower the bar. No stage shrinks scope for convenience. When reality undershoots a claim, the claim is corrected honestly; the target is not lowered in advance.
3. Design before comparing. Where existing work could be reused (repos, prior framings), design the ideal first, then compare. Reuse wins only ties or better.
4. Alex is the filter, the system is the screen. Hard gates he cannot pass (citizenship, clearance, wrong term, non-U.S. location, PhD- or graduate-only postings) are removed silently; D-tier companies are ignored automatically (reversible from /screened); everything else is pinged, best companies first. Exception (Alex, 2026-11-15, fresh-first): postings no older than 4 days are auto-approved for S/A always and for B while the usage caps allow, and B/C pings older than 14 days are archived (`pipeline/fresh.py`, config `fresh`). Apply-on-release (Alex, 2026-12-02; on only when `fresh.enabled` and `fresh.approve_on_discovery`): `collector.screen_and_ping` approves a fresh job the moment it passes the screen (`fresh.release_pick` / `approve_on_release`, tiers in `fresh.auto_tiers`, S/A/B/C at go-live) and hands it to the worker without a ping; quiet hours and the ping cap no longer hold it (`ping_deferred` NEW jobs are swept by `run_cycle`). The shared kill switch is the file `Auto Job Applier/PAUSE` (`fresh.paused()`, also read by Smart Apply). Watchlist polling (2026-12-15, "find and apply within an hour"): intervals come from `watchlist.poll_minutes_by_tier` (API boards S/A every 5 min, B/C 15, D/unscored 30; Workday S/A every 20 min, the rest hourly). Each ATS has a `watchlist.BoardReader` in `watchlist.READERS` (`register_reader` adds a platform; `api=True` readers go on the API thread pool, `api=False` on the paced thread). Workday throttles with HTTP 429, so its calls are paced per host cluster (wd1, wd3, wd5, ... each `workday_min_gap_s` apart, `workday._paced_post`); a 429 is retried after `workday_retry_waits_s`, then backs off only that cluster (`workday.host_wait`, its boards are skipped until it is free, their poll time is not stamped) and never counts as a board failure. Every page of intern results is read (`workday_max_pages` 50 is only a safety cap; it was 5, which cut boards off at 100 results). While Smart Apply fills or prefetches a Workday application it writes an expiring marker (`%LOCALAPPDATA%/SmartApply/workday_busy`, `watchlist.smartapply_workday_busy`), and the watcher skips Workday boards and its Workday thread waits a minute at a time (2026-12-03: the watcher's 429s were failing Smart Apply's fills). The collector merges and screens feeds and API boards first, then Workday, so a release is not held behind the slow Workday pass. Fast watching (Alex, 2026-12-02: "get all job listings as soon as they are posted"): with `watchlist.watch_threads` the boards leave the 15-minute collector cycle for two `collector.WatchThread`s started by `serve`: "api" (every API reader, a pass every `api_tick_s` over whatever is due, fetched on `api_workers` threads and merged in chunks, best tiers first) and "workday" (one board per host cluster per pass, the clusters in parallel, passes back to back); merges share `collector.MERGE_LOCK`. Every new job from any source with an ATS identity adds its board (`collector._watch_board` -> `watchlist.auto_add_seen`, every tier including D and unscored, `auto_add_tiers` "all"). `python -m pipeline watch-backfill` (dry run, no network, counts only) / `--apply` adds the board of every job ever stored plus every scored company whose board can be proven (Greenhouse board name, or the company named in an Ashby/Lever posting); each new board must answer and list jobs before it is enabled, a failing one is stored disabled with the reason in `last_error`. `serve` also runs `upkeep.UpkeepThread`: needs_jd jobs are retried hourly (6 tries, then the wait doubles to 24 h; short links resolved first; browser allowed; config `jd_retry`), and a health toast fires when a feed or a board group has failed for 6 h or nothing was discovered for 3 h on a weekday 8 AM to 11 PM, at most once per condition per 6 h (config `health`, on by default, separate from `notify.enabled`). Browser JD fetches all run on one dedicated thread (`browser._on_browser_thread`; Playwright objects belong to the thread that made them). A board's first poll seeds postings older than the fresh window quietly (flag `seed`, no ping). Greenhouse watch polls use the light list (no descriptions); the JD is fetched before screening. Workday "Posted N Days Ago" becomes `date_posted` (`sources.workday.posted_date`).
Release order (Alex, 2026-12-14/15): S > A > B > C (fresh) > older still-open > D. `fresh.release_low_priority` (run by
`run_cycle`) approves, two a cycle and only while `fresh.waiting` is empty (no non-D job approved or building here, or
finished and not yet started by Smart Apply, whose DB it reads read-only) and the usage full gate is open: first older
never-applied postings (`older_enabled`; seeds S/A/B/C, pinged or stale-archived S/A/B, up to `older_max_age_days`),
each confirmed still open (`postings.confirm_open`: the ATS API, else listed within 3 days; a closed one gets
`posting_gone` and goes inactive), event `approved_older`, flag `older_release`; then fresh D jobs (D in `auto_tiers`;
the collector still ignores D first), event `approved_d`, flag `d_release`. Neither is cap-exempt. Smart Apply orders
its release the same way. Company tiers are read under any spelling (`company_names.company_key`: legal suffixes,
punctuation, "The", parentheticals, aliases; Smart Apply has an identical copy); the collector scores every unscored
company past the screen each cycle (`rank.scoring_queue`); `python -m pipeline rescore [--big] [--floor C] [--apply]`.
"N Locations" is read from the posting before the screen (`locations.resolve_into`: Workday job API, else a
"Location(s):" block in the JD; any U.S. location is U.S.); `resolve-locations [--apply]` redoes old ones. Screen
(2026-12-15): a software or AI title beats the list's category (`sources.base.title_category`), deep learning / NLP /
LLM / cyber title words count, "Full-time Internship" is an internship, a degree "Incomplete" passes; `rescreen
[--days 30] [--apply]` moves back what the old rules removed. Company boards list every internship with no category, so the title alone decides
(2026-12-15: the loose rule read any "engineer", "platform", "security" or an `ios` inside "Studios" as Software and
auto-approved controls, packaging, sales and creative roles): other engineering disciplines and business words go first
(`sources.base._OTHER_DISCIPLINE`, `_BUSINESS`) unless the title names software work outright (`_NAMES_SOFTWARE`:
software, developer, ML, QA automation, information/IT/network security, platform infrastructure). `recategorize
[--days 45] [--apply]` re-files watched-board jobs: not yet approved -> screened_out, later -> `do_not_apply`.

## Where things live

- `playbooks/`: the method. `ASSETS.md` (single source of truth about Alex), `PORTFOLIO.md` (every existing repo with measured numbers), `LIBRARY.md` (generated compact index of PORTFOLIO.md), `IDEAMAKER.md`, `RUBRIC.md` (the standard, versioned), `BUILDER.md`, `RECONCILE.md`, `CRITIC.md`, `templates/`.
- `roles/`: one folder per role; `roles/INDEX.md` is the cross-role memory (names, schools, tags, projects, repos).
- `projects/`: one repo per project (13 seeded from the original portfolio; each has its own `.git` and `origin` on github.com/alexdoe-dev).
- `pipeline/`: the Python package. `python -m pipeline serve` runs everything; see README.md.
- `archetypes/`: approved archetype resumes (backend, ml, data, quant, systems) for the light and archetype lanes. Full-pipeline quality spend goes to S/A companies only (config `tiers`).
- `experiments/`: kept experiment kits (e.g. `reuse_vs_design/`, the S/A project-policy test).
- `data/`: SQLite store, logs, fetched JDs, toast XML. The private repo carries it except logs and the live database; `python scripts/data_sync.py export` refreshes `data/snapshot/` (gzipped database, project repo list) before a push, `restore` on a fresh clone.
- Usage brake (`pipeline/usage.py`, config `usage`, set by Alex 2026-10-09): every `claude -p` run's `rate_limit_event` is saved to `data/usage_latest.json`. Full-lane stages wait while this project's estimated share of the week is at `project_cap_pct` (40), its share since local midnight is at `daily_cap_pct` (6), or the account's week is at `hard_cap_pct` (70); light tailoring and company scoring stop only at the hard cap. S/A jobs (config `fresh.cap_exempt_tiers`, Alex 2026-11-15) skip the project and daily caps too and stop only at the hard cap. The dashboard shows usage as % of the week, never dollars (Alex cares about the weekly limit, not cost).
- `tests/`: pytest suite, offline by default (`python -m pytest tests -q`).

## Rules for anyone editing here (humans or headless runs)

- No em dashes anywhere (resumes, docs, READMEs, dashboard copy, this file). Alex flags them as AI-sounding. Use commas or restructure.
- Dates on resumes: never in the future, never in the current month (except real artifacts and the graduation line). Acme Labs ended Jun. 2026; never "Present".
- A headless run with cwd inside `roles/<folder>` sees this file automatically. Follow the playbook named in your prompt and the completion protocol it states. Do not ask questions; no human is watching.
- When Alex corrects something: add a line to the changelog in `playbooks/RUBRIC.md`, then apply the correction to the relevant playbook. Corrections compound; that is how quality is preserved across unattended runs.
- The three original folders under `C:\Users\Alex\Downloads` (Resume Tailor Ideamaker, 3 Projects, job notification) are never modified by this project.

## Toolchain

Python 3.12 (`C:\Users\Alex\AppData\Local\Programs\Python\Python312\python.exe`), MiKTeX pdflatex, Poppler pdfinfo, `claude` CLI (headless `-p`), `gh` (logged in as alexdoe-dev), WSL2 Ubuntu-22.04 (g++ 11.4, CUDA 12.4 at /usr/local/cuda/bin), MSVC 2019 Build Tools, JDK 21, Windows PowerShell 5.1 for toasts.

**PhD postings, 2026-12-16 (Alex: "I don't have a PhD so don't apply to any jobs like the meta PhD one"):** `screen.PHD_REQUIRED` also
catches "currently has, or is in the process of obtaining, a PhD" / "working towards" / "completing" / "enrolled in";
`screen_jd` checks the posting's own heading line (short line holding the title's first words) for "(PhD)" the list's
title dropped (Meta). A bachelor's/undergraduate mention anywhere keeps a posting in. `python -m pipeline degree-recheck
[--apply]` reruns the degree rules on unapplied jobs: not yet approved -> screened_out, later -> `do_not_apply`.
Applied on 2026-12-16: 3 screened out, 22 flagged (ten Meta "(PhD)" roles among them); 5 open Meta PhD applications
in Smart Apply were skipped. Already sent before the rule: Lucid, KLA, ASML, XPENG (Master's/PhD postings); no Meta PhD job was sent.
