-- Claude in Chrome trial review (Alex, 2026-12-15: "record all the questions and answers ... a way for me to review
-- ... which questions and answers that you did wrong that even the double checker did not find").
-- One grade per (application, field, grader). grade: ok | wrong | unsure. grader: alex | claude.
CREATE TABLE IF NOT EXISTS trial_grades (
    id INTEGER PRIMARY KEY,
    app_id INTEGER NOT NULL,
    field_key TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    value TEXT NOT NULL DEFAULT '',
    grade TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    grader TEXT NOT NULL,
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(app_id, field_key, grader)
);
