CREATE TABLE IF NOT EXISTS staff_roles (
    account_id TEXT PRIMARY KEY REFERENCES accounts(id),
    kind TEXT NOT NULL CHECK(kind IN ('doctor', 'nurse', 'terminal'))
);

CREATE TABLE IF NOT EXISTS visit_staffing (
    visit_id TEXT PRIMARY KEY REFERENCES visits(id),
    nurse_id TEXT NOT NULL REFERENCES accounts(id),
    invitation_at TEXT,
    patient_opened_at TEXT
);
CREATE INDEX IF NOT EXISTS visits_by_nurse ON visit_staffing(nurse_id);

CREATE TABLE IF NOT EXISTS followup_staff_transfers (
    sequence INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    visit_id TEXT NOT NULL REFERENCES visit_staffing(visit_id),
    role TEXT NOT NULL CHECK(role IN ('nurse','doctor')),
    actor_id TEXT NOT NULL REFERENCES accounts(id),
    previous_owner TEXT NOT NULL REFERENCES accounts(id),
    new_owner TEXT NOT NULL REFERENCES accounts(id),
    basis TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS staff_transfers_by_role ON followup_staff_transfers(visit_id,role,sequence)
    WHERE previous_owner<>new_owner;

-- Recorded in the same transaction as an actual responsibility change.
CREATE TABLE IF NOT EXISTS followup_handoff_signatures (
    transfer_sequence INTEGER PRIMARY KEY REFERENCES followup_staff_transfers(sequence),
    assigned_at TEXT NOT NULL,
    actor_label TEXT NOT NULL,
    previous_owner_label TEXT NOT NULL,
    new_owner_label TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS handoff_signatures_by_time ON followup_handoff_signatures(assigned_at);

CREATE VIEW IF NOT EXISTS followup_staffing_current AS
SELECT v.id,v.revision,v.withdrawn,v.created_at,v.coordinator_id AS doctor_id,
       t.nurse_id,t.invitation_at,t.patient_opened_at,
       v.revision || ':' || coalesce((SELECT h.sequence FROM followup_staff_transfers h
           WHERE h.visit_id=v.id AND h.role='doctor' AND h.previous_owner<>h.new_owner
           ORDER BY h.sequence DESC LIMIT 1),0) AS doctor_basis,
       v.revision || ':' || coalesce((SELECT h.sequence FROM followup_staff_transfers h
           WHERE h.visit_id=v.id AND h.role='nurse' AND h.previous_owner<>h.new_owner
           ORDER BY h.sequence DESC LIMIT 1),0) AS nurse_basis
FROM visits v JOIN visit_staffing t ON t.visit_id=v.id;

CREATE TABLE IF NOT EXISTS escalations (
    visit_id TEXT NOT NULL REFERENCES visits(id),
    revision INTEGER NOT NULL,
    question_sequence INTEGER NOT NULL,
    escalated_by TEXT NOT NULL REFERENCES accounts(id),
    at TEXT NOT NULL,
    PRIMARY KEY(visit_id, revision, question_sequence),
    FOREIGN KEY(visit_id, revision, question_sequence) REFERENCES actions(visit_id, revision, sequence)
);

CREATE TABLE IF NOT EXISTS invitation_requests (
    visit_id TEXT NOT NULL REFERENCES visits(id),
    request_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    actor_id TEXT NOT NULL REFERENCES accounts(id),
    PRIMARY KEY(visit_id, request_id)
);

CREATE TABLE IF NOT EXISTS followup_question_reply_opens (
    visit_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    answer_sequence INTEGER NOT NULL,
    patient_id TEXT NOT NULL REFERENCES accounts(id),
    at TEXT NOT NULL,
    PRIMARY KEY(visit_id,revision,patient_id,answer_sequence),
    FOREIGN KEY(visit_id,revision,answer_sequence) REFERENCES actions(visit_id,revision,sequence)
);

CREATE TABLE IF NOT EXISTS followup_question_history_opens (
    visit_id TEXT NOT NULL,
    patient_id TEXT NOT NULL,
    invitation_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    answer_sequence INTEGER NOT NULL,
    opened_at TEXT NOT NULL,
    PRIMARY KEY (visit_id,patient_id,invitation_id,revision,answer_sequence),
    FOREIGN KEY (visit_id,invitation_id) REFERENCES invitation_requests(visit_id,request_id),
    FOREIGN KEY (visit_id,revision,patient_id,answer_sequence)
        REFERENCES followup_question_reply_opens(visit_id,revision,patient_id,answer_sequence)
) WITHOUT ROWID;

CREATE TRIGGER IF NOT EXISTS forget_question_history_on_new_access
AFTER UPDATE OF credential_hash, revoked_at ON accounts
WHEN NEW.credential_hash<>OLD.credential_hash OR (OLD.revoked_at IS NULL AND NEW.revoked_at IS NOT NULL)
BEGIN
    DELETE FROM followup_question_history_opens
     WHERE visit_id IN (SELECT id FROM visits WHERE patient_id=NEW.id);
END;

CREATE TABLE IF NOT EXISTS followup_checkins (
    id TEXT PRIMARY KEY,
    visit_id TEXT NOT NULL REFERENCES visits(id),
    revision INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    by_patient TEXT NOT NULL REFERENCES accounts(id),
    trend TEXT NOT NULL CHECK(trend IN ('better','same','worse','unsure')),
    body TEXT NOT NULL,
    at TEXT NOT NULL,
    UNIQUE (visit_id,request_id),
    FOREIGN KEY(visit_id,revision) REFERENCES plans(visit_id,revision)
);
CREATE INDEX IF NOT EXISTS followup_updates_by_visit ON followup_checkins(visit_id,at);
CREATE TABLE IF NOT EXISTS followup_checkin_reviews (
    checkin_id TEXT PRIMARY KEY REFERENCES followup_checkins(id),
    nurse_id TEXT NOT NULL REFERENCES accounts(id),
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS followup_checkin_referrals (
    checkin_id TEXT PRIMARY KEY REFERENCES followup_checkins(id),
    nurse_id TEXT NOT NULL REFERENCES accounts(id),
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS followup_checkin_replies (
    checkin_id TEXT PRIMARY KEY REFERENCES followup_checkin_referrals(checkin_id),
    doctor_id TEXT NOT NULL REFERENCES accounts(id),
    body TEXT NOT NULL,
    at TEXT NOT NULL
);
