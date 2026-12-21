-- What Alex changed on a [SUBMIT] tab before he submitted it (review_watch.py, 2026-11-10): the measured error
-- rate that decides when an ATS may be submitted without review.
CREATE TABLE IF NOT EXISTS corrections (
  id         INTEGER PRIMARY KEY,
  app_id     INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
  ats        TEXT,
  kind       TEXT NOT NULL,             -- changed | cleared | added
  field_key  TEXT NOT NULL,
  label      TEXT NOT NULL DEFAULT '',
  before     TEXT,
  after      TEXT,
  ts         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS corrections_app ON corrections(app_id);

-- one row per application Alex submitted from a [SUBMIT] tab: whether it could be measured, and how many changes
CREATE TABLE IF NOT EXISTS review_outcomes (
  app_id     INTEGER PRIMARY KEY REFERENCES applications(id) ON DELETE CASCADE,
  ats        TEXT,
  measured   INTEGER NOT NULL,          -- 1 when a review snapshot existed to compare with
  changed    INTEGER NOT NULL DEFAULT 0, -- changed + cleared fields (these break a clean streak)
  added      INTEGER NOT NULL DEFAULT 0, -- fields he filled that we left blank (recorded, do not break it)
  source     TEXT,                      -- confirmation_url | human | cli | auto_submit
  ts         TEXT NOT NULL
);
