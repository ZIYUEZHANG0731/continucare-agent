CREATE TABLE IF NOT EXISTS followup_tool_observation_seed (
    id INTEGER PRIMARY KEY CHECK (id=1),
    secret BLOB NOT NULL CHECK (length(secret)=32)
);
INSERT OR IGNORE INTO followup_tool_observation_seed VALUES (1,randomblob(32));

CREATE TABLE IF NOT EXISTS followup_tool_observations (
    sequence INTEGER PRIMARY KEY,
    policy INTEGER NOT NULL,
    goal TEXT NOT NULL,
    failed TEXT NOT NULL,
    recovery TEXT NOT NULL,
    sample BLOB NOT NULL CHECK (length(sample)=32),
    round INTEGER NOT NULL,
    found INTEGER NOT NULL CHECK (found IN (0,1)),
    UNIQUE (policy,goal,failed,recovery,sample)
);

CREATE TABLE IF NOT EXISTS followup_action_examples (
    sequence INTEGER PRIMARY KEY REFERENCES followup_tool_observations(sequence) ON DELETE CASCADE,
    subject BLOB NOT NULL CHECK (length(subject)=32),
    operation BLOB NOT NULL CHECK (length(operation)=32)
);

CREATE TABLE IF NOT EXISTS followup_earlier_failures (
    policy INTEGER NOT NULL,
    cause TEXT NOT NULL CHECK (cause IN ('source','reading','uncertain','unavailable')),
    sample BLOB NOT NULL CHECK (length(sample)=32),
    PRIMARY KEY (policy,cause,sample)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS followup_tool_feedback (
    sequence INTEGER PRIMARY KEY REFERENCES followup_tool_observations(sequence) ON DELETE CASCADE,
    basis TEXT NOT NULL UNIQUE CHECK (length(basis)=64),
    helpful INTEGER CHECK (helpful IN (0,1)),
    through_sequence INTEGER,
    CHECK ((helpful IS NULL) = (through_sequence IS NULL))
);
CREATE TRIGGER IF NOT EXISTS frozen_followup_tool_feedback
    BEFORE UPDATE ON followup_tool_feedback
    WHEN OLD.helpful IS NOT NULL OR NEW.sequence != OLD.sequence OR NEW.basis != OLD.basis BEGIN
        SELECT RAISE(ABORT, 'immutable feedback');
    END;

CREATE TABLE IF NOT EXISTS followup_tool_learning_events (
    version INTEGER PRIMARY KEY,
    policy INTEGER NOT NULL,
    goal TEXT NOT NULL,
    failed TEXT NOT NULL,
    recovery TEXT NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN ('approve','pause','counterexample')),
    actor_id TEXT REFERENCES accounts(id),
    at TEXT NOT NULL,
    CHECK ((actor_id IS NULL) = (operation='counterexample'))
);
CREATE INDEX IF NOT EXISTS tool_learning_events_by_rule
    ON followup_tool_learning_events(policy,goal,failed,recovery,version);
CREATE TRIGGER IF NOT EXISTS frozen_followup_tool_learning_events_update
    BEFORE UPDATE ON followup_tool_learning_events BEGIN
        SELECT RAISE(ABORT, 'immutable record');
    END;
CREATE TRIGGER IF NOT EXISTS frozen_followup_tool_learning_events_delete
    BEFORE DELETE ON followup_tool_learning_events BEGIN
        SELECT RAISE(ABORT, 'immutable record');
    END;

CREATE TABLE IF NOT EXISTS followup_tool_restore_floor (
    id INTEGER PRIMARY KEY CHECK (id=1),
    through_version INTEGER NOT NULL
);
INSERT OR IGNORE INTO followup_tool_restore_floor VALUES (1,0);
