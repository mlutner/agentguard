"""Agent phases: roster, scout, extract, verify, insight — asyncio fan-outs of
guarded research tasks. Deterministic ingestion lives in harvest.py; these
phases only do work that needs judgment.
"""

from __future__ import annotations

import asyncio
import json

from . import config, db, prompts, runtime
from .db import finish_run, insert_metric, record_run, upsert_document


def _print(msg: str) -> None:
    print(msg, flush=True)


async def _fan_out(conn, *, phase: str, items: list, make_user, handle_result,
                   system: str, schema: dict, concurrency: int, dry_run: bool) -> dict:
    """Run one guarded agent per item with bounded concurrency."""
    if dry_run:
        for item in items[:3]:
            _print(f"--- dry-run [{phase}] {item.get('agency_id') or item}")
            _print(make_user(item)[:600])
        return {"items": len(items), "dry_run": True}

    from anthropic import AsyncAnthropic

    client = AsyncAnthropic()
    sem = asyncio.Semaphore(concurrency)
    summary = {"items": len(items), "completed": 0, "guard_stopped": 0,
               "errors": 0, "cost_usd": 0.0}

    async def one(item):
        async with sem:
            run_id = record_run(conn, phase=phase,
                                agency_id=item.get("agency_id"), model=config.MODEL)
            stats = await runtime.run_guarded(
                client, role=phase if phase in config.ROLE_CFG else "scout",
                system=system, user=make_user(item), schema=schema,
            )
            if item.get("_run_note"):
                stats["notes"] = (stats.get("notes") or "") + item["_run_note"]
            finish_run(conn, run_id, stats)
            summary["cost_usd"] += stats.get("cost_usd", 0.0)
            outcome = stats["outcome"]
            if outcome == "completed" and stats.get("result") is not None:
                try:
                    handle_result(item, stats["result"])
                    conn.commit()
                    summary["completed"] += 1
                except Exception as exc:
                    conn.rollback()
                    summary["errors"] += 1
                    _print(f"  [{phase}] {item.get('agency_id')}: result handling failed: {exc}")
            elif outcome.startswith(("interrupt", "stop")):
                summary["guard_stopped"] += 1
            else:
                summary["errors"] += 1
            _print(f"  [{phase}] {item.get('agency_id') or item.get('doc_id')}: "
                   f"{outcome} (${stats.get('cost_usd', 0):.3f}, "
                   f"{stats.get('searches', 0)}s/{stats.get('fetches', 0)}f)")

    await asyncio.gather(*(one(i) for i in items))
    _print(f"[{phase}] done: {summary['completed']}/{summary['items']} completed, "
           f"{summary['guard_stopped']} guard-stopped, {summary['errors']} errors, "
           f"${summary['cost_usd']:.2f}")
    return summary


# ---------------------------------------------------------------- roster ----

async def phase_roster(conn, *, limit=None, concurrency=None, dry_run=False):
    rows = conn.execute(
        "SELECT agency_id, name_en, acronym FROM agencies WHERE eas_client IS NULL "
        "ORDER BY agency_id" + (f" LIMIT {int(limit)}" if limit else "")
    ).fetchall()
    items = [dict(r) for r in rows]

    def make_user(item):
        return (f"Organization: {item['name_en']}"
                f"{' (' + item['acronym'] + ')' if item['acronym'] else ''}, "
                f"a federal Government of Canada organization.\n"
                f"Which EAP provider serves it — is it a Health Canada EAS client?")

    def handle(item, result):
        eas = result.get("eas_client")
        confident = result.get("confidence") in ("high", "medium")
        doc_id = None
        if result.get("evidence_url"):
            doc_id = upsert_document(
                conn, source_id=None, agency_id=item["agency_id"],
                url=result["evidence_url"], title="EAP provider evidence",
                doc_type="web_page", found_by="roster",
                relevance_note=(result.get("quote") or "")[:500],
            )
        conn.execute(
            """UPDATE agencies SET eap_provider = ?,
                 eas_client = CASE WHEN ? THEN ? ELSE eas_client END,
                 eas_evidence_doc = COALESCE(?, eas_evidence_doc),
                 updated_at = datetime('now')
               WHERE agency_id = ?""",
            (result.get("eap_provider"),
             1 if (confident and eas is not None) else 0,
             None if eas is None else int(bool(eas)),
             doc_id, item["agency_id"]),
        )

    return await _fan_out(conn, phase="roster", items=items, make_user=make_user,
                          handle_result=handle, system=prompts.ROSTER_SYSTEM,
                          schema=prompts.ROSTER_SCHEMA,
                          concurrency=concurrency or config.DEFAULT_CONCURRENCY,
                          dry_run=dry_run)


# ----------------------------------------------------------------- scout ----

async def phase_scout(conn, *, limit=None, concurrency=None, only_eas=False,
                      agency=None, dry_run=False):
    where = ["1=1"]
    params: list = []
    if agency:
        where.append("agency_id = ?")
        params.append(agency)
    if only_eas:
        where.append("eas_client = 1")
    where.append("agency_id NOT IN (SELECT agency_id FROM agent_runs "
                 "WHERE phase = 'scout' AND guard_outcome = 'completed' "
                 "AND agency_id IS NOT NULL)")
    rows = conn.execute(
        f"SELECT agency_id, name_en, acronym FROM agencies WHERE {' AND '.join(where)} "
        f"ORDER BY agency_id" + (f" LIMIT {int(limit)}" if limit else ""), params
    ).fetchall()
    items = [dict(r) for r in rows]

    def make_user(item):
        return (f"Organization: {item['name_en']}"
                f"{' (' + item['acronym'] + ')' if item['acronym'] else ''}.\n"
                f"Find public documents with per-organization workforce health / claims / "
                f"leave / well-being statistics for this organization.")

    def handle(item, result):
        for doc in (result.get("documents") or [])[:6]:
            if not doc.get("url"):
                continue
            upsert_document(
                conn, source_id=None, agency_id=item["agency_id"], url=doc["url"],
                title=doc.get("title"), doc_type=doc.get("doc_type") or "other",
                period=doc.get("period"), found_by="scout",
                relevance_note=json.dumps({
                    "expected_metrics": doc.get("expected_metrics", []),
                    "why": doc.get("why", ""),
                })[:600],
            )

    return await _fan_out(conn, phase="scout", items=items, make_user=make_user,
                          handle_result=handle, system=prompts.SCOUT_SYSTEM,
                          schema=prompts.SCOUT_SCHEMA,
                          concurrency=concurrency or config.DEFAULT_CONCURRENCY,
                          dry_run=dry_run)


# --------------------------------------------------------------- extract ----

async def phase_extract(conn, *, limit=None, concurrency=None, dry_run=False):
    rows = conn.execute(
        """SELECT d.doc_id, d.url, d.title, d.relevance_note, d.agency_id, a.name_en
           FROM documents d JOIN agencies a ON a.agency_id = d.agency_id
           WHERE d.found_by = 'scout' AND d.extracted_at IS NULL
           ORDER BY d.doc_id""" + (f" LIMIT {int(limit)}" if limit else "")
    ).fetchall()
    items = [dict(r) | {"_run_note": f" doc:{r['doc_id']}"} for r in rows]

    def make_user(item):
        return (f"Organization: {item['name_en']}\n"
                f"Document: {item['title'] or item['url']}\nURL: {item['url']}\n"
                f"Scout notes: {item.get('relevance_note') or 'n/a'}\n"
                f"Fetch the document and extract every relevant aggregate statistic.")

    def handle(item, result):
        inserted = 0
        if not result.get("no_data"):
            for m in (result.get("metrics") or [])[:20]:
                inserted += insert_metric(
                    conn,
                    agency_id=item["agency_id"] if m.get("agency_scope") == "agency" else None,
                    doc_id=item["doc_id"], metric_key=m["metric_key"][:64],
                    period=str(m["period"])[:32], value=float(m["value"]),
                    unit=m["unit"], quote=(m.get("quote") or "")[:800],
                    locator=(m.get("locator") or "")[:200],
                    method="agent_extract", status="unverified",
                )
        conn.execute("UPDATE documents SET extracted_at = datetime('now') WHERE doc_id = ?",
                     (item["doc_id"],))

    return await _fan_out(conn, phase="extract", items=items, make_user=make_user,
                          handle_result=handle, system=prompts.EXTRACT_SYSTEM,
                          schema=prompts.EXTRACT_SCHEMA,
                          concurrency=concurrency or config.DEFAULT_CONCURRENCY,
                          dry_run=dry_run)


# ---------------------------------------------------------------- verify ----

async def phase_verify(conn, *, limit=None, concurrency=None, dry_run=False,
                       batch_size=8):
    rows = conn.execute(
        """SELECT m.metric_id, m.metric_key, m.period, m.value, m.unit, m.quote,
                  m.doc_id, d.url, COALESCE(a.name_en, 'service-wide') AS org
           FROM metrics m JOIN documents d ON d.doc_id = m.doc_id
           LEFT JOIN agencies a ON a.agency_id = m.agency_id
           WHERE m.status = 'unverified' AND m.method = 'agent_extract'
           ORDER BY m.doc_id, m.metric_id""" + (f" LIMIT {int(limit)}" if limit else "")
    ).fetchall()

    # Batch by document so one fetch verifies several rows.
    batches: dict[int, list] = {}
    for r in rows:
        batches.setdefault(r["doc_id"], []).append(dict(r))
    items = []
    for doc_id, ms in batches.items():
        for i in range(0, len(ms), batch_size):
            items.append({"doc_id": doc_id, "url": ms[0]["url"], "org": ms[0]["org"],
                          "metrics": ms[i:i + batch_size],
                          "_run_note": f" doc:{doc_id}"})

    def make_user(item):
        lines = [f"Source URL: {item['url']}", f"Organization: {item['org']}",
                 "Metrics to verify:"]
        for m in item["metrics"]:
            lines.append(json.dumps({k: m[k] for k in
                                     ("metric_id", "metric_key", "period", "value",
                                      "unit", "quote")}))
        return "\n".join(lines)

    def handle(item, result):
        known = {m["metric_id"] for m in item["metrics"]}
        for v in result.get("verdicts", []):
            mid = v.get("metric_id")
            if mid not in known:
                continue
            verdict = v.get("verdict")
            if verdict == "confirmed":
                conn.execute(
                    "UPDATE metrics SET status='confirmed', verified_by=?, "
                    "verified_at=datetime('now') WHERE metric_id=?",
                    (f"verify:{config.MODEL}", mid))
            elif verdict == "corrected" and v.get("corrected_value") is not None:
                conn.execute(
                    """UPDATE metrics SET status='confirmed', value=?,
                       unit=COALESCE(?, unit), period=COALESCE(?, period),
                       verified_by=?, verified_at=datetime('now') WHERE metric_id=?""",
                    (float(v["corrected_value"]), v.get("corrected_unit"),
                     v.get("corrected_period"), f"verify-corrected:{config.MODEL}", mid))
            else:
                conn.execute(
                    "UPDATE metrics SET status='rejected', verified_by=?, "
                    "verified_at=datetime('now') WHERE metric_id=?",
                    (f"verify:{config.MODEL} — {(v.get('reason') or '')[:200]}", mid))

    return await _fan_out(conn, phase="verify", items=items, make_user=make_user,
                          handle_result=handle, system=prompts.VERIFY_SYSTEM,
                          schema=prompts.VERIFY_SCHEMA,
                          concurrency=concurrency or config.DEFAULT_CONCURRENCY,
                          dry_run=dry_run)


# --------------------------------------------------------------- insight ----

async def phase_insight(conn, *, dry_run=False):
    from . import analysis

    stats_text = analysis.stats_for_insight(conn)
    if dry_run:
        _print(stats_text[:2000])
        return {"items": 1, "dry_run": True}

    from anthropic import AsyncAnthropic

    client = AsyncAnthropic()

    run_id = record_run(conn, phase="insight", agency_id=None, model=config.MODEL)
    stats = await runtime.run_guarded(
        client, role="insight", system=prompts.INSIGHT_SYSTEM,
        user=stats_text, schema=prompts.INSIGHT_SCHEMA)
    finish_run(conn, run_id, stats)
    if stats["outcome"] != "completed" or not stats.get("result"):
        _print(f"[insight] {stats['outcome']}")
        return {"items": 1, "completed": 0}

    kept = 0
    for ins in stats["result"].get("insights", [])[:8]:
        sk_run = record_run(conn, phase="insight", agency_id=None, model=config.MODEL)
        sk = await runtime.run_guarded(
            client, role="insight", system=prompts.SKEPTIC_SYSTEM,
            user=json.dumps(ins) + "\n\nUnderlying statistics:\n" + stats_text,
            schema=prompts.SKEPTIC_SCHEMA)
        finish_run(conn, sk_run, sk)
        verdict = (sk.get("result") or {}).get("verdict", "challenged")
        objection = (sk.get("result") or {}).get("objection", "skeptic run failed")
        conn.execute(
            """INSERT INTO insights (title, statement, method, support, confidence,
                                     status, skeptic_note)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (ins["title"], ins["statement"], ins.get("method"),
             json.dumps(ins.get("support_metric_keys", [])), ins.get("confidence"),
             "confirmed" if verdict == "upheld" else "challenged", objection[:600]))
        kept += 1
    conn.commit()
    _print(f"[insight] stored {kept} insights (skeptic-reviewed)")
    return {"items": 1, "completed": kept}
