CREATE TABLE IF NOT EXISTS followup_guide_observation_seed (
    id INTEGER PRIMARY KEY CHECK (id=1),
    secret BLOB NOT NULL CHECK (length(secret)=32)
);
INSERT OR IGNORE INTO followup_guide_observation_seed VALUES (1,randomblob(32));

CREATE TABLE IF NOT EXISTS followup_guide_observations (
    expression TEXT NOT NULL,
    sample TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    PRIMARY KEY (expression,sample)
);
CREATE INDEX IF NOT EXISTS guide_observations_by_date ON followup_guide_observations(expression,last_seen);

CREATE TABLE IF NOT EXISTS followup_guide_improvements (
    version INTEGER PRIMARY KEY,
    attempt TEXT NOT NULL UNIQUE,
    expression TEXT NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN ('publish','rollback')),
    manifest TEXT NOT NULL,
    actor_id TEXT NOT NULL REFERENCES accounts(id),
    author TEXT NOT NULL,
    at TEXT NOT NULL,
    fingerprint TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS guide_improvements_by_expression ON followup_guide_improvements(expression,version);

CREATE TABLE IF NOT EXISTS followup_guide_restore_floor (
    id INTEGER PRIMARY KEY CHECK(id=1),
    through_version INTEGER NOT NULL
);
INSERT OR IGNORE INTO followup_guide_restore_floor VALUES (1,0);
