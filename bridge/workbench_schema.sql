CREATE UNIQUE INDEX IF NOT EXISTS task_identity ON tasks(task_uuid);
CREATE TRIGGER IF NOT EXISTS require_id BEFORE INSERT ON tasks WHEN NEW.task_uuid=''
BEGIN SELECT RAISE(ABORT,'upgrade client first'); END;
CREATE TRIGGER IF NOT EXISTS require_revision BEFORE UPDATE ON tasks
WHEN NEW.revision != OLD.revision+1 OR NEW.task_uuid != OLD.task_uuid
BEGIN SELECT RAISE(ABORT,'stale client'); END;
CREATE TRIGGER IF NOT EXISTS preserve_decision BEFORE DELETE ON tasks
BEGIN SELECT RAISE(ABORT,'use ignore'); END;

CREATE TABLE IF NOT EXISTS task_events(
    event_id INTEGER PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(task_uuid),
    revision INTEGER NOT NULL, actor TEXT NOT NULL, operation TEXT NOT NULL,
    changes TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(task_id,revision));
CREATE TABLE IF NOT EXISTS commands(
    key TEXT PRIMARY KEY, digest TEXT NOT NULL, result TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS task_sources(
    id INTEGER PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(task_uuid),
    provider TEXT NOT NULL, account_key TEXT NOT NULL, conversation TEXT NOT NULL,
    kind TEXT NOT NULL, external_id TEXT NOT NULL, version TEXT NOT NULL,
    last_seen TEXT NOT NULL, metadata TEXT NOT NULL,
    UNIQUE(provider,account_key,conversation,kind,external_id));
CREATE INDEX IF NOT EXISTS by_task ON task_sources(task_id);
CREATE TABLE IF NOT EXISTS sources(
    source_id TEXT PRIMARY KEY, provider TEXT NOT NULL, account_key TEXT NOT NULL,
    talker TEXT NOT NULL, name TEXT NOT NULL, policy TEXT NOT NULL DEFAULT '{}',
    revision INTEGER NOT NULL DEFAULT 1, fetch_ts INTEGER NOT NULL DEFAULT 0,
    fetch_seq INTEGER NOT NULL DEFAULT 0, last_fetch TEXT DEFAULT '', last_processed TEXT DEFAULT '',
    error TEXT NOT NULL DEFAULT '', UNIQUE(provider,account_key,talker));
CREATE TABLE IF NOT EXISTS source_events(
    event_id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES sources(source_id),
    external_id TEXT NOT NULL, fallback INTEGER NOT NULL, sent_at TEXT NOT NULL,
    sender TEXT NOT NULL, is_self INTEGER NOT NULL, body TEXT NOT NULL, digest TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued', batch_id TEXT, error TEXT DEFAULT '', saved_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS source_retention ON source_events(source_id,saved_at);
CREATE INDEX IF NOT EXISTS pending_events ON source_events(state,source_id,sent_at);
CREATE TABLE IF NOT EXISTS evidence(
    task_id TEXT NOT NULL REFERENCES tasks(task_uuid), event_id TEXT NOT NULL REFERENCES source_events(event_id),
    fragment TEXT NOT NULL, PRIMARY KEY(task_id,event_id,fragment));
CREATE TABLE IF NOT EXISTS extraction_runs(
    batch_id TEXT PRIMARY KEY, source_id TEXT NOT NULL, input_hash TEXT NOT NULL,
    model TEXT NOT NULL, settings TEXT NOT NULL, output TEXT, state TEXT NOT NULL,
    latency_ms INTEGER DEFAULT 0, attempts INTEGER DEFAULT 1, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS patrols(
    run_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, report TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS attachments(
    task_id TEXT NOT NULL REFERENCES tasks(task_uuid), name TEXT NOT NULL, digest TEXT NOT NULL,
    PRIMARY KEY(task_id,name,digest));
CREATE TABLE IF NOT EXISTS action_runs(
    run_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(task_uuid), input_revision INTEGER NOT NULL,
    manifest_hash TEXT NOT NULL, action TEXT NOT NULL, agent TEXT NOT NULL, scope TEXT NOT NULL,
    status TEXT NOT NULL, progress TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, pid INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS artifacts(
    artifact_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES action_runs(run_id),
    task_id TEXT NOT NULL REFERENCES tasks(task_uuid), path TEXT NOT NULL, digest TEXT NOT NULL,
    mime TEXT NOT NULL, verification TEXT NOT NULL, decision TEXT NOT NULL DEFAULT 'pending',
    UNIQUE(run_id,path));
CREATE TABLE IF NOT EXISTS reminders(
    reminder_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(task_uuid), trigger_at TEXT NOT NULL,
    snoozed_until TEXT NOT NULL DEFAULT '', delivered_at TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT 'desktop', UNIQUE(task_id,trigger_at));
CREATE TABLE IF NOT EXISTS devices(
    device_id TEXT PRIMARY KEY, token_hash TEXT UNIQUE, expires INTEGER, kind TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL, task_count INTEGER NOT NULL);
