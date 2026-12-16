CREATE TABLE IF NOT EXISTS roles (
    role_id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, color TEXT NOT NULL,
    icon TEXT NOT NULL, folder TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1);
INSERT OR IGNORE INTO roles(role_id,name,color,icon,folder) VALUES
 ('student','本科生','#2267ab','学','本科生'),('mentor','学友导师','#137665','导','学友导师'),
 ('research','科研与竞赛','#7356ad','研','科研与竞赛'),('club','社团工作','#b66119','社','社团工作'),
 ('party','党团事务','#ad4050','团','党团事务'),('life','个人生活','#53677b','家','个人生活');
CREATE TABLE IF NOT EXISTS task_roles (
    task_id TEXT REFERENCES tasks(task_uuid),role_id TEXT REFERENCES roles(role_id),
    PRIMARY KEY(task_id,role_id));
CREATE TABLE IF NOT EXISTS source_roles (
    source_id TEXT REFERENCES sources(source_id),role_id TEXT REFERENCES roles(role_id),
    PRIMARY KEY(source_id,role_id));
CREATE TABLE IF NOT EXISTS provider_rules (
    provider TEXT,account_key TEXT,mode TEXT NOT NULL,strict INTEGER NOT NULL,
    since INTEGER NOT NULL,revision INTEGER NOT NULL,PRIMARY KEY(provider,account_key));
CREATE TABLE IF NOT EXISTS selection (
    source_id TEXT PRIMARY KEY REFERENCES sources(source_id), since INTEGER NOT NULL, chat_type TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS message_info (
    event_id TEXT PRIMARY KEY REFERENCES source_events(event_id),server_id TEXT,reply_id TEXT,
    payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS message_server ON message_info(server_id);
CREATE TABLE IF NOT EXISTS delivery_events (
    id INTEGER PRIMARY KEY,task_id TEXT REFERENCES tasks(task_uuid),event_id TEXT REFERENCES source_events(event_id),
    state TEXT NOT NULL,reason TEXT NOT NULL,created_at TEXT NOT NULL,prior TEXT NOT NULL,
    UNIQUE(task_id,event_id));
CREATE TABLE IF NOT EXISTS handoff_dirs (
    task_id TEXT PRIMARY KEY REFERENCES tasks(task_uuid), role_id TEXT NOT NULL, folder TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS exam_reviews (
    exam TEXT PRIMARY KEY REFERENCES tasks(task_uuid), review TEXT UNIQUE REFERENCES tasks(task_uuid));
CREATE TABLE IF NOT EXISTS task_categories (
    category_id TEXT PRIMARY KEY,
    parent_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    color TEXT NOT NULL DEFAULT '#165794',
    position INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS task_category_sibling_name
    ON task_categories(parent_id, name COLLATE NOCASE);
