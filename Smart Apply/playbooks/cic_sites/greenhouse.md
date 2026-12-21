# SITE NOTES: Greenhouse

One page (sometimes the form is embedded on the company's site under the job text). The main button is "Submit
application" (never click it).

- **React selects** (class `select__control`): click by ref, type the first word of the wanted option, then `find` the
  option and click it by ref. A multi-select hides chosen options: a value already in place stays.
- **Degree lists that only search**: type "Bachelor" and pick the bachelor's option; a read-back equal to the picked
  option is correct.
- **Small multi-selects** render as a group of checkboxes: tick by label.
- **School**: "State University" (type "Illinois", pick the exact name).
- **EEO section** (gender, Hispanic/Latino, race, veteran, disability): values from PROFILE.eeo, exact options.
- Resume: the "Attach" control holds a real file input: `file_upload` works directly.
