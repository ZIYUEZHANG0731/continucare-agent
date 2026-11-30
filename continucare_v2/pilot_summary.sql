CREATE TABLE IF NOT EXISTS followup_signed_summaries (
    id TEXT PRIMARY KEY,
    visit_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    author_id TEXT NOT NULL REFERENCES accounts(id),
    author TEXT NOT NULL,
    signed_at TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    note TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    UNIQUE(visit_id,id),
    UNIQUE(visit_id,author_id,fingerprint),
    FOREIGN KEY(visit_id,revision) REFERENCES plans(visit_id,revision)
);
CREATE INDEX IF NOT EXISTS summaries_by_visit ON followup_signed_summaries(visit_id,signed_at);

CREATE TABLE IF NOT EXISTS followup_summary_requests (
    visit_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    summary_id TEXT NOT NULL,
    PRIMARY KEY(visit_id,request_id),
    FOREIGN KEY(visit_id,summary_id) REFERENCES followup_signed_summaries(visit_id,id)
);
