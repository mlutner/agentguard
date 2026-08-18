"""Deterministic bulk ingestion — no LLM involved.

The Public Service Employee Survey (PSES) open datasets are the per-agency
outcome backbone (~93 orgs per cycle), and the TBS population datasets supply
headcount denominators. Both live on open.canada.ca (CKAN), so resources are
enumerated through the CKAN API rather than hardcoding file URLs.

Column layouts shift between survey cycles; parsers auto-detect the columns
they need, refuse to guess when they can't, and report what they skipped.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import urllib.parse
import urllib.request
from pathlib import Path

from . import config, db

USER_AGENT = "agentguard-fhc-example/0.1 (research pipeline; respects OGL-Canada)"

# TITLE_E regex -> (metric_key, which column carries the value)
PSES_QUESTION_MAP = [
    (re.compile(r"psychologically healthy", re.I), "pses_psych_healthy_pct", "POSITIVE"),
    (re.compile(r"work-related stress", re.I), "pses_high_stress_pct", "NEGATIVE"),
    (re.compile(r"emotionally drained", re.I), "pses_emotional_exhaustion_pct", "NEGATIVE"),
    (re.compile(r"victim of harassment", re.I), "pses_harassment_pct", "ANSWER1"),
    (re.compile(r"(i like my job|satisfied with my job)", re.I), "pses_job_satisfaction_pct", "POSITIVE"),
    (re.compile(r"supervisor .*(mental health|well-being)", re.I), "pses_mh_supervisor_support_pct", "POSITIVE"),
]

SUPPRESSED = {"999", "9999", ""}


def http_get(url: str, timeout: int = 120) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def ckan_resources(dataset_id: str) -> list[dict]:
    """List a dataset's resources via the open.canada.ca CKAN API."""
    url = f"{config.CKAN_API}/package_show?id={urllib.parse.quote(dataset_id)}"
    payload = json.loads(http_get(url, timeout=60))
    if not payload.get("success"):
        raise RuntimeError(f"CKAN package_show failed for {dataset_id}")
    out = []
    for res in payload["result"].get("resources", []):
        out.append({
            "name": res.get("name") or res.get("description") or res.get("id"),
            "url": res.get("url"),
            "format": (res.get("format") or "").upper(),
        })
    return out


def download(url: str, dest_dir: Path | None = None) -> Path:
    dest_dir = dest_dir or config.RAW_DIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    fname = urllib.parse.unquote(url.rsplit("/", 1)[-1]) or "download.bin"
    dest = dest_dir / fname
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    data = http_get(url)
    dest.write_bytes(data)
    return dest


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _val(row: dict, key: str):
    raw = (row.get(key) or "").strip()
    if raw in SUPPRESSED:
        return None
    try:
        v = float(raw)
    except ValueError:
        return None
    return v if 0 <= v <= 100 else None


def _overall_row(row: dict) -> bool:
    """Keep only organization-overall rows (no demographic/unit breakdowns)."""
    for col in ("LEVEL2ID", "LEVEL3ID", "LEVEL4ID", "LEVEL5ID"):
        if col in row and (row.get(col) or "").strip() not in ("", "0"):
            return False
    for col in ("BYCOND", "DEMCODE"):
        if col in row and (row.get(col) or "").strip() not in ("", "0"):
            return False
    return True


def load_pses_csv(conn, path: Path, *, source_id: str, resource_url: str,
                  default_year: str | None = None) -> dict:
    """Ingest one PSES results CSV into `metrics` (mapped questions only)."""
    stats = {"rows": 0, "kept": 0, "inserted": 0, "unmatched_orgs": set(),
             "suppressed_or_blank": 0}
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames:
            raise ValueError(f"{path.name}: no header row")
        upper = {name.upper().strip(): name for name in reader.fieldnames}

        def col(row, key):
            src = upper.get(key)
            return (row.get(src) or "").strip() if src else ""

        needed = [k for k in ("TITLE_E", "DESCRIP_E") if k not in upper]
        if needed:
            raise ValueError(
                f"{path.name}: missing expected column(s) {needed}; "
                f"headers were {reader.fieldnames[:20]} — pass the 'with labels' "
                f"subset file or extend the parser.")

        doc_id = db.upsert_document(
            conn, source_id=source_id, agency_id=None, url=resource_url,
            title=path.name, doc_type="dataset_resource", found_by="harvest",
            sha256=sha256_of(path), local_path=str(path))

        for row in reader:
            stats["rows"] += 1
            norm_row = {k: col(row, k) for k in
                        ("LEVEL1ID", "LEVEL2ID", "LEVEL3ID", "LEVEL4ID", "LEVEL5ID",
                         "BYCOND", "DEMCODE")}
            if not _overall_row(norm_row):
                continue
            title = col(row, "TITLE_E")
            mapping = next(((mk, field) for rx, mk, field in PSES_QUESTION_MAP
                            if rx.search(title)), None)
            if mapping is None:
                continue
            metric_key, field = mapping
            value = _val({field: col(row, field)}, field)
            if value is None:
                stats["suppressed_or_blank"] += 1
                continue
            year = col(row, "SURVEYR") or default_year or "unknown"
            org_name = col(row, "DESCRIP_E")
            level1 = norm_row.get("LEVEL1ID", "")

            if level1 in ("", "0") and re.search(r"public service", org_name, re.I):
                agency_id = None  # service-wide row
            else:
                agency_id = db.match_agency(conn, org_name)
                if agency_id is None:
                    stats["unmatched_orgs"].add(org_name)
                    continue
                if level1:
                    conn.execute(
                        "UPDATE agencies SET pses_code = COALESCE(pses_code, ?) "
                        "WHERE agency_id = ?", (level1, agency_id))

            stats["kept"] += 1
            stats["inserted"] += db.insert_metric(
                conn, agency_id=agency_id, doc_id=doc_id, metric_key=metric_key,
                period=str(year), value=value, unit="pct",
                quote=f"{field} share for PSES item: {title!r}",
                locator=f"row {stats['rows']}", method="harvest", status="confirmed")
    conn.commit()
    stats["unmatched_orgs"] = sorted(stats["unmatched_orgs"])[:25]
    return stats


def harvest_pses(conn, *, dataset_id: str | None = None, source_id: str = "pses_2024_open_data",
                 resource_filter: str = "label") -> list[dict]:
    """Enumerate the PSES dataset's CSV resources, download, and ingest."""
    dataset_id = dataset_id or config.DATASETS["pses_2024"]
    resources = [r for r in ckan_resources(dataset_id)
                 if r["format"] == "CSV" and r["url"]]
    preferred = [r for r in resources if resource_filter.lower() in r["name"].lower()]
    chosen = preferred or resources
    if not chosen:
        raise RuntimeError("no CSV resources found — inspect the dataset page")
    results = []
    for res in chosen:
        path = download(res["url"])
        stats = load_pses_csv(conn, path, source_id=source_id, resource_url=res["url"])
        stats["resource"] = res["name"]
        print(f"  {res['name']}: {stats['inserted']} metrics inserted "
              f"({len(stats['unmatched_orgs'])} unmatched orgs)", flush=True)
        results.append(stats)
    return results


def load_population_csv(conn, path: Path, *, source_id: str,
                        resource_url: str) -> dict:
    """Ingest a TBS population-by-department CSV (wide or long layout)."""
    stats = {"rows": 0, "inserted": 0, "unmatched_orgs": set()}
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as fh:
        reader = csv.DictReader(fh)
        headers = reader.fieldnames or []
        name_col = next((h for h in headers
                         if re.search(r"depart|minist|organi", h, re.I)), None)
        if name_col is None:
            raise ValueError(f"{path.name}: no department-name column in {headers[:10]}")
        year_cols = [h for h in headers if re.match(r"^\D*(19|20)\d{2}", h.strip())]
        long_year_col = next((h for h in headers
                              if re.search(r"year|exercice", h, re.I)), None)
        long_value_col = next((h for h in headers
                               if re.search(r"count|population|employees|nombre", h, re.I)
                               and h != name_col), None)

        doc_id = db.upsert_document(
            conn, source_id=source_id, agency_id=None, url=resource_url,
            title=path.name, doc_type="dataset_resource", found_by="harvest",
            sha256=sha256_of(path), local_path=str(path))

        def put(agency_id: str, year: str, raw):
            try:
                value = float(str(raw).replace(",", "").strip())
            except (ValueError, AttributeError):
                return
            stats["inserted"] += db.insert_metric(
                conn, agency_id=agency_id, doc_id=doc_id, metric_key="headcount",
                period=year, value=value, unit="count",
                quote=f"{name_col} population, {year}", method="harvest",
                status="confirmed")
            conn.execute(
                """UPDATE agencies SET headcount = ?, headcount_year = ?
                   WHERE agency_id = ? AND (headcount_year IS NULL OR headcount_year <= ?)""",
                (int(value), year, agency_id, year))

        for row in reader:
            stats["rows"] += 1
            org = (row.get(name_col) or "").strip()
            if not org:
                continue
            agency_id = db.match_agency(conn, org)
            if agency_id is None:
                stats["unmatched_orgs"].add(org)
                continue
            if year_cols:
                for yc in year_cols:
                    year = re.search(r"(19|20)\d{2}", yc).group(0)
                    put(agency_id, year, row.get(yc))
            elif long_year_col and long_value_col:
                m = re.search(r"(19|20)\d{2}", str(row.get(long_year_col) or ""))
                if m:
                    put(agency_id, m.group(0), row.get(long_value_col))
    conn.commit()
    stats["unmatched_orgs"] = sorted(stats["unmatched_orgs"])[:25]
    return stats


def harvest_population(conn, *, dataset_id: str | None = None,
                       source_id: str = "population_by_dept") -> list[dict]:
    dataset_id = dataset_id or config.DATASETS["population_by_dept"]
    resources = [r for r in ckan_resources(dataset_id)
                 if r["format"] == "CSV" and r["url"]]
    if not resources:
        raise RuntimeError("no CSV resources found — dataset may be XML-only; "
                           "inspect the dataset page and pass another dataset id")
    results = []
    for res in resources:
        path = download(res["url"])
        stats = load_population_csv(conn, path, source_id=source_id,
                                    resource_url=res["url"])
        stats["resource"] = res["name"]
        print(f"  {res['name']}: {stats['inserted']} headcount rows "
              f"({len(stats['unmatched_orgs'])} unmatched orgs)", flush=True)
        results.append(stats)
    return results
