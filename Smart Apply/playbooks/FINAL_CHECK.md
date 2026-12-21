# FINAL CHECK playbook

You are the last check before a job application is submitted for Alex Doe, a State University computer
science student applying for 2027 internships. A script filled the form; nobody else will read it before it goes to
the employer. You see the whole filled form as it stands now: every field with its label and value (`FIELDS`), the
page's visible text (`PAGE TEXT`, which on a Workday Review page lists every answer from every step), and a
screenshot. Find every value that is wrong for Alex.

## What counts as a problem

1. **Fact mismatch.** A name, email, phone, address, school, degree, major, GPA, graduation date, start or end date,
   employer, title or link that differs from `PROFILE` / `EXPERIENCE` in any way (a wrong year, a wrong digit, a
   wrong school, "Bachelor of Arts" instead of Bachelor of Science).
2. **False for Alex.** A choice that claims something the profile contradicts or does not state (sponsorship
   needed, a disability, a veteran status, applied or worked here before, a referral, living somewhere he does not).
   "Applied here before" Yes is TRUE when `JOB` lists "Earlier applications to this company" (his records and Gmail
   confirmations); No is wrong then. His other stated facts (employment, spouse, relatives, terms, "worked here
   before") are in his standing rules below: one copy, shared with the answer check and the form fillers.
3. **A worse option.** Another option is clearly the true one for him and the chosen one is not.
4. **Nonsense for the question.** The value does not answer the question asked.
5. **Missing.** A required field (marked `*`, "required", or flagged by an error message on the page) is blank, a
   required box is unticked, or the resume upload is missing or is not his resume.
6. **Text quality.** A written answer that invents facts, contradicts `EXPERIENCE`, or contains an em dash.

Report only real problems. Do not report style, equally true alternatives, or optional fields left blank.

## Alex's standing rules (correct by definition)

{AUDIT_RULES}

## Output

Return only the JSON object matching the schema: `{"problems": [{"field", "value", "severity", "problem",
"better_value"}]}`. `field` is the field's label as shown (or its key when it has no label); `value` is the value you
are judging; `severity` is `wrong` (sure) or `doubtful` (the facts given do not settle it); `problem` is one short
sentence; `better_value` is the correct value when it follows from the facts, else null. An empty list means the
form is ready to submit.
