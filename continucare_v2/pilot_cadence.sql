CREATE TABLE IF NOT EXISTS followup_cadences (
    id INTEGER PRIMARY KEY,
    visit_id TEXT NOT NULL REFERENCES visits(id),
    revision INTEGER NOT NULL,
    doctor_id TEXT NOT NULL REFERENCES accounts(id),
    signed_at TEXT NOT NULL,
    starts TEXT NOT NULL,
    ends TEXT NOT NULL,
    prompt TEXT NOT NULL,
    reminder TEXT NOT NULL,
    cutoff TEXT NOT NULL,
    threshold INTEGER NOT NULL CHECK(threshold IN (0,2,3,4,5,6,7)),
    enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
    FOREIGN KEY(visit_id,revision) REFERENCES plans(visit_id,revision)
);
CREATE INDEX IF NOT EXISTS cadences_by_visit ON followup_cadences(visit_id,id);
CREATE TABLE IF NOT EXISTS followup_cadence_preferences (
    cadence_id INTEGER PRIMARY KEY REFERENCES followup_cadences(id),
    repeat_kind TEXT NOT NULL CHECK(repeat_kind IN ('daily','alternate','weekdays'))
);
CREATE TABLE IF NOT EXISTS followup_cadence_routine_optins (
    cadence_id INTEGER PRIMARY KEY REFERENCES followup_cadences(id)
);

CREATE TABLE IF NOT EXISTS followup_cadence_tasks (
    id TEXT PRIMARY KEY,
    cadence_id INTEGER NOT NULL REFERENCES followup_cadences(id),
    visit_id TEXT NOT NULL REFERENCES visits(id),
    kind TEXT NOT NULL CHECK(kind IN ('contact','trend')),
    day TEXT NOT NULL,
    reason TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    outcome TEXT,
    UNIQUE(cadence_id,kind,day)
);
CREATE INDEX IF NOT EXISTS cadence_tasks_by_visit ON followup_cadence_tasks(visit_id,kind,closed_at);
CREATE UNIQUE INDEX IF NOT EXISTS cadence_one_open_callback ON followup_cadence_tasks(visit_id)
    WHERE kind='contact' AND closed_at IS NULL;

CREATE TABLE IF NOT EXISTS followup_cadence_slots (
    cadence_id INTEGER NOT NULL REFERENCES followup_cadences(id),
    day TEXT NOT NULL,
    due_at TEXT NOT NULL,
    reminder_at TEXT NOT NULL,
    cutoff_at TEXT NOT NULL,
    prompted_at TEXT,
    reminded_at TEXT,
    contact_task TEXT REFERENCES followup_cadence_tasks(id),
    resolved_at TEXT,
    skipped_at TEXT,
    report_id TEXT REFERENCES followup_checkins(id),
    PRIMARY KEY(cadence_id,day)
);
CREATE INDEX IF NOT EXISTS cadence_slots_due ON followup_cadence_slots(due_at) WHERE resolved_at IS NULL;
CREATE INDEX IF NOT EXISTS cadence_pending_due ON followup_cadence_slots(due_at,cadence_id)
    WHERE resolved_at IS NULL AND skipped_at IS NULL AND contact_task IS NULL;
CREATE INDEX IF NOT EXISTS cadence_slots_by_day ON followup_cadence_slots(day);

CREATE TABLE IF NOT EXISTS followup_checkin_submissions (
    checkin_id TEXT PRIMARY KEY REFERENCES followup_checkins(id),
    mode TEXT NOT NULL CHECK(mode IN ('ordinary','scheduled','separate')),
    schedule_id INTEGER,
    day TEXT,
    CHECK((mode='scheduled' AND schedule_id IS NOT NULL AND day IS NOT NULL)
        OR (mode!='scheduled' AND schedule_id IS NULL)),
    FOREIGN KEY(schedule_id,day) REFERENCES followup_cadence_slots(cadence_id,day)
);
CREATE TABLE IF NOT EXISTS followup_routine_checkins (
    checkin_id TEXT PRIMARY KEY REFERENCES followup_checkin_submissions(checkin_id)
);

CREATE TABLE IF NOT EXISTS followup_checkin_request_closures (
    visit_id TEXT NOT NULL REFERENCES visits(id),
    request_id TEXT NOT NULL,
    PRIMARY KEY(visit_id,request_id)
);

CREATE TABLE IF NOT EXISTS followup_cadence_patient_pauses (
    id TEXT PRIMARY KEY,
    visit_id TEXT NOT NULL REFERENCES visits(id),
    cadence_id INTEGER NOT NULL REFERENCES followup_cadences(id),
    patient_id TEXT NOT NULL REFERENCES accounts(id),
    starts_at TEXT NOT NULL,
    through_day TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS cadence_patient_pauses_by_visit ON followup_cadence_patient_pauses(visit_id,starts_at);

CREATE TABLE IF NOT EXISTS followup_cadence_patient_resumes (
    id TEXT PRIMARY KEY,
    pause_id TEXT NOT NULL UNIQUE REFERENCES followup_cadence_patient_pauses(id),
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS followup_cadence_voluntary_pause_reports (
    report_id TEXT PRIMARY KEY REFERENCES followup_checkins(id),
    pause_id TEXT NOT NULL REFERENCES followup_cadence_patient_pauses(id)
);

CREATE VIEW IF NOT EXISTS followup_cadence_quiet_slots AS
SELECT s.cadence_id,s.day
FROM followup_cadence_slots s JOIN followup_cadences c ON c.id=s.cadence_id
WHERE EXISTS (
    SELECT 1 FROM followup_cadence_patient_pauses p
    LEFT JOIN followup_cadence_patient_resumes r ON r.pause_id=p.id
    WHERE p.visit_id=c.visit_id AND p.starts_at<=s.cutoff_at AND s.due_at<p.expires_at
      AND (r.at IS NULL OR s.due_at<=r.at)
);

CREATE VIEW IF NOT EXISTS followup_cadence_pending_slots AS
SELECT s.*,c.visit_id,t.patient_opened_at,t.invitation_at
FROM followup_cadence_slots s JOIN followup_cadences c ON c.id=s.cadence_id
JOIN visits v ON v.id=c.visit_id JOIN plans p ON p.visit_id=v.id AND p.revision=v.revision
JOIN visit_staffing t ON t.visit_id=v.id JOIN accounts a ON a.id=v.patient_id
WHERE s.resolved_at IS NULL AND s.skipped_at IS NULL AND s.contact_task IS NULL
  AND NOT v.withdrawn AND a.revoked_at IS NULL AND s.day<=p.appointment
  AND c.enabled AND c.revision=v.revision
  AND c.id=(SELECT max(latest.id) FROM followup_cadences latest WHERE latest.visit_id=c.visit_id)
  AND NOT EXISTS (SELECT 1 FROM followup_cadence_quiet_slots q WHERE q.cadence_id=s.cadence_id AND q.day=s.day);

CREATE TABLE IF NOT EXISTS followup_cadence_actions (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES followup_cadence_tasks(id),
    actor_id TEXT NOT NULL REFERENCES accounts(id),
    outcome TEXT NOT NULL,
    at TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS cadence_attempt_history ON followup_cadence_actions(task_id,at);

CREATE TABLE IF NOT EXISTS followup_cadence_contact_notes (
    action_id TEXT PRIMARY KEY REFERENCES followup_cadence_actions(id),
    staff_note TEXT NOT NULL CHECK(length(staff_note) BETWEEN 1 AND 400)
);

CREATE TABLE IF NOT EXISTS followup_question_replies (
    visit_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    question_sequence INTEGER NOT NULL,
    reply_id TEXT NOT NULL REFERENCES followup_cadence_actions(id),
    PRIMARY KEY(visit_id,revision,question_sequence),
    FOREIGN KEY(visit_id,revision,question_sequence) REFERENCES actions(visit_id,revision,sequence)
);

CREATE TABLE IF NOT EXISTS followup_cadence_reply_receipts (
    reply_id TEXT PRIMARY KEY REFERENCES followup_cadence_actions(id),
    patient_id TEXT NOT NULL REFERENCES accounts(id),
    seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS followup_cadence_callbacks (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES followup_cadence_tasks(id),
    nurse_id TEXT NOT NULL REFERENCES accounts(id),
    at TEXT NOT NULL,
    next_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS cadence_callbacks_by_task ON followup_cadence_callbacks(task_id,at);

CREATE TABLE IF NOT EXISTS followup_callback_handoffs (
    transfer_sequence INTEGER PRIMARY KEY REFERENCES followup_staff_transfers(sequence),
    task_id TEXT NOT NULL REFERENCES followup_cadence_tasks(id),
    assigned_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS callback_handoffs_by_time ON followup_callback_handoffs(assigned_at);
CREATE TABLE IF NOT EXISTS followup_callback_handoff_work (
    transfer_sequence INTEGER PRIMARY KEY REFERENCES followup_callback_handoffs(transfer_sequence),
    attempt_id TEXT UNIQUE REFERENCES followup_cadence_actions(id),
    booking_id TEXT UNIQUE REFERENCES followup_cadence_callbacks(id),
    CHECK((attempt_id IS NULL) <> (booking_id IS NULL))
);

CREATE TABLE IF NOT EXISTS followup_cadence_contact_closures (
    task_id TEXT NOT NULL REFERENCES followup_cadence_tasks(id),
    nurse_id TEXT NOT NULL REFERENCES accounts(id),
    operation TEXT NOT NULL CHECK(operation IN ('attempt','booking')),
    request_id TEXT NOT NULL,
    PRIMARY KEY(task_id,nurse_id,operation,request_id)
);

CREATE INDEX IF NOT EXISTS cadence_actions_for_history ON followup_cadence_actions(task_id);
CREATE INDEX IF NOT EXISTS cadence_callbacks_for_history ON followup_cadence_callbacks(task_id);

CREATE TABLE IF NOT EXISTS followup_cadence_callback_revisions (
    callback_id TEXT PRIMARY KEY REFERENCES followup_cadence_callbacks(id),
    basis TEXT NOT NULL,
    after_action_id TEXT NOT NULL REFERENCES followup_cadence_actions(id)
);

CREATE TABLE IF NOT EXISTS followup_cadence_callback_dispositions (
    action_id TEXT PRIMARY KEY REFERENCES followup_cadence_actions(id),
    callback_id TEXT NOT NULL REFERENCES followup_cadence_callbacks(id),
    disposition TEXT NOT NULL CHECK(disposition IN ('keep','due'))
);

CREATE INDEX IF NOT EXISTS cadence_dispositions_by_booking ON followup_cadence_callback_dispositions(callback_id);

CREATE TABLE IF NOT EXISTS followup_callback_booking_plans (
    booking_id TEXT PRIMARY KEY REFERENCES followup_cadence_callbacks(id),
    visit_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    FOREIGN KEY(visit_id,revision) REFERENCES plans(visit_id,revision)
);
CREATE TABLE IF NOT EXISTS followup_callback_booking_completions (
    booking_id TEXT PRIMARY KEY REFERENCES followup_cadence_callbacks(id),
    action_id TEXT NOT NULL UNIQUE REFERENCES followup_cadence_actions(id)
);

CREATE TABLE IF NOT EXISTS followup_callback_booking_replacements (
    original_id TEXT PRIMARY KEY REFERENCES followup_cadence_callbacks(id),
    replacement_id TEXT NOT NULL UNIQUE REFERENCES followup_cadence_callbacks(id),
    CHECK(original_id <> replacement_id)
);

CREATE TABLE IF NOT EXISTS followup_cadence_callback_suggestions (
    id TEXT PRIMARY KEY,
    booking_id TEXT NOT NULL REFERENCES followup_cadence_callbacks(id),
    patient_id TEXT NOT NULL REFERENCES accounts(id),
    revision INTEGER NOT NULL,
    previous_id TEXT REFERENCES followup_cadence_callback_suggestions(id),
    suggested_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS callback_suggestions_by_booking ON followup_cadence_callback_suggestions(booking_id);

CREATE TABLE IF NOT EXISTS followup_cadence_callback_suggestion_uses (
    booking_id TEXT PRIMARY KEY REFERENCES followup_cadence_callbacks(id),
    suggestion_id TEXT NOT NULL REFERENCES followup_cadence_callback_suggestions(id)
);

DROP VIEW IF EXISTS followup_cadence_contact_state;
CREATE INDEX IF NOT EXISTS cadence_slots_by_contact ON followup_cadence_slots(contact_task) WHERE contact_task IS NOT NULL;
CREATE VIEW followup_cadence_contact_state AS
SELECT t.id,t.visit_id,t.closed_at,t.outcome,
       a.id AS attempt_id,a.at AS last_attempt,a.outcome AS last_attempt_outcome,n.label AS last_attempt_by,
       b.id AS booking_id,
       CASE WHEN t.closed_at IS NULL AND a.outcome IN ('no_answer','reached') AND NOT EXISTS (
            SELECT 1 FROM followup_cadence_actions done
            WHERE done.task_id=t.id AND (done.outcome='reached' OR done.at>=b.next_at)
              AND (anchor.id IS NULL OR done.rowid>anchor.rowid)
              AND NOT EXISTS (SELECT 1 FROM followup_cadence_callback_dispositions d
                              WHERE d.action_id=done.id AND d.callback_id=b.id AND d.disposition='keep')
        ) THEN b.next_at END AS next_callback,
       (SELECT count(*) FROM followup_cadence_slots s WHERE s.contact_task=t.id) AS attached_slots,
       (SELECT count(DISTINCT s.report_id) FROM followup_cadence_slots s
        WHERE s.contact_task=t.id AND s.report_id IS NOT NULL) AS matched_reports,
       (SELECT group_concat(day) FROM (
            SELECT DISTINCT s.day FROM followup_cadence_slots s
            WHERE s.contact_task=t.id AND s.report_id IS NULL AND s.skipped_at IS NULL
            ORDER BY s.day
        )) AS missing_days
FROM followup_cadence_tasks t
LEFT JOIN followup_cadence_actions a ON a.id=(
    SELECT s.id FROM followup_cadence_actions s WHERE s.task_id=t.id ORDER BY s.rowid DESC LIMIT 1
)
LEFT JOIN accounts n ON n.id=a.actor_id
LEFT JOIN followup_cadence_callbacks b ON b.id=(
    SELECT s.id FROM followup_cadence_callbacks s WHERE s.task_id=t.id ORDER BY s.rowid DESC LIMIT 1
)
LEFT JOIN followup_cadence_callback_revisions r ON r.callback_id=b.id
LEFT JOIN followup_cadence_actions anchor ON anchor.id=r.after_action_id
WHERE t.kind='contact';

CREATE TABLE IF NOT EXISTS followup_cadence_evidence (
    task_id TEXT NOT NULL REFERENCES followup_cadence_tasks(id),
    checkin_id TEXT NOT NULL REFERENCES followup_checkins(id),
    day TEXT NOT NULL,
    PRIMARY KEY(task_id,day)
);
CREATE INDEX IF NOT EXISTS cadence_evidence_by_checkin ON followup_cadence_evidence(checkin_id,task_id);

CREATE TABLE IF NOT EXISTS followup_cadence_evidence_provenance (
    task_id TEXT NOT NULL,
    day TEXT NOT NULL,
    phase TEXT NOT NULL CHECK(phase IN ('added','context')),
    attached_at TEXT NOT NULL,
    PRIMARY KEY(task_id,day),
    FOREIGN KEY(task_id,day) REFERENCES followup_cadence_evidence(task_id,day)
);

CREATE TABLE IF NOT EXISTS followup_cadence_runtime (
    id INTEGER PRIMARY KEY CHECK(id=1),
    last_tick_at TEXT NOT NULL
);
