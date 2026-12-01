CREATE TABLE IF NOT EXISTS followup_checkin_amendments (
    id TEXT PRIMARY KEY,
    checkin_id TEXT NOT NULL REFERENCES followup_checkins(id),
    sequence INTEGER NOT NULL CHECK(sequence>0),
    parent_id TEXT REFERENCES followup_checkin_amendments(id),
    by_patient TEXT NOT NULL REFERENCES accounts(id),
    trend TEXT NOT NULL CHECK(trend IN ('better','same','worse','unsure')),
    body TEXT NOT NULL,
    at TEXT NOT NULL,
    UNIQUE(checkin_id,sequence)
);

CREATE TABLE IF NOT EXISTS followup_amendment_actions (
    amendment_id TEXT NOT NULL REFERENCES followup_checkin_amendments(id),
    kind TEXT NOT NULL CHECK(kind IN ('review','refer','reply')),
    actor_id TEXT NOT NULL REFERENCES accounts(id),
    at TEXT NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY(amendment_id,kind)
);

CREATE TABLE IF NOT EXISTS followup_checkin_reply_receipts (
    request_id TEXT PRIMARY KEY,
    visit_id TEXT NOT NULL REFERENCES visits(id),
    doctor_id TEXT NOT NULL REFERENCES accounts(id),
    checkin TEXT NOT NULL REFERENCES followup_checkins(id),
    amendment TEXT REFERENCES followup_checkin_amendments(id),
    fingerprint TEXT NOT NULL,
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS followup_checkin_reply_closures (
    request_id TEXT NOT NULL,
    visit_id TEXT NOT NULL REFERENCES visits(id),
    doctor_id TEXT NOT NULL REFERENCES accounts(id),
    checkin TEXT NOT NULL REFERENCES followup_checkins(id),
    amendment TEXT REFERENCES followup_checkin_amendments(id),
    PRIMARY KEY (visit_id, doctor_id, request_id)
);

CREATE TABLE IF NOT EXISTS followup_checkin_reply_opens (
    checkin_id TEXT NOT NULL REFERENCES followup_checkins(id),
    amendment_id TEXT REFERENCES followup_checkin_amendments(id),
    patient_id TEXT NOT NULL REFERENCES accounts(id),
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS followup_checkin_reply_tasks (
    visit_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    checkin_id TEXT NOT NULL REFERENCES followup_checkins(id),
    amendment TEXT NOT NULL,
    due_day TEXT NOT NULL,
    completed_at TEXT,
    PRIMARY KEY (checkin_id, amendment),
    FOREIGN KEY (visit_id, revision) REFERENCES plans(visit_id, revision)
);

CREATE TABLE IF NOT EXISTS followup_checkin_reply_context (
    checkin_id TEXT PRIMARY KEY REFERENCES followup_checkins(id),
    source_checkin_id TEXT NOT NULL REFERENCES followup_checkins(id),
    source_amendment_id TEXT REFERENCES followup_checkin_amendments(id),
    CHECK (checkin_id<>source_checkin_id)
);

CREATE VIEW IF NOT EXISTS followup_checkin_reply_sources AS
SELECT x.checkin_id,x.source_checkin_id AS checkin,x.source_amendment_id AS amendment,
       coalesce(original.body,amended.body) AS body,coalesce(original.at,amended.at) AS at,
       signer.label AS author
FROM followup_checkin_reply_context x
LEFT JOIN followup_checkin_replies original ON original.checkin_id=x.source_checkin_id AND x.source_amendment_id IS NULL
LEFT JOIN followup_amendment_actions amended ON amended.amendment_id=x.source_amendment_id AND amended.kind='reply'
JOIN accounts signer ON signer.id=coalesce(original.doctor_id,amended.actor_id);

CREATE VIEW IF NOT EXISTS followup_signed_checkin_versions AS
SELECT f.visit_id,f.by_patient,f.id AS checkin,NULL AS amendment,f.body AS source,f.at AS source_at,f.trend,
       r.body,r.at,d.label AS author
FROM followup_checkins f
JOIN followup_checkin_replies r ON r.checkin_id=f.id
JOIN accounts d ON d.id=r.doctor_id
UNION ALL
SELECT f.visit_id,f.by_patient,f.id,c.id,c.body,c.at,c.trend,a.body,a.at,d.label
FROM followup_checkins f
JOIN followup_checkin_amendments c ON c.checkin_id=f.id
JOIN followup_amendment_actions a ON a.amendment_id=c.id AND a.kind='reply'
JOIN accounts d ON d.id=a.actor_id;

CREATE UNIQUE INDEX IF NOT EXISTS followup_original_reply_open
    ON followup_checkin_reply_opens(checkin_id,patient_id) WHERE amendment_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS followup_amended_reply_open
    ON followup_checkin_reply_opens(checkin_id,patient_id,amendment_id) WHERE amendment_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS followup_cadence_amendment_evidence (
    task_id TEXT NOT NULL,
    day TEXT NOT NULL,
    amendment_id TEXT NOT NULL REFERENCES followup_checkin_amendments(id),
    PRIMARY KEY(task_id,day),
    FOREIGN KEY(task_id,day) REFERENCES followup_cadence_evidence(task_id,day)
);
CREATE TABLE IF NOT EXISTS followup_cadence_review_basis (
    action_id TEXT PRIMARY KEY REFERENCES followup_cadence_actions(id),
    basis TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS followup_cadence_reply_plan_receipts (
    action_id TEXT PRIMARY KEY REFERENCES followup_cadence_actions(id),
    context TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS followup_cadence_review_snapshots (
    action_id TEXT NOT NULL REFERENCES followup_cadence_actions(id),
    day TEXT NOT NULL,
    amendment_id TEXT REFERENCES followup_checkin_amendments(id),
    PRIMARY KEY(action_id,day)
);

CREATE VIEW IF NOT EXISTS followup_checkin_current AS
SELECT f.id,f.visit_id,f.revision,f.at,
       coalesce(c.trend,f.trend) AS trend,coalesce(c.body,f.body) AS body,
       f.trend AS original_trend,f.body AS original_body,
       c.id AS amendment_id,c.sequence AS amendment_sequence,c.at AS amended_at,
       r.at AS original_reviewed_at,q.at AS original_referred_at,
       a.at AS original_replied_at,a.body AS original_reply,d.label AS original_reply_by,
       CASE WHEN c.id IS NULL THEN r.at ELSE (
         SELECT min(x.at) FROM followup_amendment_actions x
         WHERE x.amendment_id=c.id AND x.kind IN ('review','refer','reply')
       ) END AS reviewed_at,
       coalesce((SELECT max(z.sequence) FROM followup_checkin_amendments z
         JOIN followup_amendment_actions x ON x.amendment_id=z.id AND x.kind='refer'
         WHERE z.checkin_id=f.id), CASE WHEN q.checkin_id IS NULL THEN -1 ELSE 0 END)
       >
       coalesce((SELECT max(z.sequence) FROM followup_checkin_amendments z
         JOIN followup_amendment_actions x ON x.amendment_id=z.id AND x.kind='reply'
         WHERE z.checkin_id=f.id), CASE WHEN a.checkin_id IS NULL THEN -1 ELSE 0 END) AS doctor_pending
FROM followup_checkins f
LEFT JOIN followup_checkin_amendments c ON c.checkin_id=f.id
  AND c.sequence=(SELECT max(z.sequence) FROM followup_checkin_amendments z WHERE z.checkin_id=f.id)
LEFT JOIN followup_checkin_reviews r ON r.checkin_id=f.id
LEFT JOIN followup_checkin_referrals q ON q.checkin_id=f.id
LEFT JOIN followup_checkin_replies a ON a.checkin_id=f.id
LEFT JOIN accounts d ON d.id=a.doctor_id;

CREATE VIEW IF NOT EXISTS followup_checkin_work AS
SELECT f.*,
       r.checkin_id IS NOT NULL AND f.amendment_id IS NULL AS routine,
       f.reviewed_at IS NULL AND (r.checkin_id IS NULL OR f.amendment_id IS NOT NULL) AS needs_review
FROM followup_checkin_current f LEFT JOIN followup_routine_checkins r ON r.checkin_id=f.id;
