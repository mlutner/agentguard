"""Central configuration: paths, models, per-role guard budgets."""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_DIR / "data"
RAW_DIR = DATA_DIR / "raw"
REPORTS_DIR = PROJECT_DIR / "reports"
DB_PATH = Path(os.environ.get("FHC_DB", DATA_DIR / "fhc.db"))
SCHEMA_PATH = PROJECT_DIR / "schema.sql"

# Default per the current model lineup; override with FHC_MODEL for cheap
# rehearsal sweeps (e.g. claude-haiku-4-5). Never hardcode date-suffixed IDs.
MODEL = os.environ.get("FHC_MODEL", "claude-opus-5")

# Server-side refusal fallbacks (Claude API beta). On models that support it,
# a safety decline is retried on a fallback model inside the same call.
# Set FHC_FALLBACKS=off to disable.
FALLBACKS_ENABLED = os.environ.get("FHC_FALLBACKS", "on") == "on"
FALLBACKS_BETA = "server-side-fallback-2026-07-01"

# USD per 1M tokens (input, output). Used for exact per-run accounting from
# response.usage; AgentGuard's CostRegulator remains the independent backstop.
PRICES_PER_MTOK = {
    "claude-fable-5": (10.00, 50.00),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-sonnet-5": (3.00, 15.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00),
}
CACHE_READ_MULT = 0.10      # cache-read tokens bill ~0.1x input
CACHE_WRITE_MULT = 1.25     # cache-write tokens bill ~1.25x input

# Per-role budgets. max_cost/max_steps/stall_timeout feed @guard directly;
# max_cost is also enforced precisely in the runtime from usage accounting.
ROLE_CFG = {
    "roster": dict(max_cost=0.50, max_steps=10, stall_timeout=180.0,
                   max_turns=3, effort="medium", max_searches=5, max_fetches=5),
    "scout": dict(max_cost=0.75, max_steps=12, stall_timeout=240.0,
                  max_turns=4, effort="medium", max_searches=8, max_fetches=6),
    "extract": dict(max_cost=0.60, max_steps=10, stall_timeout=300.0,
                    max_turns=3, effort="medium", max_searches=2, max_fetches=4),
    "verify": dict(max_cost=0.40, max_steps=8, stall_timeout=240.0,
                   max_turns=3, effort="high", max_searches=2, max_fetches=3),
    "insight": dict(max_cost=1.50, max_steps=6, stall_timeout=300.0,
                    max_turns=2, effort="xhigh", max_searches=0, max_fetches=0),
}

DEFAULT_CONCURRENCY = int(os.environ.get("FHC_CONCURRENCY", "4"))

# CKAN dataset ids on open.canada.ca (verified 2026-08-18).
CKAN_API = "https://open.canada.ca/data/api/3/action"
DATASETS = {
    "pses_2024": "7f625e97-9d02-4c12-a756-1ddebb50e69f",
    "population_by_dept": "a68c6586-8ab0-4e76-b54e-cbdbd6183c2a",
    "population_by_dept_age": "d712930d-66f4-4377-a2bf-5d55d09c1186",
}


def price_for(model: str) -> tuple[float, float]:
    for key, prices in PRICES_PER_MTOK.items():
        if model.startswith(key):
            return prices
    return PRICES_PER_MTOK["claude-opus-5"]


def estimate_cost_usd(model: str, usage) -> float:
    """Exact-ish spend from a Messages API usage object (or dict)."""
    get = usage.get if isinstance(usage, dict) else lambda k, d=0: getattr(usage, k, d) or 0
    in_price, out_price = price_for(model)
    input_toks = get("input_tokens", 0) or 0
    output_toks = get("output_tokens", 0) or 0
    cache_read = get("cache_read_input_tokens", 0) or 0
    cache_write = get("cache_creation_input_tokens", 0) or 0
    return (
        input_toks * in_price
        + output_toks * out_price
        + cache_read * in_price * CACHE_READ_MULT
        + cache_write * in_price * CACHE_WRITE_MULT
    ) / 1_000_000
