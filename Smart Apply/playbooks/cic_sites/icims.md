# SITE NOTES: iCIMS

The form runs inside an iframe (`icims_content_iframe`). The text read and `find` may not see fields inside it.

- Use `read_page` (it includes frames) and, when a field is not found, a half-size screenshot to locate it. Screenshots
  are allowed whenever the text read shows no form fields.
- iCIMS often starts with an email box ("Enter your email to start"): his email from PROFILE, then Next. A password
  box after it means `blocked: login` (SmartApply Chrome) or `needs_human` reason `login` (his Chrome).
- Steps: Contact Information > Resume > Questions > EEO > Review/Submit. The last step's button submits: stop there.
- An email code page: `blocked: code`.
