CREATE TABLE campus_settings(
    id INTEGER PRIMARY KEY CHECK(id=1), term_start TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 1, imported TEXT NOT NULL DEFAULT '');
INSERT INTO campus_settings(id) VALUES(1);
CREATE TABLE course_slots(
    slot_id TEXT PRIMARY KEY, provider TEXT NOT NULL, account TEXT NOT NULL,
    payload TEXT NOT NULL, manual TEXT NOT NULL DEFAULT '{}', active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE course_progress(
    provider TEXT NOT NULL, account TEXT NOT NULL, course_key TEXT NOT NULL,
    name TEXT NOT NULL, percent REAL NOT NULL, observed_at TEXT NOT NULL,
    PRIMARY KEY(provider,account,course_key));
CREATE TABLE course_sync(
    provider TEXT PRIMARY KEY, account TEXT NOT NULL DEFAULT '', last_success TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL, message TEXT NOT NULL, updated TEXT NOT NULL);
CREATE TABLE course_materials(
    task_id TEXT NOT NULL REFERENCES tasks(task_uuid), remote_id TEXT NOT NULL, digest TEXT NOT NULL,
    PRIMARY KEY(task_id,remote_id));
CREATE TABLE course_reviews(
    task_id TEXT PRIMARY KEY REFERENCES tasks(task_uuid), reason TEXT NOT NULL);
