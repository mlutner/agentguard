# Federal Health Claims — Guarded Multi-Agent Research Pipeline

A working research project that answers: **for the ~100 federal organizations whose EAP is
delivered by Health Canada's Employee Assistance Services, what does the public health/claims
data say, and what drives the claims?** — built as the flagship dogfooding example for
AgentGuard: every LLM agent in the fan-out runs inside `@guard`.

Read [`RESEARCH_PLAN.md`](RESEARCH_PLAN.md) first — it explains what claims data actually
exists (raw claims are Privacy Act-protected; the public aggregate layer is rich), the
source catalog, the driver-analysis methodology, and the ATIP track for the two per-agency
claims series that aren't published.

## Quickstart

```bash
cd examples/federal_health_claims
pip install -r requirements.txt

# 0. Offline: create the DB, load the 100-agency roster, 23 verified sources,
#    metric dictionary and service-wide anchor stats
python -m fhc.orchestrator init
python -m fhc.orchestrator status

# 1. Deterministic harvest (network, no LLM): per-agency PSES outcomes + headcounts
python -m fhc.orchestrator harvest --what all

# 2-5. Guarded agent phases (needs ANTHROPIC_API_KEY or `ant auth login`)
python -m fhc.orchestrator roster --limit 5        # pilot on 5 agencies first
python -m fhc.orchestrator roster                  # then the full universe
python -m fhc.orchestrator scout --only-eas
python -m fhc.orchestrator extract
python -m fhc.orchestrator verify

# 6-8. Analysis, skeptic-reviewed insights, report
python -m fhc.orchestrator analyze
python -m fhc.orchestrator insight
python -m fhc.orchestrator report                  # -> reports/findings.md
```

Every phase is idempotent — re-run it and completed work is skipped. `--dry-run` prints the
prompts a phase would send without calling the API. `--limit N` pilots any fan-out.

## Configuration

| Env var | Default | Purpose |
|---|---|---|
| `FHC_MODEL` | `claude-opus-5` | Model for all agents (e.g. `claude-haiku-4-5` for cheap rehearsals) |
| `FHC_DB` | `data/fhc.db` | SQLite path |
| `FHC_CONCURRENCY` | `4` | Parallel agents per phase |
| `FHC_FALLBACKS` | `on` | Server-side refusal fallbacks (`fallbacks="default"`) on eligible models |

Per-role guard budgets (cost/steps/turns/tool uses) live in `fhc/config.py::ROLE_CFG`.

## How the guard is wired

Each research task is an async generator of step events — one event per API turn, carrying
the turn's server-tool calls as `args` and its text — consumed through `@guard`:

- **LoopBreaker** kills a task that re-issues identical turns (same searches again).
- **CostRegulator** is the independent token-estimate backstop; the runtime *also* enforces
  a precise USD cap computed from `response.usage` at current prices, and persists exact
  spend per run in `agent_runs` (`status` shows totals and guard saves).
- **Heartbeat** kills stalled runs; `max_steps` bounds runaway continuations.

## Dogfooding notes (SDK feedback from building this)

1. **`same_tool_limit` isn't configurable.** LoopBreaker flags 5 same-tool steps in a window
   of 8. With server-side tools, one API turn legitimately bundles several `web_search`
   calls, so we emit steps at *turn* granularity to avoid false kills. Exposing
   `same_tool_limit` in `guard(**kwargs)` would let pipelines guard at native tool
   granularity.
2. **CostRegulator's pricing table predates current Claude models** (`claude-opus-5`,
   `claude-haiku-4-5` fall back to `openai/gpt-4o` prices), and it estimates from step text
   rather than accepting authoritative per-step costs. A `step["cost_usd"]` passthrough
   would make the cap exact for API-metered agents; we compensate with a precise budget
   layer in `fhc/runtime.py`.
3. **Estimation double-counts window text** — `CostRegulator.validate()` re-encodes the
   whole sliding window as "input" on every step, so long windows inflate the estimate.
   Conservative for a backstop, but worth documenting.

## Tests

```bash
pytest examples/federal_health_claims/tests -q
```

All tests run offline: schema/seed integrity, entity resolution (dataset org names →
canonical agencies), the PSES and population CSV parsers against fixtures, the pure-Python
correlation/OLS analysis, report rendering, and two guard-wiring tests proving this
pipeline's step shape actually trips LoopBreaker and CostRegulator.

## Data ethics

Aggregate statistics only — never individual-level health information; public sources only;
every stored number carries its exact quote, URL and retrieval date; uncertain extractions
are rejected by the verifier by design. See RESEARCH_PLAN.md §6.
