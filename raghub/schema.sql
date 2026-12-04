CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS principals (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'owner', 'security', 'agent', 'user')),
    key_hash TEXT NOT NULL UNIQUE,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('notion', 'yandex_disk', 'github', 'gitlab', 'jira', 'confluence', 'internal_api', 'upload')),
    config TEXT NOT NULL,
    owner_id TEXT NOT NULL REFERENCES principals(id),
    status TEXT NOT NULL DEFAULT 'new',
    detail TEXT,
    updated_at TEXT,
    last_sync TEXT
);
CREATE TABLE IF NOT EXISTS grants (
    principal_id TEXT REFERENCES principals(id) ON DELETE CASCADE,
    source_id TEXT REFERENCES sources(id) ON DELETE CASCADE,
    can_search INTEGER NOT NULL,
    can_read INTEGER NOT NULL,
    PRIMARY KEY (principal_id, source_id)
);
CREATE TABLE IF NOT EXISTS source_schedules (
    source_id TEXT PRIMARY KEY REFERENCES sources(id) ON DELETE CASCADE,
    principal_id TEXT NOT NULL REFERENCES principals(id),
    interval_minutes INTEGER NOT NULL,
    token_env TEXT NOT NULL DEFAULT '',
    next_run TEXT NOT NULL,
    refresh_interval_minutes INTEGER NOT NULL DEFAULT 0,
    next_refresh TEXT
);
CREATE TABLE IF NOT EXISTS source_freshness (
    source_id TEXT PRIMARY KEY REFERENCES sources(id) ON DELETE CASCADE,
    indexed_digest TEXT,
    changed_at TEXT,
    last_checked TEXT,
    check_error TEXT
);
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    external_key TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT,
    body TEXT NOT NULL,
    digest TEXT NOT NULL,
    version INTEGER NOT NULL,
    embedding_key TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(source_id, external_key)
);
CREATE TABLE IF NOT EXISTS document_versions (
    document_id TEXT REFERENCES documents(id) ON DELETE CASCADE,
    version INTEGER,
    indexed_at TEXT NOT NULL,
    chunk_count INTEGER NOT NULL,
    PRIMARY KEY (document_id, version)
);
CREATE TABLE IF NOT EXISTS document_snapshots (
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    url TEXT,
    PRIMARY KEY (document_id, version)
);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL,
    vector BLOB NOT NULL,
    UNIQUE(document_id, position)
);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    title, text, content='chunks', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts(rowid, title, text) VALUES (new.id, new.title, new.text);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, title, text)
    VALUES ('delete', old.id, old.title, old.text);
END;
CREATE TABLE IF NOT EXISTS entities (
    chunk_id INTEGER REFERENCES chunks(id) ON DELETE CASCADE,
    kind TEXT,
    value TEXT,
    PRIMARY KEY (chunk_id, kind, value)
);
CREATE TABLE IF NOT EXISTS rules (
    id TEXT PRIMARY KEY,
    definition TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    operation TEXT NOT NULL,
    actor_id TEXT,
    actor_name TEXT,
    role TEXT,
    user_id TEXT,
    user_name TEXT,
    query TEXT,
    outcome TEXT NOT NULL,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    model TEXT,
    tokens INTEGER,
    citation_count INTEGER NOT NULL DEFAULT 0,
    score REAL,
    decisions TEXT NOT NULL DEFAULT '[]',
    matches TEXT NOT NULL DEFAULT '[]',
    hits TEXT NOT NULL DEFAULT '[]',
    feedback TEXT,
    comment TEXT,
    client_id TEXT,
    strategy TEXT,
    rerank TEXT
);
CREATE INDEX IF NOT EXISTS audit_time ON audit(ts DESC);
