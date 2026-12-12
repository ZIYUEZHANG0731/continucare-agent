CREATE TABLE IF NOT EXISTS followup_backup_snapshots (
    id TEXT PRIMARY KEY,
    captured_at TEXT NOT NULL
);

-- The operator marks the copied database before applying other cleanup.
-- This covers earlier official operators exporting a database with this schema.
CREATE TRIGGER IF NOT EXISTS discard_prompt_shapes_in_backup
AFTER INSERT ON followup_backup_snapshots
BEGIN
    DELETE FROM orthopedic_prompt_shape_counts;
END;

CREATE TRIGGER IF NOT EXISTS discard_previsit_feedback_in_backup
AFTER INSERT ON followup_backup_snapshots
BEGIN
    DELETE FROM previsit_feedback;
END;

CREATE TABLE IF NOT EXISTS followup_backup_cases (
    snapshot_id TEXT NOT NULL REFERENCES followup_backup_snapshots(id),
    visit_id TEXT NOT NULL REFERENCES visit_staffing(visit_id),
    revision INTEGER NOT NULL,
    evidence_through TEXT NOT NULL,
    invited_at TEXT,
    opened_at TEXT,
    inherited_stop_review INTEGER REFERENCES followup_recovery_reviews(sequence),
    PRIMARY KEY(snapshot_id, visit_id)
);

CREATE TABLE IF NOT EXISTS followup_recovery_reviews (
    sequence INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    snapshot_id TEXT NOT NULL,
    visit_id TEXT NOT NULL,
    actor_id TEXT NOT NULL REFERENCES accounts(id),
    assignment TEXT NOT NULL,
    observed TEXT NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('resume','keep_stopped')),
    at TEXT NOT NULL,
    FOREIGN KEY(snapshot_id, visit_id) REFERENCES followup_backup_cases(snapshot_id, visit_id)
);
CREATE INDEX IF NOT EXISTS recovery_reviews_case
    ON followup_recovery_reviews(snapshot_id,visit_id,sequence DESC);

CREATE TABLE IF NOT EXISTS followup_backup_archive_holds (
    snapshot_id TEXT NOT NULL,
    visit_id TEXT NOT NULL,
    PRIMARY KEY(snapshot_id, visit_id),
    FOREIGN KEY(snapshot_id, visit_id) REFERENCES followup_backup_cases(snapshot_id, visit_id)
);

CREATE VIEW IF NOT EXISTS followup_backup_current AS
SELECT b.*
FROM followup_backup_cases b JOIN followup_backup_snapshots s ON s.id=b.snapshot_id
WHERE s.rowid=(SELECT max(rowid) FROM followup_backup_snapshots);
