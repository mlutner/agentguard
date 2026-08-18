"""CLI entry point.

    python -m fhc.orchestrator init
    python -m fhc.orchestrator harvest --what pses
    python -m fhc.orchestrator roster --limit 5
    python -m fhc.orchestrator scout --limit 5
    python -m fhc.orchestrator extract
    python -m fhc.orchestrator verify
    python -m fhc.orchestrator analyze
    python -m fhc.orchestrator insight
    python -m fhc.orchestrator report
    python -m fhc.orchestrator status

Run from examples/federal_health_claims/. Agent phases need ANTHROPIC_API_KEY
(or an `ant auth login` profile) and network access; init/analyze/report/status
work fully offline.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from . import agents, analysis, config, db, harvest


def cmd_init(args, conn):
    db.init_db(conn)
    counts = db.seed_all(conn)
    print("initialized:", json.dumps(counts))
    print(f"db: {config.DB_PATH}")


def cmd_harvest(args, conn):
    if args.what in ("pses", "all"):
        print("harvesting PSES open data (CKAN)...")
        harvest.harvest_pses(conn, dataset_id=args.dataset_id)
    if args.what in ("population", "all"):
        print("harvesting population by department...")
        harvest.harvest_population(conn)


def cmd_roster(args, conn):
    asyncio.run(agents.phase_roster(conn, limit=args.limit,
                                    concurrency=args.concurrency,
                                    dry_run=args.dry_run))


def cmd_scout(args, conn):
    asyncio.run(agents.phase_scout(conn, limit=args.limit,
                                   concurrency=args.concurrency,
                                   only_eas=args.only_eas, agency=args.agency,
                                   dry_run=args.dry_run))


def cmd_extract(args, conn):
    asyncio.run(agents.phase_extract(conn, limit=args.limit,
                                     concurrency=args.concurrency,
                                     dry_run=args.dry_run))


def cmd_verify(args, conn):
    asyncio.run(agents.phase_verify(conn, limit=args.limit,
                                    concurrency=args.concurrency,
                                    dry_run=args.dry_run))


def cmd_analyze(args, conn):
    stats = analysis.compute_all(conn)
    print(json.dumps(stats, indent=2, default=str)[:6000])


def cmd_insight(args, conn):
    asyncio.run(agents.phase_insight(conn, dry_run=args.dry_run))


def cmd_report(args, conn):
    path = analysis.render_report(conn)
    print(f"report written: {path}")


def cmd_status(args, conn):
    print(db.status_summary(conn))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="fhc", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=None, help="SQLite path (default data/fhc.db)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init")
    p = sub.add_parser("harvest")
    p.add_argument("--what", choices=["pses", "population", "all"], default="all")
    p.add_argument("--dataset-id", default=None,
                   help="override CKAN dataset id (e.g. an earlier PSES cycle)")
    for name in ("roster", "scout", "extract", "verify"):
        p = sub.add_parser(name)
        p.add_argument("--limit", type=int, default=None)
        p.add_argument("--concurrency", type=int, default=None)
        p.add_argument("--dry-run", action="store_true")
        if name == "scout":
            p.add_argument("--only-eas", action="store_true",
                           help="scout only confirmed Health Canada EAS clients")
            p.add_argument("--agency", default=None)
    p = sub.add_parser("insight")
    p.add_argument("--dry-run", action="store_true")
    sub.add_parser("analyze")
    sub.add_parser("report")
    sub.add_parser("status")

    args = parser.parse_args(argv)
    conn = db.connect(args.db)
    try:
        if args.cmd != "init":
            db.init_db(conn)  # make sure schema exists / is current
        handler = globals()[f"cmd_{args.cmd}"]
        handler(args, conn)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
