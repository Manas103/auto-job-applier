-- Questions for you (questions_inbox.py, 2026-12-02): every required question only Alex can answer, once,
-- grouped across jobs by its normalized label. He answers on the dashboard (/questions) "always" (a standing
-- answer every later form reuses) or "just this job"; the waiting applications are then refilled.
CREATE TABLE IF NOT EXISTS inbox_questions (
  key         TEXT PRIMARY KEY,          -- normalized label
  label       TEXT NOT NULL,             -- the label as last seen
  qtype       TEXT NOT NULL DEFAULT 'text',
  options     TEXT NOT NULL DEFAULT '[]',  -- JSON list, as last seen
  why         TEXT NOT NULL DEFAULT '',
  status      TEXT NOT NULL DEFAULT 'open',  -- open | answered | skipped
  answer      TEXT,                      -- JSON value of a standing ("always") answer
  answered_at TEXT,
  first_seen  TEXT NOT NULL,
  last_seen   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inbox_waiting (
  key         TEXT NOT NULL,
  app_id      INTEGER NOT NULL,
  question_id TEXT NOT NULL,
  answer      TEXT,                      -- JSON value of a "just this job" answer
  status      TEXT NOT NULL DEFAULT 'open',  -- open | answered | skipped | done
  added       TEXT NOT NULL,
  PRIMARY KEY (key, app_id)
);
CREATE INDEX IF NOT EXISTS inbox_waiting_app ON inbox_waiting(app_id);
