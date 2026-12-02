CREATE TABLE IF NOT EXISTS orthopedic_rounds (
    id TEXT PRIMARY KEY,
    visit_id TEXT NOT NULL REFERENCES visits(id),
    sequence INTEGER NOT NULL,
    UNIQUE(visit_id,sequence)
);

CREATE TABLE IF NOT EXISTS orthopedic_round_events (
    round_id TEXT NOT NULL REFERENCES orthopedic_rounds(id),
    version INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    actor_id TEXT NOT NULL REFERENCES accounts(id),
    request_id TEXT NOT NULL UNIQUE,
    request_hash TEXT NOT NULL,
    at TEXT NOT NULL,
    operation TEXT NOT NULL CHECK(operation IN ('start','save','submit','sign')),
    payload TEXT NOT NULL CHECK(json_valid(payload)),
    PRIMARY KEY(round_id,version)
);

CREATE TABLE IF NOT EXISTS orthopedic_handoff_codes (
    id TEXT PRIMARY KEY,
    visit_id TEXT NOT NULL REFERENCES visits(id),
    revision INTEGER NOT NULL,
    actor_id TEXT NOT NULL REFERENCES accounts(id),
    code_hash TEXT NOT NULL UNIQUE,
    ancestors TEXT NOT NULL CHECK(json_valid(ancestors)),
    expires TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orthopedic_chart_links (
    id TEXT PRIMARY KEY,
    source_visit TEXT NOT NULL REFERENCES visits(id),
    source_revision INTEGER NOT NULL,
    target_visit TEXT NOT NULL REFERENCES visits(id),
    source_round TEXT NOT NULL REFERENCES orthopedic_rounds(id),
    source_version INTEGER NOT NULL,
    mode TEXT NOT NULL CHECK(mode IN ('hospital','paper','replacement')),
    identity_proof TEXT NOT NULL,
    ancestors TEXT NOT NULL CHECK(json_valid(ancestors)),
    code_id TEXT UNIQUE REFERENCES orthopedic_handoff_codes(id),
    actor_id TEXT NOT NULL REFERENCES accounts(id),
    request_hash TEXT NOT NULL,
    at TEXT NOT NULL,
    CHECK(source_visit<>target_visit),
    FOREIGN KEY(source_round,source_version) REFERENCES orthopedic_round_events(round_id,version)
);

CREATE INDEX IF NOT EXISTS orthopedic_chart_links_source ON orthopedic_chart_links(source_visit);
CREATE INDEX IF NOT EXISTS orthopedic_chart_links_target ON orthopedic_chart_links(target_visit);

CREATE TABLE IF NOT EXISTS orthopedic_chart_unlinks (
    id TEXT PRIMARY KEY,
    link_id TEXT NOT NULL UNIQUE REFERENCES orthopedic_chart_links(id),
    actor_id TEXT NOT NULL REFERENCES accounts(id),
    request_hash TEXT NOT NULL,
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orthopedic_prompt_shape_counts (
    manifest TEXT NOT NULL,
    prompt_enabled INTEGER NOT NULL CHECK(prompt_enabled IN (0,1)),
    shape INTEGER NOT NULL CHECK(shape BETWEEN 0 AND 7),
    saves INTEGER NOT NULL CHECK(saves>0),
    PRIMARY KEY(manifest,prompt_enabled,shape)
);

CREATE TABLE IF NOT EXISTS orthopedic_prompt_decisions (
    version INTEGER PRIMARY KEY CHECK(version > 0),
    operation TEXT NOT NULL CHECK(operation IN ('pause','resume')),
    attempt TEXT NOT NULL UNIQUE,
    basis TEXT NOT NULL,
    manifest TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    actor_id TEXT NOT NULL REFERENCES accounts(id),
    author TEXT NOT NULL,
    at TEXT NOT NULL
);
