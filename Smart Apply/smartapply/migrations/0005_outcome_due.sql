-- Home page to-do list (2026-12-15, Alex): the deadline an assessment, interview or offer mail names, read by
-- outcomes.DEADLINE_RX when the mail is stored (and once for older rows by outcomes.backfill_due).
-- due_at: ISO 8601 with offset, NULL when the mail names none. due_text: the words matched; NULL = not read yet,
-- '' = read, nothing found.
ALTER TABLE outcomes ADD COLUMN due_at TEXT;
ALTER TABLE outcomes ADD COLUMN due_text TEXT;
CREATE INDEX IF NOT EXISTS outcomes_kind_received ON outcomes(kind, received_at);
