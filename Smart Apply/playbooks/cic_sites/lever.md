# SITE NOTES: Lever (Alex's own Chrome)

One page. The main button is "Submit application" (never click it). Lever's hCaptcha runs on submit; never touch it.

- **Resume first.** Lever parses it and the Simplify extension in his Chrome autofills right after: "Current company"
  comes back as "Acme Labs" (an ended internship), GitHub as http://. After the upload, set EVERY field again from
  ANSWERS. Simplify can APPEND to what you typed: for each text box use `form_input` (it replaces the value) and read
  the value back; never type into a box that already holds text.
- **Current company**: "State University" (ANSWERS). **GitHub / Portfolio**: https:// URLs from PROFILE.
- **Current location**: type just the city ("Springfield"), wait 3 s, pick "Springfield, Illinois, United States" from the
  list by ref. If the list stays empty, clear and type the city again, then wait longer.
- **University card selects** load their options only on the page: pick "State University".
- **Pronouns**: only when PROFILE.pronouns is set; otherwise leave it empty.
- An NDA or non-disclosure acknowledgement is his (left for him); employer terms and arbitration boxes are ticked
  (POLICY).
- Screenshots: one after the resume upload (to see what the parser and Simplify changed), one at the end.
