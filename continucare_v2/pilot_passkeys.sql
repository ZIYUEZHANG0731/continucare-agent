CREATE TABLE IF NOT EXISTS patient_passkeys (
    credential_id BLOB PRIMARY KEY NOT NULL,
    account_id TEXT NOT NULL REFERENCES accounts(id),
    public_key BLOB NOT NULL,
    sign_count INTEGER NOT NULL CHECK(sign_count >= 0),
    registered_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS passkeys_by_account ON patient_passkeys(account_id);

CREATE TABLE IF NOT EXISTS passkey_challenges (
    browser_hash TEXT PRIMARY KEY NOT NULL,
    purpose TEXT NOT NULL CHECK(purpose IN ('enroll','enter')),
    challenge BLOB NOT NULL,
    session_hash TEXT REFERENCES account_sessions(token_hash) ON DELETE CASCADE,
    expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS passkey_challenge_expiry ON passkey_challenges(expires);
