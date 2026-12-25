# SPDX-License-Identifier: FSL-1.1-MIT
"""SQL table schemas for Mnemostroma."""

SCHEMA_SESSIONS = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id              TEXT PRIMARY KEY,
    project_id              TEXT DEFAULT NULL,
    created_at              INTEGER,
    updated_at              INTEGER,
    importance              TEXT,
    age_signal              TEXT,
    tags                    TEXT,    -- JSON array
    brief                   TEXT,    -- max 50 symbols
    why_log                 TEXT,
    intent                  TEXT,
    conflict                INTEGER DEFAULT 0,
    content_full            TEXT,    -- optional full log
    session_type            TEXT,    -- context / content / research
    use_count               INTEGER DEFAULT 0,
    deep_use_count          INTEGER DEFAULT 0,
    last_use_ts             INTEGER,
    implicit_score          REAL    DEFAULT 0.5,
    resolution              REAL    DEFAULT 1.0,
    intensity               REAL    DEFAULT 0.0,

    -- v1.3/v1.4 columns
    urgency                 TEXT    DEFAULT 'none',
    deadline_ts             INTEGER,
    urgency_active          INTEGER DEFAULT 0,
    urgency_expired         INTEGER DEFAULT 0,
    bare_entity             INTEGER DEFAULT 0,
    event_role              TEXT,
    embedding_model_version TEXT    DEFAULT 'multilingual-e5-small',
    embedding               BLOB    -- float16 768d binary
);
"""

SCHEMA_ANCHORS = """
CREATE TABLE IF NOT EXISTS anchors (
    anchor_id        TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL,
    anchor_type      TEXT NOT NULL,
    brief            TEXT NOT NULL,
    key_facts        TEXT NOT NULL DEFAULT '[]',
    flags            TEXT NOT NULL DEFAULT '{}',
    decay_level      INTEGER NOT NULL DEFAULT 0,
    access_count     INTEGER NOT NULL DEFAULT 0,
    last_accessed_at INTEGER NOT NULL DEFAULT 0,
    t_rel            TEXT    NOT NULL DEFAULT '{"after":[],"before":[],"caused_by":[],"during":[]}',
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL,
    embedding        BLOB    -- float16 normalized, for Guardian/Surfacing semantic match
);
"""

SCHEMA_PRECISION = """
CREATE TABLE IF NOT EXISTS precision_log (
    precision_id  TEXT PRIMARY KEY,
    session_id    TEXT REFERENCES sessions(session_id),
    type          TEXT,   -- link/concept/quote/formula/data
    value         TEXT,   -- verbatim content
    context_tag   TEXT,
    importance    TEXT,
    created_at    INTEGER
);
"""

SCHEMA_CONTENT_BLOCKS = """
CREATE TABLE IF NOT EXISTS content_blocks (
    content_id   TEXT PRIMARY KEY,
    session_id   TEXT REFERENCES sessions(session_id),
    content_type TEXT,   -- function/class/chapter/scene/config
    parent_id    TEXT,
    project_id   TEXT,
    status       TEXT    -- active/completed/archived
);
"""

SCHEMA_CONTENT_VERSIONS = """
CREATE TABLE IF NOT EXISTS content_versions (
    content_id      TEXT REFERENCES content_blocks(content_id),
    version         INTEGER,
    content_hash    TEXT,
    content_raw     BLOB,     -- lz4 compressed
    content_diff    TEXT,
    content_tags    TEXT,     -- JSON array
    tags_verified   INTEGER DEFAULT 0,
    why_changed     TEXT,
    status          TEXT,     -- draft/active/rejected/archived
    rejected_reason TEXT,
    embedding       BLOB,     -- float16 768d binary
    embedding_model_version TEXT DEFAULT 'multilingual-e5-small',
    created_at      INTEGER,
    PRIMARY KEY (content_id, version)
);
"""

SCHEMA_MODEL_REGISTRY = """
CREATE TABLE IF NOT EXISTS embedding_model_registry (
    model_key        TEXT PRIMARY KEY,   -- e.g. 'multilingual-e5-small'
    model_name       TEXT,               -- human-readable
    dim              INTEGER,            -- 768
    quantization     TEXT,               -- 'int8'
    registered_at    INTEGER,            -- unix timestamp
    is_current       INTEGER DEFAULT 0   -- 1 = current active model
);
"""

INDICES = [
    "CREATE INDEX IF NOT EXISTS idx_sessions_date ON sessions(created_at);",
    "CREATE INDEX IF NOT EXISTS idx_sessions_importance ON sessions(importance);",
    "CREATE INDEX IF NOT EXISTS idx_sessions_age ON sessions(age_signal);",
    "CREATE INDEX IF NOT EXISTS idx_sessions_type ON sessions(session_type);",
    "CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project_id);",
    "CREATE INDEX IF NOT EXISTS idx_sessions_urgency ON sessions(urgency_active, deadline_ts) WHERE urgency_active = 1;",
    "CREATE INDEX IF NOT EXISTS idx_sessions_principle ON sessions(importance) WHERE importance = 'principle';",
    "CREATE INDEX IF NOT EXISTS idx_anchors_type ON anchors(anchor_type);",
    "CREATE INDEX IF NOT EXISTS idx_anchors_decay ON anchors(decay_level);",
    "CREATE INDEX IF NOT EXISTS idx_anchors_accessed ON anchors(last_accessed_at);",
    "CREATE INDEX IF NOT EXISTS idx_anchors_session ON anchors(session_id);",
    "CREATE INDEX IF NOT EXISTS idx_precision_session ON precision_log(session_id);",
    "CREATE INDEX IF NOT EXISTS idx_cv_status ON content_versions(status);",
    "CREATE INDEX IF NOT EXISTS idx_cv_session ON content_versions(content_id);",
    "CREATE INDEX IF NOT EXISTS idx_anchors_flags_outcome ON anchors(json_extract(flags, '$.outcome'));",
]

SCHEMA_EXPERIENCE = """
CREATE TABLE IF NOT EXISTS experience_metrics (
    tag                   TEXT PRIMARY KEY,
    session_count         INTEGER NOT NULL DEFAULT 0,
    score_sum             REAL    NOT NULL DEFAULT 0.0,
    conflict_count        INTEGER NOT NULL DEFAULT 0,
    last_updated          INTEGER NOT NULL,
    emotion_positive      INTEGER NOT NULL DEFAULT 0,
    emotion_negative      INTEGER NOT NULL DEFAULT 0,
    emotion_intensity_sum REAL    NOT NULL DEFAULT 0.0
);
"""

INDICES_EXPERIENCE = [
    "CREATE INDEX IF NOT EXISTS idx_exp_score ON experience_metrics(score_sum);",
    "CREATE INDEX IF NOT EXISTS idx_exp_count ON experience_metrics(session_count);",
    "CREATE INDEX IF NOT EXISTS idx_expvec_tag_charge ON experience_vectors(tag, charge);",
]

SCHEMA_SESSION_STEPS = """
CREATE TABLE IF NOT EXISTS session_steps (
    session_id   TEXT,
    msg_index    INTEGER,
    ts           INTEGER,
    importance   TEXT,
    tags         TEXT,
    outcome      TEXT,
    processed    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (session_id, msg_index)
);
"""

SCHEMA_EXPERIENCE_VECTORS = """
CREATE TABLE IF NOT EXISTS experience_vectors (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    tag     TEXT    NOT NULL,
    charge  TEXT    NOT NULL,
    vec     BLOB    NOT NULL,
    dim     INTEGER NOT NULL,
    w0      REAL    NOT NULL DEFAULT 1.0,
    ts      INTEGER NOT NULL
);
"""

# Vectors of the chunks a session's text was split into (E-2, D2). `sessions.embedding`
# holds one vector per session — the summary — and N chunk vectors cannot fit in one
# column. Search already tolerates several labels per session (`memory/search.py:55`),
# so what was missing was only the storage and the label allocator.
SCHEMA_SESSION_CHUNK_VECTORS = """
CREATE TABLE IF NOT EXISTS session_chunk_vectors (
    session_id    TEXT    NOT NULL,
    chunk_index   INTEGER NOT NULL,
    vec           BLOB    NOT NULL,
    dim           INTEGER NOT NULL,
    model_version TEXT,
    ts            INTEGER NOT NULL,
    PRIMARY KEY (session_id, chunk_index)
);
"""

# What the last idle period left about a session; one row per session.
SCHEMA_SESSION_SUMMARIES = """
CREATE TABLE IF NOT EXISTS session_summaries (
    session_id    TEXT    PRIMARY KEY,
    created_at    INTEGER NOT NULL,
    summary       TEXT    NOT NULL,
    coverage      REAL    NOT NULL,
    anchor_count  INTEGER NOT NULL
);
"""

INDICES_CHUNK_VECTORS = [
    "CREATE INDEX IF NOT EXISTS idx_chunkvec_sid ON session_chunk_vectors(session_id);",
]

ALL_SCHEMAS = [
    SCHEMA_SESSIONS,
    SCHEMA_ANCHORS,
    SCHEMA_PRECISION,
    SCHEMA_CONTENT_BLOCKS,
    SCHEMA_CONTENT_VERSIONS,
    SCHEMA_MODEL_REGISTRY,
    SCHEMA_EXPERIENCE,
    SCHEMA_SESSION_STEPS,
    SCHEMA_EXPERIENCE_VECTORS,
    SCHEMA_SESSION_CHUNK_VECTORS,
    SCHEMA_SESSION_SUMMARIES,
]

# Created after the migrations: an old table may still lack an indexed column.
ALL_INDICES = INDICES + INDICES_EXPERIENCE + INDICES_CHUNK_VECTORS

# Word search over sessions. Triggers keep it in step with every write to `sessions`;
# rows are matched by session_id because VACUUM may renumber implicit rowids.
_WORDS_INSERT = """INSERT INTO session_words(session_id, body)
    VALUES (new.session_id, coalesce(new.brief, '') || ' ' || coalesce(new.content_full, ''));"""
_WORDS_DELETE = "DELETE FROM session_words WHERE session_id = old.session_id;"

SESSION_WORDS = [
    "CREATE VIRTUAL TABLE IF NOT EXISTS session_words USING fts5("
    "session_id UNINDEXED, body, tokenize='unicode61 remove_diacritics 2')",
    f"CREATE TRIGGER IF NOT EXISTS session_words_ai AFTER INSERT ON sessions BEGIN {_WORDS_INSERT} END",
    f"CREATE TRIGGER IF NOT EXISTS session_words_ad AFTER DELETE ON sessions BEGIN {_WORDS_DELETE} END",
    f"""CREATE TRIGGER IF NOT EXISTS session_words_au AFTER UPDATE OF brief, content_full ON sessions
        WHEN new.brief IS NOT old.brief OR new.content_full IS NOT old.content_full
        BEGIN {_WORDS_DELETE} {_WORDS_INSERT} END""",
    "DELETE FROM session_words WHERE session_id NOT IN (SELECT session_id FROM sessions)",
    """INSERT INTO session_words(session_id, body)
        SELECT session_id, coalesce(brief, '') || ' ' || coalesce(content_full, '') FROM sessions
        WHERE session_id NOT IN (SELECT session_id FROM session_words)""",
]
SESSION_WORDS_TRIGGERS = ("session_words_ai", "session_words_ad", "session_words_au")
