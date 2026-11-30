CREATE TABLE IF NOT EXISTS followup_push_devices (
    visit_id TEXT PRIMARY KEY REFERENCES visits(id),
    device_id TEXT NOT NULL UNIQUE,
    endpoint TEXT NOT NULL UNIQUE,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    server_key TEXT NOT NULL,
    consented_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS followup_push_device_sessions (
    device_hash TEXT PRIMARY KEY,
    session_hash TEXT NOT NULL,
    expires INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS followup_push_attempts (
    visit_id TEXT NOT NULL REFERENCES visits(id),
    day TEXT NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('prompt', 'reminder')),
    claimed_at TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('claimed', 'accepted', 'unconfirmed', 'gone')),
    PRIMARY KEY (visit_id,day,phase)
);

CREATE INDEX IF NOT EXISTS push_unconfirmed_attempts_by_time ON followup_push_attempts(claimed_at, outcome)
WHERE outcome IN ('claimed','unconfirmed');

CREATE TABLE IF NOT EXISTS followup_push_runtime (
    transport_hash TEXT PRIMARY KEY,
    last_scan_at TEXT NOT NULL
);
