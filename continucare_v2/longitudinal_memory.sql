CREATE TABLE IF NOT EXISTS longitudinal_memory_events (
    id INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    target_round TEXT NOT NULL REFERENCES orthopedic_rounds(id),
    target_visit TEXT NOT NULL,
    target_revision INTEGER NOT NULL,
    source_round TEXT NOT NULL,
    source_version INTEGER NOT NULL,
    patient_id TEXT NOT NULL REFERENCES accounts(id),
    operation TEXT NOT NULL CHECK(operation IN ('share','revoke')),
    scope TEXT NOT NULL,
    basis TEXT NOT NULL,
    at TEXT NOT NULL,
    CHECK(target_round<>source_round),
    FOREIGN KEY(target_visit,target_revision) REFERENCES plans(visit_id,revision),
    FOREIGN KEY(source_round,source_version) REFERENCES orthopedic_round_events(round_id,version)
);

CREATE INDEX IF NOT EXISTS longitudinal_memory_events_by_record
    ON longitudinal_memory_events(target_round,source_round,source_version,id);

CREATE TRIGGER IF NOT EXISTS frozen_longitudinal_memory_events_update
BEFORE UPDATE ON longitudinal_memory_events BEGIN
    SELECT RAISE(ABORT, 'immutable record');
END;

CREATE TRIGGER IF NOT EXISTS frozen_longitudinal_memory_events_delete
BEFORE DELETE ON longitudinal_memory_events BEGIN
    SELECT RAISE(ABORT, 'immutable record');
END;

CREATE INDEX IF NOT EXISTS hospital_plan_sources_by_patient
    ON hospital_plan_sources(namespace,subject,visit_id,revision);

CREATE VIEW IF NOT EXISTS longitudinal_hospital_visit_scopes AS
SELECT v.id,v.revision,v.patient_id,p.appointment,s.namespace,s.subject,
       json_extract(s.data,'$.reference') AS reference,
       a.doctor_basis,a.nurse_basis,g_doctor.grant_id AS doctor_grant,g_nurse.grant_id AS nurse_grant,
       (SELECT i.request_id FROM invitation_requests i
        WHERE i.visit_id=v.id ORDER BY i.rowid DESC LIMIT 1) AS invitation
FROM visits v
JOIN plans p ON p.visit_id=v.id AND p.revision=v.revision
JOIN followup_staffing_current a ON a.id=v.id
JOIN hospital_plan_sources s ON s.visit_id=v.id AND s.revision=v.revision
JOIN hospital_followup_grants g_doctor
  ON g_doctor.account_id=a.doctor_id AND g_doctor.namespace=s.namespace AND g_doctor.subject=s.subject
JOIN hospital_followup_grants g_nurse
  ON g_nurse.account_id=a.nurse_id AND g_nurse.namespace=s.namespace AND g_nurse.subject=s.subject
JOIN accounts doctor ON doctor.id=a.doctor_id AND doctor.revoked_at IS NULL
JOIN accounts nurse ON nurse.id=a.nurse_id AND nurse.revoked_at IS NULL
JOIN accounts patient ON patient.id=v.patient_id AND patient.revoked_at IS NULL
WHERE NOT v.withdrawn AND a.invitation_at IS NOT NULL;
