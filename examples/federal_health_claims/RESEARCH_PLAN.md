# Federal Health Claims Research Project

**Goal:** For the ~100 federal government organizations whose Employee Assistance Program is
delivered by Health Canada's Employee Assistance Services (EAS), assemble every obtainable
health and claims signal into one queryable database, and identify the *drivers* of health
claims — which workforce and organizational factors predict higher mental-health distress,
disability claims, sick leave, and EAP demand.

This project is also the flagship dogfooding example for **AgentGuard**: every LLM agent in
the pipeline runs inside `@guard` (cost cap, loop breaker, heartbeat, step cap).

---

## 1. The question, answered honestly first

> "Can we query all of the claims information for all federal government agencies currently
> supported by Health Canada?"

**No — not raw claims.** Individual and per-agency claim records are protected under the
*Privacy Act* and are held by plan administrators (Canada Life for PSHCP since July 2023,
Sun Life for the Disability Insurance Plan, Industrial Alliance for PSMIP LTD) and by
Treasury Board Secretariat / Health Canada. No public API exposes them.

**Yes — a rich aggregate picture is public**, and one dataset is per-agency for essentially
the whole universe:

| Signal | Granularity | Public? | Access path |
|---|---|---|---|
| Psychological health, stress, burnout, harassment, job satisfaction | **Per agency** (93 orgs) | ✅ | PSES open-data CSVs, every survey cycle (2024, 2022, 2020, …) |
| Workforce size, age bands, tenure, region | **Per agency** | ✅ | TBS "Population of the Federal Public Service" open datasets |
| PSHCP claims paid ($, services, benefit mix) | Service-wide | ✅ | PSHCP Administration Authority annual report PDFs |
| Long-term disability claim causes (mental health share) | Service-wide | ✅ partial | DI Plan / PSMIP annual report summaries, board reports, press analysis |
| Paid sick-leave days | Per agency (dated) / service-wide | ✅ partial | PBO fiscal analyses, TBS leave reports |
| EAP utilization per agency (HC EAS clients) | Per agency | ❌ | **ATIP request** to Health Canada (aggregate stats are routinely releasable) |
| Workers' compensation (GECA) claims per department | Per agency | ❌ | **ATIP request** to ESDC's Federal Workers' Compensation Service |
| Which EAP provider each organization uses | Per agency | ✅ | canada.ca "Find your organization's EAP provider" |

So the honest project design is: **harvest the public aggregate layer completely, use the
per-agency PSES panel as the outcome backbone, and run a parallel ATIP track for the two
per-agency claims series that are not published.** Anything an agent "finds" beyond that is
treated as unverified until a verifier agent re-confirms it against the source.

### Verified anchor facts (retrieved 2026-08-18, re-verified on first pipeline run)

- PSES 2024: **93 departments and agencies**, 186,635 respondents (50.5% response rate).
  **59%** described their workplace as psychologically healthy (down from **68%** in 2022);
  **24%** report high or very high work-related stress; job satisfaction 77% (81% in 2022).
- PSHCP (Jan–Jun 2024 alone, during the Canada Life transition): **15.7M services paid,
  >$1,008M** in claims.
- Disability Insurance Plan (Sun Life): ~255,000 covered; mental-health conditions are
  **more than half of new LTD claims** (up from ~24% in the 1990s); the plan needed a
  $313M top-up in 2019.
- Health Canada EAS: serves **90+ federal organizations**, 265,000+ employees, plus RCMP,
  ~75,000 CAF members and ~300,000 veterans through related programs.
- PBO sick-leave analysis: ~11.5 paid sick days/employee/yr; departmental averages ranged
  7.7 to 13+ days — evidence that per-agency variation is large and measurable.

---

## 2. Architecture: guarded multi-agent pipeline

**Principle: agents only where judgment is needed.** Bulk open-data ingestion is
deterministic code (cheap, reproducible); LLM agents do discovery, PDF extraction,
verification, and insight generation — each one wrapped in AgentGuard.

```
                    ┌──────────────────────────────────────────────┐
                    │  orchestrator.py (CLI, asyncio fan-out)      │
                    └──────────────────────────────────────────────┘
   deterministic                         guarded LLM agents (@guard)
┌────────────────┐   ┌──────────┐  ┌──────────┐  ┌───────────┐  ┌──────────┐
│ harvest        │   │ roster   │  │ scout    │  │ extractor │  │ verifier │
│ PSES CSVs      │   │ which    │  │ per-org  │  │ PDF/page  │  │ re-fetch │
│ population     │   │ orgs use │  │ documents│  │ → metric  │  │ confirm/ │
│ CKAN API       │   │ HC EAS?  │  │ w/ data  │  │ rows      │  │ reject   │
└───────┬────────┘   └────┬─────┘  └────┬─────┘  └─────┬─────┘  └────┬─────┘
        │                 │             │              │             │
        ▼                 ▼             ▼              ▼             ▼
   ┌─────────────────────────────────────────────────────────────────────┐
   │  SQLite: agencies · sources · documents · metrics (with quotes,     │
   │  provenance, status) · agent_runs (spend) · insights · atip_requests│
   └───────────────────────────────┬─────────────────────────────────────┘
                                   ▼
                    ┌──────────────────────────────┐     ┌──────────┐
                    │ analysis.py (deterministic   │ ──▶ │ insight  │
                    │ panel, correlations, OLS)    │     │ + skeptic│
                    └──────────────────────────────┘     └──────────┘
```

### Agent roles

| Agent | Fan-out | Tools | What it returns (JSON schema enforced) |
|---|---|---|---|
| **Roster** | 1 × per agency | web search + fetch | EAP provider, `eas_client` true/false/unknown, evidence URL + quote |
| **Scout** | 1 × per agency | web search + fetch | ≤6 candidate documents (DRR well-being sections, audits, ATIP summaries, union/news) with expected metrics |
| **Extractor** | 1 × per document | web fetch | metric rows: key, period, value, unit, exact quote, locator |
| **Verifier** | 1 × per metric batch | web fetch | confirmed / corrected / rejected, with reason — *defaults to reject when unsure* |
| **Insight** | 1 + 1 skeptic | none (works from computed stats) | driver hypotheses citing metric IDs; skeptic tries to refute each |

### Why the guard matters here

A 100-agency × multi-phase fan-out is exactly the workload that silently burns money:
one agency page that 404s can send a scout into a search-rephrase loop; a mega-PDF can
stall an extractor. Every agent run is wrapped:

```python
@guard(max_cost=0.75, max_steps=12, stall_timeout=180.0)
async def scout_agency(agency): ...
```

- **LoopBreaker** kills repeated identical turns (same searches re-issued).
- **CostRegulator** is the token-estimate backstop; the runtime *also* enforces a precise
  USD budget from `response.usage` and records exact spend per run in `agent_runs`.
- **Heartbeat** kills stalled fetches.
- Guard verdicts are persisted (`agent_runs.guard_outcome`), so "how often did the guard
  save us" is itself a queryable result of the research project.

### Cost envelope (defaults: `claude-opus-5`, effort tuned per role)

| Phase | Runs | Budget/run | Phase cap |
|---|---|---|---|
| roster | ~100 | $0.50 | ~$50 |
| scout | ~100 | $0.75 | ~$75 |
| extract | ~200 docs | $0.60 | ~$120 |
| verify | ~400 metrics (batched) | $0.40 | ~$60 |
| insight + skeptic | ~10 | $1.50 | ~$15 |

Order-of-magnitude ~$300 for a full pass at Opus 5 quality; set `FHC_MODEL` to a smaller
model for cheap rehearsal sweeps, and `--limit 5` to pilot any phase. Deterministic
harvesting of the entire PSES panel costs $0.

---

## 3. Database design

SQLite (single file, zero infra; the schema ports to Postgres unchanged if the project
grows). Non-negotiable rule: **no number without provenance** — every `metrics` row keys to
a `documents` row (URL, retrieval date) and carries the exact supporting quote and a
`status` lifecycle: `seed_verified` / `unverified` → `confirmed` | `rejected`.

Core tables: `agencies` (the ~100-org universe + EAS flag + headcount), `sources`
(catalog of 20+ verified data sources), `documents`, `metrics` (long/tidy: agency × key ×
period × value; `agency_id NULL` = service-wide), `agent_runs` (per-run tokens, cost, guard
outcome), `insights` (with skeptic verdicts), `atip_requests`, `agency_aliases` (entity
resolution: dataset org names ↔ canonical IDs).

Views: `v_agency_panel` (tidy per-agency series), `v_latest_outcomes` (latest period per
agency+metric), `v_service_wide` (national claims picture with quotes).

---

## 4. Finding the drivers

Two levels, because the data has two levels.

**Level 1 — what drives the claims mix (service-wide).** From PSHCP/DI/PSMIP annual
reports: benefit-category shares and growth (drugs vs paramedical vs mental-health
practitioners), the mental-health share of new LTD claims over time, plan-design shocks
(July 2023 modernization raised the mental-health practitioner maximum; expect a visible
paramedical mix shift in the 2023–2024 reports). This answers *what kind of claims* are
growing and *when the bends happen*.

**Level 2 — what predicts distress across agencies (the panel).** Outcomes: PSES
psychological-health %, high-stress %, emotional exhaustion, harassment, and (via ATIP)
EAP utilization and GECA claim rates. Candidate drivers, all per-agency: headcount and
growth, age/tenure mix, regional distribution, operational vs policy mandate (enforcement,
inspection, call-centre, corrections vs central agencies), harassment rates, PSES workload
items, org shocks (restructuring, Phoenix-pay exposure legacy, return-to-office).

Methods, in order of increasing ambition (all in `analysis.py`, deterministic):
1. **League tables & movers** — rank agencies per outcome; biggest 2022→2024 deltas.
2. **Correlation screen** — Pearson + Spearman across agencies, flagged for multiplicity.
3. **Small OLS** — outcome ~ size + operational flag + age mix; R² and coefficients.
4. **Archetype clustering** — group agencies (enforcement/operational, science/regulatory,
   policy/central, service-delivery) and compare outcome distributions.
5. **Insight agent + skeptic** — the LLM writes claims *only* from the computed statistics,
   each citing metric IDs; a skeptic agent attacks confounding, denominators, response
   bias; only surviving insights are marked `confirmed`.

Validity threats we manage explicitly: ecological fallacy (agency-level ≠ individual
inference), survey non-response bias, small-agency noise (suppress n<3 outcomes),
denominator drift (headcount changes), the 1990s→2020s DI comparison spanning definitional
changes.

---

## 5. ATIP track (the only way to per-agency claims)

The two per-agency claims series that matter most are routinely releasable in aggregate:

1. **Health Canada** — "Annual EAP utilization statistics by client organization for
   FY2019-20 through FY2024-25: cases opened, utilization rate, top presenting issues,
   in aggregate form." (Health Canada EAS reports these to client departments.)
2. **ESDC (Federal Workers' Compensation Service)** — "Annual count of GECA claims by
   federal department/agency, by injury type, FY2019-20 through FY2024-25."

The pipeline stores request templates and status in `atip_requests`, and the scout agents
search open.canada.ca's completed-ATIP summaries first — someone may have already asked.
Statutory response time is 30 days (extensions common), so file these in week 1.

---

## 6. Guardrails & ethics

- **Aggregate only.** Agents are instructed never to record individual-level health
  information; anything resembling PII is dropped at extraction and again at verification.
- **Public sources only.** No auth walls, no paywalls, respect robots.txt; open-data reuse
  under the Open Government Licence – Canada; report content quoted minimally with URLs.
- **Provenance or it didn't happen.** Metrics without a quote+URL are rejected at review.
- **Budget discipline.** AgentGuard cap per run, precise usage accounting per run, phase
  caps in config, and a `status` command that shows cumulative spend.
- **Verification bias to reject.** The verifier's prompt instructs: uncertain → reject.
  We prefer coverage gaps to confident fabrications.

---

## 7. Phased runbook

| Phase | Command | Network | LLM | Output |
|---|---|---|---|---|
| 0 | `init` | – | – | schema + 100-agency roster + 23 sources + verified service-wide anchors |
| 1 | `harvest --what pses --year 2024` (and 2022) | ✅ | – | per-agency outcome metrics for ~93 orgs |
| 1 | `harvest --what population` | ✅ | – | headcounts per agency |
| 2 | `roster` | ✅ | ✅ | `eas_client` flag per agency (the "~100 supported by Health Canada" list, evidenced) |
| 3 | `scout [--limit N]` | ✅ | ✅ | candidate documents per agency |
| 4 | `extract` | ✅ | ✅ | unverified metric rows with quotes |
| 5 | `verify` | ✅ | ✅ | confirmed/rejected metrics |
| 6 | `analyze` | – | – | panel stats, correlations, OLS, movers |
| 7 | `insight` | – | ✅ | driver insights + skeptic verdicts |
| 8 | `report` | – | – | `reports/findings.md` with citations |

Every phase is idempotent and resumable; re-runs skip completed work (upserts keyed on
natural keys). `status` prints coverage and spend at any time.
