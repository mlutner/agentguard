-- Federal Health Claims Research — SQLite schema.
-- Idempotent: safe to re-apply. Rule of the house: no metric without provenance.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS agencies (
    agency_id   TEXT PRIMARY KEY,
    name_en     TEXT NOT NULL,
    acronym     TEXT,
    org_type    TEXT NOT NULL DEFAULT 'department',  -- department | separate_agency | small_agency_or_tribunal
    eap_provider TEXT,                               -- filled by roster agent
    eas_client  INTEGER,                             -- 1 = served by Health Canada EAS, 0 = other provider, NULL = unknown
    eas_evidence_doc INTEGER,                        -- documents.doc_id backing the eas_client call
    pses_code   TEXT,                                -- LEVEL1ID / dept code once matched in PSES data
    headcount   INTEGER,
    headcount_year TEXT,
    notes       TEXT,
    updated_at  TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS agency_aliases (
    alias      TEXT PRIMARY KEY,                     -- normalized (lowercase) name variant
    agency_id  TEXT NOT NULL REFERENCES agencies(agency_id)
);

CREATE TABLE IF NOT EXISTS sources (
    source_id  TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    publisher  TEXT,
    url        TEXT,
    source_type TEXT,                                -- open_data | report_pdf | web_page | statcan | news | atip
    per_agency INTEGER DEFAULT 0,                    -- 1 if the source breaks down by organization
    cadence    TEXT,
    license    TEXT,
    notes      TEXT
);

CREATE TABLE IF NOT EXISTS documents (
    doc_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id  TEXT REFERENCES sources(source_id),
    agency_id  TEXT REFERENCES agencies(agency_id),  -- NULL = service-wide document
    url        TEXT NOT NULL,
    title      TEXT,
    doc_type   TEXT,                                 -- dataset_resource | annual_report | drr | audit | atip_summary | news | web_page | other
    period     TEXT,                                 -- '2024', '2023-24', '2024H1', ...
    retrieved_at TEXT,
    sha256     TEXT,
    local_path TEXT,
    found_by   TEXT DEFAULT 'seed',                  -- seed | harvest | roster | scout
    relevance_note TEXT,
    extracted_at TEXT                                -- set once an extractor agent has processed it
);

-- SQLite UNIQUE treats NULLs as distinct, so NULL-agency rows need their own
-- partial indexes to stay idempotent.
CREATE UNIQUE INDEX IF NOT EXISTS uq_documents_agency
    ON documents(url, agency_id) WHERE agency_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_documents_service
    ON documents(url) WHERE agency_id IS NULL;

CREATE TABLE IF NOT EXISTS metrics (
    metric_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    agency_id  TEXT REFERENCES agencies(agency_id),  -- NULL = service-wide
    doc_id     INTEGER NOT NULL REFERENCES documents(doc_id),
    metric_key TEXT NOT NULL,
    period     TEXT NOT NULL,
    value      REAL NOT NULL,
    unit       TEXT NOT NULL,                        -- pct | count | cad | days | score
    numerator  REAL,
    denominator REAL,
    quote      TEXT,                                 -- exact supporting quote / cell provenance
    locator    TEXT,                                 -- page, section, or row locator inside the document
    method     TEXT NOT NULL DEFAULT 'harvest',      -- seed | harvest | agent_extract
    status     TEXT NOT NULL DEFAULT 'unverified',   -- seed_verified | unverified | confirmed | rejected
    verified_by TEXT,
    verified_at TEXT,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_metrics_agency
    ON metrics(agency_id, metric_key, period, doc_id) WHERE agency_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_metrics_service
    ON metrics(metric_key, period, doc_id) WHERE agency_id IS NULL;
CREATE INDEX IF NOT EXISTS idx_metrics_agency ON metrics(agency_id, metric_key, period);
CREATE INDEX IF NOT EXISTS idx_metrics_key ON metrics(metric_key, period);

CREATE TABLE IF NOT EXISTS metric_dictionary (
    metric_key TEXT PRIMARY KEY,
    label      TEXT NOT NULL,
    unit       TEXT NOT NULL,
    level      TEXT NOT NULL,                        -- agency | service_wide
    direction  TEXT,                                 -- higher_is_worse | higher_is_better | neutral
    preferred_source TEXT,
    definition TEXT
);

CREATE TABLE IF NOT EXISTS agent_runs (
    run_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    phase      TEXT NOT NULL,                        -- roster | scout | extract | verify | insight
    agency_id  TEXT,
    model      TEXT,
    started_at TEXT DEFAULT (datetime('now')),
    finished_at TEXT,
    turns      INTEGER DEFAULT 0,
    searches   INTEGER DEFAULT 0,
    fetches    INTEGER DEFAULT 0,
    input_tokens  INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    cost_usd   REAL DEFAULT 0,
    guard_outcome TEXT,                              -- completed | interrupt:<reason> | stop:<reason> | refusal | error:<...>
    notes      TEXT
);

CREATE TABLE IF NOT EXISTS insights (
    insight_id INTEGER PRIMARY KEY AUTOINCREMENT,
    title      TEXT NOT NULL,
    statement  TEXT NOT NULL,
    method     TEXT,
    support    TEXT,                                 -- JSON: metric keys/ids and statistics used
    confidence TEXT,                                 -- high | medium | low
    status     TEXT DEFAULT 'draft',                 -- draft | challenged | confirmed | retired
    skeptic_note TEXT,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS atip_requests (
    atip_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    institution TEXT NOT NULL,                       -- e.g. 'Health Canada', 'ESDC'
    agency_id  TEXT REFERENCES agencies(agency_id),  -- NULL = covers many agencies
    target     TEXT NOT NULL,
    template   TEXT,
    status     TEXT DEFAULT 'draft',                 -- draft | submitted | received | loaded
    reference_no TEXT,
    submitted_at TEXT,
    notes      TEXT
);

-- Tidy per-agency series (excludes rejected rows).
CREATE VIEW IF NOT EXISTS v_agency_panel AS
SELECT a.agency_id, a.name_en, a.acronym, a.eas_client,
       m.metric_key, m.period, m.value, m.unit, m.status, m.metric_id
FROM metrics m
JOIN agencies a ON a.agency_id = m.agency_id
WHERE m.status <> 'rejected';

-- Latest period per agency + metric.
CREATE VIEW IF NOT EXISTS v_latest_outcomes AS
SELECT agency_id, metric_key, period, value, unit, metric_id
FROM (
    SELECT m.*, ROW_NUMBER() OVER (
        PARTITION BY m.agency_id, m.metric_key ORDER BY m.period DESC
    ) AS rn
    FROM metrics m
    WHERE m.agency_id IS NOT NULL AND m.status <> 'rejected'
)
WHERE rn = 1;

-- National/service-wide claims picture with provenance.
CREATE VIEW IF NOT EXISTS v_service_wide AS
SELECT m.metric_key, m.period, m.value, m.unit, m.status, m.quote,
       s.name AS source_name, d.url
FROM metrics m
JOIN documents d ON d.doc_id = m.doc_id
LEFT JOIN sources s ON s.source_id = d.source_id
WHERE m.agency_id IS NULL AND m.status <> 'rejected';
