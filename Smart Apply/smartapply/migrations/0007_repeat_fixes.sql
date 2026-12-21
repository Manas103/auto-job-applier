-- Repeat mistakes (2026-12-16): what was decided about a group of check findings sharing a topic and a producer
-- (smartapply/findings.py). status: open | fixed | needs_you | checker_wrong | ignore.
CREATE TABLE IF NOT EXISTS repeat_fixes (
  group_key   TEXT PRIMARY KEY,
  status      TEXT NOT NULL DEFAULT 'open',
  commit_sha  TEXT NOT NULL DEFAULT '',
  note        TEXT NOT NULL DEFAULT '',
  ts          TEXT NOT NULL
);
