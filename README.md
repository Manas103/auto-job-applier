# Auto Job Applier

Two cooperating tools for internship applications, driven by Claude Code (`claude -p`) on Windows:

| Folder | What it does |
|---|---|
| `Total Job Application process flow/` | **Resume pipeline.** Collects new internship postings from public lists and watches company job boards directly (Greenhouse, Lever, Ashby, Workday and others), screens them (U.S.-only, no PhD-only roles), ranks companies into tiers, and for each approved job builds a one-page LaTeX resume: either the full tailoring stages (ideamaker, builder, reconcile, critic) or the faster *library* lane, which picks the best-fitting projects from a fixed project library by keyword coverage. Local dashboard on `127.0.0.1:8765`. |
| `Smart Apply/` | **Form filler.** Takes a finished resume from the pipeline, opens the job's application in its own Chrome window, and fills it (Workday, Greenhouse, Lever and Ashby adapters; other sites go to a fenced browser agent or a Claude in Chrome lane). Every filled form is double-checked (a rule check of each answer plus a model check of the final page) before anything is submitted. Dashboard and home page on `127.0.0.1:8770`. |

Each folder has its own README (setup and commands) and CLAUDE.md (design rules and hard-won ATS quirks).

## What it can do now

- **Apply on release.** With `fresh.enabled` (pipeline) and `release.enabled` (Smart Apply), a new posting is found within minutes of going up, gets its resume and is filled the same hour. Both are **off** in the example configs.
- **Auto-submit, off by default.** `auto_submit.mode` is `dry` in `config.example.json`: forms are filled and checked, but held for you. Set it to `live` only after you have watched a few dry runs; `max_per_day` caps it, `python -m smartapply pause` stops it.
- **Questions inbox.** Questions the rules cannot answer from your profile are collected on the dashboard; your answer is remembered and the job is refilled.
- **Email codes and outcomes.** Read-only Gmail IMAP enters post-submit security codes, confirms submissions, and sorts replies (assessments, interviews, rejections) per resume cohort (`python -m smartapply outcomes --scan`).
- **Do-it-yourself pile.** Sites that cannot be automated (for example SmartRecruiters uploads) and referral companies go to a pile with a ready-made packet (`python -m smartapply self`).

## Setup

1. Python 3.12, Google Chrome, the Claude Code CLI on `PATH` (logged in), and for the pipeline a LaTeX install (`pdflatex`, `pdfinfo`).
2. In each folder: `pip install -r requirements.txt`, then copy `config.example.json` to `config.json` and adjust.
3. Describe yourself:
   - `Total Job Application process flow/playbooks/ASSETS.md`, `PORTFOLIO.md` and `playbooks/library/` (`projects.yaml`, `skills.yaml`) hold a **fictional example applicant** (Alex Doe). Replace them with your own facts and repos.
   - `Smart Apply/profile.example.yaml` -> `Smart Apply/profile.yaml`, or run `python -m smartapply setup`.
4. Optional: Gmail confirmation and verification-code reading uses read-only IMAP with an app password in `Smart Apply/mail.env` (`GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`). Never commit it.

Everything personal (`profile.yaml`, `config.json`, `data/`, role folders, generated resumes, documents) is git-ignored.

## Tests

```
cd "Total Job Application process flow" && python -m pytest tests -q
cd "Smart Apply" && python -m pytest tests -q
```

The Smart Apply guard and adapter tests launch a real Chrome on a temporary profile against local fixture pages. Tests that need a running install (your `config.json`, `profile.yaml`, role folders or project repos) skip until those exist.

## Ground rules baked into the code

- Filling never submits. Three guard layers block submit clicks, submit requests and form submits while filling; submitting is a separate step that runs only after both checks pass, and only when you turned auto-submit on.
- Knock-out answers (sponsorship, citizenship, clearance, salary, relocation) come only from your profile or are left for you.
- No CAPTCHA solving (a CAPTCHA is brought to the front for you), no LinkedIn Easy Apply automation, no em dashes in generated text.
- No secrets in the repo, the database or logs; site passwords live in Windows Credential Manager.
- Signatures, NDAs, non-competes and anything only you can decide are left for you.
