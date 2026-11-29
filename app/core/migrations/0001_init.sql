-- 0001_init.sql · T0 基础表（后续阶段表由各自工单的迁移追加）
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    schema_version INTEGER NOT NULL DEFAULT 1,
    event_type TEXT NOT NULL,
    risk_level TEXT NOT NULL CHECK (risk_level IN ('R0', 'R1', 'R2')),
    source TEXT NOT NULL,
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX idx_events_ts ON events(ts);
CREATE INDEX idx_events_type_ts ON events(event_type, ts);

CREATE TABLE scheduler_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    error_code TEXT,
    duration_ms INTEGER
);

CREATE TABLE daily_reports (
    report_date TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'generating', 'generated', 'mailed', 'mail_failed', 'skipped')),
    lease_until TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error_code TEXT,
    read_in_pet INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT
);

CREATE TABLE package_verifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    package_path_tail TEXT NOT NULL,
    package_sha256 TEXT,
    profile_id TEXT NOT NULL,
    verdict TEXT NOT NULL
        CHECK (verdict IN ('trusted', 'partial', 'mismatch', 'undetermined')),
    level_reached INTEGER NOT NULL DEFAULT 0,
    evidence_sha256 TEXT,
    differences_json TEXT NOT NULL DEFAULT '[]',
    verified_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX idx_pkgver_sha ON package_verifications(package_sha256);

CREATE TABLE archive_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    src_tail TEXT NOT NULL,
    dst_tail TEXT NOT NULL,
    src_mtime TEXT,
    tree_manifest_hash TEXT,
    status TEXT NOT NULL DEFAULT 'planned'
        CHECK (status IN ('planned', 'moved', 'rolled_back', 'restored', 'failed')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX idx_archive_batch ON archive_ledger(batch_id);

CREATE TABLE commitments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    summary TEXT NOT NULL,
    due_at TEXT,
    due_basis TEXT,
    source_date TEXT,
    confidence REAL,
    snooze_until TEXT,
    status TEXT NOT NULL DEFAULT 'candidate'
        CHECK (status IN ('candidate', 'confirmed', 'done', 'dismissed')),
    message_id TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE mail_cursor (
    account_key TEXT PRIMARY KEY,
    uidvalidity INTEGER NOT NULL,
    last_uid INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT
);