CREATE TABLE IF NOT EXISTS followup_patient_report_drafts (
    visit_id TEXT PRIMARY KEY REFERENCES visits(id),
    generation INTEGER NOT NULL CHECK (generation > 0),
    request_id TEXT NOT NULL,
    payload TEXT CHECK (payload IS NULL OR json_valid(payload)),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS followup_patient_report_draft_requests_closed (
    visit_id TEXT NOT NULL REFERENCES visits(id),
    request_id TEXT NOT NULL,
    PRIMARY KEY (visit_id, request_id)
);
