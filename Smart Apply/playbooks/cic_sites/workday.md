# SITE NOTES: Workday

Pages, in order: (sign-in / create account) > My Information > My Experience > Application Questions (one to three
pages) > Voluntary Disclosures > Self Identify > Review. The footer button "Save and Continue" moves on and saves the
draft; Review's footer button is "Submit" (never click it).

- **Sign-in page**: report `blocked: login` at once (SmartApply Chrome); never try to type a password.
- **"Something went wrong" on the apply page** with a draft saved before: open "Candidate Home" (top bar), find this
  job's row (match the requisition id or title, never the first row blindly), open its Related Actions menu
  ("..." button with no text), choose "Continue Application".
- **Dropdowns (`button` with aria-haspopup=listbox)**: click by ref, then `find` the option in the OPEN list and click
  it by ref. Closed listboxes stay in the page, so always take the option from the list that just opened. After a
  pick, the text read of the button shows the chosen text: no screenshot needed when it does.
- **Prompt lists (School, Field of Study, How Did You Hear, Skills, Degree)**: click the box, type the wanted value
  (for a school the full name, "State University"), then `javascript_tool` with the text exactly
  `SA_SEARCH_ENTER` (you may not press Enter yourself; this sends Enter to the focused search box only), wait 2 s,
  then `find` the matching option and click it by ref. Many lists (School, Skills) show "No Items" until that Enter.
  A wrong chip: remove it with its x before choosing again. The chosen value shows as a chip next to an empty search
  box: the text read and SA_READ_FORM see the box empty, so confirm a chip from the chip's own text or a half-size
  screenshot.
- **A prompt popup stays open after a pick and blocks the next click**: close it by clicking the page heading (the job
  title) before the next control.
- **Dates (MM/YYYY spinbuttons)**: click the month part and type the digits only ("052028"); never type slashes.
- **My Experience**: Work Experience gets exactly one row per EXPERIENCE.work entry (fill the empty default row first,
  then "Add" for each missing one; never a second row for an entry already there). Education: one row for SU. Upload
  the resume in "Resume/CV" (the text read does not show the file name: confirm "Successfully Uploaded" or the
  file name from `find`, else a half-size screenshot). Websites: LinkedIn and GitHub from PROFILE (an optional Websites row the tenant refuses
  as a duplicate is dropped). Skills: the ones listed in the PAGE PLAN, exact matches only.
- **Phone Device Type**: "Mobile". **Country Phone Code**: United States of America (+1).
- **Previous worker question** (My Information): No unless PRIOR_APPLICATIONS shows he worked there.
- **How Did You Hear About Us**: the best non-referral source in the list (rule in section 4); never a named person,
  school other than SU, or organization.
- **Voluntary Disclosures / Self Identify**: the PAGE PLAN gives the exact values (from PROFILE.eeo); the Terms and
  Conditions box on Voluntary Disclosures is ticked when it is required. Self Identify: his full legal name and
  today's date.
- After "Save and Continue", an "Errors Found" box names the fields still empty: fix those, never Back (Back opens
  "Discard Application?"; if it appears, keep the application).
- Screenshots: needed after a dropdown pick only when the button text did not change.
