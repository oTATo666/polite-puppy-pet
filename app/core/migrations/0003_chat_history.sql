-- 0003_chat_history.sql · AG-1B 本地多会话聊天历史（用户自有数据，仅本地保存，不进日报不外发）
CREATE TABLE chat_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL DEFAULT '新对话',
    form TEXT NOT NULL DEFAULT 'academy',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
    form TEXT NOT NULL DEFAULT 'academy',
    content TEXT NOT NULL,
    bubbles_json TEXT NOT NULL DEFAULT '[]',
    route TEXT NOT NULL DEFAULT 'local',
    tier TEXT NOT NULL DEFAULT 'T0',
    model TEXT NOT NULL DEFAULT '',
    fallback INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX idx_chat_messages_session ON chat_messages(session_id, id);
