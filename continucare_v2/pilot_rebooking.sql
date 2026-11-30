CREATE TABLE IF NOT EXISTS followup_rebookings (
    id TEXT PRIMARY KEY,
    visit_id TEXT NOT NULL REFERENCES visits(id),
    patient_id TEXT NOT NULL REFERENCES accounts(id),
    origin_revision INTEGER NOT NULL,
    requested_at TEXT NOT NULL,
    availability TEXT NOT NULL,
    reason TEXT NOT NULL,
    phase TEXT NOT NULL DEFAULT 'nurse' CHECK (phase IN ('nurse','doctor','signed','closed','withdrawn')),
    version INTEGER NOT NULL DEFAULT 1,
    UNIQUE (visit_id,id),
    FOREIGN KEY (visit_id,origin_revision) REFERENCES plans(visit_id,revision)
);
CREATE UNIQUE INDEX IF NOT EXISTS followup_rebooking_one_open
    ON followup_rebookings(visit_id) WHERE phase IN ('nurse','doctor');
CREATE INDEX IF NOT EXISTS followup_rebooking_history ON followup_rebookings(visit_id);

CREATE TABLE IF NOT EXISTS followup_rebooking_events (
    visit_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    attempt_id TEXT NOT NULL,
    actor_id TEXT NOT NULL REFERENCES accounts(id),
    author TEXT NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('doctor','signed','closed','withdrawn')),
    fingerprint TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    signed_revision INTEGER,
    note TEXT NOT NULL,
    CHECK ((phase='signed') = (signed_revision IS NOT NULL)),
    PRIMARY KEY (request_id,sequence),
    UNIQUE (visit_id,attempt_id),
    FOREIGN KEY (visit_id,request_id) REFERENCES followup_rebookings(visit_id,id),
    FOREIGN KEY (visit_id,signed_revision) REFERENCES plans(visit_id,revision)
);
