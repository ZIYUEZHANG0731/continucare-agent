CREATE TABLE IF NOT EXISTS workspaces (
    id TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id),
    role TEXT NOT NULL CHECK (role IN ('patient', 'nurse', 'doctor')),
    expires INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS drafts (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id),
    request_id TEXT NOT NULL,
    original TEXT NOT NULL,
    proposal TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (workspace_id, request_id)
);

CREATE TABLE IF NOT EXISTS confirmations (
    record_id TEXT PRIMARY KEY REFERENCES drafts(id),
    observations TEXT NOT NULL,
    questions TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS handoffs (
    record_id TEXT PRIMARY KEY REFERENCES confirmations(record_id),
    note TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS replies (
    record_id TEXT PRIMARY KEY REFERENCES confirmations(record_id),
    role TEXT NOT NULL CHECK (role IN ('nurse', 'doctor')),
    body TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    sequence INTEGER PRIMARY KEY,
    record_id TEXT NOT NULL REFERENCES drafts(id),
    action TEXT NOT NULL CHECK (action IN ('drafted', 'confirmed', 'handed_off', 'replied')),
    role TEXT NOT NULL CHECK (role IN ('patient', 'nurse', 'doctor')),
    occurred_at TEXT NOT NULL,
    UNIQUE (record_id, action)
);

CREATE TABLE IF NOT EXISTS knowledge_runs (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id),
    request_id TEXT NOT NULL,
    parent_id TEXT,
    context_card TEXT,
    question TEXT NOT NULL,
    result TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (workspace_id, id),
    UNIQUE (workspace_id, request_id),
    CHECK ((parent_id IS NULL) = (context_card IS NULL)),
    FOREIGN KEY (workspace_id, parent_id) REFERENCES knowledge_runs(workspace_id, id)
);

CREATE TABLE IF NOT EXISTS care_step_events (
    workspace_id TEXT NOT NULL REFERENCES workspaces(id),
    plan_version TEXT NOT NULL,
    step_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version > 0),
    expected_version INTEGER NOT NULL CHECK (expected_version = version - 1),
    request_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN (
        'check', 'uncheck', 'later', 'resume', 'ask', 'answer', 'finish', 'withdraw'
    )),
    actor TEXT NOT NULL CHECK (actor IN ('patient', 'nurse', 'doctor')),
    detail TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    PRIMARY KEY (workspace_id, plan_version, step_id, version),
    UNIQUE (workspace_id, request_id)
);
