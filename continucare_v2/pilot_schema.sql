CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('coordinator', 'patient')),
    credential_hash TEXT NOT NULL UNIQUE,
    revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS account_sessions (
    token_hash TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(id),
    expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_by_account ON account_sessions(account_id);

CREATE TABLE IF NOT EXISTS timeline_progress (
    scope TEXT PRIMARY KEY NOT NULL,
    snapshot TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS visits (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    coordinator_id TEXT NOT NULL REFERENCES accounts(id),
    issued_by TEXT NOT NULL REFERENCES accounts(id),
    patient_id TEXT NOT NULL UNIQUE REFERENCES accounts(id),
    contact TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    withdrawn INTEGER NOT NULL DEFAULT 0 CHECK (withdrawn IN (0, 1)),
    created_at TEXT NOT NULL,
    publish_key TEXT NOT NULL,
    publish_hash TEXT NOT NULL,
    UNIQUE (issued_by, publish_key)
);
CREATE INDEX IF NOT EXISTS visits_by_coordinator ON visits(coordinator_id);

CREATE TABLE IF NOT EXISTS plans (
    visit_id TEXT NOT NULL REFERENCES visits(id),
    revision INTEGER NOT NULL,
    instruction TEXT NOT NULL,
    provenance TEXT NOT NULL,
    kind TEXT NOT NULL,
    appointment TEXT NOT NULL,
    published_at TEXT NOT NULL,
    PRIMARY KEY (visit_id, revision)
);

CREATE TABLE IF NOT EXISTS followup_plan_display_seed (
    id INTEGER PRIMARY KEY CHECK (id=1),
    secret BLOB NOT NULL CHECK (length(secret)=32)
);
INSERT OR IGNORE INTO followup_plan_display_seed VALUES (1,randomblob(32));

CREATE TABLE IF NOT EXISTS followup_plan_displays (
    visit_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    patient_id TEXT NOT NULL REFERENCES accounts(id),
    access_cycle TEXT NOT NULL,
    displayed_at TEXT NOT NULL,
    PRIMARY KEY (visit_id, patient_id, access_cycle, revision),
    FOREIGN KEY (visit_id, revision) REFERENCES plans(visit_id, revision)
);

CREATE TRIGGER IF NOT EXISTS forget_plan_displays_on_new_access
AFTER UPDATE OF credential_hash, revoked_at ON accounts
WHEN NEW.credential_hash<>OLD.credential_hash OR (OLD.revoked_at IS NULL AND NEW.revoked_at IS NOT NULL)
BEGIN
    DELETE FROM followup_plan_displays
     WHERE visit_id IN (SELECT id FROM visits WHERE patient_id=NEW.id);
END;

CREATE TABLE IF NOT EXISTS actions (
    visit_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    sequence INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    actor_id TEXT NOT NULL REFERENCES accounts(id),
    actor TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN (
        'check', 'uncheck', 'later', 'resume', 'ask', 'answer', 'finish', 'withdraw'
    )),
    detail TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    PRIMARY KEY (visit_id, revision, sequence),
    UNIQUE (visit_id, request_id),
    FOREIGN KEY (visit_id, revision) REFERENCES plans(visit_id, revision)
);

CREATE TABLE IF NOT EXISTS guide_runs (
    visit_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    question TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('local', 'public')),
    result TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (visit_id, request_id),
    FOREIGN KEY (visit_id, revision) REFERENCES plans(visit_id, revision)
);

CREATE TABLE IF NOT EXISTS access_events (
    id INTEGER PRIMARY KEY,
    actor_id TEXT REFERENCES accounts(id),
    visit_id TEXT REFERENCES visits(id),
    action TEXT NOT NULL,
    occurred_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS access_events_by_visit_and_action ON access_events(visit_id,action);

CREATE TABLE IF NOT EXISTS followup_response_windows (
    visit_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    version INTEGER NOT NULL,
    doctor_id TEXT NOT NULL REFERENCES accounts(id),
    days TEXT NOT NULL CHECK(days IN ('unset','daily','weekdays')),
    opens TEXT NOT NULL,
    closes TEXT NOT NULL,
    signed_at TEXT NOT NULL,
    PRIMARY KEY(visit_id,revision,version),
    FOREIGN KEY(visit_id,revision) REFERENCES plans(visit_id,revision)
);

CREATE TABLE IF NOT EXISTS alignment_drafts (
    id TEXT PRIMARY KEY,
    visit_id TEXT NOT NULL,
    plan_revision INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    title TEXT NOT NULL,
    document_date TEXT NOT NULL,
    transcript TEXT NOT NULL,
    comparison TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (visit_id, request_id),
    FOREIGN KEY (visit_id, plan_revision) REFERENCES plans(visit_id, revision)
);
CREATE INDEX IF NOT EXISTS alignment_by_visit ON alignment_drafts(visit_id, created_at);

CREATE TABLE IF NOT EXISTS alignment_events (
    draft_id TEXT NOT NULL REFERENCES alignment_drafts(id),
    sequence INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    actor_id TEXT NOT NULL REFERENCES accounts(id),
    actor_label TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('share','keep','update','seen','withdraw')),
    payload TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    PRIMARY KEY (draft_id, sequence),
    UNIQUE (draft_id, request_id)
);
