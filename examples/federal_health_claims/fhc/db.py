"""SQLite layer: schema, seed loading, provenance-enforcing writers."""

from __future__ import annotations

import csv
import re
import sqlite3
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from . import config

SEED_FOUND_BY = "seed"

# Extra name variants seen in TBS datasets / PSES files, beyond name+acronym.
EXTRA_ALIASES = {
    "national defence": "national_defence",
    "department of national defense": "national_defence",
    "environment canada": "environment_climate_change",
    "citizenship and immigration canada": "immigration_refugees_citizenship",
    "foreign affairs trade and development canada": "global_affairs",
    "aboriginal affairs and northern development canada": "crown_indigenous_relations",
    "indian affairs and northern development": "crown_indigenous_relations",
    "infrastructure canada": "housing_infrastructure_communities",
    "office of infrastructure of canada": "housing_infrastructure_communities",
    "public works and government services canada": "public_services_procurement",
    "human resources and skills development canada": "employment_social_development",
    "department of fisheries and oceans": "fisheries_oceans",
    "canada employment and immigration commission": "employment_social_development",
    "western economic diversification canada": "prairies_economic_development",
    "national energy board": "canada_energy_regulator",
    "canadian environmental assessment agency": "impact_assessment_agency",
    "status of women canada": "women_gender_equality",
    "royal canadian mounted police (civilian staff)": "royal_canadian_mounted_police",
    "communications security establishment canada": "communications_security_establishment",
    "elections canada": "elections_canada",
    "office of the chief electoral officer": "elections_canada",
    "statcan": "statistics_canada",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_path or config.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(config.SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.commit()


def normalize_name(name: str) -> str:
    """Fold accents/case/punctuation so dataset org names match the roster."""
    s = unicodedata.normalize("NFKD", name)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower().strip()
    s = re.sub(r"\(.*?\)", " ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    s = re.sub(r"\b(the|of|for|de|du|des|la|le)\b", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _read_csv(path: Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def seed_all(conn: sqlite3.Connection, data_dir: Path | None = None) -> dict:
    """Load agencies, aliases, sources, metric dictionary and verified
    service-wide anchor metrics. Idempotent (INSERT OR IGNORE / upsert)."""
    data_dir = data_dir or config.DATA_DIR
    counts = {}

    agencies = _read_csv(data_dir / "agencies_seed.csv")
    for row in agencies:
        conn.execute(
            """INSERT INTO agencies (agency_id, name_en, acronym, org_type, notes)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(agency_id) DO UPDATE SET
                 name_en = excluded.name_en, acronym = excluded.acronym,
                 org_type = excluded.org_type""",
            (row["agency_id"], row["name_en"], row["acronym"] or None,
             row["org_type"], row.get("notes") or None),
        )
        for alias in {normalize_name(row["name_en"]),
                      normalize_name(row["acronym"] or row["name_en"])}:
            if alias:
                conn.execute(
                    "INSERT OR IGNORE INTO agency_aliases (alias, agency_id) VALUES (?, ?)",
                    (alias, row["agency_id"]),
                )
    for alias, agency_id in EXTRA_ALIASES.items():
        conn.execute(
            "INSERT OR IGNORE INTO agency_aliases (alias, agency_id) VALUES (?, ?)",
            (normalize_name(alias), agency_id),
        )
    counts["agencies"] = len(agencies)

    sources = _read_csv(data_dir / "sources_seed.csv")
    for row in sources:
        conn.execute(
            """INSERT INTO sources (source_id, name, publisher, url, source_type,
                                    per_agency, cadence, license, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(source_id) DO UPDATE SET
                 name = excluded.name, url = excluded.url, notes = excluded.notes""",
            (row["source_id"], row["name"], row["publisher"], row["url"],
             row["source_type"], int(row["per_agency"] or 0),
             row.get("cadence") or None, row.get("license") or None,
             row.get("notes") or None),
        )
    counts["sources"] = len(sources)

    dictionary = _read_csv(data_dir / "metric_dictionary.csv")
    for row in dictionary:
        conn.execute(
            """INSERT OR REPLACE INTO metric_dictionary
               (metric_key, label, unit, level, direction, preferred_source, definition)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (row["metric_key"], row["label"], row["unit"], row["level"],
             row.get("direction") or None, row.get("preferred_source") or None,
             row.get("definition") or None),
        )
    counts["metric_dictionary"] = len(dictionary)

    anchors = _read_csv(data_dir / "service_wide_seed.csv")
    loaded = 0
    for row in anchors:
        src = conn.execute(
            "SELECT url, name FROM sources WHERE source_id = ?", (row["source_id"],)
        ).fetchone()
        if src is None:
            raise ValueError(f"service_wide_seed references unknown source {row['source_id']}")
        doc_id = upsert_document(
            conn, source_id=row["source_id"], agency_id=None, url=src["url"],
            title=src["name"], doc_type="web_page", period=row["period"],
            found_by=SEED_FOUND_BY,
        )
        loaded += insert_metric(
            conn, agency_id=None, doc_id=doc_id, metric_key=row["metric_key"],
            period=row["period"], value=float(row["value"]), unit=row["unit"],
            quote=row["quote"], method="seed", status=row["status"],
        )
    counts["service_wide_metrics"] = loaded
    conn.commit()
    return counts


def upsert_document(conn, *, source_id, agency_id, url, title=None, doc_type=None,
                    period=None, found_by="scout", relevance_note=None,
                    sha256=None, local_path=None) -> int:
    existing = conn.execute(
        "SELECT doc_id FROM documents WHERE url = ? AND agency_id IS ?",
        (url, agency_id),
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE documents SET retrieved_at = ?, "
            "title = COALESCE(?, title), sha256 = COALESCE(?, sha256), "
            "local_path = COALESCE(?, local_path) WHERE doc_id = ?",
            (now_iso(), title, sha256, local_path, existing["doc_id"]),
        )
        return existing["doc_id"]
    cur = conn.execute(
        """INSERT INTO documents (source_id, agency_id, url, title, doc_type, period,
                                  retrieved_at, sha256, local_path, found_by, relevance_note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (source_id, agency_id, url, title, doc_type, period, now_iso(),
         sha256, local_path, found_by, relevance_note),
    )
    return cur.lastrowid


def insert_metric(conn, *, agency_id, doc_id, metric_key, period, value, unit,
                  quote=None, locator=None, numerator=None, denominator=None,
                  method="harvest", status="unverified") -> int:
    """Provenance-enforcing metric writer. Returns 1 if inserted, 0 if duplicate."""
    if doc_id is None:
        raise ValueError("metrics require a doc_id (no number without provenance)")
    exists = conn.execute(
        "SELECT 1 FROM metrics WHERE agency_id IS ? AND metric_key = ? "
        "AND period = ? AND doc_id = ?",
        (agency_id, metric_key, period, doc_id),
    ).fetchone()
    if exists:
        return 0
    cur = conn.execute(
        """INSERT INTO metrics
           (agency_id, doc_id, metric_key, period, value, unit, numerator,
            denominator, quote, locator, method, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (agency_id, doc_id, metric_key, period, value, unit, numerator,
         denominator, quote, locator, method, status),
    )
    return cur.rowcount


def match_agency(conn, name: str) -> str | None:
    """Resolve a dataset/report organization name to a canonical agency_id."""
    norm = normalize_name(name)
    if not norm:
        return None
    row = conn.execute(
        "SELECT agency_id FROM agency_aliases WHERE alias = ?", (norm,)
    ).fetchone()
    if row:
        return row["agency_id"]
    # Fallback: containment either way against known aliases (longest first).
    candidates = conn.execute("SELECT alias, agency_id FROM agency_aliases").fetchall()
    best = None
    for cand in sorted(candidates, key=lambda r: -len(r["alias"])):
        alias = cand["alias"]
        if len(alias) >= 8 and (alias in norm or norm in alias):
            best = cand["agency_id"]
            break
    if best:
        conn.execute(
            "INSERT OR IGNORE INTO agency_aliases (alias, agency_id) VALUES (?, ?)",
            (norm, best),
        )
    return best


def record_run(conn, *, phase, agency_id, model) -> int:
    cur = conn.execute(
        "INSERT INTO agent_runs (phase, agency_id, model) VALUES (?, ?, ?)",
        (phase, agency_id, model),
    )
    conn.commit()
    return cur.lastrowid


def finish_run(conn, run_id: int, stats: dict) -> None:
    conn.execute(
        """UPDATE agent_runs SET finished_at = ?, turns = ?, searches = ?, fetches = ?,
           input_tokens = ?, output_tokens = ?, cost_usd = ?, guard_outcome = ?, notes = ?
           WHERE run_id = ?""",
        (now_iso(), stats.get("turns", 0), stats.get("searches", 0),
         stats.get("fetches", 0), stats.get("input_tokens", 0),
         stats.get("output_tokens", 0), round(stats.get("cost_usd", 0.0), 6),
         stats.get("outcome", "completed"), stats.get("notes"), run_id),
    )
    conn.commit()


def status_summary(conn) -> str:
    lines = []
    q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]
    lines.append(f"agencies: {q('SELECT COUNT(*) FROM agencies')}"
                 f" (EAS confirmed: {q('SELECT COUNT(*) FROM agencies WHERE eas_client = 1')},"
                 f" other provider: {q('SELECT COUNT(*) FROM agencies WHERE eas_client = 0')},"
                 f" unknown: {q('SELECT COUNT(*) FROM agencies WHERE eas_client IS NULL')})")
    lines.append(f"sources: {q('SELECT COUNT(*) FROM sources')}   "
                 f"documents: {q('SELECT COUNT(*) FROM documents')}")
    for status in ("seed_verified", "unverified", "confirmed", "rejected"):
        n = q("SELECT COUNT(*) FROM metrics WHERE status = ?", status)
        lines.append(f"metrics[{status}]: {n}")
    lines.append(f"per-agency metric rows: "
                 f"{q('SELECT COUNT(*) FROM metrics WHERE agency_id IS NOT NULL')}")
    row = conn.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(cost_usd),0) c, COALESCE(SUM(input_tokens),0) i,"
        " COALESCE(SUM(output_tokens),0) o FROM agent_runs"
    ).fetchone()
    lines.append(f"agent runs: {row['n']}  spend: ${row['c']:.2f}  "
                 f"tokens in/out: {row['i']}/{row['o']}")
    guard_rows = conn.execute(
        "SELECT guard_outcome, COUNT(*) n FROM agent_runs "
        "WHERE guard_outcome LIKE 'interrupt%' OR guard_outcome LIKE 'stop%' "
        "GROUP BY guard_outcome"
    ).fetchall()
    if guard_rows:
        lines.append("guard saves: " + ", ".join(f"{r['guard_outcome']}×{r['n']}" for r in guard_rows))
    n_insights = q("SELECT COUNT(*) FROM insights")
    n_confirmed = q("SELECT COUNT(*) FROM insights WHERE status = ?", "confirmed")
    lines.append(f"insights: {n_insights} (confirmed: {n_confirmed})")
    return "\n".join(lines)
