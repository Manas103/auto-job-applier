-- What happened after each application (outcomes.py, 2026-12-02): one row per employer mail, read-only from Gmail.
-- job_id is the pipeline job id (applications sent outside Smart Apply count too).
CREATE TABLE IF NOT EXISTS outcomes (
  id          INTEGER PRIMARY KEY,
  job_id      INTEGER NOT NULL,
  company     TEXT NOT NULL,
  kind        TEXT NOT NULL,             -- confirmation | rejection | assessment | interview | offer | other
  received_at TEXT NOT NULL,
  msg_key     TEXT NOT NULL UNIQUE,
  subject     TEXT NOT NULL DEFAULT '',
  from_addr   TEXT NOT NULL DEFAULT '',
  how         TEXT NOT NULL DEFAULT 'rule', -- rule | model
  ts          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS outcomes_job ON outcomes(job_id);
