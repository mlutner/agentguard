"""Offline tests for the federal health claims pipeline (no network, no API)."""

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

from fhc import analysis, config, db, harvest, prompts, runtime

FIXTURES = Path(__file__).parent / "fixtures"

def _tokenizer_available() -> bool:
    """agentguard's CostRegulator needs tiktoken AND its encoding data, which
    tiktoken downloads on first use (blocked in offline/sandboxed environments)."""
    if importlib.util.find_spec("tiktoken") is None:
        return False
    try:
        import tiktoken
        tiktoken.get_encoding("cl100k_base")
        return True
    except Exception:
        return False


HAS_TIKTOKEN = _tokenizer_available()


@pytest.fixture()
def conn(tmp_path):
    c = db.connect(tmp_path / "test.db")
    db.init_db(c)
    yield c
    c.close()


@pytest.fixture()
def seeded(conn):
    db.seed_all(conn)
    return conn


# ------------------------------------------------------------ schema/seeds --

def test_seeds_load(seeded):
    assert seeded.execute("SELECT COUNT(*) FROM agencies").fetchone()[0] == 100
    assert seeded.execute("SELECT COUNT(*) FROM sources").fetchone()[0] >= 20
    assert seeded.execute("SELECT COUNT(*) FROM metric_dictionary").fetchone()[0] >= 20
    n_anchors = seeded.execute(
        "SELECT COUNT(*) FROM metrics WHERE agency_id IS NULL").fetchone()[0]
    assert n_anchors >= 18
    # every anchor has provenance
    orphan = seeded.execute(
        "SELECT COUNT(*) FROM metrics m LEFT JOIN documents d ON d.doc_id = m.doc_id "
        "WHERE d.doc_id IS NULL").fetchone()[0]
    assert orphan == 0
    # views work
    rows = seeded.execute("SELECT * FROM v_service_wide").fetchall()
    assert any(r["metric_key"] == "pses_psych_healthy_pct" and r["value"] == 59
               for r in rows)


def test_seed_idempotent(seeded):
    before = seeded.execute("SELECT COUNT(*) FROM metrics").fetchone()[0]
    db.seed_all(seeded)
    after = seeded.execute("SELECT COUNT(*) FROM metrics").fetchone()[0]
    assert before == after == 19


def test_status_summary(seeded):
    text = db.status_summary(seeded)
    assert "agencies: 100" in text
    assert "metrics[seed_verified]: 18" in text


def test_metric_requires_provenance(seeded):
    with pytest.raises(ValueError):
        db.insert_metric(seeded, agency_id="health_canada", doc_id=None,
                         metric_key="x", period="2024", value=1, unit="pct")


# ------------------------------------------------------- entity resolution --

@pytest.mark.parametrize("name,expected", [
    ("Health Canada", "health_canada"),
    ("  HEALTH CANADA ", "health_canada"),
    ("Department of National Defence", "national_defence"),
    ("Environment Canada", "environment_climate_change"),
    ("Fisheries and Oceans Canada (including Canadian Coast Guard)", "fisheries_oceans"),
    ("Canada Border Services Agency", "canada_border_services_agency"),
    ("Acme Corporation", None),
])
def test_match_agency(seeded, name, expected):
    assert db.match_agency(seeded, name) == expected


# ------------------------------------------------------------ pses harvest --

def test_pses_loader(seeded):
    stats = harvest.load_pses_csv(
        seeded, FIXTURES / "pses_sample.csv",
        source_id="pses_2024_open_data",
        resource_url="https://example.test/pses_sample.csv")
    # service-wide psych-healthy row
    sw = seeded.execute(
        "SELECT value FROM metrics WHERE agency_id IS NULL AND method = 'harvest' "
        "AND metric_key = 'pses_psych_healthy_pct' AND period = '2024'").fetchone()
    assert sw["value"] == 59
    # per-agency values
    hc = seeded.execute(
        "SELECT value FROM metrics WHERE agency_id = 'health_canada' "
        "AND metric_key = 'pses_psych_healthy_pct'").fetchone()
    assert hc["value"] == 63
    stress = seeded.execute(
        "SELECT value FROM metrics WHERE agency_id = 'health_canada' "
        "AND metric_key = 'pses_high_stress_pct'").fetchone()
    assert stress["value"] == 25  # NEGATIVE share of the stress item
    har = seeded.execute(
        "SELECT value FROM metrics WHERE agency_id = 'canada_border_services_agency' "
        "AND metric_key = 'pses_harassment_pct'").fetchone()
    assert har["value"] == 14  # ANSWER1 (Yes)
    # branch-level and demographic rows filtered out
    n_cbsa_psych = seeded.execute(
        "SELECT COUNT(*) FROM metrics WHERE agency_id = 'canada_border_services_agency' "
        "AND metric_key = 'pses_psych_healthy_pct'").fetchone()[0]
    assert n_cbsa_psych == 1
    # suppressed 9999 dropped; unknown org recorded; unmapped question ignored
    assert stats["suppressed_or_blank"] == 1
    assert "Some Unknown Board" in stats["unmatched_orgs"]
    assert stats["inserted"] == 5
    # pses_code captured from LEVEL1ID
    code = seeded.execute(
        "SELECT pses_code FROM agencies WHERE agency_id = 'health_canada'").fetchone()
    assert code["pses_code"] == "14"


def test_population_loader(seeded):
    stats = harvest.load_population_csv(
        seeded, FIXTURES / "population_sample.csv",
        source_id="population_by_dept",
        resource_url="https://example.test/population_sample.csv")
    assert stats["inserted"] == 6  # 3 matched orgs x 2 years
    hc = seeded.execute(
        "SELECT headcount, headcount_year FROM agencies "
        "WHERE agency_id = 'health_canada'").fetchone()
    assert hc["headcount"] == 9800 and hc["headcount_year"] == "2024"
    ec = seeded.execute(
        "SELECT headcount FROM agencies WHERE agency_id = 'environment_climate_change'"
    ).fetchone()
    assert ec["headcount"] == 7300  # via 'Environment Canada' alias
    assert "Some Unknown Entity" in stats["unmatched_orgs"]


# ---------------------------------------------------------------- analysis --

def _synthetic_panel(conn, n=10):
    doc_id = db.upsert_document(conn, source_id="pses_2024_open_data", agency_id=None,
                                url="https://example.test/synth", title="synth",
                                doc_type="dataset_resource", found_by="harvest")
    ids = [r["agency_id"] for r in
           conn.execute("SELECT agency_id FROM agencies LIMIT ?", (n,)).fetchall()]
    for i, aid in enumerate(ids):
        healthy = 50 + i * 2                    # 50..68
        stress = 40 - i * 1.5                   # negatively correlated
        head = 1000 * (i + 1)
        for key, val, unit in (("pses_psych_healthy_pct", healthy, "pct"),
                               ("pses_high_stress_pct", stress, "pct"),
                               ("headcount", head, "count")):
            db.insert_metric(conn, agency_id=aid, doc_id=doc_id, metric_key=key,
                             period="2024", value=val, unit=unit,
                             method="harvest", status="confirmed")
    conn.commit()
    return ids


def test_correlations_and_regression(seeded):
    _synthetic_panel(seeded)
    corr = analysis.correlation_screen(seeded)
    pair = next(c for c in corr if {c["x"], c["y"]} ==
                {"pses_psych_healthy_pct", "pses_high_stress_pct"})
    assert pair["pearson"] < -0.95
    fit = analysis.size_regression(seeded, "pses_psych_healthy_pct")
    assert fit is not None and fit["n"] == 10 and fit["r2"] > 0.5


def test_ols_recovers_coefficients():
    X = [[float(x)] for x in range(1, 12)]
    y = [2.0 * x[0] + 1.0 for x in X]
    fit = analysis.ols(y, X)
    assert abs(fit["coefs"][0] - 2.0) < 1e-9
    assert abs(fit["intercept"] - 1.0) < 1e-9
    assert abs(fit["r2"] - 1.0) < 1e-9


def test_stats_and_report(seeded, tmp_path):
    _synthetic_panel(seeded)
    text = analysis.stats_for_insight(seeded)
    assert "League table" in text and "Service-wide anchors" in text
    out = analysis.render_report(seeded, tmp_path / "findings.md")
    content = Path(out).read_text(encoding="utf-8")
    assert "Federal Health Claims" in content
    assert "pses_psych_healthy_pct" in content


# ------------------------------------------------------------ runtime bits --

def test_build_tools_variants():
    modern = runtime.build_tools("claude-opus-5", 5, 5)
    assert modern[0]["type"] == "web_search_20260209"
    assert modern[1]["type"] == "web_fetch_20260209"
    legacy = runtime.build_tools("claude-haiku-4-5", 5, 5)
    assert legacy[0]["type"] == "web_search_20250305"
    assert legacy[1]["type"] == "web_fetch_20250910"
    assert runtime.build_tools("claude-opus-5", 0, 0) == []


def test_output_config_effort_rules():
    cfg = runtime._output_config("claude-sonnet-4-6", "xhigh", None)
    assert cfg["effort"] == "high"  # xhigh capped on 4.6-generation models
    cfg = runtime._output_config("claude-opus-5", "xhigh", prompts.ROSTER_SCHEMA)
    assert cfg["effort"] == "xhigh" and cfg["format"]["type"] == "json_schema"
    assert runtime._output_config("claude-haiku-4-5", "high", None) is None


def test_schemas_are_serializable():
    for schema in (prompts.ROSTER_SCHEMA, prompts.SCOUT_SCHEMA, prompts.EXTRACT_SCHEMA,
                   prompts.VERIFY_SCHEMA, prompts.INSIGHT_SCHEMA, prompts.SKEPTIC_SCHEMA):
        payload = json.dumps(schema)
        assert '"additionalProperties": false' in payload


# ------------------------------------------------------- agentguard wiring --

@pytest.mark.skipif(not HAS_TIKTOKEN, reason="agentguard requires tiktoken")
def test_guard_kills_looping_step_stream():
    from agentguard import guard

    async def looping_agent():
        for _ in range(10):
            yield {"type": "llm_turn", "tool": "llm_turn",
                   "args": '[{"tool": "web_search", "input": {"query": "same"}}]',
                   "text": "same turn"}

    async def run():
        events = []
        async for step in guard(max_cost=100.0, max_steps=50)(looping_agent)():
            events.append(step)
        return events

    events = asyncio.run(run())
    assert any(e.get("type") == "interrupt" and "loop" in str(e.get("reason", ""))
               for e in events)
    assert len(events) < 10


@pytest.mark.skipif(not HAS_TIKTOKEN, reason="agentguard requires tiktoken")
def test_guard_enforces_cost_cap():
    from agentguard import guard

    async def chatty_agent():
        for i in range(50):
            yield {"type": "llm_turn", "tool": "llm_turn", "args": f"turn:{i}",
                   "text": "verbose output " * 2000}

    async def run():
        events = []
        async for step in guard(max_cost=0.001, max_steps=100)(chatty_agent)():
            events.append(step)
        return events

    events = asyncio.run(run())
    assert any(e.get("type") == "stop" and e.get("reason") == "budget_exceeded"
               for e in events)
