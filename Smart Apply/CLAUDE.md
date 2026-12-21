# Smart Apply

Fills job applications up to Submit, and (since 2026-11-10, only through `submit.py`'s gate) may submit them. Reads the pipeline's role folders and jobs
(`C:\Users\Alex\Downloads\Auto Job Applier\Total Job Application process flow`, read-only), opens each application in the
SmartApply Chrome profile (its own window, never focused), fills it, and leaves the tab for Alex to review and
submit in one sitting. Design and evidence: `research/00-RECOMMENDATION.md`.

## Rules that do not bend

1. **Only `submit.py`'s gate may submit an application** (Alex, 2026-11-10: "it can just do the application itself
   and then click apply"). Filling never submits: three guard layers are always on while filling
   (`smartapply/browser/guard.py` + `actions.py`): tool-level refusal on the real element, per-page network aborts of
   the ATS submit request, and a TTL-bound DOM blocker. `submit.submit_now` runs after the fill, on a new connection
   with the guard disarmed, and clicks the one visible submit button of the form (never Enter, never `form.submit()`,
   never a model, never the browser agent). The gate (`submit.gate`) needs ALL of: the ATS in config
   `auto_submit.enabled_ats` (`"*"` = every site, Alex 2026-12-02) and not in `never_ats`; no `PAUSE` file
   (`Auto Job Applier/PAUSE`, `smartapply pause|resume`, dashboard Control page; checked again right before the click);
   Review reached with nothing failed, left or unanswered; both answer checks clean (`audit.json`, `audit_fill.json`);
   every answer at least `min_confidence`; no duplicate company+title applied; pipeline flags clean (location flags
   `non_us_location`/`location_unknown` fail it); under `max_per_day` (0 = no daily cap since 2026-12-02, Alex: "we can do it unlimited"); the tab still holding exactly what the fill
   left; then, right before the click, `form_check` (free: names, email, phone, address with apartment, zip, LinkedIn,
   page error banners) and `final_check` (one Sonnet pass over fields, page text and screenshots) find nothing wrong,
   else the app is held as `precheck`. These double checks stay on every submit ("We won't ever remove double checking
   for right now", 2026-12-02). The 50-review clean streak and spot checks are no longer gates (his decision that day);
   `smartapply trust` still measures them. `auto_submit.mode` "dry" stops one step short: the gate and both checks run,
   event `auto_submit_dry`, tab labeled "[SUBMIT] ... (checks passed)"; only "live" clicks.
   **Claude in Chrome lane** (`chrome_lane.py`, `playbooks/CHROME_LANE.md`, `hooks/chrome_lane_guard.py`; Alex
   2026-12-02: "Run it automatically but only give me the pop-up if there is a CAPTCHA"): Lever, Workable,
   SmartRecruiters and iCIMS (`submit.CHROME_LANE_ATS`) reject the SmartApply browser, so `claude -p --chrome` fills
   them in his own Chrome (config `chrome_lane.device_id`), in a tab group of that session, never submitting (guard: no
   Enter, no newline, JS only to set the title, uploads only from the workdir). The same gate (`lane="chrome"`; the
   before-typing answer check is waived only when nothing was drafted) plus `form_check` and a text-only `final_check`
   (no screenshots of his browser) then allow a second, resumed session exactly ONE click (counted by the guard) on
   the submit button the snapshot named. This is the only path where a model clicks Submit, and only after the gate.
   **After the click**: confirmed text = applied; a CAPTCHA challenge or an email-code page goes to `presence.py`
   (pop-up now when he is "here" and active within `presence.idle_away_s`, else waits; one pop-up at a time, given up
   after `give_up_s`); an email code is read from Gmail and entered by Smart Apply itself since 2026-12-16
   (`auto_code.py`, no pop-up; before that it was put on his clipboard and never typed);
   errors or no proof leave it [YOU] (`submit_error`, `submit_unconfirmed`). Never widen the gate without Alex,
   never add another submit path, and never let a model click Submit outside the Chrome lane's gated one-click step.
2. **The SmartApply window never takes focus.** Tabs are created with CDP `Target.createTarget(background=true)`
   plus an attach nudge (`chrome.open_background_tab`); every application gets its own window, parked off-screen
   in the normal state and never minimized by us (a minimized window renders at 1 fps and restoring it via CDP
   steals focus; see `ensure_parked`). Never call `Target.activateTarget` (it moves the foreground when Chrome was
   started from a terminal; `activate_tab` is a no-op on purpose) and never share a window between applications
   (a non-active tab is throttled). `unpark_all`/`bring_to_front` run only from `Runner.open_review` and
   `smartapply review`, i.e. only because Alex asked. The one other exception: a fill that stops on a CAPTCHA pops its own window to the
   front (`Chrome.pop_up`, called from `filler._present` when the reason is `captcha`), because the challenge expires
   (Alex, 2026-10-30). It fills his vertical side monitor when one is connected (Alex, 2026-12-02; config
   `chrome.popup_monitor`, "portrait" or "main"): placed on-screen by CDP, then moved by Win32 in physical pixels,
   because CDP and DPI-unaware coordinates shift with his scaling and arrangement (measured: 150% main put a
   CDP-placed window off-screen). Nothing here solves the CAPTCHA. When a fill ends, `Chrome.present` moves its window on-screen
   behind every other window (CDP bounds plus a Win32 `SWP_NOACTIVATE` push to the bottom; measured: the foreground
   window does not change), because a parked window's taskbar button only "activated" it off-screen (2026-10-05). Never call Playwright's `new_page()` on the SmartApply browser.
3. **Never write the pipeline's DB or role folders.** "Applied" is reported through the pipeline dashboard's own
   `POST /job/<id>/applied` (`smartapply/applied.py`).
4. **Never guess a knock-out answer** (sponsorship, citizenship, clearance, relocation, salary): those come from
   `profile.yaml` or are left `needs_human`. Never claim anything the reconciled resume does not support.
5. **No em dashes anywhere**, including generated answers (`util.scan_em_dashes` gates them).
6. **No LinkedIn Easy Apply automation**, no CAPTCHA solving, no third-party CAPTCHA services.
7. **Secrets live in Windows Credential Manager (`vault.py`) and Archon's `.env`, never in the DB or logs.** Gmail is
   read-only IMAP (`BODY.PEEK`). The one copy outside them is the private repo's `secrets/` (Alex, 2026-11-21: commit
   everything a fresh clone needs; the repo stays private), written only by `scripts/secrets_sync.py export` and
   loaded on another machine by `restore`.
8. **Every subprocess uses `CREATE_NO_WINDOW`** (`util.no_window_flags`); Chrome uses `util.detached_flags`. The
   scheduled task runs `pythonw`, so `__main__` redirects stdout/stderr to `data/logs/pythonw.log` first.

## Where things live

- `smartapply/` package: `intake` (pipeline jobs, role folders, ATS detection), `profile`, `tracker` + `models`
  (state machine), `browser/` (chrome, guard, actions, later mcp_server), `adapters/` (one per ATS), `prefetch/`
  (question readers), `answers` (Claude answer writer), `claude_runner`, `applied`, `daemon`, `web/` (dashboard on
  127.0.0.1:8770), `notify`.
- `playbooks/`: method files given to Claude runs (`ANSWERS.md`, `BROWSER_AGENT.md`).
- `data/`: SQLite tracker, logs, `applications/<pipeline job id>/` workdirs. Committed except logs and the live database (`data/snapshot/` holds a copy made by `secrets_sync.py export`).
- `documents/` (committed to the private repo): `Alex_Doe_Unofficial_Transcript.pdf` (cleaned: no student ID, birth date or residency line; source `documents/src/transcript.tex`), uploaded on Greenhouse and Ashby when a file question asks for a transcript (`profile.transcript_path`); the unredacted original is in `documents/private/`.
- `research/`: the five research reports and captures behind the design.
- Chrome profile: `%LOCALAPPDATA%\SmartApply\ChromeProfile` (port from `DevToolsActivePort`, never a fixed port).

## Commands

`python -m smartapply setup | doctor [--agent] | queue [--candidates | --add IDS] | fill JOB_ID [--dry-run] | batch [--n N | --ids IDS | --ats agent | --no-agent | --fresh | --skip-if-busy] |
review | applied JOB_ID | memory [--forget ID] | account list|set|delete | chrome start|status|tabs | serve | install-task |
trust [--changes N] | submit JOB_ID [--now] | policy [--set k=yes ...] | pause | resume | here | away | release-status |
chrome-lane JOB_ID | outcomes [--scan] [--days N] [--no-model]`. Tests: `python -m pytest tests -q` (the guard and
adapter tests launch a real Chrome on a temp profile and fill fixture pages under `tests/fixtures/pages/`).

## Adapters (Workday, Greenhouse, Lever, Ashby; the browser agent for the rest)

An adapter fills only what the prefetcher listed plus what a DOM sweep finds (Greenhouse education and EEO controls
differ per board; Ashby adds texting consent), and records every field as filled / failed / left_for_human /
skipped. New rules in `answers.py` must be profile facts or exact option picks (GPA ranges, graduation dates,
school lists with an honest "Other"), never inferences about Alex; optional questions nobody but he can answer
are skipped rather than sent to Claude. Compliance attestations (relatives, government employment, convictions,
non-competes, debarment) come only from `profile.attestations`; `None` means left for him. Logistics Alex stated
once (2026-10-01) live in `profile.defaults` (summer start, driver's licence, essential functions, travel, on-site,
commute city, pay range, salary text, full-time availability, offer deadlines) and `school.high_school_*`;
`answers._logistics` applies them with the job row (title, locations, posted pay) for context. Embargoed-country
questions ("are you a citizen or permanent resident of Iran, Cuba, ...") are answered "No" only when the whole list is in
the label and none of `work_auth.citizenship` (from the profile) is on it; a "confirm you are not ..." wording
stays his. The "a country that is NOT Iran, ..." wording is answered by his U.S. permanent residence (a generic export-control rule once answered "Yes" to the plain one because
its label says "export control laws"; Workday dropdowns cannot be reset to "Select One", only a reload of an unsaved
page clears them). Every fill rebuilds answers.json (free; earlier Claude answers are reused): a refill that reused an old packet kept "decline" answers after Alex set his EEO facts (DraftKings, 2026-10-01). Gender matching knows Male/Man/Cisgender man; the previous-employee rule answers yes/no questions only (it once matched an essay). Fixed 2026-10-09 from Alex's 2026-10-06 report: "If yes / If so" follow-ups to a question answered No stay blank ("N/A" when a required text box) and wait for him when the parent is his; ranked "First/Second/Third location preference" take distinct cities in his order; "current or previous job title" is his most recent non-open-source role title (Software Engineer Intern), never the student line; "Do you require work authorization?" is the sponsorship question (No); race is South Asian (falls back to a plain Asian option, never East/Southeast Asian), sexual orientation Heterosexual, transgender No; further education and current offers are No (`profile.defaults`).

Workday (`adapters/workday.py`, measured live on Stryker, Amgen, DraftKings and Barr): wrappers are
`formField-<name>` with `data-fkit-id="<row>--<field>"`; rows are located by that prefix after Add, never by assumed
numbering; a tenant's undeletable default row is reused. Dropdown listboxes stay in the DOM after closing (pick the
visible one), prompt popups stay open after a pick and intercept the next click (close with an outside click on
the job title), date spinbuttons are typed digit by digit behind their `-display` div (one Backspace per digit when
clearing, never more), and long prompt lists only search on Enter: `Actions.press_search` allows Enter solely in
an `<input>` outside any `<form>` marked as a search box. The DOM guard blocks a form submit only when its submitter
looks like "submit the application" (Workday's sign-in and Save and Continue are real form submits). Accounts:
`vault.py` (Credential Manager, key `workday:<tenant>`), password saved before the Create click. Every new account
gets Alex's default password (`vault.new_account_password`: the Credential Manager entry `default:new_account`, set
with `smartapply account default`; a generated one only when a site's rules reject it). Never write that password into
the repo, the DB, logs or memory. verification link
from `mail.py` (`BODY.PEEK`, sender `*@otp.workday.com`, link `/activate/<token>`) opened in a second background
tab. A page is left for Alex when a required answer is his (Next only shows the inline errors), so he finishes
that wizard himself. Learned 2026-09-27 on DraftKings, Amgen, Stryker and Barr: some sign-in pages open with
Apple / Google / "Sign in with email" buttons (`_reveal_email_form` clicks the email one first); the auth overlay
`click_filter` can itself be `div[role=button][aria-label=Submit]`, so both guard layers judge the button it covers
(`AUTH_AUTOMATION_IDS` exempts the two auth button ids from the "submit in the automation id" rule; a covered
"Submit" stays blocked, `tests/fixtures/pages/overlay.html`); reopening `/apply/applyManually` while a saved draft
exists renders "Something went wrong", and the draft is continued from Candidate Home through the application's
Related Actions menu (`_continue_from_candidate_home`, page name `error`); a resumed draft keeps the legal name in
hidden inputs, which count as kept, not failed. Every SmartApply Chrome restart loses the open tabs (target ids die
with the process): refill the rows that point at dead tabs. 2026-10-01 batch of 20: a required default Languages
row (HP) is filled from `profile.defaults.languages` with the strongest proficiency (`_fill_languages`); the
My Information "How Did You Hear About Us?" list falls back through Job Board, Career Site, Company Website, Other
(Cigna); a verification mail is searched back to the account's creation time on a refill (P&G). An existing account
whose password is not in the vault (Salesforce) stops at `login` for `smartapply account set <tenant>`.

Ashby saves every field to its server as it changes (`op=ApiSetFormValue`, each response is the whole form with every stored value) and Submit validates that copy, not the page: Harvey (2026-10-05) showed four filled fields that the server never had, and a date typed key by key was stored as 2002-05-01. So dates are typed MM/DD/YYYY in one step, and `_verify_server` compares every filled field with the last server copy at the end of the fill, re-enters a mismatch once (an unchanged value saves nothing, so text is cleared first and boxes are re-ticked) and fails it otherwise. The "are you based in this location" statement question is answered from the commute city, never by the on-site rule's "Yes" (which once claimed he lived in San Francisco).

Fixed 2026-10-10 from the first autofill round after the reset: Ashby yes/no buttons and option radios toggle, so a refill leaves a pressed or checked answer alone (clicked off and on only when the server copy needs a resave); `server_values` maps a ValueSelect's stored option id to its label; a Workday source category whose sub-list has no honest entry is backed out of so the next candidate is tried (Adobe, Kensho: none fits, left for Alex); Greenhouse degree lists that only search get the first word typed ("Bachelor") and a read-back equal to the picked option counts; master's/PhD-premise questions are No (N/A when offered); `\bmajor\b` ("majority owned"); graduation options "May/June 2028", "Spring/Summer 2028" and month-only lists.

Fixed 2026-10-13: "how did you hear" takes the best non-referral option (`best_how_heard`, Alex 2026-10-11), and named organizations or programs never count (TMCF, NSBE, "Wall Street Bound": membership claims); Workday `_pick_source` backs out of a category whose sub-list has nothing honest and tries the next one; free-text how-heard is "Company careers website". The relatives rule skips citizenship and export-control labels (Intel's note says "family based immigration" and "U.S. Government", and it answered "No" to "are you a U.S. citizen or lawful permanent resident"). A graduation text box with a stated MM/YYYY format gets that format. "Able to live in the country where this role is located" is Yes for a U.S. posting. Later the same day, from Alex: `attestations.owns_intellectual_property` (No) and `relatives_employers` ([Initech]: a relatives question there stays his), "family member of a partner at <firm>" reads the relatives fact, "what year in college" follows from the graduation date, a salary-expectation text box takes the posted pay only when it reads as money, and "Campus Ambassador" is never a how-heard pick. Evening: English proficiency picks "Native" over "Fluent" (he is a native speaker; Workday `PROFICIENCY_PREFERENCE` too); the Workday Skills prompt gets up to 8 skills from the role's tailored resume Skills section (`intake.resume_skills`, exact matches on the tenant list only); the IP rule leaves "bound by any confidentiality/non-compete agreement" to the agreements rule; "SF"/"LA"/"DC"/"NY" count as U.S. locations. Brevan's visa/non-compete textareas only register typed input (`insert_text` plus input/change events), not `fill`. Salary expectations (Alex, 2026-10-13): a posted range is quoted back ("In line with the posted range ($X)", the low number in a number field); without one the question goes to Claude despite KNOCKOUT (`SALARY_ASK`), which names a figure at the low-to-middle of the company's usual pay, and "Open / negotiable" is only the no-Claude fallback. The text degree rule skips "what opportunities / area of interest" questions (Intel typed his degree there). Workday adds a Languages row per profile language when the section is empty (Intel), closes popups before each row field (Adobe's year fields), opens a generic "<Company> Source" folder for how-heard, and the skills step waits for fresh search results (stale lists made 3 refills pick 2 of 8). Fixed 2026-10-14: profile rules for full legal name, "current school or university", "provide your phone number", government-or-public-institution employment, valid work/residency permit (Yes for a U.S. posting), winter-or-summer preference (Summer), and graduation lists "May - Aug 2028" / "2028 academic school year"; LGBTQ+ is "No" (Alex), never the decline option. Workday Candidate Home with several drafts matched nothing (the Related Actions button has no text) and continued the first draft, so the HPE Software Engineer refill filled the Software Intern draft: drafts are now matched on their row's requisition id or title, and an unmatched list stops instead of guessing. Fixed 2026-10-15 (Alex): every fill ends by labeling its tab (`filler.tab_label`): "[SUBMIT] <company> <title>" on Review, "[YOU] <company>: <first questions left>" or the reason (sign in, solve the CAPTCHA) otherwise; an interval keeps the title because single-page ATSs rewrite it. A major or degree question that also asks why or what inspired it goes to Claude, not the one-word rule (`answers.ESSAY_TAIL`). Same day: "Are you younger than 18?" is No (GE HealthCare got Yes from the over-18 rule; "18 or older? If you are under 18, ..." stays the plain question), a notice-period list without "none" takes its "Less than N days" bracket, and "do you require relocation assistance / housing" no longer reads the relocation fact (S&P got Yes).

Fixed 2026-11-10 from the Claude-in-Chrome comparison (9 jobs, both systems): an option that claims he lives near the office ("Yes, I live locally", "Yes, local to NYC") is never picked away from his commute city; it becomes the willing-to-relocate option or waits for him (`answers._local_claim_fix`, after every select pick, whichever rule chose it). Disability options worded "I do not have a disability ..." match; password boxes are never filled; the full-time rule skips "have you ever applied to a full time or internship position"; offer deadlines No picks a "Not right now" statement and leaves "If you have upcoming deadlines" blank; sponsorship lists prefer "N/A (I do not require ...)" over an option that only starts with "No" ("No Current Work Authorization"); "(Please enter N/A if you do not require work authorization)" boxes get "N/A"; name pronunciation is his (the pronoun rule matched "pronounced"); "If you selected 'Other'" / "If you heard through an employee" / self-describe follow-ups stay blank; a list-the-countries export-control text box is his (it got "Yes"); a school select with no listed options (Lever "university" cards) passes the name to the live select. Workday degree candidates include "Bachelor Degree" (GM). Greenhouse react-selects keep a value already in place (a multi-select hides selected options, so refills found nothing). The agent's `upload` resolves a custom "Select file" button to its hidden file input (or catches the file chooser), and the snapshot keeps opacity-0 checkboxes/radios that have a visible label (Eightfold). Refills clear a text box whose answer is now blank only when it still holds a value a fill of ours typed (`typed_history.json` per workdir, `Adapter.clear_stale_text`).

## Toward no review (2026-11-10)

Alex's goal: fills accurate enough that he does not review them, then submitted automatically. Four parts:

- **Answer check (`audit.py`, `playbooks/AUDIT.md`, model `claude.audit_model`, Sonnet).** Before typing, every
  drafted answer (with options, section, help text, the question before it and its answer, the posting's
  location and where he lives) is read by one model call; a sure problem with a listed better option is corrected
  (source `audit`), otherwise a required question is left for him and an optional one left blank. Knock-outs are
  only corrected when `policy.knockouts_from_profile` is on. After typing, `audit_fill` checks the values the
  first check never saw (DOM-sweep extras, the browser agent's fields) and fails a bad field. Identical inputs reuse
  the verdict (refills are free). Measured live 2026-11-10 on the 7 wrong answers from the Chrome comparison: all 7
  caught, the correct GPA left alone, 8 to 14 s and about $0.03 to $0.07 per call. The answer writer
  (`ANSWERS.md`) now also gets the posting location, his city and each question's previous question.
- **Standing policy (`profile.policy`, `smartapply policy [--set k=yes]`).** `consent_data_processing` (recruiting
  data/privacy consent boxes, never marketing/SMS/partners), `certify_true` (true-and-complete certification),
  `knockouts_from_profile` (unanswered knock-outs go to the answer writer, accepted only with `profile_fact`
  naming a stated profile path and confidence 0.9), `previously_applied_from_records` ("applied here before?" is No
  unless Smart Apply or the pipeline has an applied record for that company, `answers.applied_before`; a record
  makes it his even without the policy), `e_signature` (legal name in signature boxes, today's date beside them).
  None = left for him, as before. The Greenhouse checkbox sweep ticks boxes the policy covers.
- **Measuring (`review_watch.py`, tables `corrections` and `review_outcomes`, `smartapply trust`).** The fill's
  end state is saved (`fill_snapshot.json`); the daemon re-reads each [SUBMIT] tab every 10 s over CDP
  (read-only `Runtime.evaluate`) into `review_snapshot.json`; when the application is marked applied the two are
  diffed. Workday's summary page is compared by text lines. A snapshot with far fewer fields (thank-you page) never
  replaces the form. Only applications that were on Review count; changed or cleared fields break the streak,
  fields he added that we left blank are recorded but do not.
- **Cleanup (`filler._maybe_rescue`, config `rescue`).** A Workday/Greenhouse/Ashby/Lever fill that stopped only on
  controls its adapter could not operate (LookupError, timeouts, read-back mismatches, Ashby server copy, required
  fields with no rule) and on nothing of Alex's gets one browser-agent pass on the same tab (`AgentAdapter.run(...,
  rescue=items)`, `RESCUE_INSTRUCTIONS`: fix only the listed items, never touch filled fields, continue to Review).
  Cost row purpose `rescue`. A leftover that is his (knock-out, `check:` flag, his essay) means no cleanup run.
  **A/B test since 2026-12-03 (Alex; `rescue_ab.py`, config `rescue.ab`, `smartapply rescue-ab [--rows]`):** each
  stuck fill gets a sticky random arm. A = the gate above. B = `filler.rescue_items_wide`: every leftover except
  `HIS_ONLY` (knock-outs, essays, passwords, CAPTCHA, e-signature, attestations) goes to the agent, `check:` items
  without their old value, even when other items stay his; prompt adds `RESCUE_WIDE_INSTRUCTIONS` (Workday: never
  re-add rows, never Back, prompt-list method), PAGE_ERRORS, STILL_HIS and AUDIT.md's "Rules Alex set"; 100 turns;
  a ready rescue drops the first fill's stale `page` error rows. At `per_arm` (15) each, a toast fires and everything
  runs as A until he chooses. Both arms keep the answer check and the pre-submit checks.
- **Fix before Submit (Alex, 2026-12-04; `submit.fix_items`, `_run_fix`, config `precheck_fix`).** When the
  pre-submit checks find problems the agent can fix ("wrong" ones, plus "doubtful" ones on skills, education or work
  history), the cleanup agent gets ONE pass on the tab (`PRECHECK_FIX_INSTRUCTIONS`: Workday may go Back to the step,
  then Save and Continue to Review), the fill snapshot is retaken and both checks run again; still wrong = held as
  before. Page banners and checks that did not run are never "fixed". Cost purpose and events `precheck_fix`, kept out
  of the A/B arms (`rescue-ab` shows "freed only by check fix" per arm).
- **Decided 2026-11-10 (Alex):** all five policies on. Text messages only when the form requires the consent
  (optional ones declined/unticked). "Applied before" reads Gmail (`mail.application_confirmations`, All Mail,
  read-only, cached per company): a confirmation means Yes (a "this role" question is Yes only when the record names
  the role), none means No. Workday's 403 `S22 permission denied` from the job endpoint is a closed posting (its page
  says "The page you are looking for doesn't exist"), reported as posting_gone. The agent snapshot separates a
  reCAPTCHA badge (ignored), a checkbox widget inside the form (`CAPTCHA_WIDGET`: fill everything else, leave it)
  and a challenge (`CAPTCHA_PRESENT`: stop). The answer check gets the role's experience write-ups and his standing
  rules (how-heard ranking, logistics) so they are not flagged.
- **Applied detection from mail (`confirm_mail.py`, 2026-11-12).** The tab-URL check caught 4 of 21 submits on
  2026-11-11 (Ashby keeps its URL, embedded Greenhouse forms confirm elsewhere, and he closes each tab right after
  submitting). The daemon now reads confirmation mails (All Mail, read-only) every `applied_mail_check_s` (180) s and
  a minute after a tracked tab closes. A mail marks an open application applied only when it arrived after that
  application's last fill started, names the company (a `<tenant>@myworkday.com` sender names only its tenant; one
  bare word counts only in the sender or subject), and, with several candidates, names one title best. Applications
  already applied take part in the matching, so their mails are never handed to another open role at the same
  company (GM 2026-11-12: the "AI & Hardware Analytics" mail marked the open "Mapping" role; undone through the
  pipeline's `/job/<id>/unapplied`). A subject naming a role must share a word with the title. "Continue to apply" /
  "Complete your application" mails never count. Replayed against the 2026-11-11 mails: 21 of 21, no extras.
- **Submitting (`submit.py`, `smartapply submit JOB_ID [--now]`):** see rule 1. Called by `filler.fill_application`
  after a fill that reached Review; does nothing at all while `enabled_ats` is empty.
- **Readable resumes only (`resume_fix.py`, 2026-11-12):** role PDFs built before 2026-11-01 have Type 3 bitmap
  fonts, so an ATS reads "PyT orch" and "classier". 170 of 185 applications through 2026-11-11 uploaded one.
  `intake.stage_resume` and `intake.ensure_clean_resume` (run by `fill_application` before every fill and by
  `selfapply.write_packet`) rebuild a broken staged copy from the role `.tex`, adding `lmodern`, `glyphtounicode` and
  `\pdfgentounicode=1` after the T1 fontenc line. A rebuild is kept only when it compiles, has no Type 3 fonts and
  keeps the page count; otherwise the fill stops as needs_human `broken_resume`. `Actions.upload` refuses any
  `*resume*.pdf` that still has Type 3 fonts. With Alex's go (2026-11-12), the pending role folders were recompiled
  the same way; originals are backed up in that session's scratchpad `role_backup/`.

Fixed 2026-11-13 (34-fill round): "how did you hear" never picks a named school other than SU ("Amherst College",
"Arizona State University", "Illinois State University" on the Federal Reserve list; `answers._NAMED_SCHOOL`); a
Workday phone type is matched exactly first and a "Work Mobile" pick fails the field; `address.county` (Orange)
fills a required Workday "County" (Alcon); a placeholder label ("Select One") under a "How did you hear" section is
read as the section (Hermeus); Lever location retypes just the city and waits 9 s when the first query returns
nothing; a select whose options load only on the page (Lever "university" card) keeps the school name, and
"Level of education completed once you've graduated" is the degree, not the date (Tinder); Guardian's
"resigned in anticipation of involuntary discharge" is No and its AI-screening opt-in "for future opportunities" takes
`defaults.future_consideration` (Yes); the answer check sees the start and the end of a label longer than 700 characters (`audit._clip`; the question
is usually the last sentence); answer memory never reuses a text answer over 200 characters (`memory.ESSAY_CHARS`:
"Why HP IQ?" from the Developer Productivity role was copied onto the AML role); `confirm_mail` ignores "An update on
your ... application" status mails and rejections (one marked the open Coinbase form applied; undone through
`/job/5198/unapplied`). A Workday refill resumes at the draft's last page, so a wrong My Information answer saved in
the draft stays until Alex changes it. A free-text "where did you hear" box repeats the source the form's list picked
(Tinder: the check failed "Company careers website" beside "LinkedIn - Job Posting"). Timeouts seen the same day:
Oracle shows "your session was ended due to inactivity", Workday shows "Something went wrong ... VPS"; both
are fixed by a refill (Workday resumes the saved draft). **Lever cannot be submitted from the SmartApply browser at all** (its hCaptcha rejects the debug-port browser and
answers "There was an error verifying your application", even on a fresh load: 2026-10-20, and six fills on
2026-11-13 that were wrongly blamed on timeouts); Workable likewise. `batch.NO_SUBMIT_ATS` keeps them out of
batches; use `smartapply self`. A refill used to keep a Lever/Greenhouse/Ashby tab that was already on the form URL, expired token
and all; `filler._prenavigate` now always reloads those three over raw CDP (accepting a beforeunload prompt) and
never reloads Workday. Workday's "An error occurred. Please contact Workday Support ... Support ID" on every page of
a tenant was a wd5 outage (2026-11-13 evening: Cloudflare 521 on all *.wd5.myworkdayjobs.com, wd1 fine); check with
curl before debugging.

Refilling a reused tab (2026-10-06, Stripe and Pinterest): when one Playwright connection navigates a tab to a page with
reCAPTCHA iframes, its later `page.route` / `unroute` calls wait minutes or forever. So `filler._prenavigate` loads the
form over the tab's own CDP socket (`Chrome.navigate_raw`) before Playwright attaches, `_same_form` treats
boards.greenhouse.io and its job-boards redirect as the same form, and when Playwright must navigate anyway the guard is
armed first. The Greenhouse question API has one host for both regions (`boards-api.eu.greenhouse.io` does not resolve).

Greenhouse: a career site that only links to the board (Epic Games, Zipline: `?gh_jid=` pages with an "Apply" button
and no `form#application-form`) is left for the hosted board URL built from `ats_params` (same ids). A multi-select
with few options renders as a `fieldset.checkbox` (Rocket Lab, DV Trading): `_checkbox_group` ticks by label.

## The browser agent (every other site)

`adapters/agent.py` + `browser/mcp_server.py` + `playbooks/BROWSER_AGENT.md` + `hooks/deny_all_but_mcp.py`. The filler
opens the tab, disconnects, and spawns `claude -p` (Sonnet) with exactly one MCP server (`--strict-mcp-config`), the
server running under `pythonw.exe` so no console can appear. The server attaches to that one tab over CDP on its
own Playwright thread, arms the guard there (heartbeat every 10 s while idle), and exposes only typed tools built on
`Actions`: `snapshot` (refs like `e12`, stable for the life of the document via `data-sa-ref`; announces a visible
CAPTCHA frame), `fill` (commits a single matching suggestion on a combobox), `fill_many`, `fill_profile` (a profile
fact by field path, so the model never retypes an address or phone), `fill_password` (vault key `agent:<host>`, the
model never sees a password), `select` (native, or a custom widget opened through its `aria-controls` toggle button
with options read inside the controlled popup, Oracle JET included; types the first letter to list options and
matches decline synonyms), `check`, `click`, `upload` (workdir only), `open_application_form`, `navigate` (same site
only), `wait`, `read_verification_mail` (mails since the run started), `report` (`agent_report.json`, rewritten after
every action). After the run, `suspicious_fills` compares every typed value with the profile (case and punctuation
ignored) and turns a near-miss into a failed field for Alex. The prompt hands over `EXPERIENCE.work` and
`EXPERIENCE.projects` separately: projects are never employer rows. Verified live on Oracle HCM (BNY: email code from
Gmail, four sections, final step reached, about $1). Fences, all of them at once: `--tools ""`, `--allowedTools
mcp__smartapply`, `--disallowedTools` of every built-in, `--setting-sources ""`, `--permission-mode dontAsk`, and the
PreToolUse hook passed through `--settings` (verified: a Bash call is denied and shows up in `permission_denials`).
`AgentAdapter.build_report` flags any tool in the run's `system/init` inventory beyond ours; `doctor --agent` runs a
real self-test. `select` on a custom widget clicks the control first and the toggle only if no popup appeared (Oracle
reports `aria-expanded=true` with the popup gone, and its toggle then closes); when nothing matches, the error lists
the widget's unfiltered options so the model leaves a list with no fitting choice (Citizens' Gender: Female / Male
only) instead of probing letters for 120 turns. Tesla's careers site answers automation with an Akamai "Access
Denied": manual apply. The one deliberate exception to "never click an Apply button" is `Actions.open_apply`: on a page
with no fillable field (verified in the DOM) it navigates to the Apply link's href, or clicks a script-driven Apply
button with the DOM layer paused for that click; nothing can be submitted from a page without fields. Never widen
that precondition.

## Neighbours

- Pipeline dashboard: 127.0.0.1:8765. Archon serve: 7788. Smart Apply: 8770.
- The pipeline dashboard's "Fill application" button (its `views.smartapply_fill_button`, URL from its config
  `smartapply.url`) posts `job_id` to our `POST /fill`, which is trusted by the browser's Origin header (pipeline or
  own dashboard), not by our CSRF token. Never make that route a GET.
- Archon counts applied/day from the pipeline's `job_events` with `date(ts, 'localtime')` (fixed 2026-09-27; it used
  the UTC date before). Smart Apply records `ts_local` regardless.
- A pipeline job flagged `do_not_apply` is never a candidate (`intake.candidate_jobs`): set on the pipeline side when
  an application would be a duplicate (HRT Data Scientist 9735, 2026-10-10: HRT takes one application per cycle and
  Alex applied to its program on 2026-08-26). Applications he submitted outside Smart Apply were found in Gmail
  confirmations on 2026-10-10 and marked applied through the dashboard route.
- Answer memory (`memory.py`): only Claude-written answers of an application Alex marked applied, never profile
  facts or knock-outs; `answers.deterministic_answers` takes a remembered answer where the profile has none.
- Claude runs use the Max login through `claude -p` (no API key is configured on this machine). `claude_runner` records each run's weekly-usage reading in `data/usage_latest.json` and starts no Claude call once the week is at 70% (`usage.py`, config `usage_hard_cap_pct`; Alex, 2026-10-09), or once this project (pipeline stages plus our runs) has used the pipeline config's `usage.daily_cap_pct` (6) of the week since local midnight or `project_cap_pct` (40) this week (Alex, 2026-10-10: autofill shares the 6% a day). A batch stops at the brake instead of leaving every written answer blank. Fresh-first (Alex, 2026-11-15: apply within 4 days of posting): `intake.candidate_jobs` puts postings no older than `batch.fresh_days` (4, from the earlier of `date_posted` and `first_seen`) ahead of the backlog, best company then newest; `batch --fresh` fills only those; S/A jobs (`batch.cap_exempt_tiers`, tier from the pipeline's `company_scores`) are filled inside `usage.caps_exempt()`, so only the hard cap stops them, while other jobs are skipped under the project/daily caps. The `SmartApplyFreshFill` task (`scripts/install_fresh_task.ps1`) runs `batch --fresh --n 15 --skip-if-busy` at 9 AM, 1 PM and 6 PM; `--skip-if-busy` does nothing while another `fill` or `batch` process runs.

## Do-it-yourself jobs (added 2026-10-16)

**Initech referral (Alex, 2026-11-20):** a family member works at Initech and refers him, so every Initech job (`intake.referral_reason`: company matching `initech` or a initech host) goes to the do-it-yourself pile and is never filled: `batch.pick_candidates` skips it, `batch.route_referrals` (start of every batch) writes its packet, and `filler.fill_application` refuses it from any entry point (dashboard button, `smartapply fill`). `intake.job_tier` makes it S, as the pipeline does. The Data Engineering Intern (18513) was filled and submitted on 2026-11-20 before this rule existed.

`smartapply self <job ids> --reason "..."` moves an application to state `self_apply` (fills and batches skip it)
and writes `self_apply/<Company>_<Title>_<id>/` with APPLY.md (link, reason, his standard answers, drafted answers),
the tailored resume, the transcript, the experience write-ups and the JD. `smartapply self` lists them;
`--undo` puts one back in the fill queue. Use it for captcha-every-time sites (JPMorgan), Tesla and Google (he does
those himself), postings that forbid AI help (Talos), and forms automation cannot render (Cvent iCIMS).

Fixed 2026-11-15 (10-fill round): a bachelor's pick on a Workday dropdown or prompt never takes an option that leads
with another degree (`workday._no_other_degree`: Bracco's "Master degree (Old bachelor's degree 4-6 years)" matched
"Bachelor's Degree"); "applied for any prior position(s) at ABA within the past 12 months" is the applied-before
question; a month-only graduation list may carry an "*N/A (Not pursuing ...)" option (HNTB); a Workday questionnaire
"Resume Attachment" file box gets the role resume (Ketjen). AUDIT.md now knows English is native, Workday "*"-prefixed
option labels, that an EXPERIENCE "only three entries" note never moves a project into a Workday row, and that a
how-heard pick with no options shown came from the live list. `audit_fill.json` is reused by a digest that does not
include AUDIT.md: after changing the playbook, move the workdir's `audit_fill.json` aside before refilling.

## Apply-on-release (2026-12-02)

Alex's goal: a new posting applied to within minutes, with nothing from him but CAPTCHAs and email codes. The pipeline
approves an S/A/B/C posting the moment it is screened (`fresh.release_pick`, `collector.screen_and_ping`) and builds its
Library Apply resume; the daemon's `release.tick` (every `release.interval_s`, at most `max_queued` on the SmartApply
worker) queues finished fresh jobs, sending `CHROME_LANE_ATS` jobs to the Chrome-lane thread (`Runner.chrome_q`). Queues
are in memory; `release.requeue_after_restart` puts `release_queued` applications back after a restart. This replaces
the `SmartApplyFreshFill` batches (keep that task disabled: two processes would drive the SmartApply Chrome).
`outcomes.py` (table `outcomes`, `smartapply outcomes [--scan]`): employer mail since each applied job (headers first,
bodies only for mails naming an applied company), classified by rules (code/account mails skipped), unclear ones in one
Sonnet call; toasts for assessments and interviews; per-cohort report (custom / light / library) against the
0-interviews-in-226 baseline. `outcomes.daily` (after 8 PM, once a day): that scan, a toast for every automatic submit
with no confirmation mail after 24 h, and the evening summary. Notifications: `notify.enabled`.

## Holds, labels, tabs and the Questions page (2026-12-02 night, Alex)

Every hold has one cause (`tabs.classify`): [YOU] only for what is his (CAPTCHA, email code, password reset,
e-signature, a file only he has, a question), [FIX] for our failures (retried, never shown to him), no label and the
tab closed for applied/skipped/duplicate/closed postings; Review shows [CHECKING] until the gate judges it. Tabs
close by themselves (`tabs.lifecycle_tick`, once a minute): applied after 5 min, skipped at once, waiting tabs when
their form would expire anyway (SuccessFactors 25 min, Oracle 30, Workday 60, others 12 h), oldest first under 2 GB
free RAM, never the one popped for him. While he is "here", waiting [YOU] jobs are refilled fresh and popped on his
side monitor one at a time; a mid-fill email code is copied to the clipboard (never typed). Questions only he can
answer go to `127.0.0.1:8770/questions` (`questions_inbox.py`): answered once ("always" = standing answer used by
the rules, the browser agent and both checks; or "just these jobs"), then the waiting jobs refill. Workday 429s go
back to the queue after 10/30/90 min (`daemon._retry_later`). Facts he stated: spring (Jan 2027) and fall (late Aug
2027) terms are fine, no spouse or partner, not currently employed, no senior-level relative; salary with no posted
pay is our estimate.


## Audit fixes (2026-12-15, Alex's Dec 14 audit; plan `~/.claude/plans/joyful-napping-sparkle-of-812a97f0-...md`)

- **Login health (`health.py`)**: every `claude -p` result is classified; an authentication failure ("Failed to
  authenticate", "reached its time limit") marks the login down in `data/health.json` (toast once), model runs are
  then skipped without a process (`run_claude` returns subtype `auth_down`), `release.tick` starts nothing, and a fill
  stops before typing (`util.InfraError`). A tiny Haiku probe runs every 30 min (5 while down) from the daemon.
  `health.requeue_stranded` puts back applications stopped by infrastructure, never by their content: failed with a
  429 / dropped CDP / network / login reason, answer-writer failures, gate holds for "tab gone" or a check that did
  not run, and needs_human apps whose questions are all answered but never refilled. Retry ladder 10 m .. 24 h
  (`RETRY_LADDER_MIN`), at once after the login comes back. Events `infra_retry`.
- **Gate**: the posting's own locations block a foreign-only job (`submit.us_job`; NVIDIA Canada went in); the
  pipeline screen no longer counts a bare "Remote" beside Canada as U.S. A "doubtful" final-check note now holds
  (after the one fix pass), and a field held earlier with the same value still holds (`same_answer_as_last_hold`:
  re-rolled checks let 16 held apps through).
- **Checks get the posting**: `intake.write_job_json` stores the whole pipeline row (pay, jd_text);
  `refresh_job_json` upgrades older workdirs before each fill.
- **form_check**: whole-word name boxes only; work rows are counted against the role's EXPERIENCE employer entries.
- **Mail**: a mail from another employer's own domain confirms a company only if its subject names it (Waymo's F-1
  visa mail marked Visa applied).
- **Questions page shows only his questions**: answer-writer failures and untriggered follow-ups are ours (hidden,
  retried or skipped). Before anything reaches the page, rule stops ("citizenship option must be chosen", "no degree
  option matches") get one look by the answer writer (`answers.build_packet` second pass; knock-outs only with a
  quoted profile fact). 24 standing answers were saved on 2026-12-15 from known facts.
- Workday skills match "Python (Programming Language)" / "Structured Query Language (SQL)" (`skill_matches`).

## Release order (2026-12-15, Alex: D "after the other types of companies")

`release.tick` takes `batch.pick_candidates(release=True)`: `intake.candidate_jobs` sorts by `intake.release_class`
(fresh non-D, then older postings the pipeline confirmed still open and flagged `older_release`, then D fresh or
`d_release`; the backlog is never released), then tier, company score, newest. A D job is queued only when no better
job was left waiting this tick (held by the room or the usage brake). Only fresh S/A are cap-exempt; older postings and
D use leftover capacity. `intake.job_tier` reads the score under any spelling (`company_names.py`, an identical copy
of the pipeline's; a test in each project checks they match). The `release_queued` event records the class.

## Home page (2026-12-15, Alex: "the best way to ask me one-time questions ... to-dos and when they are due, stats")

`127.0.0.1:8770/` (was a redirect to /queue) is the one place to look: `home.py` gathers (read-only; the pipeline DB
through `intake.open_pipeline_db`), `web/home_view.py` renders. Sections: **Questions** (`questions_inbox.open_questions`,
the first two cards open, "Always" preselected; the answer form carries `back=/` and returns to `/#questions`);
**To do**, soonest first, past-due ones folded below: assessments / interviews / offers from `outcomes` (due from the
mail, `outcomes.due_at` via `parse_due` on DEADLINE_RX, else "about" a week after it came; a later rejection or a
"thanks for taking" mail closes it), CAPTCHA / code / sign-in tabs (due at `tabs.expiry_s`), questions (posting + 4 days),
do-it-yourself jobs (same window, `/packet/<app id>` shows APPLY.md; Initech referrals badged); **This month and last**:
applied (pipeline `applied` events, flags still applied) by tier (`intake.job_tier`) and by who sent it (Smart Apply /
Claude in Chrome auto-submit events, "you, on our fill" = a fill of ours reached Review, else by hand), replies received
in the month, response rate of the month's applications, % applied within 1 h of discovery, median posting to applied,
and the week's usage in % with the 70% cap; **Health**: pause, daemon, Claude login, boards watched / blocked (3+
failures) / stale (no good poll in 24 h), last posting found, trial x/30. `/api/home` is the same as JSON. Measured on
copies of the live DBs: about 60 ms warm. Charts are inline SVG per the dataviz skill (one blue ramp, two validated steps).
Mail: `outcomes.hourly` scans the last 3 days every hour (and reads due dates of up to 15 older rows,
`backfill_due`); `outcomes.daily` keeps the 45-day scan, 24 h confirmation check and summary after 8 PM. Toasts: the
hourly questions toast is gone; one daily "N questions waiting, about M min" after `notify.questions_hour` (9) outside
quiet hours (`questions_inbox.daily_toast`), plus one at once when an S/A application stops on his question
(`maybe_toast_blocked`, once per application per 12 h, event `question_toast`). Migration 0005 adds `outcomes.due_at`,
`due_text`. The pipeline dashboard's nav links back here.

## Claude in Chrome trial (2026-12-15, Alex: "switch all the jobs to using claude in chrome ... a batch of 30")

`chrome_trial.py` (config `chrome_trial {enabled, size: 30, device_id}`, `smartapply chrome-trial [--rows]`): while on,
`release.tick` sends every released job to the Chrome lane (one at a time; event `chrome_trial` with ats/device), then
ends itself at `size` with a toast. Lever, Workable and iCIMS stay in his own Chrome (`chrome_lane.device_id`); every
other site runs in the SmartApply Chrome's own Claude extension (`chrome_trial.device_id`; paired as "SmartApply",
needs his sign-in there). Refills follow the stored lane (`Runner.enqueue_fill` reads `health.lane_of`).
**Helpers (`cic_help.py`, his rule: Smart Apply does only the step Claude in Chrome cannot):** the session stops with
status `blocked` + `{"kind": login|upload|code}` (CHROME_LANE.md 2b); login = Workday `account_step` or vault
email/password boxes (the session clicks Sign in), upload = CDP `DOM.setFileInputFiles` on the pierced document
(reaches closed shadow roots; test `test_upload_reaches_a_closed_shadow_root`), code = `mail.find_code` handed to the
session; then the same session resumes (at most 3 times). Page helpers need the SmartApply Chrome.
**Checks in the lane now:** the fill writes its own fill_report.json (no stale SmartApply rows), the snapshot is
merged with an independent CDP read of the tab (SmartApply Chrome), the after-typing answer check runs on it,
final_check gets screenshots there, doubtful notes hold (no fix pass in the lane) and an unchanged held answer holds
again. A login or machine failure in a session raises `InfraError` (health requeues it, lane kept).
**Workday cap (Alex, 2026-12-15):** RTX, the first trial job, took 151 turns and about 0.6% of the week and ran out on
page 4 of about 7 (a screenshot per dropdown). `chrome_trial.ats_caps` = {workday: 5}: past it, Workday goes to the
SmartApply worker and the trial fills with other sites (`chrome_trial.takes`). Workday sessions get 300 turns / 75 min
(`chrome_lane.max_turns_by_ats`), and CHROME_LANE.md asks for `browser_batch` groups with one screenshot each.
**Review:** `/trial/pdf` (or `smartapply chrome-trial --pdf`, file `data/reports/`, git-ignored) lists every question
and answer per trial job with check flags, for Alex to read through; `/trial/<id>` holds per-field grades.
**Parallel sessions (Alex, 2026-12-15):** `chrome_lane.workers` threads (config 2 to start) run Chrome-lane jobs side
by side, one application never on two workers; the release keeps `workers + 1` in flight. A same-role application
(applied, or earlier and open) is skipped before the fill (`chrome_lane.duplicate_of`). A restart that cut the checks
of a filled job resumes from the gate (`chrome_lane.undecided`, never after a click).


## Claude in Chrome speed test (2026-12-15, Alex: improved Claude in Chrome alone vs split vs Smart Apply alone)

`cic_test.py` (config `cic_test {enabled, per_cell: 4, max_days: 5, measure_first}`, `smartapply cic-test [--rows |
--pdf | --reads APP | --go APP | --measured APP]`). Setups: A = Claude in Chrome alone (playbook v2), B = split (Smart
Apply's adapter fills its part on the session's tab, then the same session goes on), C = Smart Apply alone. Cells:
Workday A/B/C, Greenhouse+Ashby A/B/C, other sites A/C, Lever+Workable A (his Chrome; iCIMS too). `release.tick` asks
`cic_test.assign` per released job (rotation per group in release order, full cells skipped; event `cic_test`). The
first job of each Claude in Chrome cell is a measure run: every field read from text and from a half-size screenshot
(`reading_check.json`) against the page's own read, held before the gate (`cic_test_hold`) until I read it
(`--go` = on to the gate and checks; `--measured` = read, no gate); its cell takes no more jobs until then. The test
ends at full cells or `max_days` (event `cic_test_complete`, toast). The old 30-job trial was closed at 25 for it.
**Playbook v2** (`CHROME_LANE.md`, every Chrome-lane run, not only the test): act by element reference (`form_input`,
`left_click` + `ref`, `scroll_to`), one `browser_batch` per page, text reads by default and half-size screenshots only
where text can be wrong, START_URL straight to the form (the adapter's own `start_url` where one exists), per-site
notes (`playbooks/cic_sites/<site>.md`, `cic_plan.site_key`), and a PAGE PLAN (`cic_plan.build`: answers.json grouped by
page with the exact option text; Workday's My Information / My Experience / disclosures from the profile, EXPERIENCE
and the resume Skills). The guard lets `javascript_tool` run the exact text `SA_READ_FORM`, swapped by the hook
(`updatedInput`) for `review_watch.SNAPSHOT_JS`; a PostToolUse run of the same hook (`post`) saves each read to
`page_reads.jsonl` from the tool's own response. His Chrome's checks now merge that read (no CDP there);
`cic_read_mismatch` logs fields the session reported differently from the page. **Split**: the session opens the
form, reports `blocked: prefill`; `cic_help._prefill` runs the adapter on that tab (Workday `fill(stop_before=
WORKDAY_HANDOFF)` stops on the first question page; Greenhouse/Ashby do their whole fill), writes
`prefill_report.json` (event `cic_split`), and the session resumes with Smart Apply's leftovers;
`chrome_lane.with_split_rows` adds Smart Apply's filled rows to the checks and the review sheet. **Review**: while the
test has jobs, `/trial` shows only its PDFs, one per cell, labelled X/Y/Z from `data/reports/cic_test_key.json`
(random per group); which setup is which shows once every PDF is marked read. Setup C's sheet comes from
`fill_report.json` (every page), not `fill_snapshot.json` (Workday's Review summary only).

## Smart Apply first, Claude in Chrome when it stops (2026-12-15, Alex: "test this in the next 8 or so stops")

`sa_fallback.py` (config `sa_fallback {enabled, max_jobs: 8}`, `smartapply sa-fallback`): after a SmartApply-worker
fill ends `needs_human` with `unanswered_required` / `adapter_error` / `unknown_site`, or failed on a site API error
(`crash: HttpError`, never PostingGone), `Runner._maybe_fallback` hands it to the Chrome lane (event `sa_fallback` with
the SmartApply Chrome device, `release_queued` lane chrome) and Claude in Chrome does the whole form from the start.
Not for speed-test jobs, Lever/Workable/SmartRecruiters, check holds, CAPTCHAs or unconfirmed submits. Same gate and
checks. The Dec 3 cleanup A/B (`rescue-ab`, a patch of Smart Apply's tab by its own agent) freed 7 of 15 at best;
this tests a fresh Claude in Chrome fill instead. Results also go in `SPEED_TEST_STATUS.md`.
**Every tier since 2026-12-15 night** (Alex, after 3 of 8 sent and Smart Apply alone sending 0 of 4 other-site
jobs in the speed test): `max_jobs` 0 (no limit), `max_per_site` 3 hand-overs per site family a day, and `direct`:
`release.tick` sends every site that is not Workday/Greenhouse/Ashby (and not Lever/Workable/SmartRecruiters/iCIMS,
which have their own routes) straight to the Chrome lane in the SmartApply Chrome (event `cic_direct`, in
`cic_help.lane_device`), within the Chrome lane's room (`chrome_slots - chrome_busy`); a job the speed test takes
keeps its cell. The 12% daily cap is the cost guard. `smartapply sa-fallback` and the Stats page track both routes.

## Dashboard redesign (2026-12-15, Alex: "look a little bit nicer and feel more intuitive for me to answer questions, as well as look at stats"; "it doesn't have to be a blue palette")

Sidebar layout (`views.page`): Home, Questions (open count), Applications, Stats, then Tools (Control, Speed test
review, Answer memory, Usage by run, Doctor, Pipeline), with live pills (applying/paused, daemon, login, filling).
Neutral greys with one violet accent (`static/style.css`); chart colors validated with the dataviz skill's
`validate_palette.js` on the card surfaces (ordinal violet pair for this/last month, categorical violet/orange/aqua
for who sent it; light orange/aqua are under 3:1, so every chart keeps hover labels and a table view).
`static/app.js` is only an enhancement: question forms post with `X-Requested-With: fetch` and get JSON
`{ok, note}` (`Handler._wants_json`), the card closes with the note and the next opens; keys 1-9 pick an option,
Enter saves, n/p move; chart marks carry `data-tip`; `input[data-filter]` filters rows; `[data-live]` panels
refresh every 30 s (`/api/feed`). **Questions** are ordered by `home.annotate_cards` (answer-by date = earliest
posting + 4 days, inside the window first, then tier and job count; the past-window ones under a divider).
**Applications** (`/apps?tab=`, `web/apps_view.py`) replaces Queue / Review / Needs you / Applied (those URLs open
their tab): Your turn / In progress / Checking before Submit / Stuck on our side / Sent / Closed, sorted by
`tabs.cause_of`, reasons in plain words (`home.friendly_reason`), rows older than 4 days under a divider, Answer
button only for jobs waiting on an open question card. **Stats** (`/stats`, `stats.py` + `web/stats_view.py`): usage
today vs the daily cap, project week vs its cap, the account's week vs the hard cap, usage per day for 7 days, sent
per day for 30 days by who sent it, this month's funnel, each site type over 14 days (sent share, your turn, stuck,
usage per sent) and the `sa_fallback` table. `/costs` is "Usage by run", in % of the week, never dollars.

## Notes as answers, visa branches, retry tiers (2026-12-16, Alex)

"Most of the time I'm talking to you and not actually filling out the answer": `question_notes.py` spots a saved
answer that is a note to Claude (`looks_like_note`: addresses me, "just do", "does not apply", a date or number box
that does not parse) and one Sonnet call (`interpret`) turns it into the box's value, a blank, or "unclear" (not
saved; the card stays open with the reason). Option picks never go through it. Notes and results:
`data/question_notes/notes.jsonl`. "Are you not able to infer ... I-140": `answers._visa_branch` answers visa-process
questions from permanent residence (I-140/I-485/H-1B petitioner/OPT/CPT: No or the N/A option; months of authorization
left: the open-ended bracket; current visa status: the permanent-resident option; a visa end date stays empty and is
never his card), never a citizen option, and leaves plain authorized/sponsorship questions to their own rules. Hours a
week: 20 for a school-term posting, 40 otherwise. Retry tiers: after he answers, only S/A/B applications refill
(`questions_inbox.worth_retrying`, also in `health.requeue_stranded`); C/D ones are closed as skipped
(`not_retried_tier`); his answer still counts for later jobs.

## Repeat mistakes (2026-12-16, Alex: "what's your solution for this problem?")

The pre-submit checks caught a real mistake on about one form in four, and the fix pass repaired the tab, not the
rule, so the same mistakes came back. Now every finding feeds back into its rule:
- **Cause tags (`findings.py`)**: findings are read back from the `precheck_form` / `precheck_model` /
  `precheck_fix_done` events (no new writes in the submit path) and tagged with a topic (`topic_of`, from the field
  label) and a producer (`producer_of`: our answer rule / writer / memory / standing answer / answer-check correction
  from answers.json, the site filler `adapter:<ats>`, the browser agent, or Claude in Chrome following our draft vs
  its own choice). Outcome: cleared by the fix pass, or held again.
- **Repeat list**: `findings.repeats` groups topic+producer on 2+ applications (14 days); Home page "Repeat mistakes"
  (cached 5 min), `smartapply repeats [--weekly] [--set KEY STATUS --commit SHA --note ...]`. Status (table
  `repeat_fixes`, migration 0007): open, fixed, needs_you, checker_wrong, ignore; a fixed group that shows up after
  its fix date is "came back". Read `smartapply repeats` at the start of a session.
- **Fixing**: plain bugs are fixed without asking; anything about his facts or preferences waits for his OK
  (`needs_you`). Every fix saves its real failing case and must-not-break cases of the same topic with
  `scripts/case_from_app.py APP "label words" --expect VALUE|<blank> | --keep --why ...` into
  `tests/fixtures/cases/`; `tests/test_real_cases.py` answers them all against profile.yaml (the set only grows).
- **One source**: `intake.posted_pay` (pipeline pay, else the posting text's) feeds the salary rule and
  `answers.job_context`, which the answer writer, both checks, the browser agent and Claude in Chrome all read.
  AUDIT.md "Rules Alex set" is the one copy of his standing rules: the answer check, final check, browser agent and
  Claude in Chrome (every fill, not only fix passes) read it; `tests/test_standing_rules.py` keeps it that way, and
  facts are never copied into FINAL_CHECK.md or CHROME_LANE.md. The checks get the role's WORK ROWS spelled out
  (`audit._truth_sources`): a profile job the role's file leaves out (Vision Lab) is never "missing".
- **Measure**: `findings.weekly` (Stats page, Home, `repeats --weekly`): forms checked, held and findings per 100,
  model-check and fix-pass usage in % of the week. Both rates should fall.
Fixed the first day (each with real cases): "CI/CD" stays one skill (`resume_skills`; two-letter bracket
abbreviations never match), pay from the posting text (iCapital), "race if not Hispanic" is the race question,
military / veteran events never a how-heard pick, bare "highest level of education" = High School (Alex) and a "Did
not obtain" / "Some Secondary" option is never picked, parents' education is his, explicit browser-lane rules for
the apartment line, travel = highest option, job alerts unticked, summer start May 2027.

## Tabs closed sooner, daily random review (2026-12-16, Alex)

"All the chrome tabs that are still open take up a lot of memory, so make sure to exit them when we don't need them":
`tabs.lifecycle_tick` now keeps a waiting tab at most an hour on any site (was 12 h; a waiting [YOU] job is refilled
fresh before it is popped), closes a tab that waits only on his answer to a question after 10 min (answering refills
it), closes finished Claude in Chrome tabs (`[SA-<id>]` of an application no longer filling or on its gate) and
visibly dead pages (confirmation, "session expired") after 5 min even while other fills run, keeps a code/CAPTCHA page
only within 2 h of a Submit click (before Submit it is refilled anyway), and frees memory below 4 GB (was 2). In his own
Chrome Smart Apply has no debug port, so the Chrome lane's submit session closes its own tab after a confirmed submit
(`tabs_close_mcp` allowed by `hooks/chrome_lane_guard.py` only in the submit step, only after its one click, once).
"Are jobs chosen at random throughout the day to be in the review pdf": `daily_review.py` (config `daily_review
{enabled, n: 5, hour: 21}`): each evening one application is drawn at random from each fifth of the day's sent
applications (click order, seeded by the date, saved in setting `daily_review:<day>`), written with
`trial_review.document_html` to `data/reports/daily_review_<day>.pdf`, toast "Today's review is ready"; Home To do
lists it until opened; `/daily-review` lists every day and makes "today so far".

Text messages (Alex, 2026-12-16, replaces the 2026-11-10 "required = Yes"): a text-message question that offers a
No / Opt-Out / "I do not consent" answer takes it even when required; Yes only when required and Yes is the only answer
(a lone required checkbox, one "I agree" option); optional boxes stay unticked; "Email" over "Email & Text/SMS". A
texting question that asks for the mobile number gets the number in the stated format. Student organizations: member,
never a leadership role (confirmed the same day). Both in AUDIT.md "Rules Alex set".

## Email codes entered by us, no pop-ups (2026-12-16, Alex)

"Stop them because they're kind of irritating me. I want you to fill out the security codes yourself because most of
the time I cannot": with `auto_code.enabled` (default on), `presence.request` puts every code step on the
`auto_codes` list (setting) instead of popping a window or sending a toast; codes already waiting move there on the
next presence tick, and `tabs.next_for_presence` never brings a code job to him. The daemon's `_code_tick` (own thread)
reads the code mail since the click or fill start (`mail.find_code`, 15 s per try, every `try_every_s` 60, up to
`max_wait_min` 20), then in the SmartApply Chrome types it (`auto_code.type_code`: one code box, or one character per
box; never a zip / postal / phone / promo "code") and clicks the button that sends it (after Submit: the form's own
submit button again via `submit._submit_button`, outcome read by `submit._await_outcome`, applied when confirmed;
mid-form: the one Verify / Confirm / Continue button, then a refill continues the form). Claude in Chrome tabs:
`chrome_lane.enter_code` resumes the session in guard phase "code" (`SA_CODE`: only that code may be typed or
form_input'ed, no keys, at most 3 clicks). A refused code waits for a newer mail once (`max_entries` 2); no mail, no
box or no button leaves an ordinary waiting tab, no pop-up. Events `code_auto_queued`, `code_entered_auto`,
`code_auto_result`, `code_auto_gave_up`; the code is never stored. CAPTCHAs still pop up and are never solved.
