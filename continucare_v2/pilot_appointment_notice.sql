CREATE TABLE IF NOT EXISTS followup_appointment_notice_events (
    sequence INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    cycle TEXT NOT NULL,
    visit_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    actor_id TEXT NOT NULL REFERENCES accounts(id),
    assignment TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('open','unreached','informed','stopped')),
    source TEXT NOT NULL CHECK (source IN ('','current','staff')),
    verified_at TEXT,
    recorded_at TEXT NOT NULL,
    FOREIGN KEY (visit_id,revision) REFERENCES plans(visit_id,revision),
    CHECK ((action='informed')=(verified_at IS NOT NULL)),
    CHECK ((action='informed')=(source<>''))
);

CREATE INDEX IF NOT EXISTS appointment_notice_by_visit
ON followup_appointment_notice_events(visit_id, sequence DESC);

CREATE VIEW IF NOT EXISTS followup_appointment_notice_pending AS
SELECT e.* FROM followup_appointment_notice_events e
WHERE e.action IN ('open','unreached') AND e.sequence=(
    SELECT latest.sequence FROM followup_appointment_notice_events latest
    WHERE latest.visit_id=e.visit_id ORDER BY latest.sequence DESC LIMIT 1
);
