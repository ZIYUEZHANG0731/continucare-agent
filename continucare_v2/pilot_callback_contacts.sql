CREATE TABLE IF NOT EXISTS followup_callback_contacts (
    visit_id TEXT PRIMARY KEY REFERENCES visits(id),
    generation INTEGER NOT NULL CHECK(generation>0),
    request_id TEXT,
    number TEXT,
    expires_at TEXT,
    CHECK ((number IS NULL) = (expires_at IS NULL))
);

CREATE INDEX IF NOT EXISTS followup_callback_contact_expiry
    ON followup_callback_contacts(expires_at) WHERE number IS NOT NULL;

CREATE TRIGGER IF NOT EXISTS forget_callback_contact_on_withdrawal
AFTER UPDATE OF withdrawn ON visits WHEN OLD.withdrawn=0 AND NEW.withdrawn=1
BEGIN
    UPDATE followup_callback_contacts
       SET number=NULL, expires_at=NULL, request_id=NULL, generation=generation+1
     WHERE visit_id=NEW.id;
END;

CREATE TRIGGER IF NOT EXISTS forget_callback_contact_on_new_access
AFTER UPDATE OF credential_hash, revoked_at ON accounts
WHEN NEW.credential_hash<>OLD.credential_hash OR (OLD.revoked_at IS NULL AND NEW.revoked_at IS NOT NULL)
BEGIN
    UPDATE followup_callback_contacts
       SET number=NULL, expires_at=NULL, request_id=NULL, generation=generation+1
     WHERE visit_id IN (SELECT id FROM visits WHERE patient_id=NEW.id);
END;
