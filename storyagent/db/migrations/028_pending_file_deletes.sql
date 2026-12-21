CREATE TABLE IF NOT EXISTS pending_file_deletes (
    path TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
