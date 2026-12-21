# SITE NOTES: UKG / UltiPro job boards (recruiting*.ultipro.com, sign-in on signin-us.ultipro.com)

- The job page (OpportunityDetail) has an "Apply" button: click it (it opens the sign-in page, nothing is submitted).
- Every UltiPro company has its own candidate account. Unless this application's notes say an account exists, assume
  there is none: go to "Create account" / "Sign up" first, then `blocked: login` so Smart Apply fills the email,
  password and confirm-password boxes; you click "Create account" (tick a terms box if the page needs it). A
  verification code or link mail is `blocked: code`.
- Never click "Sign in" more than once with the same password. If it answers "Invalid email or password", do not ask
  for the same sign-in again: go to "Create account" (above). If the account already exists, report `needs_human`
  reason `login` with that in the detail; never try "Forgot password".
- "Too many attempts from this network" (Cloudflare) means stop at once: `needs_human`, reason `login`, detail
  "UltiPro rate limit". Every further attempt extends the block.
