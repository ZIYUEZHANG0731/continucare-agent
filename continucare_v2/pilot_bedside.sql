CREATE TABLE IF NOT EXISTS followup_bedside_codes (
    visit_id TEXT PRIMARY KEY REFERENCES visits(id),
    code_hash TEXT NOT NULL UNIQUE,
    nurse_id TEXT NOT NULL REFERENCES accounts(id),
    revision INTEGER NOT NULL,
    proof TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    redeemed_session_hash TEXT,
    redeemed_scan_hash TEXT,
    can_recover INTEGER NOT NULL DEFAULT 0 CHECK (can_recover IN (0, 1))
);
CREATE INDEX IF NOT EXISTS followup_bedside_expiry ON followup_bedside_codes(expires_at);
